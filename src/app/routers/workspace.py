"""工作台路由：把「我是谁、我能做什么、我不能做什么、我该做什么」一次说清。

前端登录后的首屏用它渲染角色卡与待办。它不替代 deps 的硬校验，
只是把同一份 ROLE_ACTIONS / ROLE_PROFILES 用人话展示出来——
用户看到「我不能签核」和真的去签核被 403，必须是一致的。
"""

from __future__ import annotations  # 延迟注解

from fastapi import APIRouter, Depends  # 路由与依赖

from ..agents import registry  # 模型状态与 Agent 清单
from ..db import get_conn  # 数据库
from ..deps import ROLE_ACTIONS, ROLE_NAMES, allowed_store_ids, get_current_user, scope_payload  # 权限
from ..errors import ok  # 统一响应
from ..llm import provider  # 当前模型
from ..roles import ACTION_LABELS, DOMAIN_LABELS, ROLE_PROFILES, profile_for  # 职责卡
from ..services import kb  # 知识域

router = APIRouter(prefix="/api/workspace", tags=["workspace"])  # 路由前缀


def _order_counts(conn, user: dict) -> dict:
    """按数据域统计单据状态（SQL 聚合，不受列表接口的 200 条上限影响）。

    入参：conn；user。
    出参：{DRAFT, PENDING_SIGN, SIGNED, REJECTED, STOPPED, total}。
    失败时的行为：无可见门店时返回全 0。
    """

    stores = allowed_store_ids(conn, user)  # 数据域
    counts = {status: 0 for status in ("DRAFT", "PENDING_SIGN", "SIGNED", "REJECTED", "STOPPED")}
    counts["total"] = 0
    if not stores:  # 无可见门店
        return counts
    marks = ",".join("?" for _ in stores)  # 占位符
    rows = conn.execute(
        f"SELECT status, COUNT(*) AS n FROM replenishment_orders WHERE store_id IN ({marks}) GROUP BY status",
        stores,
    ).fetchall()  # 按状态聚合
    for row in rows:
        if row["status"] in counts:
            counts[row["status"]] = row["n"]
        counts["total"] += row["n"]
    return counts


def _todos(conn, user: dict, counts: dict) -> list[dict]:
    """按角色生成待办清单。

    入参：conn；user；counts 单据状态计数。
    出参：[{key, title, count, hint, view, action}]，count 为 0 的也保留（让人知道本职范围）。
    失败时的行为：不抛异常。
    """

    role = user["role"]
    items: list[dict] = []

    if role == "planner":
        items.append({"key": "draft", "title": "草稿待提交", "count": counts["DRAFT"],
                      "hint": "生成建议后提交，等待运营总监签核", "view": "replenish", "action": "order.submit"})
        items.append({"key": "pending", "title": "待签核跟进", "count": counts["PENDING_SIGN"],
                      "hint": "签核前仍可修改建议量", "view": "replenish", "action": "order.update"})
    elif role == "ops_director":
        items.append({"key": "sign", "title": "待你签核", "count": counts["PENDING_SIGN"],
                      "hint": "签核是唯一会产生业务动作的环节，签前先看溯源", "view": "replenish", "action": "order.sign"})
    elif role == "loss_manager":
        items.append({"key": "review", "title": "待复核单据", "count": counts["PENDING_SIGN"],
                      "hint": "重点看促销、临期与账实不符", "view": "replenish", "action": "order.reject"})
        items.append({"key": "stopped", "title": "兜底停止待确认", "count": counts["STOPPED"],
                      "hint": "命中 f44 五类，已停止自动建议，等待人工确认", "view": "replenish", "action": "order.reject"})
    elif role == "store_manager":
        items.append({"key": "incoming", "title": "本店待签核/待确认", "count": counts["PENDING_SIGN"] + counts["SIGNED"],
                      "hint": "核对到店量与货架执行情况", "view": "replenish", "action": "order.view"})
    elif role == "logistics":
        items.append({"key": "deliver", "title": "已签核待配送", "count": counts["SIGNED"],
                      "hint": "按配送日历安排到店，签收后回传", "view": "replenish", "action": "order.view"})
    elif role == "data_engineer":
        unsigned = conn.execute("SELECT COUNT(*) AS n FROM metric_definitions WHERE signed_by IS NULL").fetchone()["n"]
        items.append({"key": "unsigned", "title": "未签发口径", "count": unsigned,
                      "hint": "口径未签发不出数（R10），需业务方签发", "view": "dashboard", "action": "metrics.view"})
        items.append({"key": "readiness", "title": "就绪度缺口", "count": len(
            conn.execute("SELECT 1 FROM metric_definitions WHERE signed_by IS NULL").fetchall()),
                      "hint": "缺时间戳与缺分母的指标集中在溯源页", "view": "trace", "action": "readiness.view"})
    elif role == "admin":
        denied = conn.execute("SELECT COUNT(*) AS n FROM audit_logs WHERE decision = 'deny'").fetchone()["n"]
        items.append({"key": "denied", "title": "越权尝试留痕", "count": denied,
                      "hint": "被拒的动作都在审计里，可导出复核", "view": "admin", "action": "audit.view"})
        users = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        items.append({"key": "users", "title": "在册账号", "count": users,
                      "hint": "账号与数据域的唯一维护者", "view": "admin", "action": "users.manage"})
    return items


