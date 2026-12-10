"""问答 Agent：按权限查阅「单据 + 知识库 + 指标」，给出带引用的回答。

它是第五个 Agent，也是唯一同时接触三类事实的 Agent：
- 单据事实：按用户数据域裁剪（店长只看本店，计划员只看本区域）
- 知识事实：按用户知识域裁剪（商务报价只有管理员与损耗经理能查到）
- 指标事实：口径与签发状态（未签发只报状态，不给数）

模型不可用时走确定性模板回答，标注 degraded；三种事实仍然照常给，
所以「规则基线」在这个 Agent 上不是残废版，只是少了润色。
"""

from __future__ import annotations  # 延迟注解

from . import registry  # 留痕
from ..config import settings  # 上下文上限
from ..deps import ROLE_NAMES, allowed_store_ids  # 数据域与角色名
from ..llm import prompts, provider  # 提示词与模型分发
from ..roles import DOMAIN_LABELS, ROLE_PROFILES  # 知识域与角色可见域
from ..services import kb  # 知识库

# 意图关键词（确定性分类，不交给模型判断——分类错了会答错权限范围）
ORDER_WORDS = ("单据", "待签", "签核", "驳回", "草稿", "积压", "待办", "我这", "订单", "数量")
METRIC_WORDS = ("指标", "缺货率", "账实", "周转", "报废", "口径", "时效", "出数")

# 问题 → 知识域：命中即限定在该域检索；该域不可见时直接说明边界，不让模型去猜
DOMAIN_HINTS: list[tuple[str, tuple[str, ...]]] = [
    ("commercial", ("报价", "总价", "付款", "折扣", "人天", "单价", "实施成本", "年服务费", "合同", "预算")),
    ("metric", ("指标", "口径", "缺货率", "账实", "周转", "报废", "时效", "分子", "分母", "签发")),
    ("guardrail", ("兜底", "拦截", "红线", "合规", "促销", "f44", "停止建议")),
    ("data", ("部署", "接口", "数据库", "字段", "技术", "模型", "ollama", "deepseek", "上线", "知识库")),
    ("ops", ("流程", "审批", "职责", "角色", "会议", "交接", "谁签", "工作范围")),
]


def guess_domain(question: str) -> str | None:
    """按关键词猜测问题所属知识域。

    入参：question 用户问题。
    出参：知识域代码，或 None（未命中则全域检索）。
    失败时的行为：不抛异常。
    """

    for domain, words in DOMAIN_HINTS:  # 按优先级顺序命中即返回
        if any(word in question for word in words):
            return domain
    return None


def _order_facts(conn, user: dict) -> dict:
    """统计当前用户可见的单据事实。

    入参：conn；user。
    出参：{total, DRAFT, PENDING_SIGN, SIGNED, REJECTED, STOPPED, recent, stores}。
    失败时的行为：SQL 异常向上抛出。
    """

    stores = allowed_store_ids(conn, user)  # 数据域内门店
    empty = {"DRAFT": 0, "PENDING_SIGN": 0, "SIGNED": 0, "REJECTED": 0, "STOPPED": 0,
             "total": 0, "recent": [], "stores": stores}
    if not stores:  # 无可见门店
        return empty
    marks = ",".join("?" for _ in stores)  # 占位符
    rows = conn.execute(
        f"SELECT status, COUNT(*) AS n FROM replenishment_orders WHERE store_id IN ({marks}) GROUP BY status",
        stores,
    ).fetchall()  # SQL 聚合，避免列表接口的 200 条上限导致统计偏小
    counter = {r["status"]: r["n"] for r in rows}
    recent = [dict(r) for r in conn.execute(
        f"""SELECT biz_no, store_id, sku_id, biz_date, status, final_qty, reason
            FROM replenishment_orders WHERE store_id IN ({marks})
            ORDER BY created_at DESC LIMIT 5""",
        stores,
    ).fetchall()]  # 最近五单
    payload = {status: counter.get(status, 0) for status in
               ("DRAFT", "PENDING_SIGN", "SIGNED", "REJECTED", "STOPPED")}
    payload.update({"total": sum(counter.values()), "recent": recent, "stores": stores})
    return payload


