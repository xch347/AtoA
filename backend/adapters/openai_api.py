import json
import os
from urllib.parse import urlsplit

import httpx

from ..models import provider_base
from .base import AdapterEvent, AgentAdapter, TurnResult, group_line


PRESETS = [
    ("DeepSeek 官方", "https://api.deepseek.com/v1", ["deepseek-chat", "deepseek-reasoner"]),
    ("火山方舟标准 API", "https://ark.cn-beijing.volces.com/api/v3",
     ["deepseek-v3-250324", "doubao-1-5-pro-32k-250115"]),
    ("OpenAI 官方", "https://api.openai.com/v1", ["gpt-4.1", "gpt-4.1-mini", "o4-mini"]),
    ("OpenRouter", "https://openrouter.ai/api/v1",
     ["openai/gpt-4.1", "anthropic/claude-sonnet-4", "deepseek/deepseek-r1"]),
    ("通义千问 DashScope", "https://dashscope.aliyuncs.com/compatible-mode/v1", ["qwen-max", "qwen-plus"]),
    ("硅基流动 SiliconFlow", "https://api.siliconflow.cn/v1", ["deepseek-ai/DeepSeek-V3", "deepseek-ai/DeepSeek-R1"]),
    ("本地 Ollama", "http://127.0.0.1:11434/v1", ["qwen2.5:14b", "deepseek-r1:14b"]),
]


def resolve_api_key(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("env:"):
        name = raw[4:].strip()
        key = os.environ.get(name, "").strip()
        if not key:
            raise RuntimeError(f"未设置 API Key 环境变量 {name}")
        return key
    return raw


def credentials(base, raw):
    key = resolve_api_key(raw)
    if not key and urlsplit(base).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("远程服务需要 API Key")
    if key and (not key.isascii() or not key.isprintable()):
        raise ValueError("API Key 含无效字符")
    return key, {"Authorization": f"Bearer {key}"} if key else {}


def redact(text, key):
    return text.replace(key, "****") if key else text


def error_detail(data, key):
    error = data.get("error", data) if isinstance(data, dict) else {}
    if isinstance(error, dict):
        error = error.get("message") or error.get("detail")
    return redact(error, key)[:500] if isinstance(error, str) else ""


async def check_response(response, key, retry_fields=()):
    if response.is_success:
        return []
    await response.aread()
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code in (400, 422):
        unsupported = [name for name in retry_fields if name in response.text.lower()]
        if unsupported:
            return unsupported
    reason = "认证失败，请检查 API Key" if response.status_code in (401, 403) else "服务商请求失败"
    raise RuntimeError(f"{reason}（HTTP {response.status_code}）{error_detail(data, key)}")


async def fetch_provider_models(base_url: str, api_key: str) -> list[dict]:
    base = provider_base(base_url)
    key, headers = credentials(base, api_key)
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(base + "/models", headers=headers)
            await check_response(response, key)
            rows = response.json()["data"]
            if not isinstance(rows, list):
                raise TypeError
    except httpx.HTTPError:
        raise RuntimeError("无法连接模型服务，请检查 API Base URL 和网络") from None
    except (ValueError, TypeError, KeyError):
        raise RuntimeError("服务商未返回有效的模型列表，请手动填写模型 ID") from None
    ids = {redact(m["id"], key) for m in rows if isinstance(m, dict) and isinstance(m.get("id"), str)}
    return [{"id": mid, "label": mid} for mid in sorted(ids, key=str.casefold)]


def chat_messages(agent, prompt):
    messages = [{"role": "system", "content": prompt}]
    for m in agent["full_history"]:
        own = m.get("agent_id") == agent["id"]
        role = "assistant" if own else "user"
        text = m["content"] if own else group_line(m)
        if messages[-1]["role"] == role:
            messages[-1]["content"] += "\n" + text
        else:
            messages.append({"role": role, "content": text})
    hint = agent.get("mention_hint", "")
    if messages[-1]["role"] != "user":
        messages.append({"role": "user", "content": hint or "请根据群聊记录决定是否回应。"})
    elif hint:
        messages[-1]["content"] += "\n" + hint
    return messages


async def read_stream(response, key, emit):
    result = TurnResult(session_id="api")
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        if not data:
            continue
        try:
            chunk = json.loads(data)
        except ValueError:
            raise RuntimeError("服务商返回了无效的 SSE 数据") from None
        if chunk.get("error"):
            raise RuntimeError("模型调用失败：" + error_detail(chunk, key))
        usage = chunk.get("usage")
        if usage:
            result.usage = {dest: usage[src] for src, dest in (
                ("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"),
                ("total_tokens", "total_tokens")) if isinstance(usage.get(src), int)}
        if not chunk.get("choices"):
            continue
        delta = chunk["choices"][0].get("delta") or {}
        if delta.get("reasoning_content") or delta.get("reasoning"):
            await emit(AdapterEvent(result.text, "深度思考中…"))
        if delta.get("content"):
            result.text = redact(result.text + delta["content"], key)
            await emit(AdapterEvent(result.text))
    if not result.text.strip():
        raise RuntimeError("模型未返回有效正文，请检查模型 ID 和流式接口")
    return result


class OpenAIAPI(AgentAdapter):
    stateless = True

    async def list_models(self, cwd):
        return {"models": [], "efforts": ["low", "medium", "high"],
                "presets": [{"name": name, "base_url": url, "models": models}
                            for name, url, models in PRESETS]}

    async def turn(self, agent, prompt, cwd, emit):
        base = provider_base(agent["api_base_url"])
        key, headers = credentials(base, agent.get("api_key", ""))
        payload = {"model": agent["model"], "messages": chat_messages(agent, prompt),
                   "stream": True, "stream_options": {"include_usage": True}}
        if agent.get("effort"):
            payload["reasoning_effort"] = agent["effort"]
        optional = {"stream_options", "reasoning_effort"}.intersection(payload)
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                while True:
                    async with client.stream("POST", base + "/chat/completions",
                                             json=payload, headers=headers) as response:
                        remove = await check_response(response, key, optional)
                        if not remove:
                            return await read_stream(response, key, emit)
                        for name in remove:
                            del payload[name]
                        optional.clear()  # Only retry once, before any stream data.
        except httpx.HTTPError:
            raise RuntimeError("模型服务连接失败或超时，请检查 API Base URL 和网络") from None
