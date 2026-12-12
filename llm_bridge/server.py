"""本地模型网关：一个进程，对外只开一个 OpenAI 兼容地址。

    python custom_nodes/ComfyUi-clh-Tool/llm_bridge/server.py

把节点或别的工具的 base_url 指到 http://127.0.0.1:8787/v1 就行。上游可以是
OpenAI Chat 或 Anthropic Messages，凭据只从环境变量 / 令牌文件读：

    UPSTREAM_PROTOCOL    openai | anthropic          默认 openai
    UPSTREAM_BASE        https://api.deepseek.com/v1
    UPSTREAM_KEY         直接写密钥
    UPSTREAM_KEY_FILE    密钥文件，改完下次请求即生效（优先于 UPSTREAM_KEY）
    UPSTREAM_MODEL       上游不给 /v1/models 时，用这个当默认模型名
    BRIDGE_TOKEN         进来那一侧的 Bearer，留空则不校验
    BRIDGE_LISTEN        默认 127.0.0.1:8787
    UPSTREAM_READ_TIMEOUT  相邻数据块的最长等待秒数，默认 300

本脚本不读取也不解密 ~/.workbuddy/keyblob，上游凭据由你自己提供。
"""

import argparse
import asyncio
import json
import os
import time
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web

# 上游偶发失败，退避一次就够；真挂了重试也救不回来。
RETRY_STATUS = {429, 500, 502, 503, 504, 529}

# Anthropic 的 stop_reason 到 OpenAI finish_reason 的映射。
FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool_calls"}


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _anthropic_content(content):
    if isinstance(content, str):
        return content
    blocks = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            blocks.append({"type": "text", "text": part.get("text", "")})
            continue
        if part.get("type") != "image_url":
            continue
        url = (part.get("image_url") or {}).get("url", "")
        if not url.startswith("data:"):
            continue  # Anthropic 只吃 base64，不吃图床地址
        head, data = url.split(",", 1)
        mime = head[5:].split(";")[0] or "image/jpeg"
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
    return blocks


