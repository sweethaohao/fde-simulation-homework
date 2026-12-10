"""知识库检索：片段级权限过滤 + 向量/FTS5 双通道。

与图谱检索的区别：图谱回答「这条建议凭什么」，知识库回答「我们为什么这么定规矩」。
权限落在**片段**上（kb_chunks.roles），不是整库放开：同一个知识库里，
商务报价片段只有管理员与损耗经理查得到，门店 SOP 片段七个角色都能查。
"""

from __future__ import annotations  # 延迟注解

import json  # roles / f_codes 解析

from ..config import settings  # top_k
from ..llm import provider  # 嵌入
from ..roles import DOMAIN_LABELS, profile_for  # 知识域中文名与角色可见域
from .retrieval import cjk_tokens  # 复用中文二元组切分


def visible_domains(user: dict) -> list[dict]:
    """当前用户可见的知识域。

    入参：user 当前用户。
    出参：[{domain, label}]。
    失败时的行为：未知角色返回空列表。
    """

    codes = profile_for(user["role"]).get("kb_domains") or []  # 职责卡里声明的可见域
    return [{"domain": code, "label": DOMAIN_LABELS.get(code, code)} for code in codes]  # 补中文名


def _role_clause(alias: str) -> str:
    """构造角色过滤 SQL 片段。

    入参：alias 表别名。
    出参：`EXISTS (...)` 形式的条件串（参数用 ? 占位）。
    失败时的行为：不抛异常。
    """

    return (
        f"EXISTS (SELECT 1 FROM json_each({alias}.roles) WHERE value IN ('all', ?))"
    )  # roles 是 JSON 数组，json_each 展开后判断


def _fts_search(conn, query: str, user: dict, top_k: int, domain: str | None) -> list[dict]:
    """知识库关键词检索。

    入参：conn；query；user；top_k；domain 可选知识域。
    出参：[{chunk_id, doc_id, heading, text, domain, score, source}]。
    失败时的行为：FTS 语法异常时返回空列表（降级不报错）。
    """

    tokens = cjk_tokens(query)[:16]  # 限制 token 数
    if not tokens:  # 空查询
        return []
    match = " OR ".join('"' + t.replace('"', '') + '"' for t in tokens)  # 引号包裹降低语法风险
    sql = f"""
        SELECT c.chunk_id, c.doc_id, c.heading, c.text, c.domain, c.f_codes, bm25(kb_fts) AS score
        FROM kb_fts
        JOIN kb_chunks c ON c.chunk_id = kb_fts.chunk_id
        WHERE kb_fts MATCH ? AND {_role_clause('c')}
    """
    params: list = [match, user["role"]]  # MATCH + 角色
    if domain:  # 限定知识域
        sql += " AND c.domain = ?"
        params.append(domain)
    sql += " ORDER BY score LIMIT ?"  # bm25 分数越小越相关
    params.append(top_k * 3)  # 多取一些候选，用于覆盖度重排
    try:
        rows = conn.execute(sql, params).fetchall()
    except Exception:  # FTS 表缺失/语法错误时静默降级
        return []
    query_set = set(tokens)  # 查询 token 集合
    phrase = query.strip()  # 完整查询串，用于短语命中加权
    ranked: list[dict] = []
    for r in rows:  # 逐条计算覆盖度：二元组切分后单 token 命中噪声大，必须重排
        heading = r["heading"] or ""
        body = r["text"] or ""
        haystack = set(cjk_tokens(f"{heading} {body}"))  # 片段 token 集合
        coverage = len(query_set & haystack) / max(1, len(query_set))  # 正文覆盖度
        heading_hit = len(query_set & set(cjk_tokens(heading))) / max(1, len(query_set))  # 标题覆盖度
        bm25_norm = 1.0 / (1.0 + abs(float(r["score"] or 0)))  # bm25 归一化
        phrase_bonus = 0.1 if (phrase and (phrase in body or phrase in heading)) else 0.0  # 整串命中
        ranked.append({
            "chunk_id": r["chunk_id"], "doc_id": r["doc_id"], "heading": heading,
            "text": body, "domain": r["domain"],
            "f_codes": json.loads(r["f_codes"] or "[]"),
            "score": round(0.45 * coverage + 0.20 * bm25_norm + 0.25 * heading_hit + phrase_bonus, 4),
            "source": "fts5", "coverage": round(coverage, 3),
        })
    ranked.sort(key=lambda x: (x["score"], x["coverage"]), reverse=True)  # 标题与短语命中优先
    return ranked[:top_k]


