from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import quote

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError, PluginHttpResponse

MODEL_PROTOCOLS = {
    "chat_completions": "OpenAI Chat Completions",
    "responses": "OpenAI Responses",
    "anthropic_messages": "Anthropic Messages",
    "gemini_generate_content": "Google Gemini",
}


class PluginTextGenerationError(RuntimeError):
    """通用文本生成服务无法完成请求或返回了无效结果。"""


class ProviderProbeError(PluginTextGenerationError):
    def __init__(self, status: int, snippet: str):
        reason = {
            400: "请求格式或模型参数不受支持", 401: "密钥或认证方式无效", 402: "供应商余额不足",
            403: "供应商拒绝访问", 404: "接口或模型不存在", 405: "接口不支持该请求方式",
            422: "供应商拒绝请求参数", 429: "请求过多或额度不足",
        }.get(status, "供应商服务异常" if status >= 500 else "接口返回异常状态")
        super().__init__(f"HTTP {status} · {reason}")
        self.snippet = snippet


@dataclass(frozen=True)
class PluginTextGenerationResult:
    """插件可以持久化的最小生成结果，不包含供应商原始响应。"""

    text: str
    token_usage: int


@dataclass(frozen=True)
class GenerationImage:
    """已校验的有限图片字节，不允许模型服务代取任意 URL 或本地路径。"""

    data: bytes = field(repr=False)
    mime_type: str = "image/jpeg"
    caption: str = ""


class PluginTextGenerationClient:
    """基于 OpenAI-compatible 契约提供与具体供应商无关的文本生成能力。"""

    def __init__(
        self,
        *,
        api_base: str,
        model: str,
        api_key: str = "",
        api_protocol: str = "chat_completions",
        auth_mode: str = "protocol",
        headers: Mapping[str, str] | None = None,
        output_limit: int | None = None,
        default_reasoning: str | None = None,
        http_client: PluginHttpClient | None = None,
    ):
        self.api_base = str(api_base or "").strip().rstrip("/")
        self.model = str(model or "").strip()
        self.api_key = str(api_key or "").strip()
        self.api_protocol = _normalize_protocol(api_protocol)
        self.auth_mode = auth_mode
        self.extra_headers = dict(headers or {})
        self.output_limit = output_limit
        self.default_reasoning = default_reasoning
        self.http_client = http_client or PluginHttpClient()
        if not self.api_base or not self.model:
            raise PluginTextGenerationError("文本生成服务需要配置 API 地址和模型")

    def generate(
        self,
        *,
        user_prompt: str,
        system_prompt: str = "",
        user_id: str = "plugin-user",
        timeout_seconds: int = 60,
        temperature: float = 0.3,
        max_tokens: int = 1600,
        images: tuple[GenerationImage, ...] = (),
        api_protocol: str | None = None,
        reasoning_effort: str | None = None,
        stream: bool = False,
        max_redirects: int = 2,
        diagnostics: bool = False,
    ) -> PluginTextGenerationResult:
        """调用 OpenAI-compatible 文本接口，并只返回文本与总 token 数。

        ``stream`` 只改变上游传输方式：SSE 增量在客户端内累积完成后才返回，
        这样插件仍能沿用现有的结构化 JSON 校验和统一回复链路。
        """

        normalized_prompt = str(user_prompt or "").strip()
        if not normalized_prompt:
            raise PluginTextGenerationError("文本生成提示词不能为空")
        protocol = _normalize_protocol(api_protocol or self.api_protocol)
        if stream and protocol in {"anthropic_messages", "gemini_generate_content"}:
            raise PluginTextGenerationError("此文本调用入口暂不支持所选协议的流式响应")
        normalized_reasoning = _normalize_reasoning_effort(reasoning_effort or self.default_reasoning)
        messages: list[dict[str, Any]] = []
        normalized_system = str(system_prompt or "").strip()
        if normalized_system:
            messages.append({"role": "system", "content": normalized_system})
        content: str | list[dict[str, Any]] = normalized_prompt
        if images:
            if len(images) > 8:
                raise PluginTextGenerationError("一次最多分析 8 张图片或视频帧")
            content = [{"type": "text", "text": normalized_prompt}]
            for picture in images:
                if picture.mime_type not in {"image/jpeg", "image/png"} or not 0 < len(picture.data) <= 2 * 1024 * 1024:
                    raise PluginTextGenerationError("模型图片格式无效或超过 2 MiB")
                if picture.caption:
                    content.append({"type": "text", "text": picture.caption[:200]})
                encoded = base64.b64encode(picture.data).decode("ascii")
                content.append({"type": "image_url", "image_url": {"url": f"data:{picture.mime_type};base64,{encoded}"}})
        messages.append({"role": "user", "content": content})
        body = _build_request_body(
            protocol=protocol,
            model=self.model,
            messages=messages,
            max_tokens=min(max_tokens, self.output_limit) if self.output_limit else max_tokens,
            temperature=temperature,
            user_id=user_id,
            reasoning_effort=normalized_reasoning,
            stream=bool(stream),
        )
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Fulcrum/1.0",
        }
        headers.update(protocol_headers(protocol, self.api_key, self.auth_mode))
        headers.update(self.extra_headers)
        try:
            response = self.http_client.post_json(
                f"{self.api_base}/{protocol_endpoint(protocol, self.model)}",
                body,
                headers=headers,
                # HTTP 客户端把该值同时用作单次 socket 读超时：非流式的推理类模型要先思考再一次性
                # 返回，读超时若比总时限短（原先写死 10 秒）就会在模型还没答完时被误判为超时。
                connect_timeout_seconds=max(1, min(int(timeout_seconds), 300)),
                total_timeout_seconds=max(5, min(int(timeout_seconds), 300)),
                max_response_bytes=2 * 1024 * 1024,
                max_redirects=0 if images or self.extra_headers else max_redirects,
                **({"redact_headers": tuple(self.extra_headers)} if self.extra_headers else {}),
            )
        except PluginHttpError as exc:
            raise PluginTextGenerationError(str(exc) if diagnostics else "文本生成服务暂时不可用") from exc
        if diagnostics and not 200 <= response.status_code < 300:
            protected = [self.api_key, *self.extra_headers.values()]
            raise ProviderProbeError(response.status_code, _safe_probe_message(response, protected))
        if stream:
            return _parse_stream_response(response, protocol=protocol)
        return _parse_generation_response(response, protocol=protocol)


