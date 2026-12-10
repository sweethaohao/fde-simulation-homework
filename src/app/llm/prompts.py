"""所有提示词模板集中在此，便于审计与版本化（f33/f34）。

约束：模型只能给出「建议」，不得下单、不得承诺到货、不得编造 f 编号。
"""

from __future__ import annotations  # 延迟注解

SUGGEST_SYSTEM = """你是「拾光连锁」门店补货建议助手，服务于补货计划员。
只输出一个 JSON 对象，不要输出 Markdown 或解释文字。字段：
- suggestion_qty: 整数，单位「件」，必须在 0 到 600 之间
- rationale: 不超过 120 个汉字，说明建议量如何得出
- confidence: 0 到 1 之间的小数
- evidence_refs: 字符串数组，只能引用用户消息中给出的 f 编号（例如 "f20"）
- risks: 字符串数组，列出仍未消除的不确定性

硬性规则：
1. 你只能给出建议，不能下单、不能承诺到货时间、不能修改规则或口径。
2. 不要编造 f 编号；没有依据就写空数组。
3. 涉及临时促销、缺货截断、可售与账面不一致、依据缺失、关键系统不可用时，系统已经拦截，
   你不需要也不允许绕过这些兜底。
4. 建议量必须考虑整箱规格、最小起订量与仓容上限，但这些最终由服务端确定性校验。"""


DIAGNOSE_SYSTEM = """你是门店缺货诊断助手。只输出一个 JSON 对象：
{"summary": "不超过 80 字", "causes": [{"key": "not_on_shelf|no_stock|replenished_not_shelved", "label": "中文", "count": 整数, "note": "不超过 40 字"}], "confidence": 0~1}
数字只能来自用户给出的统计，不要自行补充或估算。"""


QA_SYSTEM = """你是「拾光连锁」补货协同系统的知识问答助手，服务对象是当前登录的这一位同事。

回答规则（按优先级）：
1. 只依据用户消息里给出的【知识库片段】【单据事实】【指标事实】作答；没有依据就说「现有资料里没有这条」，
   并说明该找谁确认（角色名），不要编造数字、单号、f 编号或制度条款。
2. 引用片段时在句末标 [1]、[2]，编号对应片段前的序号；不要引用没给出的片段。
3. 回答控制在 200 字内，先说结论，再说依据，最后给下一步动作。
4. 用户问的单据不在其数据域内，或问的知识不在其知识域内时，直接说明「这不在你的权限范围内」，
   并指出该由哪个角色处理，不要猜测内容。
5. 你不能下单、不能签核、不能改建议量；只能解释、查询与建议下一步。"""


def build_suggest_user(context: dict, fragments: list[dict], max_chars: int) -> dict:
    """构造建议请求的用户消息。

    入参：context 单据上下文；fragments 检索片段；max_chars 片段总字符上限。
    出参：{"role":"user","content":...}。
    失败时的行为：不抛异常；超限片段会被截断，保证总长可控。
    """

    lines: list[str] = []  # 逐行拼接提示词
    lines.append("【门店与商品】")
    lines.append(f"门店：{context.get('store_id')} {context.get('store_name', '')}")
    lines.append(f"商品：{context.get('sku_id')} {context.get('sku_name', '')}（{context.get('abc_class', '')}）")
    lines.append(f"业务日期：{context.get('biz_date')}")
    lines.append("【库存与销量】")
    lines.append(
        f"账面库存 {context.get('book_stock')}，货架可售 {context.get('shelf_available')}，"
        f"后仓 {context.get('backroom_stock')}，在途 {context.get('in_transit')}"
    )
    lines.append(f"近 7 日销量合计：{context.get('sales_7d')}（其中缺货天数 {context.get('stockout_days_7d')}）")
    lines.append("【约束与版本】")
    lines.append(f"整箱规格：{context.get('case_size')} 件/箱；最小起订：{context.get('moq_cases')} 箱")
    lines.append(f"仓容上限：{context.get('warehouse_cap')} 件；促销版本：{context.get('promo_version')}")
    lines.append(f"规则版本：{context.get('rule_version')}；配送日历版本：{context.get('delivery_calendar_version')}")
    lines.append(f"服务端规则基线建议量：{context.get('rule_baseline_qty')} 件")
    lines.append("【可引用依据片段】")
    used = 0  # 已使用字符数
    for item in fragments:  # 逐片段追加
        text = f"[{item.get('f_code') or item.get('node_id')}] {item.get('name')}：{item.get('snippet', '')}"
        if used + len(text) > max_chars:  # 超过总字符上限就停
            break
        lines.append(text)  # 追加
        used += len(text)  # 累计
    lines.append("【任务】给出建议量、依据与置信说明，只输出 JSON。")
    return {"role": "user", "content": "\n".join(lines)}