def _metric_facts(conn) -> list[dict]:
    """读取指标口径与签发状态。

    入参：conn。
    出参：[{name, signed_by, required_signer}]。
    失败时的行为：表缺失时返回空列表。
    """

    try:
        rows = conn.execute(
            "SELECT name, signed_by, required_signer FROM metric_definitions ORDER BY metric_code"
        ).fetchall()
    except Exception:  # 表不存在时不影响问答
        return []
    return [dict(r) for r in rows]


def _rule_answer(user: dict, question: str, kb_items: list[dict], orders: dict | None,
                 metrics: list[dict]) -> str:
    """模型不可用时的模板回答。

    入参：user；question；kb_items；orders 单据事实（可为空）；metrics 指标事实。
    出参：回答文本。
    失败时的行为：不抛异常。
    """

    parts: list[str] = []
    if kb_items:
        top = kb_items[0]
        parts.append(f"《{top['doc_title']}·{top['heading']}》的相关段落：{top['text'][:180]}…")
        if len(kb_items) > 1:
            parts.append(f"另有 {len(kb_items) - 1} 条片段可查（{', '.join(i['doc_title'] for i in kb_items[1:3])}）。")
    else:
        parts.append("现有资料里没有直接对应的段落，建议找对应责任人确认。")
    if orders is not None:
        parts.append(
            f"你可见的单据共 {orders['total']} 张：待签核 {orders['PENDING_SIGN']}、草稿 {orders['DRAFT']}、"
            f"已签核 {orders['SIGNED']}、已驳回 {orders['REJECTED']}、兜底停止 {orders['STOPPED']}。"
        )
    if metrics:
        unsigned = [m["name"] for m in metrics if not m["signed_by"]]
        if unsigned:
            parts.append(f"口径状态：{('、'.join(unsigned))} 尚未签发，按 R10 不出数。")
    parts.append("（模型未接通，以上为规则回答；接入 Ollama 或 DeepSeek 后会自动补充推理与引用。）")
    return "".join(parts)


