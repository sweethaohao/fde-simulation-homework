"""工作台、知识库与模型接入的测试。

覆盖三件事：
1. 职责卡（人话）与 ROLE_ACTIONS（硬校验）必须一致——不一致就等于对用户撒谎；
2. 知识库按角色过滤、越域问答必须被拒并留痕；
3. 模型接入只有管理员能改，且不泄漏 key。
"""

from __future__ import annotations  # 延迟注解

import os  # 读取测试库路径

import pytest  # 测试框架

from src.app.db import get_conn  # 审计核对
from src.app.deps import ROLE_ACTIONS  # 权威权限表
from src.app.roles import ROLE_PROFILES  # 职责卡


@pytest.fixture(scope="session")
def kb_seeded(prepared_db) -> int:
    """把知识库灌进测试库。

    入参：prepared_db 已建好的库。
    出参：片段总数。
    失败时的行为：切片失败直接抛错。
    """

    from scripts.seed_kb import build  # 局部导入，避免影响其他测试的导入顺序

    result = build(os.environ["APP_DB_PATH"], embed=False)  # 不生成向量，走 FTS5
    assert result["chunks"] > 50  # 至少要有实际内容
    return result["chunks"]


def test_role_cards_match_actions() -> None:
    """职责卡与权限表逐角色一致。

    入参：无。
    出参：无。
    失败时的行为：断言失败并指出差异角色。
    """

    for role, profile in ROLE_PROFILES.items():  # 逐角色比对
        actual = {action for action, roles in ROLE_ACTIONS.items() if role in roles}  # 代码允许
        declared = set(profile["can"])  # 职责卡声明
        assert actual == declared, f"{role} 职责卡与权限表不一致：差 {sorted(actual ^ declared)}"  # 必须相等


def test_workspace_me_planner(client, headers) -> None:
    """计划员工作台返回角色卡、待办与知识域。

    入参：client；headers。
    出参：无。
    失败时的行为：断言失败。
    """

    res = client.get("/api/workspace/me", headers=headers["planner"])  # 请求
    assert res.status_code == 200  # 必须成功
    data = res.json()["data"]  # 数据
    assert data["user"]["role"] == "planner"  # 角色
    assert "补货" in data["duty"]  # 职责一句话
    assert data["scope"]["type"] == "region"  # 数据域
    assert data["capabilities"], "计划员必须有可执行动作"  # 能力清单
    denied = [item["what"] for item in data["denied"]]  # 禁止项
    assert any("签核" in item for item in denied), "计划员必须明确不能签核"  # 边界
    assert data["kb_domains"], "计划员必须有可见知识域"  # 知识域
    assert "commercial" not in [d["domain"] for d in data["kb_domains"]], "计划员不应看到商务知识域"  # 域边界


def test_workspace_capabilities_match_me(client, headers) -> None:
    """工作台能力清单与 /auth/me 的动作列表一致。

    入参：client；headers。
    出参：无。
    失败时的行为：断言失败。
    """

    me = client.get("/api/auth/me", headers=headers["store_manager"]).json()["data"]  # 动作列表
    ws = client.get("/api/workspace/me", headers=headers["store_manager"]).json()["data"]  # 工作台
    assert {c["action"] for c in ws["capabilities"]} == set(me["actions"])  # 必须一致


def test_kb_docs_role_filter(client, headers, kb_seeded) -> None:
    """知识库文档按角色过滤。

    入参：client；headers；kb_seeded。
    出参：无。
    失败时的行为：断言失败。
    """

    planner = client.get("/api/kb/docs", headers=headers["planner"]).json()["data"]  # 计划员
    admin = client.get("/api/kb/docs", headers=headers["admin"]).json()["data"]  # 管理员
    assert "commercial" not in [d["domain"] for d in planner["domains"]]  # 计划员无商务域
    assert "commercial" in [d["domain"] for d in admin["domains"]]  # 管理员有
    assert len(planner["documents"]) < len(admin["documents"])  # 可见文档更少


