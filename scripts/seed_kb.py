"""把交付文档、指标口径与兜底规则切片灌入知识库（幂等）。

为什么需要这一步：Agent 要能「查阅分析」的不只是图谱里的规则节点，
还包括访谈原文、流程断点、口径定义与合规红线。这些内容散落在 docs/ 下，
不切片就检索不到，用户问「为什么这么定」时只能编。

权限设计：每个文档声明 domain（知识域）与 roles（可见角色），
片段继承文档声明。商务报价只给管理员与损耗经理——越域提问会被拒并留痕，
这本身就是一个可演示的权限点。

用法：python scripts/seed_kb.py [--db data/mvp.db] [--no-embed]
"""

from __future__ import annotations  # 延迟注解

import argparse  # 命令行
import json  # roles / f_codes
import re  # 标题与 f 编号
import sys  # 导入路径
from pathlib import Path  # 路径

ROOT = Path(__file__).resolve().parents[1]  # 仓库根
if str(ROOT) not in sys.path:  # 允许直接运行
    sys.path.insert(0, str(ROOT))

from src.app.db import connect, init_schema, now_iso  # noqa: E402  # 连接与建表
from src.app.services.retrieval import cjk_tokens  # noqa: E402  # 中文二元组切分

F_CODE_RE = re.compile(r"\bf\d{2}\b")  # f 编号
HEAD_RE = re.compile(r"^(#{1,3})\s+(.+)$")  # Markdown 一至三级标题
MAX_CHUNK_CHARS = 900  # 单片段字符上限，过长会稀释检索精度

# 文档 → (doc_id, 标题, 知识域, 可见角色)。路径不存在时跳过，不报错。
DOCS: list[tuple[str, str, str, str, list[str]]] = [
    ("docs/门店补货与库存协同-业务挖掘报告.md", "kb-business-mining", "业务挖掘报告", "business", ["all"]),
    ("docs/门店补货与库存协同-现场调研报告.md", "kb-field-survey", "现场调研报告", "business", ["all"]),
    ("docs/discovery-report.md", "kb-discovery", "业务发现台账（f00–f55）", "business", ["all"]),
    ("docs/作业内容分析/01-2-baseline-value-hypothesis.md", "kb-value-hypothesis", "基线价值假设", "business", ["all"]),
    ("docs/作业内容分析/01-3-project-charter-stakeholder-map.md", "kb-charter", "项目章程与干系人地图", "ops", ["all"]),
    ("docs/作业内容分析/02-1-interview-record-role-map.md", "kb-interview", "访谈记录与角色地图", "business", ["all"]),
    ("docs/作业内容分析/02-2-current-process-flow.md", "kb-process", "现状流程与断点", "ops", ["all"]),
    ("docs/作业内容分析/02-3-four-source-convergence.md", "kb-convergence", "四来源收敛", "business", ["all"]),
    ("docs/门店补货与库存协同-智能体系统-提示词.md", "kb-agent-prompt", "智能体系统提示词与约束", "data",
     ["admin", "data_engineer", "ops_director", "loss_manager"]),
    ("docs/上线部署说明.md", "kb-deploy", "上线部署说明", "data", ["admin", "data_engineer"]),
    ("docs/报价包/练6-正式报价单.csv", "kb-quote", "正式报价单（商务）", "commercial", ["admin", "loss_manager"]),
]

# 指标口径与兜底规则的可见角色（口径透明，但需要懂业务的人看）
METRIC_ROLES = ["all"]
GUARDRAIL_ROLES = ["planner", "ops_director", "loss_manager", "admin", "data_engineer"]


def split_markdown(text: str) -> list[tuple[str, str]]:
    """按标题切分 Markdown。

    入参：text 原文。
    出参：[(heading, body)]，超长块按空行再切。
    失败时的行为：不抛异常；空文档返回空列表。
    """

    blocks: list[tuple[str, str]] = []
    heading = "概述"
    buffer: list[str] = []

    def flush() -> None:
        """把当前缓冲写入 blocks（内部函数）。"""

        body = "\n".join(buffer).strip()
        if body:
            for piece in _split_long(body):
                blocks.append((heading, piece))
        buffer.clear()

    for line in text.splitlines():
        match = HEAD_RE.match(line.strip())
        if match:  # 遇到新标题：先落盘上一段
            flush()
            heading = line.strip().lstrip("#").strip()
            continue
        buffer.append(line)
    flush()
    return blocks


