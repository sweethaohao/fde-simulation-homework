"""知识库路由：文档清单、检索、按权限问答。

越域处理是这里的重点：用户口问「S07 现在什么情况」时，问题文本里带着别的门店，
必须当场拒绝并写审计，而不是让模型去编一个答案。
"""

from __future__ import annotations  # 延迟注解

import re  # 门店号识别

from fastapi import APIRouter, Depends  # 路由与依赖
from pydantic import BaseModel, Field  # 入参校验

from ..agents import qa as qa_agent  # 问答 Agent
from ..db import get_conn  # 数据库
from ..deps import allowed_store_ids, get_current_user, require_action  # 权限
from ..errors import AppError, ErrorCode, ok  # 统一响应
from ..roles import DOMAIN_LABELS  # 知识域中文名
from ..services import kb as kb_service  # 知识库
from ..services.audit import write_audit  # 越域留痕

router = APIRouter(prefix="/api/kb", tags=["knowledge"])  # 路由前缀

STORE_RE = re.compile(r"\bS\d{2}\b")  # 门店号形如 S01 / S07


class SearchIn(BaseModel):
    """检索入参。"""

    q: str = Field(min_length=1, max_length=200)  # 查询词
    domain: str | None = Field(default=None, max_length=32)  # 可选知识域


class AskIn(BaseModel):
    """问答入参。"""

    question: str = Field(min_length=2, max_length=500)  # 问题
    domain: str | None = Field(default=None, max_length=32)  # 可选知识域


@router.get("/docs")
def list_docs(user: dict = Depends(get_current_user)) -> dict:
    """列出当前用户可见的知识库文档。

    入参：user。
    出参：统一响应，含知识域与文档清单。
    失败时的行为：无可见域时返回空清单。
    """

    require_action(user, "kb.view")  # 动作权限
    with get_conn() as conn:  # 独立连接
        return ok(kb_service.list_documents(conn, user))


@router.post("/search")
def search(payload: SearchIn, user: dict = Depends(get_current_user)) -> dict:
    """知识库检索（按角色过滤）。

    入参：payload 查询词与可选域；user。
    出参：统一响应，含片段、来源文档与检索模式。
    失败时的行为：指定了不可见域时返回空结果而不是 403（避免用报错探测知识存在性）。
    """

    require_action(user, "kb.view")  # 动作权限
    with get_conn() as conn:  # 独立连接
        result = kb_service.search(conn, payload.q, user, domain=payload.domain)  # 检索
    return ok(result)


@router.post("/ask")
def ask(payload: AskIn, user: dict = Depends(get_current_user)) -> dict:
    """按权限提问。

    入参：payload 问题与可选域；user。
    出参：统一响应，含回答、引用、意图、模型来源与用到的工具。
    失败时的行为：问题中出现域外门店时 403 FORBIDDEN_SCOPE 并写审计。
    """

    require_action(user, "qa.ask")  # 动作权限
    with get_conn() as conn:  # 独立连接
        stores = set(allowed_store_ids(conn, user))  # 数据域
        mentioned = set(STORE_RE.findall(payload.question))  # 问题里提到的门店
        outside = sorted(mentioned - stores)  # 域外门店
        if outside:  # 越域提问：先留痕再拒绝
            write_audit(
                conn, actor=user, action="qa.ask", resource="store", resource_id=",".join(outside),
                decision="deny", error_code=ErrorCode.FORBIDDEN_SCOPE.value,
                detail={"mentioned": sorted(mentioned), "allowed": sorted(stores)},  # 记录比对结果
            )
            conn.commit()  # 先落审计
            raise AppError(
                ErrorCode.FORBIDDEN_SCOPE,
                f"{'、'.join(outside)} 不在你的数据域内，无法回答该门店的问题",
                status=403,
                data={"allowed_stores": sorted(stores), "hint": "跨店查询需区域经理或运营总监处理"},
            )
        result = qa_agent.answer(conn, user, payload.question, payload.domain)  # 问答主链路
        write_audit(
            conn, actor=user, action="qa.ask", resource="kb", resource_id=payload.domain or "auto",
            decision="allow", detail={
                "intent": result["intent"], "mode": result["mode"], "citations": len(result["citations"]),
                "question": payload.question[:120],  # 只记摘要，不记完整对话
            },
        )
    return ok(result)
