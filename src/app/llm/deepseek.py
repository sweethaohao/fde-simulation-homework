"""DeepSeek（OpenAI 兼容）客户端：线上 MVP 的模型接入。

为什么要这个文件：本地部署实际接入 Ollama；线上沙箱里没有显卡、跑不动 9B 模型，
测评期间改用 DeepSeek API 作为演示模型。两者共用同一套 Agent 与提示词，
只在这里换传输层，业务代码不感知。

约束：
1. 只在本包内出现 httpx（R9）；
2. API key 只从环境变量或管理面板（库内配置）读取，不打印、不写日志、不回显；
3. 失败一律抛 LlmUnavailable，由上层降级为规则基线，不阻断主链路。
"""

from __future__ import annotations  # 延迟注解

import os  # 读取 API key 环境变量
import time  # 计时
from typing import Any  # 返回结构

import httpx  # 仅允许在 llm 包内使用

from ..config import settings  # 端点与模型名
from .ollama import LlmUnavailable  # 复用同一异常类型，调用方只认这一种


def api_key(explicit: str | None = None) -> str:
    """取得 API key。

    入参：explicit 管理面板临时传入的 key（可为空）。
    出参：key 字符串（可能为空串）。
    失败时的行为：不抛异常；空串由调用方判定为未配置。
    """

    if explicit:  # 面板显式传入优先
        return explicit.strip()
    return (os.environ.get(settings.llm.api_key_env, "") or "").strip()  # 其次读环境变量


def _max_tokens(format_json: bool) -> int:
    """按任务类型给 max_tokens。

    入参：format_json 是否要求 JSON 输出。
    出参：生成上限。JSON 任务（补货建议）留足 reasoning + 正文的空间，
          否则会被推理过程吃满额度、正文为空。
    失败时的行为：不抛异常。
    """

    base = max(1, int(settings.llm.num_predict))  # 配置值兜底
    return max(base, 900) if format_json else base  # JSON 任务抬到 900


def chat(messages: list[dict], format_json: bool = True, *, api_base: str | None = None,
         model: str | None = None, key: str | None = None, timeout: int | None = None) -> dict:
    """调用 DeepSeek 对话接口。

    入参：messages OpenAI 风格消息；format_json 是否要求 JSON 对象；其余为可覆盖的接入参数。
    出参：{content, thinking, tokens, duration_ms, model}（与 Ollama 客户端同构）。
    失败时的行为：未配置 key、网络异常、非 2xx、空内容统一抛 LlmUnavailable。
    """

    token = api_key(key)  # 取 key
    if not token:  # 没 key 直接按不可用处理，不发无意义请求
        raise LlmUnavailable("未配置 DeepSeek API key")
    base = (api_base or settings.llm.api_base).rstrip("/")  # 端点去掉尾部斜杠
    used_model = model or settings.llm.api_model  # 模型名
    budget = _max_tokens(format_json)  # 首次生成额度
    # 刻意不发 response_format={"type":"json_object"}：该端点在 JSON 模式下会把全部额度耗在
    # reasoning 上，content 为空、finish_reason=length（实测 420/1200 两档均如此）。
    # JSON 约束改由系统提示词承担，解析端已容忍 ```json 代码块与前后缀说明。
    started = time.perf_counter()  # 开始计时
    body: dict[str, Any] = {}
    content = ""
    for attempt in range(2):  # 额度耗尽导致空正文时，放大额度重试一次（推理型模型会吃满额度）
        payload: dict[str, Any] = {
            "model": used_model,
            "messages": messages,
            "temperature": settings.llm.temperature,  # 与本地保持同一采样参数
            "max_tokens": budget,
            "stream": False,
        }
        try:
            with httpx.Client(timeout=timeout or settings.llm.api_timeout_seconds) as client:  # 独立连接
                resp = client.post(
                    f"{base}/chat/completions",
                    json=payload,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
                resp.raise_for_status()
                body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:  # 网络/解析异常统一降级
            raise LlmUnavailable(str(exc)) from exc
        choices = body.get("choices") or []  # 兼容缺字段
        if not choices:  # 无候选视为失败
            raise LlmUnavailable("模型未返回候选结果")
        choice = choices[0]  # 首个候选
        content = ((choice.get("message") or {}).get("content") or "").strip()  # 正文
        if content:  # 拿到正文就结束
            break
        if choice.get("finish_reason") != "length":  # 不是额度问题，重试也没意义
            break
        budget = budget * 3  # 放大额度再试一次
    if not content:  # 空内容按失败处理，避免下游解析出空建议
        raise LlmUnavailable("模型返回空 content（额度耗尽或输出为空）")
    usage = body.get("usage") or {}  # token 统计
    return {
        "content": content,
        "thinking": "",  # 该接口不返回思考过程
        "tokens": int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0),
        "duration_ms": int((time.perf_counter() - started) * 1000),
        "model": body.get("model") or used_model,
    }


def embed(texts: list[str]) -> list[list[float]]:
    """嵌入接口（DeepSeek 未提供）。

    入参：texts 文本列表。
    出参：不返回。
    失败时的行为：恒抛 LlmUnavailable，检索层据此降级为 FTS5 关键词检索。
    """

    raise LlmUnavailable("DeepSeek 不提供嵌入接口，检索降级为 FTS5")


def health(*, api_base: str | None = None, key: str | None = None, model: str | None = None) -> dict:
    """探测线上模型是否可用。

    入参：api_base / key / model 可覆盖当前配置（管理面板校验时用）。
    出参：{ok, detail, models}。
    失败时的行为：不抛异常，返回 ok=false 与原因。
    """

    token = api_key(key)  # 取 key
    if not token:  # 未配置
        return {"ok": False, "detail": "未配置 API key", "models": []}
    base = (api_base or settings.llm.api_base).rstrip("/")  # 端点
    try:
        with httpx.Client(timeout=8) as client:  # 探测要快
            resp = client.get(f"{base}/models", headers={"Authorization": f"Bearer {token}"})
            resp.raise_for_status()
            names = [m.get("id") for m in resp.json().get("data", [])]  # 可用模型
    except (httpx.HTTPError, ValueError) as exc:  # 探测失败
        return {"ok": False, "detail": str(exc)[:200], "models": []}
    wanted = model or settings.llm.api_model  # 期望模型（运行时配置优先）
    return {"ok": bool(names), "detail": "" if names else "端点未返回模型列表", "models": names[:20], "model_ready": wanted in names}