def _safe_probe_message(response: PluginHttpResponse, protected: list[str]) -> str:
    try:
        payload = response.json()
    except (TypeError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    message = (error.get("message") if isinstance(error, dict) else error) or payload.get("message")
    if not isinstance(message, str):
        return ""
    for secret in sorted(set(filter(None, protected)), key=len, reverse=True):
        message = message.replace(secret, "[已遮蔽]")
        message = message.replace(quote(secret, safe=""), "[已遮蔽]")
    message = re.sub(r"https?://[^\s<>]+|\b(?:Bearer\s+|sk-)[\w.-]+", "[已遮蔽]", message, flags=re.I)
    return " ".join(message.split())[:1500]


def _parse_generation_response(
    response: PluginHttpResponse,
    *,
    protocol: str = "chat_completions",
) -> PluginTextGenerationResult:
    """严格解析 OpenAI-compatible 响应，不增加供应商私有字段回退。"""

    if response.status_code < 200 or response.status_code >= 300:
        raise PluginTextGenerationError(f"文本生成服务返回 HTTP {response.status_code}")
    try:
        payload = response.json()
    except (TypeError, ValueError) as exc:
        raise PluginTextGenerationError("文本生成服务未返回合法 JSON") from exc
    if not isinstance(payload, Mapping):
        raise PluginTextGenerationError("文本生成服务响应不是对象")
    usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
    total_tokens = usage.get("total_tokens")
    if protocol == "anthropic_messages":
        text = _join_text_blocks(payload.get("content"), "text")
        total_tokens = sum(_bounded_nonnegative_int(usage.get(key), maximum=10_000_000) for key in ("input_tokens", "output_tokens"))
    elif protocol == "gemini_generate_content":
        candidates = payload.get("candidates")
        first = candidates[0] if isinstance(candidates, list) and candidates and isinstance(candidates[0], Mapping) else {}
        content = first.get("content") if isinstance(first.get("content"), Mapping) else {}
        text = _join_text_blocks(content.get("parts"), skip_thought=True)
        usage = payload.get("usageMetadata") if isinstance(payload.get("usageMetadata"), Mapping) else {}
        total_tokens = usage.get("totalTokenCount")
    elif protocol == "responses":
        text = _extract_responses_text(payload)
    else:
        text = _extract_chat_completion_text(payload)
    if not text:
        raise PluginTextGenerationError("文本生成服务未返回文本")
    return PluginTextGenerationResult(
        text=text,
        token_usage=_bounded_nonnegative_int(total_tokens, maximum=10_000_000),
    )


def _build_request_body(
    *,
    protocol: str,
    model: str,
    messages: list[dict[str, Any]],
    max_tokens: int,
    temperature: float,
    user_id: str,
    reasoning_effort: str | None,
    stream: bool,
) -> dict[str, Any]:
    """将同一组已校验的文字和图像转换为实际发出的协议格式。"""

    normalized_max_tokens = max(1, min(int(max_tokens), 32_000))
    normalized_user = str(user_id or "plugin-user").strip() or "plugin-user"
    if protocol in {"anthropic_messages", "gemini_generate_content"}:
        return _native_request_body(protocol, model, messages, normalized_max_tokens, temperature)
    if protocol == "responses":
        input_items = []
        for message in messages:
            content = message.get("content")
            if isinstance(content, str):
                content_items = [{"type": "input_text", "text": content}]
            else:
                content_items = []
                for item in content if isinstance(content, list) else []:
                    if item.get("type") == "text":
                        content_items.append({"type": "input_text", "text": str(item.get("text") or "")})
                    elif item.get("type") == "image_url":
                        image_url = item.get("image_url") if isinstance(item.get("image_url"), Mapping) else {}
                        content_items.append({"type": "input_image", "image_url": str(image_url.get("url") or "")})
            input_items.append({"role": message.get("role", "user"), "content": content_items})
        body: dict[str, Any] = {
            "model": model,
            "input": input_items,
            "max_output_tokens": normalized_max_tokens,
            "stream": bool(stream),
            "user": normalized_user,
        }
        # Responses 推理模型不接受 temperature；只有显式关闭推理时才省略字段。
        if reasoning_effort:
            body["reasoning"] = {"effort": reasoning_effort}
        return body
    body = {
        "model": model,
        "messages": messages,
        "temperature": max(0.0, min(float(temperature), 2.0)),
        "max_tokens": normalized_max_tokens,
        "stream": bool(stream),
        "user": normalized_user,
    }
    if stream:
        # OpenAI-compatible Chat Completions 只有显式开启后才会在末尾事件返回 usage。
        body["stream_options"] = {"include_usage": True}
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    return body


def _join_text_blocks(items, kind: str | None = None, *, skip_thought: bool = False) -> str:
    return "".join(part["text"] for part in items if isinstance(part, Mapping)
                   and isinstance(part.get("text"), str) and (kind is None or part.get("type") == kind)
                   and (not skip_thought or not part.get("thought"))).strip() if isinstance(items, list) else ""


def _native_request_body(protocol: str, model: str, messages: list[dict[str, Any]],
                         max_tokens: int, temperature: float) -> dict[str, Any]:
    anthropic = protocol == "anthropic_messages"
    system = next((message["content"] for message in messages if message["role"] == "system"), "")
    content = messages[-1]["content"]
    parts = []
    for item in ([{"type": "text", "text": content}] if isinstance(content, str) else content):
        if item["type"] == "text":
            parts.append({"type": "text", "text": item["text"]} if anthropic else {"text": item["text"]})
        else:
            prefix, _, data = item["image_url"]["url"].partition(",")
            mime_type = prefix.removeprefix("data:").split(";", 1)[0]
            parts.append(
                {"type": "image", "source": {"type": "base64", "media_type": mime_type, "data": data}}
                if anthropic else {"inline_data": {"mime_type": mime_type, "data": data}}
            )
    if anthropic:
        body = {"model": model, "max_tokens": max_tokens, "temperature": max(0.0, min(temperature, 1.0)),
                "messages": [{"role": "user", "content": parts}]}
        if system:
            body["system"] = system
        return body
    body = {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"maxOutputTokens": max_tokens, "temperature": max(0.0, min(temperature, 2.0))}}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    return body


