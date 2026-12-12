import base64
import json
import os
import time
import wave
from io import BytesIO

import numpy as np
import requests
from PIL import Image

from comfy_api.latest import io

# provider -> (default base url, default model, api key env var)
PROVIDERS = {
    "DeepSeek": ("https://api.deepseek.com", "deepseek-flash", "DEEPSEEK_API_KEY"),
    "Agnes": ("https://apihub.agnes-ai.com/v1", "agnes-2.5-flash", "AGNES_API_KEY"),
    "CC Switch": ("http://127.0.0.1:15721", "", "CCSWITCH_API_KEY"),
    # WorkBuddy 没有可直连的 chat 接口（模型调用走 ACP over SSE），base 由本机桥提供。
    "WorkBuddy": ("", "", "WORKBUDDY_TOKEN"),
    "Custom": ("", "", "LLM_API_KEY"),
}

# 本地路由/桥的地址允许留在环境变量里，省得每次在节点里重填。
ENV_BASE_URL = {"CC Switch": "CCSWITCH_BASE_URL", "WorkBuddy": "WORKBUDDY_BASE_URL"}

PROTOCOLS = ["自动", "Anthropic Messages", "OpenAI Chat"]

ANTHROPIC_VERSION = "2023-06-01"

# 下拉框里代表"不用下拉选中的模型"的哨兵值
NO_MODEL = "不使用"

MODEL_CACHE_SECONDS = 15.0

# 正文被额度截断、或被思考吃光时按这个额度重试一次；已经给到 RETRY_MAX_TOKENS 就不再重试，避免白花钱。
RETRY_MIN_TOKENS = 4096
RETRY_MAX_TOKENS = 16000

# Vision models downscale bigger images on their side anyway, so sending more pixels only costs bandwidth.
MAX_IMAGE_SIDE = 1568

# 多图槽位的数量上限，前端靠这个决定最多能加几个槽位。image 是第 0 张，槽位从 image_1 编到 image_8。
MAX_IMAGE_SLOTS = 8

_model_cache = {"at": 0.0, "models": []}


def _image_base64(frame):
    array = np.clip(frame.cpu().numpy() * 255.0, 0, 255).astype(np.uint8)
    pil = Image.fromarray(array).convert("RGB")
    if max(pil.size) > MAX_IMAGE_SIDE:
        pil.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
    buffer = BytesIO()
    pil.save(buffer, format="JPEG", quality=95)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _video_frames_base64(video, count):
    images = video.get_components().images
    total = images.shape[0]
    if total <= count:
        return [_image_base64(images[i]) for i in range(total)]
    picked = np.linspace(0, total - 1, count).round().astype(int)
    return [_image_base64(images[i]) for i in picked]


def _audio_base64(audio):
    # 16-bit PCM WAV keeps the original sample rate and channel count, at a quarter of the float32 payload.
    samples = audio["waveform"][0].cpu().numpy()
    samples = (np.clip(samples, -1.0, 1.0) * 32767.0).round().astype("<i2").T
    buffer = BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(samples.shape[1])
        wav.setsampwidth(2)
        wav.setframerate(int(audio["sample_rate"]))
        wav.writeframes(samples.tobytes())
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _openai_endpoint(base_url):
    url = base_url.strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    return url + "/chat/completions"


def _anthropic_endpoint(base_url):
    url = base_url.strip().rstrip("/")
    if url.endswith("/v1/messages"):
        return url
    if url.endswith("/v1"):
        return url + "/messages"
    return url + "/v1/messages"


def _resolve_protocol(provider, protocol):
    if protocol != "自动":
        return protocol
    return "Anthropic Messages" if provider == "CC Switch" else "OpenAI Chat"


def _slot_order(name):
    # 槽位名是 image_1、image_2 …，按数字排序；加到两位数时字符串序会把 image_10 排到 image_2 前面。
    tail = name.rpartition("_")[2]
    return (0, int(tail), name) if tail.isdigit() else (1, 0, name)


def _models_endpoint(base_url):
    url = base_url.strip().rstrip("/")
    return url + "/models" if url.endswith("/v1") else url + "/v1/models"