@router.get("/me")
def workspace_me(user: dict = Depends(get_current_user)) -> dict:
    """当前用户的工作台数据。

    入参：user 依赖注入。
    出参：统一响应，含角色卡、能力清单、禁止项、待办、知识域与模型状态。
    失败时的行为：未登录由依赖抛 401。
    """

    profile = profile_for(user["role"])  # 职责卡
    with get_conn() as conn:  # 独立连接
        scope = scope_payload(conn, user)  # 数据域
        counts = _order_counts(conn, user)  # 单据计数
        todos = _todos(conn, user, counts)  # 待办
        doms = kb.visible_domains(user)  # 知识域
        for dom in doms:  # 补文档数，工作台直接展示「我能查几份」
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM kb_documents WHERE domain = ?", (dom["domain"],)
            ).fetchone()
            dom["doc_count"] = row["n"] if row else 0
    actions = sorted(a for a, roles in ROLE_ACTIONS.items() if user["role"] in roles)  # 后端权威动作
    capabilities = [{
        "action": action,
        "label": ACTION_LABELS.get(action, {}).get("label", action),
        "desc": ACTION_LABELS.get(action, {}).get("desc", ""),
    } for action in actions]  # 转人话
    model = provider.effective()  # 顶部状态条用
    return ok({
        "user": {
            "user_id": user["user_id"], "username": user["username"], "display_name": user["display_name"],
            "role": user["role"], "role_name": ROLE_NAMES.get(user["role"], user["role"]),
        },
        "duty": profile["duty"],
        "focus": profile["focus"],
        "scope": scope,
        "capabilities": capabilities,
        "denied": profile["cannot"],
        "todos": todos,
        "order_counts": counts,
        "kb_domains": doms,
        "model": {
            "provider": model["provider"], "provider_label": model["provider_label"],
            "model": model["model"], "key_set": model["key_set"],
            "local_equivalent": model["local_equivalent"],
        },
    })


@router.get("/roles")
def roles_matrix(user: dict = Depends(get_current_user)) -> dict:
    """全角色权限对照表（所有登录用户可看，权限边界本来就该透明）。

    入参：user。
    出参：统一响应，含角色、职责、关键动作的允许矩阵。
    失败时的行为：未登录由依赖抛 401。
    """

    key_actions = ["suggestion.generate", "order.update", "order.submit", "order.sign",
                   "order.reject", "audit.view", "users.manage", "llm.configure"]  # 最容易混淆的八项
    rows = []
    for role, prof in ROLE_PROFILES.items():  # 逐角色生成一行
        rows.append({
            "role": role, "role_name": ROLE_NAMES.get(role, role), "duty": prof["duty"],
            "allowed": {action: (role in ROLE_ACTIONS.get(action, set())) for action in key_actions},
            "cannot": prof["cannot"],
        })
    return ok({
        "actions": [{"action": a, **ACTION_LABELS.get(a, {})} for a in key_actions],
        "roles": rows,
        "knowledge_domains": DOMAIN_LABELS,
        "model": provider.effective(),
        "agents": registry.registry_payload()["agents"],
    })