def _parse_stream_response(response: PluginHttpResponse, *, protocol: str) -> PluginTextGenerationResult:
    """累积标准 SSE 文本增量；不把事件原文写入结果或日志。"""

    if response.status_code < 200 or response.status_code >= 300:
        raise PluginTextGenerationError(f"文本生成服务返回 HTTP {response.status_code}")
    text_parts: list[str] = []
    token_usage = 0
    saw_event = False
    for event in _iter_sse_payloads(response.text):
        saw_event = True
        event_type = str(event.get("type") or "")
        if (
            isinstance(event.get("error"), Mapping)
            or event_type.endswith(".error")
            or event_type in {"error", "response.failed", "response.incomplete"}
        ):
            raise PluginTextGenerationError("文本生成服务返回错误事件")
        if protocol == "responses":
            if event_type == "response.output_text.delta":
                text_parts.append(str(event.get("delta") or ""))
            completed = event.get("response") if event_type == "response.completed" else None
            if isinstance(completed, Mapping):
                usage = completed.get("usage") if isinstance(completed.get("usage"), Mapping) else {}
                token_usage = _bounded_nonnegative_int(usage.get("total_tokens"), maximum=10_000_000)
        else:
            choices = event.get("choices")
            choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], Mapping) else {}
            delta = choice.get("delta") if isinstance(choice, Mapping) else {}
            if isinstance(delta, Mapping):
                value = delta.get("content")
                if isinstance(value, str):
                    text_parts.append(value)
            usage = event.get("usage") if isinstance(event.get("usage"), Mapping) else {}
            if usage:
                token_usage = _bounded_nonnegative_int(usage.get("total_tokens"), maximum=10_000_000)
    text = "".join(text_parts).strip()
    if not saw_event or not text:
        raise PluginTextGenerationError("文本生成服务未返回文本")
    return PluginTextGenerationResult(text=text, token_usage=token_usage)