def _split_long(body: str) -> list[str]:
    """把超长文本按空行切成若干段。

    入参：body 文本。
    出参：字符串列表，每段尽量不超过 MAX_CHUNK_CHARS。
    失败时的行为：不抛异常。
    """

    if len(body) <= MAX_CHUNK_CHARS:
        return [body]
    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for para in body.split("\n\n"):
        if size + len(para) > MAX_CHUNK_CHARS and current:  # 超限先落盘
            pieces.append("\n\n".join(current).strip())
            current, size = [], 0
        current.append(para)
        size += len(para) + 2
    if current:  # 收尾
        pieces.append("\n\n".join(current).strip())
    return [p for p in pieces if p]


def split_csv(text: str) -> list[tuple[str, str]]:
    """把 CSV 按行块切片（商务文档不适合按段切）。

    入参：text 原文。
    出参：[(heading, body)]。
    失败时的行为：不抛异常。
    """

    lines = [ln for ln in text.splitlines() if ln.strip()]  # 去空行
    if not lines:
        return []
    header = lines[0]  # 表头一起带上，否则片段失去列含义
    blocks: list[tuple[str, str]] = []
    step = 12  # 每块 12 行
    for i in range(1, len(lines), step):
        body = "\n".join([header] + lines[i:i + step])
        blocks.append((f"明细 {i}–{min(i + step - 1, len(lines) - 1)}", body))
    return blocks


def _write(conn, doc_id: str, title: str, domain: str, roles: list[str], source: str,
           blocks: list[tuple[str, str]]) -> int:
    """写入一个文档及其片段。

    入参：conn；文档元数据；blocks 切片结果。
    出参：写入片段数。
    失败时的行为：SQL 异常向上抛出。
    """

    created = now_iso()
    roles_json = json.dumps(roles, ensure_ascii=False)
    summary = ""
    for _, body in blocks:  # 跳过平台导出模板那几行，取第一段有实质内容的文字做摘要
        if "导出时间" in body or "项目练习" in body or len(body) < 40:
            continue
        summary = " ".join(body.split())[:160]
        break
    if not summary and blocks:  # 兜底：实在没有就用首段
        summary = " ".join(blocks[0][1].split())[:160]
    conn.execute(
        "INSERT OR REPLACE INTO kb_documents(doc_id,title,domain,source_path,roles,summary,chunk_count,created_at,is_synthetic)"
        " VALUES (?,?,?,?,?,?,?,?,1)",
        (doc_id, title, domain, source, roles_json, summary, len(blocks), created),
    )
    for seq, (heading, body) in enumerate(blocks, start=1):
        chunk_id = f"{doc_id}#{seq:03d}"
        f_codes = sorted(set(F_CODE_RE.findall(body)))
        conn.execute(
            "INSERT OR REPLACE INTO kb_chunks(chunk_id,doc_id,seq,heading,text,domain,roles,f_codes,created_at,is_synthetic)"
            " VALUES (?,?,?,?,?,?,?,?,?,1)",
            (chunk_id, doc_id, seq, heading, body, domain, roles_json,
             json.dumps(f_codes, ensure_ascii=False), created),
        )
        conn.execute("INSERT INTO kb_fts(chunk_id, text) VALUES (?,?)",
                     (chunk_id, " ".join(cjk_tokens(f"{title} {heading} {body}"))))
    return len(blocks)