def _parse_model_ids(payload):
    if not isinstance(payload, dict):
        return []
    entries = payload.get("data") or payload.get("models") or []
    ids = []
    for entry in entries:
        if isinstance(entry, str):
            ids.append(entry.strip())
            continue
        if not isinstance(entry, dict):
            continue
        for key in ("id", "slug", "name", "display_name"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                ids.append(value.strip())
                break
    return sorted(seen for seen in dict.fromkeys(ids) if seen)


def _ccswitch_model_options():
    # 模型名只有本地路由运行时才拿得到；路由不校验密钥，占位符就够。
    base = os.environ.get("CCSWITCH_BASE_URL", PROVIDERS["CC Switch"][0])
    now = time.monotonic()
    if now - _model_cache["at"] > MODEL_CACHE_SECONDS:
        models = []
        try:
            response = requests.get(
                _models_endpoint(base),
                headers={"Authorization": "Bearer PROXY_MANAGED"},
                timeout=1.5,
            )
            if response.status_code == 200:
                models = _parse_model_ids(response.json())
        except (requests.RequestException, ValueError):
            models = []
        _model_cache.update(at=now, models=models)
    return [NO_MODEL] + _model_cache["models"]


def _openai_content(parts, prompt):
    content = [{"type": "text", "text": prompt}]
    for kind, data in parts:
        if kind == "text":
            content.append({"type": "text", "text": data})
        elif kind == "image":
            content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + data}})
        else:
            content.append({"type": "input_audio", "input_audio": {"data": data, "format": "wav"}})
    return content if len(content) > 1 else prompt


def _anthropic_content(parts, prompt):
    content = [{"type": "text", "text": prompt}]
    for kind, data in parts:
        if kind == "audio":
            raise ValueError("Anthropic Messages 协议没有音频输入块，音频请改用 OpenAI Chat 协议")
        if kind == "text":
            content.append({"type": "text", "text": data})
        else:
            content.append(
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}
            )
    return content


def _openai_result(data):
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content or "", message.get("reasoning_content") or "", choice.get("finish_reason") == "length"


def _anthropic_result(data):
    text, reasoning = [], []
    for block in data.get("content", []):
        if block.get("type") == "text":
            text.append(block.get("text", ""))
        elif block.get("type") == "thinking":
            reasoning.append(block.get("thinking", ""))
    return "".join(text), "".join(reasoning), data.get("stop_reason") == "max_tokens"


def _check_status(response, label):
    if response.status_code != 200:
        raise RuntimeError(f"{label} API 返回 {response.status_code}: {response.text[:800]}")


def _stream_chunk(data):
    try:
        chunk = json.loads(data)
    except ValueError:
        return None
    error = chunk.get("error") if isinstance(chunk, dict) else None
    if error:
        detail = error.get("message") if isinstance(error, dict) else error
        raise RuntimeError(f"流式响应返回错误: {detail}")
    return chunk


def _openai_delta(chunk):
    choice = (chunk.get("choices") or [{}])[0]
    delta = choice.get("delta") or {}
    content = delta.get("content")
    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
    return (
        content if isinstance(content, str) else "",
        reasoning if isinstance(reasoning, str) else "",
        choice.get("finish_reason") == "length",
    )


def _anthropic_delta(chunk):
    if chunk.get("type") == "content_block_delta":
        delta = chunk.get("delta") or {}
        if delta.get("type") == "text_delta":
            return delta.get("text") or "", "", False
        if delta.get("type") == "thinking_delta":
            return "", delta.get("thinking") or "", False
    if chunk.get("type") == "message_delta":
        return "", "", (chunk.get("delta") or {}).get("stop_reason") == "max_tokens"
    return "", "", False


def _read_stream(response, parse_chunk):
    # 返回 (正文, 思考, 非 SSE 原始行, 是否被额度截断)：有上游会无视 stream 字段直接回整段 JSON，留着给上层回退。
    text, reasoning, plain, truncated = [], [], [], False
    for raw in response.iter_lines():
        if not raw:
            continue
        line = raw.decode("utf-8", "replace").strip()
        if not line or line.startswith(("event:", "id:", "retry:", ":")):
            continue
        if not line.startswith("data:"):
            plain.append(line)
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        chunk = _stream_chunk(data)
        if chunk is None:
            continue
        piece_text, piece_reasoning, piece_truncated = parse_chunk(chunk)
        if piece_text:
            text.append(piece_text)
        if piece_reasoning:
            reasoning.append(piece_reasoning)
        truncated = truncated or piece_truncated
    return "".join(text), "".join(reasoning), "\n".join(plain), truncated


def _complete(url, headers, body, parse, parse_result, label, timeout, stream):
    body["stream"] = stream
    if not stream:
        response = requests.post(url, headers=headers, json=body, timeout=timeout)
        _check_status(response, label)
        return parse_result(response.json())

    with requests.post(url, headers=headers, json=body, timeout=timeout, stream=True) as response:
        _check_status(response, label)
        text, reasoning, plain, truncated = _read_stream(response, parse)
    # 上游无视 stream 字段、直接回整段 JSON 时按非流式解析。
    if plain and not text and not reasoning:
        return parse_result(json.loads(plain))
    return text, reasoning, truncated


