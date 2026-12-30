"""Minimal streaming Chat Completions client. Do not retain private reasoning or raw errors."""

import asyncio
import json
from weakref import WeakKeyDictionary
from urllib.parse import urlparse

import httpx

from .config import base_url, public_config, setting


_clients = WeakKeyDictionary()


def connection():
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if not client or client.is_closed:
        client = _clients[loop] = httpx.AsyncClient(trust_env=False)
    return client


async def close():
    client = _clients.pop(asyncio.get_running_loop(), None)
    if client:
        await client.aclose()


class ModelError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


async def stream(messages, tools):
    config = public_config()
    base = base_url()
    host = urlparse(base)
    if host.scheme != "https" and host.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ModelError("请为模型配置 HTTPS 接口。")
    headers = {"Authorization": "Bearer " + setting("LLM_API_KEY")}
    body = dict(
        model=config["model"],
        messages=messages,
        tools=tools,
        stream=True,
        stream_options={"include_usage": True},
        temperature=0.15,
        max_tokens=3000,
    )
    # With no usable initial evidence the caller offers just the question tool.
    if len(tools) == 1 and tools[0]["function"]["name"] == "ask_merchant":
        body["tool_choice"] = "required"
    if host.hostname == "api.deepseek.com":
        body["thinking"] = {"type": "disabled"}
    calls = {}
    content = ""
    usage = {}
    finish = None
    done = False
    client = connection()
    timeout = float(setting("LLM_TIMEOUT", "50"))
    async with client.stream(
        "POST", base + "/chat/completions", headers=headers, json=body, timeout=timeout
    ) as resp:
        if resp.status_code != 200:
            reason = {
                401: "密钥无效",
                402: "余额不足",
                403: "暂无权限",
                404: "请检查接口地址或模型名",
                429: "请求过于频繁",
            }.get(resp.status_code, "暂时不可用")
            raise ModelError(f"模型服务{reason}（HTTP {resp.status_code}）。", resp.status_code)
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                done = True
                break
            data = json.loads(payload)
            if data.get("usage"):
                usage = data["usage"]
            if not data.get("choices"):
                continue
            choice = data["choices"][0]
            finish = choice.get("finish_reason") or finish
            delta = choice.get("delta") or {}
            for part in delta.get("tool_calls") or []:
                i = part["index"]
                call = calls.setdefault(
                    i, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                )
                if part.get("id"):
                    call["id"] = part["id"]
                for key in ("name", "arguments"):
                    call["function"][key] += (part.get("function") or {}).get(key) or ""
            if chunk := delta.get("content"):
                content += chunk
                if not calls:
                    yield "text", chunk
    if finish is None and content.strip() and not calls and done:
        finish = "stop"
    if finish not in ("stop", "tool_calls"):
        raise ModelError(
            f"响应未完成，结束标记 {finish or 'missing'}，工具数 {len(calls)}，正文长度 {len(content)}"
        )
    reply = {"role": "assistant", "content": content or None}
    if calls:
        reply["tool_calls"] = list(calls.values())
    yield "reply", (reply, usage)