def test_kb_ask_cross_store_denied(client, headers, kb_seeded) -> None:
    """店长问其他门店必须 403 并留痕。

    入参：client；headers；kb_seeded。
    出参：无。
    失败时的行为：断言失败。
    """

    res = client.post("/api/kb/ask", json={"question": "S07 门店现在缺哪些货？"}, headers=headers["store_manager"])
    assert res.status_code == 403  # 越域
    body = res.json()  # 响应
    assert body["error"]["code"] == "FORBIDDEN_SCOPE"  # 错误码
    with get_conn() as conn:  # 独立连接查审计
        row = conn.execute(
            "SELECT * FROM audit_logs WHERE action='qa.ask' AND decision='deny' ORDER BY audit_id DESC LIMIT 1"
        ).fetchone()  # 最新一条拒绝
    assert row and row["error_code"] == "FORBIDDEN_SCOPE"  # 审计已留痕


def test_kb_ask_domain_denied(client, headers, kb_seeded) -> None:
    """计划员问商务内容时给出权限边界回答而不是编造。

    入参：client；headers；kb_seeded。
    出参：无。
    失败时的行为：断言失败。
    """

    res = client.post("/api/kb/ask", json={"question": "正式报价单的总价是多少？"}, headers=headers["planner"])
    assert res.status_code == 200  # 允许提问，但答案是边界说明
    data = res.json()["data"]  # 数据
    assert data["mode"] == "policy"  # 权限边界模式
    assert data["denied_domain"] == "commercial"  # 命中的域
    assert "不在你的知识域内" in data["answer"]  # 明确拒绝
    assert data["citations"] == []  # 不给任何片段


def test_kb_ask_business_has_citation(client, headers, kb_seeded) -> None:
    """管理员问业务规则能拿到带引用的回答（模型不可用时降级也要有引用）。

    入参：client；headers；kb_seeded。
    出参：无。
    失败时的行为：断言失败。
    """

    res = client.post("/api/kb/ask", json={"question": "临时促销生效时为什么不能直接给建议量？"}, headers=headers["admin"])
    assert res.status_code == 200  # 成功
    data = res.json()["data"]  # 数据
    assert data["citations"], "必须带引用"  # 引用
    assert data["mode"] in ("llm", "degraded")  # 模型或规则
    assert "kb.search" in data["tools"]  # 用到了知识库工具


def test_llm_config_requires_admin(client, headers) -> None:
    """模型接入配置只有管理员可读写。

    入参：client；headers。
    出参：无。
    失败时的行为：断言失败。
    """

    assert client.get("/api/admin/llm", headers=headers["planner"]).status_code == 403  # 读
    assert client.post("/api/admin/llm", json={"provider": "ollama"}, headers=headers["planner"]).status_code == 403  # 写
    res = client.get("/api/admin/llm", headers=headers["admin"])  # 管理员可读
    assert res.status_code == 200 and res.json()["data"]["provider"] in ("ollama", "deepseek")  # 字段齐全


def test_llm_key_not_echoed(client, headers, monkeypatch) -> None:
    """保存 key 后接口只回尾号，不回明文。

    入参：client；headers；monkeypatch 用于临时清掉环境变量里的 key
          （环境变量优先级高于面板，不清理则断言的是环境变量而非面板写入值）。
    出参：无。
    失败时的行为：断言失败。
    """

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)  # 只测面板写入路径

    secret = "sk-test-1234567890abcdef"  # 测试用假 key
    res = client.post(
        "/api/admin/llm",
        json={"provider": "deepseek", "api_base": "https://api.deepseek.com", "api_model": "deepseek-chat", "api_key": secret},
        headers=headers["admin"],
    )
    assert res.status_code == 200  # 保存成功
    text = res.text  # 原始响应
    assert secret not in text, "响应不得回显明文 key"  # 不泄漏
    data = res.json()["data"]["config"]  # 配置
    assert data["key_set"] is True  # 已配置
    assert data["key_hint"].endswith(secret[-4:])  # 只回尾号
    client.post("/api/admin/llm", json={"provider": "ollama"}, headers=headers["admin"])  # 复原，避免影响后续测试
