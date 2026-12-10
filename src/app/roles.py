"""角色职责卡与动作字典：把「权限」翻译成人话。

三层权限在 deps.py 里是硬校验；这里回答用户真正关心的问题：
我是谁、我能看什么、我能做什么、我**不能**做什么（以及为什么）、我该做什么。
`ROLE_ACTIONS` 是唯一权威，职责卡只做描述，不另立一套规则——两者不一致就是 bug。
"""

from __future__ import annotations  # 延迟注解

from typing import Any  # 结构

# 知识域：与 kb_documents.domain 一一对应，决定每个角色能问到哪些知识
DOMAIN_LABELS: dict[str, str] = {
    "business": "业务与现场",
    "metric": "指标口径",
    "guardrail": "兜底与合规",
    "ops": "流程与签核",
    "data": "数据与系统",
    "commercial": "商务与报价",
}

# 动作中文名与一句话说明（前端、权限对照表共用）
ACTION_LABELS: dict[str, dict[str, str]] = {
    "dashboard.view": {"label": "查看诊断看板", "desc": "看缺货三因、账实差异与数据就绪度"},
    "metrics.view": {"label": "查看指标", "desc": "读取已签发口径的数字"},
    "graph.view": {"label": "查看溯源图谱", "desc": "沿建议→规则→证据→责任人回溯"},
    "readiness.view": {"label": "查看数据就绪度", "desc": "哪些指标缺依据、缺在哪"},
    "guardrail.view": {"label": "查看兜底规则", "desc": "f44 五类硬拦截的定义"},
    "suggestion.generate": {"label": "生成补货建议", "desc": "对某店某 SKU 出建议量"},
    "order.view": {"label": "查看单据", "desc": "按数据域看补货单据"},
    "order.submit": {"label": "提交待签核", "desc": "把草稿推进到待签核"},
    "order.update": {"label": "修改建议量", "desc": "在签核前调整最终量"},
    "order.sign": {"label": "签核单据", "desc": "批准单据，产生业务动作"},
    "order.reject": {"label": "驳回单据", "desc": "以风险为由退回"},
    "order.rebuild": {"label": "重建建议", "desc": "按最新库存与版本重算"},
    "audit.view": {"label": "查看审计日志", "desc": "谁在什么时候做了什么、被拒了什么"},
    "audit.export": {"label": "导出审计", "desc": "导出 CSV 用于复核"},
    "users.manage": {"label": "管理账号", "desc": "新建、停用、改角色与数据域"},
    "agents.view": {"label": "查看 Agent 注册表", "desc": "四个 Agent 与七个工具的边界"},
    "kb.view": {"label": "查阅知识库", "desc": "检索自己知识域内的文档片段"},
    "qa.ask": {"label": "提问", "desc": "就单据、指标、流程向 Agent 提问"},
    "llm.configure": {"label": "配置模型接入", "desc": "切换本地 Ollama / 线上 DeepSeek 并填 key"},
}