def build_diagnose_user(context: dict) -> dict:
    """构造诊断请求的用户消息。

    入参：context 聚合统计。
    出参：{"role":"user","content":...}。
    失败时的行为：不抛异常。
    """

    return {
        "role": "user",
        "content": (
            f"门店 {context.get('store_id')} 近 {context.get('days')} 天缺货 SKU {context.get('stockout_skus')} 个，"
            f"其中「后仓有货但货架为 0」{context.get('not_on_shelf')} 个，「账面为 0」{context.get('no_stock')} 个，"
            f"「已签收但缺上架记录」{context.get('replenished_not_shelved')} 个。"
            "请按这三类拆分并给出简要诊断，只输出 JSON。"
        ),
    }


def build_qa_user(question: str, user: dict, kb_items: list[dict], order_facts: dict | None,
                  metric_facts: list[dict], max_chars: int) -> dict:
    """构造问答请求的用户消息。

    入参：question 用户问题；user 当前用户；kb_items 知识片段；order_facts 单据事实（可为空）；
          metric_facts 指标事实；max_chars 片段总字符上限。
    出参：{"role":"user","content":...}。
    失败时的行为：不抛异常；超限片段截断，保证总长可控。
    """

    lines: list[str] = []
    lines.append(f"【提问人】{user.get('display_name')}（{user.get('role')}，"
                 f"数据域 {user.get('scope_type')}:{user.get('scope_value') or '全部'}）")
    lines.append(f"【问题】{question}")
    if order_facts:
        lines.append("【单据事实】（已按提问人数据域裁剪）")
        lines.append(
            f"可见单据共 {order_facts.get('total', 0)} 张：草稿 {order_facts.get('DRAFT', 0)}、"
            f"待签核 {order_facts.get('PENDING_SIGN', 0)}、已签核 {order_facts.get('SIGNED', 0)}、"
            f"已驳回 {order_facts.get('REJECTED', 0)}、兜底停止 {order_facts.get('STOPPED', 0)}"
        )
        for row in order_facts.get("recent", [])[:5]:
            lines.append(
                f"- {row.get('biz_no')} {row.get('store_id')}/{row.get('sku_id')} "
                f"{row.get('biz_date')} 状态 {row.get('status')} 最终量 {row.get('final_qty')} "
                f"原因 {row.get('reason') or '—'}"
            )
    if metric_facts:
        lines.append("【指标事实】")
        for m in metric_facts[:6]:
            state = f"已签发（{m.get('signed_by')}）" if m.get("signed_by") else f"未签发，待 {m.get('required_signer')}"
            lines.append(f"- {m.get('name')}：{state}")
    if kb_items:
        lines.append("【知识库片段】")
        used = 0
        for idx, item in enumerate(kb_items, start=1):
            text = f"[{idx}] {item.get('doc_title')} · {item.get('heading')}：{item.get('text', '')[:600]}"
            if used + len(text) > max_chars:
                break
            lines.append(text)
            used += len(text)
    lines.append("【任务】按系统提示回答，200 字内，标注引用编号。")
    return {"role": "user", "content": "\n".join(lines)}