def answer(conn, user: dict, question: str, domain: str | None = None) -> dict:
    """回答一次提问。

    入参：conn；user；question；domain 可选知识域限定。
    出参：{answer, citations, intent, mode, provider, model, tokens, duration_ms, facts, tools}。
    失败时的行为：模型异常时降级为模板回答；不向调用方抛模型错误。
    """

    allowed_domains = {d["domain"] for d in kb.visible_domains(user)}  # 我的知识域
    guessed = guess_domain(question)  # 问题落在哪个域
    target_domain = domain or guessed  # 显式指定优先
    if target_domain and target_domain not in allowed_domains:  # 域不可见：直接说边界，不让模型猜
        label = DOMAIN_LABELS.get(target_domain, target_domain)
        who = [ROLE_NAMES.get(r, r) for r, prof in ROLE_PROFILES.items()
               if target_domain in (prof.get("kb_domains") or [])]  # 该由谁看
        text = (
            f"「{label}」这一块不在你的知识域内，我不能替你查阅或推断具体内容。"
            f"这类问题请找 {('、'.join(who) or '管理员')} 处理；"
            f"你可见的知识域是：{('、'.join(DOMAIN_LABELS.get(d, d) for d in sorted(allowed_domains)))}。"
        )
        registry.record_run(
            "tool", agent="qa", tool="kb.search", input_summary=question[:120],
            output_summary=f"知识域越权被拒：{target_domain}", status="denied",
            detail={"requested": target_domain, "allowed": sorted(allowed_domains)},
        )
        return {
            "answer": text, "citations": [], "intent": "permission", "mode": "policy",
            "degraded": False, "provider": provider.effective()["provider"], "model": None,
            "tokens": 0, "duration_ms": 0,
            "facts": {"orders": None, "metrics": [], "kb_mode": "blocked",
                      "visible_domains": kb.visible_domains(user)},
            "tools": ["kb.search"], "denied_domain": target_domain,
        }

    want_orders = any(w in question for w in ORDER_WORDS)  # 是否问单据
    want_metrics = any(w in question for w in METRIC_WORDS)  # 是否问指标
    intent = "orders" if want_orders and not want_metrics else ("metrics" if want_metrics else "knowledge")

    search_result = kb.search(conn, question, user, top_k=4, domain=target_domain)  # 知识检索（自带角色过滤）
    registry.record_run(
        "tool", agent="qa", tool="kb.search",
        input_summary=question[:120],
        output_summary=f"{len(search_result['items'])} 条，mode={search_result['mode']}",
        status="ok", detail={"degraded": search_result["degraded"], "domain": domain},
    )
    orders = _order_facts(conn, user) if want_orders else None  # 单据事实按需取
    if orders is not None:
        registry.record_run(
            "tool", agent="qa", tool="orders.query", input_summary=question[:120],
            output_summary=f"{orders['total']} 张单据", status="ok",
            detail={"stores": len(orders["stores"])},
        )
    metrics = _metric_facts(conn) if want_metrics else []  # 指标事实按需取
    if metrics:
        registry.record_run(
            "tool", agent="qa", tool="metrics.query", input_summary=question[:120],
            output_summary=f"{len(metrics)} 项口径", status="ok", detail={},
        )

    citations: list[dict] = []
    seen_docs: dict[str, int] = {}  # 同一份文档最多引两条，避免四条引用全来自同一页
    for item in search_result["items"]:
        used = seen_docs.get(item["doc_id"], 0)
        if used >= 2 or len(citations) >= 4:  # 控制引用条数与重复度
            continue
        seen_docs[item["doc_id"]] = used + 1
        citations.append({
            "chunk_id": item["chunk_id"], "doc_id": item["doc_id"], "doc_title": item["doc_title"],
            "heading": item["heading"], "domain": item["domain"], "domain_label": item["domain_label"],
            "text": item["text"][:400], "f_codes": item["f_codes"], "score": item["score"],
        })  # 引用卡片

    messages = [
        {"role": "system", "content": prompts.QA_SYSTEM},
        prompts.build_qa_user(question, user, search_result["items"], orders, metrics,
                              settings.llm.max_context_chars),
    ]
    mode = "llm"
    meta = {"provider": provider.effective()["provider"], "model": None, "tokens": 0, "duration_ms": 0}
    try:
        reply = provider.chat(messages, format_json=False)  # 自然语言回答，不强制 JSON
        text = reply["content"].strip()
        meta.update({"model": reply["model"], "tokens": reply["tokens"], "duration_ms": reply["duration_ms"]})
        registry.record_run(
            "llm", agent="qa", input_summary=question[:120], output_summary=text[:200],
            duration_ms=reply["duration_ms"], tokens=reply["tokens"], status="ok",
            detail={"provider": reply.get("provider"), "model": reply["model"]},
        )
    except provider.LlmUnavailable as exc:  # 模型不可用 → 模板回答
        text = _rule_answer(user, question, citations, orders, metrics)
        mode = "degraded"
        registry.record_run(
            "llm", agent="qa", input_summary=question[:120], output_summary="模型不可用，规则回答",
            status="degraded", detail={"error": str(exc)[:200], "provider": meta["provider"]},
        )

    return {
        "answer": text,
        "citations": citations,
        "intent": intent,
        "mode": mode,
        "degraded": mode == "degraded",
        "provider": meta["provider"],
        "model": meta["model"],
        "tokens": meta["tokens"],
        "duration_ms": meta["duration_ms"],
        "facts": {
            "orders": orders,
            "metrics": metrics,
            "kb_mode": search_result["mode"],
            "visible_domains": search_result["visible_domains"],
        },
        "tools": ["kb.search"] + (["orders.query"] if orders is not None else [])
                 + (["metrics.query"] if metrics else []) + ["llm.chat"],
    }