def _vector_search(conn, query: str, user: dict, top_k: int, domain: str | None) -> tuple[list[dict], bool]:
    """知识库向量检索。

    入参：conn；query；user；top_k；domain。
    出参：([结果], 是否走了向量通道)。
    失败时的行为：嵌入不可用返回 ([], False)，由关键词通道兜底。
    """

    try:
        qvec = provider.embed([query])[0]  # 查询向量
    except provider.LlmUnavailable:  # 本地无嵌入（或线上 provider 不提供嵌入）→ 降级
        return [], False
    sql = f"SELECT chunk_id, vector FROM kb_embeddings WHERE EXISTS (SELECT 1 FROM kb_chunks c WHERE c.chunk_id = kb_embeddings.chunk_id AND {_role_clause('c')})"
    params: list = [user["role"]]
    if domain:  # 限定知识域
        sql += " AND EXISTS (SELECT 1 FROM kb_chunks c2 WHERE c2.chunk_id = kb_embeddings.chunk_id AND c2.domain = ?)"
        params.append(domain)
    rows = conn.execute(sql, params).fetchall()  # 候选向量（规模小，全量算）
    scored: list[tuple[float, str]] = []
    for row in rows:
        try:
            vec = json.loads(row["vector"])
        except json.JSONDecodeError:
            continue
        scored.append((_cosine(qvec, vec), row["chunk_id"]))
    scored.sort(reverse=True)
    results: list[dict] = []
    for score, chunk_id in scored[:top_k]:
        row = conn.execute("SELECT * FROM kb_chunks WHERE chunk_id = ?", (chunk_id,)).fetchone()
        if row and score > 0:
            results.append({
                "chunk_id": row["chunk_id"], "doc_id": row["doc_id"], "heading": row["heading"] or "",
                "text": row["text"], "domain": row["domain"],
                "f_codes": json.loads(row["f_codes"] or "[]"),
                "score": round(score, 4), "source": "vector",
            })
    return results, True


def _cosine(a: list[float], b: list[float]) -> float:
    """余弦相似度。

    入参：a、b 等长向量。
    出参：[-1,1] 浮点。
    失败时的行为：维度不一致返回 0。
    """

    import math  # 局部导入，避免与检索主流程耦合
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def search(conn, query: str, user: dict, top_k: int | None = None,
           domain: str | None = None) -> dict:
    """知识库混合检索（按角色过滤）。

    入参：conn；query；user；top_k；domain。
    出参：{mode, degraded, items, visible_domains}。
    失败时的行为：不抛异常；任一通道失败返回另一通道结果。
    """

    k = top_k or settings.retrieval.top_k  # 条数
    domains = [d["domain"] for d in visible_domains(user)]  # 可见域
    if not domains:  # 没有可见域直接返回空
        return {"mode": "none", "degraded": True, "items": [], "visible_domains": []}
    if domain and domain not in domains:  # 指定了不可见域：按空处理，不越权
        return {"mode": "none", "degraded": True, "items": [], "visible_domains": visible_domains(user)}
    vec_items, vec_ok = _vector_search(conn, query, user, k, domain)  # 向量通道
    fts_items = _fts_search(conn, query, user, k, domain)  # 关键词通道
    merged: dict[str, dict] = {}
    for item in vec_items + fts_items:  # 去重取高分
        current = merged.get(item["chunk_id"])
        if current is None or item["score"] > current["score"]:
            merged[item["chunk_id"]] = item
    items = sorted(merged.values(), key=lambda x: x["score"], reverse=True)[:k]
    for item in items:  # 补文档标题，前端引用要显示来源
        doc = conn.execute("SELECT title FROM kb_documents WHERE doc_id = ?", (item["doc_id"],)).fetchone()
        item["doc_title"] = doc["title"] if doc else item["doc_id"]
        item["domain_label"] = DOMAIN_LABELS.get(item["domain"], item["domain"])
    return {
        "mode": "hybrid" if vec_ok else "fts5",
        "degraded": not vec_ok,
        "items": items,
        "visible_domains": visible_domains(user),
    }


def list_documents(conn, user: dict) -> dict:
    """列出当前用户可见的知识库文档。

    入参：conn；user。
    出参：{domains:[...], documents:[...]}。
    失败时的行为：不抛异常。
    """

    domains = visible_domains(user)  # 可见域
    if not domains:  # 无可见域
        return {"domains": [], "documents": []}
    marks = ",".join("?" for _ in domains)  # 占位符
    rows = conn.execute(
        f"""
        SELECT d.doc_id, d.title, d.domain, d.summary, d.chunk_count, d.source_path
        FROM kb_documents d
        WHERE d.domain IN ({marks})
          AND EXISTS (SELECT 1 FROM json_each(d.roles) WHERE value IN ('all', ?))
        ORDER BY d.domain, d.doc_id
        """,
        [d["domain"] for d in domains] + [user["role"]],
    ).fetchall()
    docs = [{
        "doc_id": r["doc_id"], "title": r["title"], "domain": r["domain"],
        "domain_label": DOMAIN_LABELS.get(r["domain"], r["domain"]),
        "summary": r["summary"] or "", "chunk_count": r["chunk_count"], "source_path": r["source_path"] or "",
    } for r in rows]
    for d in domains:  # 每个域补文档数，前端好分组
        d["doc_count"] = sum(1 for doc in docs if doc["domain"] == d["domain"])
    return {"domains": domains, "documents": docs}


def get_documents_by_role(conn, role: str) -> list[dict]:
    """权限对照用：按角色粗查可见文档（不做用户级校验）。

    入参：conn；role。
    出参：文档数组。
    失败时的行为：不抛异常。
    """

    rows = conn.execute(
        """
        SELECT doc_id, title, domain FROM kb_documents
        WHERE EXISTS (SELECT 1 FROM json_each(roles) WHERE value IN ('all', ?))
        ORDER BY domain, doc_id
        """,
        (role,),
    ).fetchall()
    return [dict(r) for r in rows]