class CustomLLMAPI(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="CustomLLMAPI",
            display_name="Custom LLM API (DeepSeek / Agnes)",
            category="LLM/API",
            description="调用 OpenAI Chat 或 Anthropic Messages 兼容接口。支持多张图片、视频抽帧、音频，以及 CC Switch 本地路由。",
            inputs=[
                io.Combo.Input("provider", options=list(PROVIDERS), default="DeepSeek"),
                io.Combo.Input(
                    "protocol",
                    options=PROTOCOLS,
                    default="自动",
                    tooltip="自动：CC Switch 走 Anthropic Messages（由路由转成上游格式），其余走 OpenAI Chat。",
                ),
                io.String.Input(
                    "api_key",
                    default="",
                    tooltip="留空则读取环境变量 DEEPSEEK_API_KEY / AGNES_API_KEY / CCSWITCH_API_KEY / WORKBUDDY_TOKEN / LLM_API_KEY。CC Switch 路由不校验密钥，留空即可。WorkBuddy 的凭据以 static-v1 加密存在 ~/.workbuddy/keyblob，本节点不解密，只接受你通过桥或环境变量提供的令牌。",
                ),
                io.String.Input("model", default="", tooltip="留空使用厂商默认模型；CC Switch 可从下面的下拉框选，也可直接填"),
                io.String.Input("system_prompt", multiline=True, default="You are a helpful assistant."),
                io.String.Input("user_prompt", multiline=True, default=""),
                io.Int.Input(
                    "max_tokens",
                    default=2048,
                    min=1,
                    max=393216,
                    tooltip="输出总额度，推理模型把它连同思考内容一起算。给太小（几十到几百）时额度会全被思考吃掉，正文返回空。正文被截断时会自动抬到 4 倍（最低 4096、最高 16000）重试一次，还不够就直接报错，不会再悄悄返回半截文字。",
                ),
                io.Float.Input("temperature", default=0.7, min=0.0, max=2.0, step=0.05),
                io.Combo.Input(
                    "ccswitch_model",
                    options=_ccswitch_model_options(),
                    default=NO_MODEL,
                    optional=True,
                    tooltip="启动 CC Switch 本地路由后自动读取模型列表。model 输入框非空时以输入框为准；列表为空说明路由没启动，可用 CCSWITCH_BASE_URL 环境变量换地址。",
                ),
                io.Image.Input(
                    "image",
                    display_name="image_0",
                    optional=True,
                    tooltip="第 0 张图：单张或一批（IMAGE 的 batch 会整批发送）。要再加图就点下面 images 的 +，编号依次是 image_1、image_2 …",
                ),
                io.Autogrow.Input(
                    "images",
                    optional=True,
                    template=io.Autogrow.TemplateNames(
                        input=io.Image.Input("extra_image"),
                        names=[f"image_{i}" for i in range(1, MAX_IMAGE_SLOTS + 1)],
                        min=0,
                    ),
                    tooltip="额外的图片，编号从 image_1 开始（image_0 是上面那根线）。点插槽上的 + 增加，最多 8 根，按编号顺序拼在 image_0 之后。",
                ),
                io.Video.Input("video", optional=True),
                io.Audio.Input("audio", optional=True),
                io.Int.Input(
                    "video_frames",
                    default=4,
                    min=1,
                    max=64,
                    optional=True,
                    tooltip="从视频里按时间均匀抽取多少帧送给模型，没有视频输入时无效",
                ),
                io.Combo.Input(
                    "thinking",
                    options=["自动", "关闭"],
                    default="自动",
                    optional=True,
                    tooltip="「关闭」会发送 thinking: {type: disabled}，让额度全部留给正文（DeepSeek V4 默认开思考，写提示词时关掉能省八成输出）。其他厂商不支持该字段就保持自动。",
                ),
                io.String.Input(
                    "base_url",
                    default="",
                    optional=True,
                    tooltip="留空使用厂商默认地址，Custom 与 WorkBuddy 时必须填写（WorkBuddy 也可设 WORKBUDDY_BASE_URL）。可填 https://host/v1，也可直接填完整的 /chat/completions 或 /v1/messages 地址。",
                ),
                io.Int.Input(
                    "timeout",
                    default=180,
                    min=10,
                    max=1800,
                    optional=True,
                    tooltip="关闭流式时是整次请求的总超时；打开流式时是相邻数据块之间的最长等待，长输出不会再被总时长卡断。",
                ),
                io.Boolean.Input(
                    "stream",
                    default=True,
                    label_on="流式读取",
                    label_off="一次性返回",
                    optional=True,
                    tooltip="开启后边收边解析 SSE，适合长输出与慢模型；关闭则等上游把完整响应一次性返回，个别不支持流式的网关或中转需要关掉。",
                ),
            ],
            outputs=[
                io.String.Output(display_name="text"),
                io.String.Output(display_name="reasoning"),
            ],
        )

    @classmethod
    def execute(
        cls,
        provider,
        protocol,
        api_key,
        model,
        system_prompt,
        user_prompt,
        max_tokens,
        temperature,
        ccswitch_model=NO_MODEL,
        image=None,
        images=None,
        video=None,
        audio=None,
        video_frames=4,
        thinking="自动",
        base_url="",
        timeout=180,
        stream=True,
    ):
        default_base, default_model, env_name = PROVIDERS[provider]
        env_base_name = ENV_BASE_URL.get(provider, "")
        base = base_url.strip() or os.environ.get(env_base_name, "").strip() or default_base
        if not base:
            hint = f"，或设置环境变量 {env_base_name}" if env_base_name else ""
            raise ValueError(f"{provider} 需要填写 base_url{hint}")
        if ccswitch_model == NO_MODEL:
            ccswitch_model = ""
        model = model.strip() or ccswitch_model.strip() or default_model
        if not model:
            raise ValueError(f"{provider} 没有默认模型，请在 model 里填写上游实际支持的模型名")

        key = api_key.strip() or os.environ.get(env_name, "")
        if not key and provider == "CC Switch":
            key = "PROXY_MANAGED"
        if not key:
            raise ValueError(f"没有提供 api_key，也没有设置环境变量 {env_name}")

        parts = []
        if video is not None:
            frames = _video_frames_base64(video, video_frames)
            parts.append(("text", f"以下是同一段视频按时间顺序抽取的 {len(frames)} 帧。"))
            parts.extend(("image", frame) for frame in frames)
        if image is not None:
            parts.extend(("image", _image_base64(frame)) for frame in image)
        for name in sorted(images or {}, key=_slot_order):
            batch = images[name]
            if batch is not None:
                parts.extend(("image", _image_base64(frame)) for frame in batch)
        if audio is not None:
            parts.append(("audio", _audio_base64(audio)))

        protocol = _resolve_protocol(provider, protocol)
        if protocol == "Anthropic Messages":
            body = {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": [{"role": "user", "content": _anthropic_content(parts, user_prompt)}],
            }
            if system_prompt.strip():
                body["system"] = system_prompt
            headers = {
                "x-api-key": key,
                "Authorization": f"Bearer {key}",
                "anthropic-version": ANTHROPIC_VERSION,
                "Content-Type": "application/json",
            }
            url = _anthropic_endpoint(base)
            parse, parse_result = _anthropic_delta, _anthropic_result
        else:
            content = _openai_content(parts, user_prompt)
            messages = []
            if system_prompt.strip():
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": content})
            body = {
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
            url = _openai_endpoint(base)
            parse, parse_result = _openai_delta, _openai_result

        if thinking == "关闭":
            body["thinking"] = {"type": "disabled"}

        text, reasoning, truncated = _complete(url, headers, body, parse, parse_result, provider, timeout, stream)
        budget = min(max(max_tokens * 4, RETRY_MIN_TOKENS), RETRY_MAX_TOKENS)
        if (truncated or (not text and reasoning)) and budget - max_tokens >= 1024:
            # 正文被额度截断，或者正文为空而思考有内容（思考把额度吃光），都放大额度再要一次。
            # 抬不到 1K 就别重跑了，白花一次请求。
            body["max_tokens"] = budget
            print(f"[LLM API] max_tokens={max_tokens} 不够用，按 {budget} 重试")
            text, reasoning, truncated = _complete(url, headers, body, parse, parse_result, provider, timeout, stream)

        if truncated:
            spent = f"，其中思考占 {len(reasoning)} 字" if reasoning else ""
            raise ValueError(
                f"输出被 max_tokens={body['max_tokens']} 截断：正文只有 {len(text)} 字{spent}。"
                "把它调大（推理模型还要预留思考占用的额度），或把 thinking 设为「关闭」。"
            )
        if not text:
            if reasoning:
                raise ValueError(
                    "正文为空：max_tokens 被思考内容占满。"
                    f"把 max_tokens 从 {body['max_tokens']} 继续调大，或把 thinking 设为「关闭」。"
                )
            raise ValueError("模型返回空内容，检查 user_prompt 与上游响应")
        return io.NodeOutput(text, reasoning)


NODE_CLASS_MAPPINGS = {
    "CustomLLMAPI": CustomLLMAPI,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "CustomLLMAPI": "Custom LLM API (DeepSeek / Agnes)",
}