def _write_structured(conn) -> int:
    """把指标口径与兜底规则转成知识片段。

    入参：conn。
    出参：写入片段数。
    失败时的行为：表缺失时返回 0（不阻断文档入库）。
    """

    created = now_iso()
    count = 0
    metrics = conn.execute("SELECT * FROM metric_definitions").fetchall()
    if metrics:  # 每个指标一段：口径、排除规则、签发状态
        blocks = []
        for m in metrics:
            body = (
                f"指标：{m['name']}（{m['metric_code']}）\n"
                f"分子：{m['numerator_def']}\n分母：{m['denominator_def']}\n"
                f"统计周期：{m['period']}\n排除规则：{m['exclusion_rule']}\n"
                f"签发状态：{'已签发，签发人 ' + (m['signed_by'] or '') if m['signed_by'] else '未签发，不出数（R10），待 ' + (m['required_signer'] or '') + ' 签发'}\n"
                f"证据编号：{m['evidence_f']}\n备注：{m['notes'] or ''}"
            )
            blocks.append((m["name"], body))
        count += _write(conn, "kb-metrics", "指标口径定义（5 项）", "metric", METRIC_ROLES,
                        "metric_definitions", blocks)

    try:
        from src.app.agents.guardrail import GUARDRAIL_RULES  # 运行时导入，避免循环依赖
    except Exception:  # 取不到规则就跳过
        return count
    blocks = []
    for rule in GUARDRAIL_RULES:
        body = (
            f"规则：{rule.get('title') or rule.get('rule_code')}（{rule.get('rule_code')}）\n"
            f"触发条件：{rule.get('condition') or ''}\n处置：{rule.get('action') or ''}\n"
            f"接手人：{rule.get('owner_name') or ''}（{rule.get('owner_role') or ''}）\n"
            f"证据编号：{rule.get('f_code', 'f44')}"
        )
        blocks.append((rule.get("title") or rule.get("rule_code"), body))
    if blocks:
        count += _write(conn, "kb-guardrails", "兜底规则 f44（五类硬拦截）", "guardrail", GUARDRAIL_ROLES,
                        "agents/guardrail.py", blocks)
    return count


def build(db_path: str, embed: bool = True) -> dict:
    """重建知识库。

    入参：db_path 数据库路径；embed 是否生成向量（本地 Ollama 可用时才有意义）。
    出参：{documents, chunks, embedded, skipped}。
    失败时的行为：SQL 异常向上抛出；嵌入失败只记录不抛。
    """

    conn = connect(db_path)
    init_schema(conn)
    for table in ("kb_fts", "kb_embeddings", "kb_chunks", "kb_documents"):  # 幂等：先清后灌
        conn.execute(f"DELETE FROM {table}")
    total_chunks = 0
    docs_done = 0
    skipped: list[str] = []
    for rel, doc_id, title, domain, roles in DOCS:
        path = ROOT / rel
        if not path.exists():  # 允许文档未就绪
            skipped.append(rel)
            continue
        text = path.read_text(encoding="utf-8-sig", errors="ignore")
        blocks = split_csv(text) if path.suffix.lower() == ".csv" else split_markdown(text)
        total_chunks += _write(conn, doc_id, title, domain, roles, rel, blocks)
        docs_done += 1
    total_chunks += _write_structured(conn)  # 结构化知识
    docs_done += 2
    conn.commit()

    embedded = 0
    if embed:  # 向量化：本地有 nomic-embed-text 才会成功
        embedded = _embed_all(conn)
    conn.close()
    return {"documents": docs_done, "chunks": total_chunks, "embedded": embedded, "skipped": skipped}


def _embed_all(conn) -> int:
    """为全部片段生成向量（失败则跳过，检索降级 FTS5）。

    入参：conn。
    出参：成功向量化的片段数。
    失败时的行为：不抛异常。
    """

    from src.app.llm import provider  # 局部导入，避免脚本在无配置时启动失败
    rows = conn.execute("SELECT chunk_id, text FROM kb_chunks").fetchall()
    done = 0
    for i in range(0, len(rows), 16):  # 分批，避免单次请求过大
        batch = rows[i:i + 16]
        try:
            vectors = provider.embed([r["text"][:1200] for r in batch])
        except Exception as exc:  # 模型不可用：记录后跳过
            print(f"[kb] 跳过向量化：{str(exc)[:120]}")
            return done
        for row, vec in zip(batch, vectors):
            conn.execute(
                "INSERT OR REPLACE INTO kb_embeddings(chunk_id,vector,model,created_at) VALUES (?,?,?,?)",
                (row["chunk_id"], json.dumps(vec), "nomic-embed-text", now_iso()),
            )
            done += 1
        conn.commit()
    return done


def main() -> None:
    """命令行入口。"""

    parser = argparse.ArgumentParser(description="重建知识库")
    parser.add_argument("--db", default="data/mvp.db", help="数据库路径")
    parser.add_argument("--no-embed", action="store_true", help="只切片不生成向量")
    args = parser.parse_args()
    result = build(args.db, embed=not args.no_embed)
    print(f"[kb] 文档 {result['documents']} 份、片段 {result['chunks']} 条、向量 {result['embedded']} 条")
    if result["skipped"]:
        print(f"[kb] 跳过缺失文档：{', '.join(result['skipped'])}")


if __name__ == "__main__":
    main()