class Upstream:
    def __init__(self, protocol, base, key, key_file, default_model):
        self.protocol = protocol
        self.base = base.rstrip("/")
        self.key = key
        self.key_file = Path(key_file).expanduser() if key_file else None
        self.default_model = default_model
        self._cached = (None, "")

    def token(self):
        if self.key_file is not None:
            try:
                mtime = self.key_file.stat().st_mtime_ns
            except OSError:
                mtime = None
            if mtime is not None and mtime != self._cached[0]:
                self._cached = (mtime, self.key_file.read_text(encoding="utf-8").strip())
            if self._cached[1]:
                return self._cached[1]
        return self.key

    def reload(self):
        self._cached = (None, "")

    def models_url(self):
        # Anthropic 没有约定模型列表，只在它自己的 /v1/models 上碰运气。
        return self.base + "/models" if self.base.endswith("/v1") else self.base + "/v1/models"

    def chat_url(self):
        if self.protocol == "anthropic":
            return self.base + "/messages" if self.base.endswith("/v1") else self.base + "/v1/messages"
        if self.base.endswith("/chat/completions"):
            return self.base
        return self.base + "/chat/completions"

    def headers(self):
        token = self.token()
        if self.protocol == "anthropic":
            # 国内中转有的只认 x-api-key，有的只认 Bearer，两个都发。
            return {
                "x-api-key": token,
                "Authorization": f"Bearer {token}",
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def convert(self, body):
        if self.protocol == "openai":
            return dict(body)

        system_parts, messages = [], []
        for message in body.get("messages", []):
            role = message.get("role")
            content = message.get("content")
            if role == "system":
                system_parts.append(_text_of(content))
                continue
            messages.append(
                {
                    "role": "assistant" if role == "assistant" else "user",
                    "content": _anthropic_content(content),
                }
            )
        payload = {
            "model": body.get("model") or self.default_model,
            "max_tokens": body.get("max_tokens") or 4096,  # Anthropic 必填
            "messages": messages,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        for source, target in (("temperature", "temperature"), ("top_p", "top_p")):
            if body.get(source) is not None:
                payload[target] = body[source]
        stop = body.get("stop")
        if stop:
            payload["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
        return payload


def _completion(model, content, reasoning, finish, usage):
    message = {"role": "assistant", "content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": usage,
    }


def _usage(usage):
    prompt = usage.get("input_tokens") or usage.get("prompt_tokens") or 0
    completion = usage.get("output_tokens") or usage.get("completion_tokens") or 0
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def _from_anthropic(data, model):
    text, reasoning = [], []
    for block in data.get("content", []):
        if block.get("type") == "text":
            text.append(block.get("text", ""))
        elif block.get("type") == "thinking":
            reasoning.append(block.get("thinking", ""))
    return _completion(
        data.get("model") or model,
        "".join(text),
        "".join(reasoning),
        FINISH.get(data.get("stop_reason"), "stop"),
        _usage(data.get("usage") or {}),
    )


def _chunk(chunk_id, model, delta=None, finish=None):
    return {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}],
    }


async def _lines(response):
    # 按行读，别按 chunk 切——SSE 的一行经常跨两个 chunk。
    while True:
        raw = await response.content.readline()
        if not raw:
            return
        yield raw.decode("utf-8", "replace").rstrip("\r\n")


async def _send(upstream, session, payload):
    # 换令牌和退避各给一次机会，两者互不占用额度。
    auth_retried = backoff_retried = False
    while True:
        response = await session.post(upstream.chat_url(), json=payload, headers=upstream.headers())
        if response.status in (401, 403) and not auth_retried:
            auth_retried = True
            upstream.reload()  # 令牌可能是刚换进文件的
            response.close()
            continue
        if response.status in RETRY_STATUS and not backoff_retried:
            backoff_retried = True
            delay = response.headers.get("Retry-After")
            response.close()
            await _sleep(delay)
            continue
        return response


async def _sleep(retry_after):
    try:
        delay = float(retry_after)
    except (TypeError, ValueError):
        delay = 1.0
    await asyncio.sleep(min(max(delay, 0.2), 10.0))


def _authorized(request):
    expected = os.environ.get("BRIDGE_TOKEN", "").strip()
    if not expected:
        return True
    given = request.headers.get("Authorization", "")
    given = given[7:].strip() if given.startswith("Bearer ") else given.strip()
    if not given:
        given = request.headers.get("x-api-key", "").strip()
    return given == expected


async def health(request):
    upstream = request.app["upstream"]
    return web.json_response(
        {
            "ok": True,
            "protocol": upstream.protocol,
            "base": upstream.base,
            "chat_url": upstream.chat_url(),
            "has_token": bool(upstream.token()),
        }
    )


async def models(request):
    upstream = request.app["upstream"]
    data = []
    timeout = aiohttp.ClientTimeout(total=5)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            async with session.get(upstream.models_url(), headers=upstream.headers()) as response:
                if response.status == 200:
                    payload = await response.json()
                    entries = payload.get("data") or payload.get("models") or []
                    for entry in entries:
                        if isinstance(entry, dict):
                            name = entry.get("id") or entry.get("slug") or entry.get("name")
                        else:
                            name = entry
                        if name:
                            data.append({"id": name, "object": "model", "owned_by": upstream.protocol})
        except (aiohttp.ClientError, ValueError, TimeoutError):
            pass
    if not data and upstream.default_model:
        data.append({"id": upstream.default_model, "object": "model", "owned_by": upstream.protocol})
    return web.json_response({"object": "list", "data": data})


async def chat(request):
    if not _authorized(request):
        return web.json_response({"error": {"message": "bridge 要求 BRIDGE_TOKEN，请求未带或不对"}}, status=401)

    body = await request.json()
    upstream = request.app["upstream"]
    payload = upstream.convert(body)
    stream = bool(body.get("stream"))
    payload["stream"] = stream
    model = payload.get("model") or upstream.default_model

    timeout = aiohttp.ClientTimeout(
        total=None, sock_read=float(os.environ.get("UPSTREAM_READ_TIMEOUT", "300"))
    )
    async with aiohttp.ClientSession(timeout=timeout) as session:
        response = await _send(upstream, session, payload)

        if response.status != 200:
            detail = (await response.text())[:800]
            response.close()
            return web.json_response(
                {"error": {"message": f"上游返回 {response.status}: {detail}", "upstream_status": response.status}},
                status=response.status,
            )

        if not stream:
            if upstream.protocol == "anthropic":
                return web.json_response(_from_anthropic(await response.json(), model))
            return web.json_response(await response.json())

        out = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await out.prepare(request)
        chunk_id = "chatcmpl-" + uuid.uuid4().hex

        async def emit(delta=None, finish=None, raw=None):
            line = raw if raw is not None else json.dumps(_chunk(chunk_id, model, delta, finish), ensure_ascii=False)
            await out.write(b"data: " + line.encode("utf-8") + b"\n\n")

        finish = "stop"
        if upstream.protocol == "openai":
            async for line in _lines(response):
                if line.startswith("data:"):
                    await out.write(line.encode("utf-8") + b"\n\n")
        else:
            async for line in _lines(response):
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data:
                    continue
                event = json.loads(data)
                kind = event.get("type")
                if kind == "content_block_delta":
                    delta = event.get("delta") or {}
                    if delta.get("type") == "text_delta":
                        await emit({"content": delta.get("text", "")})
                    elif delta.get("type") == "thinking_delta":
                        await emit({"reasoning_content": delta.get("thinking", "")})
                elif kind == "message_delta":
                    finish = FINISH.get((event.get("delta") or {}).get("stop_reason"), finish)
                elif kind == "message_stop":
                    break
                elif kind == "error":
                    message = (event.get("error") or {}).get("message", "upstream error")
                    await emit({"content": f"[error] {message}"})
                    break
            await emit({}, finish)
            await out.write(b"data: [DONE]\n\n")

        await out.write_eof()
        return out


def main():
    parser = argparse.ArgumentParser(description="本地 OpenAI 兼容网关")
    parser.add_argument("--listen", default=os.environ.get("BRIDGE_LISTEN", "127.0.0.1:8787"))
    parser.add_argument("--base", default=os.environ.get("UPSTREAM_BASE", ""))
    parser.add_argument("--protocol", default=os.environ.get("UPSTREAM_PROTOCOL", "openai"), choices=("openai", "anthropic"))
    args = parser.parse_args()
    if not args.base:
        parser.error("需要 UPSTREAM_BASE 或 --base，例如 https://api.deepseek.com/v1")

    upstream = Upstream(
        args.protocol,
        args.base,
        os.environ.get("UPSTREAM_KEY", ""),
        os.environ.get("UPSTREAM_KEY_FILE", ""),
        os.environ.get("UPSTREAM_MODEL", ""),
    )
    if not upstream.token():
        print("[bridge] 警告：没有上游令牌，先设 UPSTREAM_KEY 或往 UPSTREAM_KEY_FILE 里写")

    app = web.Application()
    app["upstream"] = upstream
    app.router.add_get("/healthz", health)
    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", chat)

    host, _, port = args.listen.rpartition(":")
    web.run_app(app, host=host or "127.0.0.1", port=int(port), print=None)


if __name__ == "__main__":
    main()