# 角色职责卡
ROLE_PROFILES: dict[str, dict[str, Any]] = {
    "admin": {
        "duty": "保证系统可用与可追溯：管账号、盯审计、看全局数据质量。",
        "focus": [
            "全局可见，但只做「管理」，不介入业务判断",
            "账号与数据域的唯一维护者，改权限必须留痕",
            "审计日志的完整性与导出",
        ],
        "can": ["dashboard.view", "metrics.view", "graph.view", "readiness.view", "guardrail.view",
                "order.view", "order.rebuild", "audit.view", "audit.export", "users.manage",
                "agents.view", "kb.view", "qa.ask", "llm.configure"],
        "cannot": [
            {"what": "签核业务单据", "why": "刻意保留人在环：管理员能改权限，若还能签核，等于一个人能闭环业务动作"},
            {"what": "生成补货建议 / 修改建议量 / 提交单据", "why": "建议与提交是计划员职责，管理员代做会让责任主体消失"},
            {"what": "驳回单据", "why": "风险否决权归商品与损耗经理，管理员不代行专业判断"},
        ],
        "kb_domains": ["business", "metric", "guardrail", "ops", "data", "commercial"],
    },
    "ops_director": {
        "duty": "对补货结果负责：决定哪些单据放行、哪些退回，并对全局指标做经营判断。",
        "focus": [
            "全局视角看缺货、账实差异与单据积压",
            "签核是唯一能产生业务动作的环节，签前必须看溯源",
            "对高风险单据可与商品与损耗经理一样行使否决，但不替计划员改数",
        ],
        "can": ["dashboard.view", "metrics.view", "graph.view", "readiness.view", "guardrail.view",
                "order.view", "order.sign", "order.reject", "order.rebuild", "agents.view", "kb.view", "qa.ask"],
        "cannot": [
            {"what": "修改建议量 / 提交单据", "why": "改数与提交是计划员的动作，总监改数会破坏「谁建议、谁负责」的链条"},
            {"what": "生成补货建议", "why": "生成权归计划员，避免自己生成再自己签核"},
            {"what": "查看与导出审计日志", "why": "审计面向管理员与损耗经理，避免被考核人自查记录"},
        ],
        "kb_domains": ["business", "metric", "guardrail", "ops"],
    },
    "loss_manager": {
        "duty": "守住损耗与合规底线：对高风险单据行使否决权，复核指标口径。",
        "focus": [
            "以风险视角审单据，重点是促销、临期、账实不符",
            "口径未签发就不出数，这一条由你签发后才解除",
            "审计日志可查，用于事后复盘",
        ],
        "can": ["dashboard.view", "metrics.view", "graph.view", "readiness.view", "guardrail.view",
                "order.view", "order.reject", "order.rebuild", "audit.view", "agents.view", "kb.view", "qa.ask"],
        "cannot": [
            {"what": "签核单据", "why": "签核权归运营总监：放行与否决必须分开，否则没有制衡"},
            {"what": "生成建议 / 改建议量", "why": "不参与建议生成，保持复核者的独立性"},
            {"what": "管理账号", "why": "账号与权限只由管理员维护"},
        ],
        "kb_domains": ["business", "metric", "guardrail", "ops", "commercial"],
    },
    "planner": {
        "duty": "把库存与销量变成可执行的补货建议，并对每一单的依据负责。",
        "focus": [
            "生成建议 → 看兜底是否命中 → 提交待签核",
            "数据域为华东区域，只能对本区域门店动手",
            "模型只是助手，最终数量由规则与服务端校验决定",
        ],
        "can": ["dashboard.view", "metrics.view", "graph.view", "readiness.view", "guardrail.view",
                "suggestion.generate", "order.view", "order.submit", "order.update", "order.rebuild",
                "kb.view", "qa.ask"],
        "cannot": [
            {"what": "签核单据", "why": "签核权归运营总监：自己建议自己签核等于没有复核"},
            {"what": "驳回单据", "why": "驳回是风险否决权，归商品与损耗经理"},
            {"what": "查看审计日志 / 管理账号", "why": "审计与账号属管理面，计划员只看业务数据"},
        ],
        "kb_domains": ["business", "guardrail", "ops", "metric"],
    },
    "store_manager": {
        "duty": "对门店货架负责：说清哪款货缺、缺在哪一环，并确认到店执行。",
        "focus": [
            "只能看本店（S01），看不到别家门店的数",
            "重点回答「后仓有货没上架」还是「真的没货」",
            "可重建建议，但不能自己生成或签核",
        ],
        "can": ["dashboard.view", "metrics.view", "graph.view", "readiness.view",
                "order.view", "order.rebuild", "kb.view", "qa.ask"],
        "cannot": [
            {"what": "查看其他门店数据", "why": "数据域锁定本店，跨店查询会被 403 并写入审计"},
            {"what": "生成建议 / 签核", "why": "门店是需求提出方与执行方，不承担补货决策"},
            {"what": "查看兜底规则原文", "why": "兜底规则面向计划与管理者，门店只需知道「被拦住了」"},
        ],
        "kb_domains": ["business", "ops", "guardrail"],
    },
    "logistics": {
        "duty": "把已签核的量送到店：关心配送节奏、在途与到店时效。",
        "focus": [
            "区域视角看已签核单据与在途库存",
            "不参与建议与签核，只对履约负责",
            "上架时效指标缺时间戳，永远显示 DATA_NOT_READY",
        ],
        "can": ["dashboard.view", "metrics.view", "graph.view", "readiness.view", "guardrail.view",
                "order.view", "order.rebuild", "kb.view", "qa.ask"],
        "cannot": [
            {"what": "生成建议 / 改量 / 签核", "why": "补货决策在计划员与总监，物流只执行"},
            {"what": "查看审计日志", "why": "审计属管理面"},
        ],
        "kb_domains": ["business", "ops", "guardrail"],
    },
    "data_engineer": {
        "duty": "保证数据可信：口径、就绪度、导入批次与 Agent 留痕。",
        "focus": [
            "全局看数据质量，指出哪些指标还缺依据",
            "维护指标口径的定义，但签发权不在你",
            "看得见 Agent 与工具的调用留痕",
        ],
        "can": ["dashboard.view", "metrics.view", "graph.view", "readiness.view",
                "agents.view", "kb.view", "qa.ask"],
        "cannot": [
            {"what": "签核 / 驳回 / 生成建议", "why": "数据工程师不介入业务判断，只对数据负责"},
            {"what": "查看或重建具体单据", "why": "你只看聚合数据与就绪度；单据是业务凭证，由计划员与门店处理"},
            {"what": "管理账号 / 查看审计", "why": "账号与审计属管理员职责"},
        ],
        "kb_domains": ["business", "metric", "data", "guardrail"],
    },
}


def profile_for(role: str) -> dict[str, Any]:
    """取角色职责卡。

    入参：role 角色代码。
    出参：职责卡字典；未知角色返回最小可见的空卡。
    失败时的行为：不抛异常。
    """

    return ROLE_PROFILES.get(role) or {
        "duty": "未定义角色", "focus": [], "can": [], "cannot": [], "kb_domains": [],
    }
