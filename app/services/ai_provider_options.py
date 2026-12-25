"""供应商协议、代理与加密请求头的存储和校验。"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from app.services.plugin_runtime.http_client import PluginHttpClient
from app.services.plugin_runtime.proxy import PluginProxyConfigError, approved_direct, approved_proxy
from app.services.plugin_runtime.text_generation import MODEL_PROTOCOLS, PluginTextGenerationClient, PluginTextGenerationError
from app.services.security import decrypt_secret, encrypt_secret

HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
ENV_ALIAS = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
MANAGED_HEADERS = {
    "authorization", "proxy-authorization", "x-api-key", "x-goog-api-key", "api-key",
    "host", "connection", "content-length", "content-type", "transfer-encoding", "te",
    "trailer", "upgrade", "expect",
}


def decode_object(value: str | None) -> dict:
    try:
        result = json.loads(value or "{}")
    except ValueError:
        return {}
    return result if isinstance(result, dict) else {}


@dataclass(frozen=True)
class ConnectionOptions:
    protocol: str = "chat_completions"
    auth_mode: str = "protocol"
    proxy_mode: str = "app"
    proxy_url: str = ""
    headers: dict[str, str] = field(default_factory=dict, repr=False)

    def http_client(self) -> PluginHttpClient:
        if self.proxy_mode == "direct":
            try:
                return PluginHttpClient(proxy=approved_direct(), public_only=True)
            except PluginProxyConfigError:
                raise ValueError("平台未允许显式直连") from None
        if self.proxy_mode == "system":
            return PluginHttpClient(proxy=None, public_only=True)
        if self.proxy_mode == "custom":
            try:
                return PluginHttpClient(proxy=approved_proxy(self.proxy_url), public_only=True)
            except PluginProxyConfigError:
                raise ValueError("此代理地址未获平台许可") from None
        return PluginHttpClient(public_only=True)

    def client(self, api_base: str, model: str, api_key: str, *,
               output_limit: int | None = None, reasoning: str | None = None) -> PluginTextGenerationClient:
        try:
            http = self.http_client()
        except ValueError as exc:
            raise PluginTextGenerationError(str(exc)) from exc
        return PluginTextGenerationClient(
            api_base=api_base, model=model, api_key=api_key, api_protocol=self.protocol,
            auth_mode=self.auth_mode, headers=self.headers, output_limit=output_limit,
            default_reasoning=reasoning, http_client=http,
        )


def stored_connection(value: str | None, *, reveal: bool = False) -> ConnectionOptions:
    data = decode_object(value)
    headers = data.get("headers")
    return ConnectionOptions(
        protocol=data.get("protocol", "chat_completions"), auth_mode=data.get("auth_mode", "protocol"),
        proxy_mode=data.get("proxy_mode", "app"), proxy_url=data.get("proxy_url", ""),
        headers=decode_object(decrypt_secret(headers)) if reveal and isinstance(headers, str) else {},
    )


def resolve_env(tenant_id: int, alias: str) -> str:
    """只允许读取部署方显式交给当前租户的 AI 凭据，不能引用其他进程变量。"""

    if not isinstance(alias, str) or not ENV_ALIAS.fullmatch(alias):
        return ""
    return os.environ.get(f"FULCRUM_AI_PROVIDER_KEY_{tenant_id}_{alias}", "").strip()


def resolve_header_values(tenant_id: int, headers: dict[str, str]) -> dict[str, str]:
    resolved = {}
    for name, value in headers.items():
        if value.startswith("env:"):
            value = resolve_env(tenant_id, value[4:])
            if not value:
                raise ValueError("自定义请求头的租户环境变量未配置")
        if any(ord(char) < 32 or ord(char) > 255 for char in value):
            raise ValueError("自定义请求头值含有非法字符")
        resolved[name] = value
    return resolved


def update_connection(current: str | None, values: Mapping[str, str]) -> str:
    data = decode_object(current)
    protocol = values.get("protocol", "chat_completions")
    auth_mode = values.get("auth_mode", "protocol")
    proxy_mode = values.get("proxy_mode", "app")
    proxy_url = values.get("proxy_url", "").strip() if proxy_mode == "custom" else ""
    if protocol not in MODEL_PROTOCOLS or auth_mode not in {"protocol", "bearer", "none"}:
        raise ValueError("请选择有效的接口协议和认证方式")
    if proxy_mode not in {"app", "system", "direct", "custom"}:
        raise ValueError("请选择有效的代理方式")
    if proxy_mode == "custom":
        try:
            parsed_proxy = urlsplit(proxy_url)
        except ValueError:
            raise ValueError("代理地址无效") from None
        if parsed_proxy.username is not None or parsed_proxy.password is not None:
            raise ValueError("请使用平台提供的无凭据代理地址")
        try:
            if not approved_proxy(proxy_url):
                raise ValueError("请填写自定义代理地址")
        except PluginProxyConfigError:
            raise ValueError("代理地址无效或未获平台许可") from None
    if proxy_mode == "direct":
        try:
            approved_direct()
        except PluginProxyConfigError:
            raise ValueError("平台未允许显式直连") from None
    data.update(protocol=protocol, auth_mode=auth_mode, proxy_mode=proxy_mode, proxy_url=proxy_url)
    replace_headers(data, values.get("headers", ""), values.get("clear_headers") == "on")
    patch_headers(data, values.get("header_delta", ""))
    return json.dumps(data, ensure_ascii=False)


def patch_headers(data: dict, delta: str) -> None:
    if not delta:
        return
    updated = decode_object(decrypt_secret(data.get("headers")))
    if len(delta) > 20_000:
        raise ValueError("自定义请求头超过数量或长度限制")
    try:
        changes = json.loads(delta)
    except ValueError:
        raise ValueError("请求头变更无效") from None
    if not isinstance(changes, list) or len(changes) > 48:
        raise ValueError("请求头变更无效")
    seen = set()
    for change in changes:
        if not isinstance(change, list) or len(change) != 2 or not isinstance(change[0], str):
            raise ValueError("请求头变更无效")
        name, value = change[0].strip().lower(), change[1]
        if not HEADER_NAME.fullmatch(name) or name in seen or name in MANAGED_HEADERS:
            raise ValueError("请求头名称无效或重复")
        seen.add(name)
        if value is None:
            updated.pop(name, None)
        elif isinstance(value, str) and value.strip() and not any(ord(char) < 32 or ord(char) > 255 for char in value):
            updated[name] = value.strip()
        else:
            raise ValueError("请求头值不能为空或包含控制字符")
    replace_headers(data, "\n".join(f"{key}: {value}" for key, value in updated.items()), not updated)


def replace_headers(data: dict, raw: str, clear: bool) -> None:
    if clear and raw.strip():
        raise ValueError("请勿同时填写并清除请求头")
    if clear:
        data.pop("headers", None)
    elif raw.strip():
        headers = {}
        for line in raw.strip().splitlines():
            if not line.strip():
                continue
            prefix, separator, rest = line.partition(":")
            name, value = prefix.strip().lower(), rest.strip()
            if (not separator or not HEADER_NAME.fullmatch(name) or not value or name in MANAGED_HEADERS
                    or name in headers or any(ord(char) < 32 or ord(char) > 255 for char in value)):
                raise ValueError("请求头须每行填写一个有效的名称和值，名称不能重复或使用内置认证与传输头")
            if value.startswith("env:") and not ENV_ALIAS.fullmatch(value[4:]):
                raise ValueError("请求头的环境变量名称无效")
            headers[name] = value
            if len(headers) > 24 or len(raw) > 12_000:
                raise ValueError("自定义请求头超过数量或长度限制")
        data["headers"] = encrypt_secret(json.dumps(headers, ensure_ascii=False))
