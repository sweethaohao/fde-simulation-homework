"""模型接入分发层：本地 Ollama 与线上 DeepSeek 共用同一套调用契约。

设计取舍：
1. 业务代码只认 `provider.chat()` / `provider.embed()` / `provider.health()`，不判断 provider；
2. 当前生效的 provider、端点、模型名可由管理面板在**运行时**修改，写入 `app_settings`，
   不需要重新部署——测评现场换模型或换 key 是必要能力；
3. API key 只存在库/环境变量里，对外只返回「是否已配置 + 尾号 4 位」。

本地部署实际接入 Ollama；线上 MVP 用 DeepSeek API 作为演示模型。这是一句事实陈述，
不是降级：两者都走真实模型推理，规则基线只在模型确实不可达时才接管。
"""

from __future__ import annotations  # 延迟注解

import os  # 环境变量命中判断
from typing import Any  # 结构

from ..config import settings  # 静态配置（默认值）
from ..db import get_conn, now_iso  # 运行时配置读写
from . import deepseek  # 线上客户端
from . import ollama  # 本地客户端
from .ollama import LlmUnavailable  # 共用异常

# 运行时覆盖项的键名（写进 app_settings）
KEY_PROVIDER = "llm.provider"
KEY_API_BASE = "llm.api_base"
KEY_API_MODEL = "llm.api_model"
KEY_API_KEY = "llm.api_key"  # 演示环境存库；生产应改用密钥管理服务

_CACHE: dict[str, str] = {}  # 进程内缓存，避免每次请求都查库
_LOADED = False  # 是否已从库加载过


def _load() -> None:
    """从 app_settings 载入运行时覆盖项（只做一次）。

    入参：无。
    出参：无。
    失败时的行为：库不可用时静默使用静态配置（启动早期表可能尚未建好）。
    """

    global _LOADED  # 需要修改模块级标志
    if _LOADED:  # 已加载
        return
    try:
        with get_conn() as conn:  # 独立连接
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()  # 全部覆盖项
    except Exception:  # 表不存在/库损坏都不应阻断启动
        return
    for row in rows:  # 写入缓存
        _CACHE[row["key"]] = row["value"]
    _LOADED = True  # 标记完成


def _api_key() -> str:
    """取得当前生效的 API key。

    入参：无。
    出参：key 字符串（可能为空）。
    失败时的行为：不抛异常。
    """

    _load()  # 确保运行时配置已载入
    env_key = (os.environ.get(settings.llm.api_key_env, "") or "").strip()  # 环境变量优先，便于部署注入
    return env_key or _CACHE.get(KEY_API_KEY, "").strip()  # 其次用面板写入库里的值


def effective() -> dict[str, Any]:
    """当前生效的模型接入配置。

    入参：无。
    出参：{provider, model, base_url, key_set, key_hint, provider_label}。
    失败时的行为：不抛异常。
    """

    _load()  # 懒加载
    provider = _CACHE.get(KEY_PROVIDER, settings.llm.provider).strip()  # 运行时覆盖优先
    key = _api_key()  # 当前 key
    if provider == "deepseek":  # 线上
        return {
            "provider": "deepseek",
            "provider_label": "DeepSeek API（线上演示）",
            "model": _CACHE.get(KEY_API_MODEL, settings.llm.api_model),
            "base_url": _CACHE.get(KEY_API_BASE, settings.llm.api_base),
            "key_set": bool(key),
            "key_hint": ("****" + key[-4:]) if len(key) >= 8 else "",
            "local_equivalent": f"本地部署实际接入 Ollama {settings.llm.chat_model}",
        }
    return {
        "provider": "ollama",
        "provider_label": "Ollama 本地模型",
        "model": settings.llm.chat_model,
        "base_url": settings.llm.base_url,
        "key_set": True,  # 本地不需要 key
        "key_hint": "",
        "local_equivalent": f"本地部署实际接入 Ollama {settings.llm.chat_model}",
    }


def save(*, provider: str | None = None, api_base: str | None = None, api_model: str | None = None,
         api_key: str | None = None, actor: str = "") -> dict[str, Any]:
    """保存运行时接入配置。

    入参：provider/api_base/api_model/api_key 可选；actor 操作人（审计用）。
    出参：保存后的 effective()。
    失败时的行为：provider 非法时抛 ValueError；库写入失败向上抛出。
    """

    if provider is not None and provider not in ("ollama", "deepseek"):  # 只接受两个已知实现
        raise ValueError("provider 只支持 ollama 或 deepseek")
    updates: dict[str, str] = {}
    if provider is not None:  # 逐个字段组装
        updates[KEY_PROVIDER] = provider
    if api_base:  # 空值不覆盖，便于只改一项
        updates[KEY_API_BASE] = api_base.rstrip("/")
    if api_model:
        updates[KEY_API_MODEL] = api_model
    if api_key:  # 空串表示"不改"，避免误清空
        updates[KEY_API_KEY] = api_key
    with get_conn() as conn:  # 写库
        for key, value in updates.items():
            conn.execute(
                """
                INSERT INTO app_settings(key, value, updated_by, updated_at) VALUES (?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by, updated_at=excluded.updated_at
                """,
                (key, value, actor, now_iso()),
            )
    _CACHE.update(updates)  # 同步内存
    return effective()  # 返回最新状态


def chat(messages: list[dict], format_json: bool = True) -> dict:
    """按当前 provider 调用对话模型。

    入参：messages 消息列表；format_json 是否要求 JSON 输出。
    出参：{content, thinking, tokens, duration_ms, model, provider}。
    失败时的行为：任何不可用都抛 LlmUnavailable（上层据此降级并标注 degraded）。
    """

    conf = effective()  # 当前配置
    if conf["provider"] == "deepseek":  # 线上：端点与模型必须取自运行时配置，不能回落到静态默认值
        result = deepseek.chat(messages, format_json, key=_api_key(),
                               api_base=conf["base_url"], model=conf["model"])  # 运行时配置优先
    else:  # 本地
        result = ollama.chat(messages, format_json)
    result["provider"] = conf["provider"]  # 回带来源，便于留痕与前端展示
    return result


def embed(texts: list[str]) -> list[list[float]]:
    """按当前 provider 生成向量。

    入参：texts 文本列表。
    出参：向量列表。
    失败时的行为：DeepSeek 无嵌入接口、Ollama 不可达时均抛 LlmUnavailable（检索降级 FTS5）。
    """

    conf = effective()  # 当前配置
    if conf["provider"] == "deepseek":  # 线上
        return deepseek.embed(texts)  # 恒抛，交给检索层降级
    return ollama.embed(texts)


def health() -> dict:
    """探测当前模型接入是否可用。

    入参：无。
    出参：{ok, detail, models, provider, model}。
    失败时的行为：不抛异常。
    """

    conf = effective()  # 当前配置
    if conf["provider"] == "deepseek":  # 线上
        probe = deepseek.health(api_base=conf["base_url"], key=_api_key(), model=conf["model"])  # 探测运行时端点
    else:  # 本地
        probe = ollama.health()
    return {**probe, "provider": conf["provider"], "model": conf["model"]}