def _iter_sse_payloads(raw_text: str):
    """逐事件读取 SSE data 行，忽略注释和供应商扩展字段。"""

    for line in str(raw_text or "").splitlines():
        normalized = line.strip()
        if not normalized or normalized.startswith(":") or not normalized.startswith("data:"):
            continue
        data = normalized[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            payload = json.loads(data)
        except (TypeError, ValueError) as exc:
            raise PluginTextGenerationError("文本生成服务返回非法流式事件") from exc
        if not isinstance(payload, Mapping):
            raise PluginTextGenerationError("文本生成服务流式事件格式无效")
        yield payload


def _extract_chat_completion_text(payload: Mapping[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise PluginTextGenerationError("文本生成服务响应缺少 choices")
    message = choices[0].get("message")
    if not isinstance(message, Mapping):
        raise PluginTextGenerationError("文本生成服务响应缺少 message")
    return str(message.get("content") or "").strip()


def _extract_responses_text(payload: Mapping[str, Any]) -> str:
    direct = payload.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    output = payload.get("output")
    parts: list[str] = []
    for item in output if isinstance(output, list) else []:
        if not isinstance(item, Mapping):
            continue
        content = item.get("content")
        for part in content if isinstance(content, list) else []:
            if isinstance(part, Mapping) and part.get("type") in {"output_text", "text"}:
                parts.append(str(part.get("text") or ""))
    return "".join(parts).strip()


def protocol_endpoint(protocol: str, model: str = "") -> str:
    """使用已知协议的路径，模型名称作为路径数据编码。"""

    normalized = _normalize_protocol(protocol)
    if normalized == "gemini_generate_content":
        return f"models/{quote(model.removeprefix('models/'), safe='')}:generateContent"
    return {"responses": "responses", "anthropic_messages": "messages"}.get(normalized, "chat/completions")


def protocol_headers(protocol: str, key: str, auth_mode: str = "protocol") -> dict[str, str]:
    headers = {"anthropic-version": "2023-06-01"} if protocol == "anthropic_messages" else {}
    if key and auth_mode != "none":
        if auth_mode == "bearer":
            headers["Authorization"] = f"Bearer {key}"
        elif protocol == "anthropic_messages":
            headers["x-api-key"] = key
        elif protocol == "gemini_generate_content":
            headers["x-goog-api-key"] = key
        else:
            headers["Authorization"] = f"Bearer {key}"
    return headers


def _normalize_protocol(value: Any) -> str:
    normalized = str(value or "chat_completions").strip().lower()
    if normalized not in MODEL_PROTOCOLS:
        return "chat_completions"
    return normalized


def _normalize_reasoning_effort(value: Any) -> str | None:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in {"low", "medium", "high"} else None


def _bounded_nonnegative_int(value: Any, *, maximum: int) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(normalized, maximum))
