"""租户 AI 连接、模型目录和凭据边界；不从消息或能力配置借用密钥。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session, load_only

from app.models.entities import AiProvider, Chatroom, TenantAiSetting
from app.core.time import now_shanghai
from app.services.ai_provider_catalog import TEMPLATES
from app.services.ai_provider_options import (
    ENV_ALIAS, ConnectionOptions, decode_object, patch_headers, replace_headers, resolve_env, resolve_header_values,
    stored_connection, update_connection,
)
from app.services.group_features.ai_chat import FEATURE as AI_CHAT, get_override
from app.services.group_features.store import get_state, save_state
from app.services.plugin_runtime.http_client import (
    PluginHttpClient, PluginHttpError, PluginHttpRedirectError, PluginHttpResponseTooLarge, PluginHttpTimeoutError,
)
from app.services.plugin_runtime.text_generation import protocol_headers
from app.services.security import decrypt_secret, encrypt_secret

MAX_MODELS = 500


@dataclass(frozen=True)
class ModelConfig:
    api_base: str
    model: str
    api_key: str = field(repr=False)
    connection: ConnectionOptions = field(default_factory=ConnectionOptions)
    max_output: int | None = None
    reasoning: str | None = None
    context: int | None = None
    compact_mode: str = "global"
    compact_value: int | None = None
    vision: bool | None = None

    def client(self):
        return self.connection.client(self.api_base, self.model, self.api_key,
                                      output_limit=self.max_output, reasoning=self.reasoning)

    def trim_history(self, history: tuple[str, ...], *, fixed_prompt: str) -> tuple[str, ...]:
        """优先保留最近消息，按 UTF-8 字节保守估算不同供应商的输入预算。"""

        threshold = self.context
        if self.compact_mode == "fixed":
            threshold = self.compact_value
        elif threshold and self.compact_mode == "reserve":
            threshold -= self.compact_value or 0
        elif threshold and self.compact_mode == "percent":
            threshold = threshold * (self.compact_value or 100) // 100
        elif threshold:
            threshold -= self.max_output or 1024
        if threshold is None:
            return history
        budget = threshold - len(fixed_prompt.encode()) - 64
        kept = []
        for message in reversed(history):
            budget -= len(message.encode()) + 4
            if budget < 0:
                break
            kept.append(message)
        return tuple(reversed(kept))


def model_name(value: str) -> str:
    name = str(value or "").strip()
    if len(name) > 100 or any(character.isspace() or not character.isprintable() for character in name):
        raise ValueError("模型名称不能超过 100 个字符，且不能包含空白或控制字符")
    return name


def _model_list(value) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_MODELS:
        raise ValueError("模型列表最多允许 500 项")
    return sorted({model_name(item) for item in value if isinstance(item, str) and item.strip()})


def stored_models(value: str) -> list[str]:
    try:
        return _model_list(json.loads(value or "[]"))
    except (ValueError, TypeError):
        return []


def available_models(provider: AiProvider) -> list[str]:
    rows, source = model_directory(provider)
    return sorted(name for name, options in rows.items() if name in source and model_is_enabled(options))


def provider_template(provider: AiProvider) -> dict:
    return TEMPLATES.get(decode_object(provider.connection_json).get("template"), {})


def source_models(provider: AiProvider) -> dict:
    settings = decode_object(provider.connection_json)
    online = settings.get("catalog_metadata", {})
    return {**online, **provider_template(provider).get("models", {})}


def candidate_models(provider: AiProvider) -> set[str]:
    fetched = set(stored_models(provider.models_json))
    if provider.catalog_updated_at or fetched:
        metadata = decode_object(provider.connection_json).get("catalog_metadata", {})
        non_chat = set(provider_template(provider).get("non_chat", []))
        non_chat.update(name for name, options in metadata.items() if options.get("chat") is False)
        return fetched - non_chat
    return set(source_models(provider))


def model_directory(provider: AiProvider) -> tuple[dict, set[str]]:
    stored = decode_object(provider.model_options_json)
    source = source_models(provider)
    candidates = candidate_models(provider)
    manual = set(stored_models(provider.manual_models_json))
    listed = set(manual)
    template = provider_template(provider)
    built_in = template.get("models", {})
    imported = not template
    for name in candidates:
        config = stored.get(name, {})
        if not config.get("excluded") and (imported or source.get(name, {}).get("chat") is True
                                            or name in built_in or config.get("included")):
            listed.add(name)
    listed.update(name for name, options in stored.items() if not options.get("excluded") and
                  (options.get("included") or name in manual or any(
                      key not in {"included", "excluded"} for key in options)))
    rows = {name: {**source.get(name, {}), **stored.get(name, {})} for name in listed | candidates | stored.keys()}
    if not imported:
        for name, options in rows.items():
            if (name not in manual or options.get("requires_context")) and not options.get("legacy") and not options.get("context"):
                options["requires_context"] = True
            elif options.get("context"):
                options.pop("requires_context", None)
    return rows, listed


def model_is_enabled(options: dict) -> bool:
    return not options.get("excluded") and not options.get("requires_context") and options.get("enabled", True)


def list_providers(db: Session) -> list[AiProvider]:
    return list(db.scalars(select(AiProvider).order_by(AiProvider.name, AiProvider.id)))


def get_provider(db: Session, provider_id: int) -> AiProvider:
    if not isinstance(provider_id, int) or not 0 < provider_id <= 2_147_483_647:
        raise ValueError("请选择有效的 AI 供应商")
    provider = db.get(AiProvider, provider_id)
    if provider is None:
        raise ValueError("AI 供应商不存在或不属于当前租户")
    return provider


def ready(provider: AiProvider | None, tenant_id: int) -> bool:
    return bool(provider and provider.tenant_id == tenant_id and provider.enabled and provider.api_base
                and (provider.api_key_encrypted or stored_connection(provider.connection_json).auth_mode == "none"
                     or resolve_env(tenant_id, decode_object(provider.connection_json).get("key_env", ""))))


def snapshot(provider: AiProvider | None, tenant_id: int, model: str, *, allow_disabled_model: bool = False,
             catalog: bool = False) -> ModelConfig | None:
    """在会话内取纯数据，慢请求只使用副本；外租户关系和停用连接均不降级。"""

    if not ready(provider, tenant_id) or not model:
        return None
    try:
        name = model_name(model)
    except ValueError:
        return None
    connection = stored_connection(provider.connection_json, reveal=True)
    secret = decrypt_secret(provider.api_key_encrypted) or resolve_env(tenant_id, decode_object(provider.connection_json).get("key_env", ""))
    if not secret and connection.auth_mode != "none":
        return None
    settings = decode_object(provider.connection_json)
    options = model_directory(provider)[0].get(name, {}) if not catalog else {}
    if not allow_disabled_model and not model_is_enabled(options):
        return None
    if options.get("headers"):
        connection = replace(connection, headers={**connection.headers, **decode_object(decrypt_secret(options["headers"]))})
    template = provider_template(provider)
    address = provider.api_base
    if not catalog and template and not settings.get("protocol_override"):
        default = template.get("addresses", {}).get(template["protocol"])
        if address == default or address in template.get("regions", {}).values():
            wire = options.get("protocol", connection.protocol)
            route = template.get("addresses", {}).get(wire)
            if route:
                connection = replace(connection, protocol=wire)
                if address == default:
                    address = route
    try:
        connection = replace(connection, headers=resolve_header_values(tenant_id, connection.headers))
    except ValueError:
        return None
    return ModelConfig(address, name, secret, connection, options.get("max_output"), options.get("reasoning"),
        options.get("context"), options.get("compact_mode", "global"), options.get("compact_value"), options.get("vision"))


def validate_selection(db: Session, provider_id, model: str, *, required: bool = False) -> tuple[int | None, str]:
    try:
        selected = int(provider_id) if provider_id not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        raise ValueError("请选择有效的 AI 供应商") from None
    name = model_name(model)
    if selected is not None:
        provider = get_provider(db, selected)
        if not name:
            raise ValueError("选择供应商后请同时选择或填写模型")
        if required and not snapshot(provider, provider.tenant_id, name):
            raise ValueError("所选 AI 供应商或模型当前不可用")
    if required and not (selected and name):
        raise ValueError("启用该能力前请选择供应商和模型")
    return selected, name


def save_provider(db: Session, *, provider_id: int | None, name: str, api_base: str, api_key: str,
                  enabled: bool, manual_models: str | None = None, clear_key: bool = False,
                  expected_revision: int | None = None, connection_values: dict | None = None,
                  template_id: str = "", allow_unconfigured: bool = False) -> AiProvider:
    """改地址不沿用旧密钥；先完成所有验证，错误不会修改当前对象。"""

    provider = get_provider(db, provider_id) if provider_id is not None else None
    title, address, secret = name.strip(), api_base.strip().rstrip("/"), api_key.strip()
    if not title or len(title) > 100:
        raise ValueError("供应商名称必填且不能超过 100 个字符")
    try:
        parsed = urlsplit(address)
        valid = parsed.scheme in {"http", "https"} and parsed.hostname and parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment
        parsed.port
    except ValueError:
        valid = False
    if not valid or len(address) > 255 or any(character.isspace() or not character.isprintable() for character in address):
        raise ValueError("接口地址必须是无账号、查询参数的 HTTP(S) API 地址")
    if clear_key and secret:
        raise ValueError("请勿同时填写并清除密钥")
    encrypted = provider.api_key_encrypted if provider and provider.api_base == address and not clear_key else None
    previous_connection = provider.connection_json if provider else None
    connection_json = previous_connection
    changed_address = bool(provider and provider.api_base != address)
    if changed_address:
        existing_settings = decode_object(previous_connection)
        for field_name in ("headers", "key_env"):
            existing_settings.pop(field_name, None)
        connection_json = json.dumps(existing_settings)
    if connection_values is not None:
        connection_json = update_connection(connection_json, connection_values)
    connection = stored_connection(connection_json)
    stored = decode_object(connection_json)
    if provider is None and template_id in TEMPLATES:
        stored["template"] = template_id
    template = TEMPLATES.get(stored.get("template"))
    if template:
        stored["protocol_override"] = connection.protocol != template["protocol"]
    if clear_key or secret:
        stored.pop("key_env", None)
        if secret.startswith("env:"):
            if not ENV_ALIAS.fullmatch(secret[4:]):
                raise ValueError("API 密钥的环境变量名称无效")
            stored["key_env"] = secret[4:]
            encrypted = None
            secret = ""
        connection_json = json.dumps(stored, ensure_ascii=False) if stored else None
    if secret:
        encrypted = encrypt_secret(secret)
    if enabled and not allow_unconfigured and not encrypted and not stored.get("key_env") and connection.auth_mode != "none":
        raise ValueError("启用供应商前请填写密钥；更换接口地址需重新填写密钥")
    models = _model_list(manual_models.strip().splitlines()) if manual_models is not None else None
    duplicate = db.scalar(select(AiProvider.id).where(AiProvider.name == title, AiProvider.id != (provider_id or 0)))
    if duplicate:
        raise ValueError("供应商名称已存在")
    values = dict(name=title, api_base=address, api_key_encrypted=encrypted, enabled=bool(enabled))
    previous_options = stored_connection(previous_connection)
    old_headers = decode_object(previous_connection).get("headers")
    if (provider is None or changed_address or secret or clear_key or previous_options != connection
            or old_headers != stored.get("headers")
            or decode_object(previous_connection).get("key_env") != stored.get("key_env")):
        stored["connection_version"] = uuid4().hex
        stored.pop("catalog_error", None)
        if provider and changed_address and not provider.catalog_updated_at:
            values["models_json"] = "[]"
    values["connection_json"] = json.dumps(stored, ensure_ascii=False) if stored else None
    if changed_address:
        rows = decode_object(provider.model_options_json)
        for options in rows.values():
            options.pop("headers", None)
        values["model_options_json"] = json.dumps(rows, ensure_ascii=False)
    if models is not None:
        values["manual_models_json"] = json.dumps(models, ensure_ascii=False)
    if provider is not None:
        revision = provider.revision if expected_revision is None else expected_revision
        _update_at_revision(db, provider.id, revision, "供应商配置已改变，请重新打开连接设置", **values)
        return provider
    provider = AiProvider(**values)
    db.add(provider)
    db.flush()
    return provider


def fetch_models(config: ModelConfig) -> dict[str, dict]:
    """仅请求配置地址的模型目录；无生成费用，不跟随携带密钥的重定向。"""

    try:
        response = config.connection.http_client().request("GET", config.api_base + "/models",
            headers={"Accept": "application/json", **protocol_headers(config.connection.protocol, config.api_key,
                config.connection.auth_mode), **config.connection.headers},
            connect_timeout_seconds=15, total_timeout_seconds=15, max_response_bytes=2 * 1024 * 1024, max_redirects=0,
            redact_headers=tuple(config.connection.headers))
    except PluginHttpTimeoutError:
        raise ValueError("模型目录请求超时，请检查供应商服务后重试") from None
    except PluginHttpRedirectError:
        raise ValueError("接口返回重定向，请填写最终的 API 根地址") from None
    except PluginHttpResponseTooLarge:
        raise ValueError("模型目录响应超过 2 MiB，可以手动填写模型 ID") from None
    except (PluginHttpError, ValueError, UnicodeError):
        raise ValueError("无法连接供应商，请检查接口地址和网络") from None
    status = response.status_code
    if status in {401, 403}:
        raise ValueError(f"目录请求被拒绝（HTTP {status}），请检查密钥或访问权限")
    if status in {404, 405, 501}:
        raise ValueError(f"目录接口不可用（HTTP {status}），请检查 API 根地址，或手动添加模型")
    if status == 429:
        raise ValueError("目录请求受限（HTTP 429），请检查额度或稍后重试")
    if 300 <= status < 400:
        raise ValueError("接口返回重定向，请填写最终的 API 根地址")
    if not 200 <= status < 300:
        raise ValueError(f"目录请求失败（HTTP {status}），请检查供应商服务")
    try:
        payload = response.json()
        gemini = config.connection.protocol == "gemini_generate_content"
        data = payload.get("models" if gemini else "data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            raise ValueError
        models = {}
        for item in data:
            try:
                model_id = item.get("name" if gemini else "id") if isinstance(item, dict) else None
                name = model_name(model_id.removeprefix("models/") if gemini else model_id) if isinstance(model_id, str) else ""
            except ValueError:
                continue
            if name:
                models[name] = _catalog_metadata(item)
            if len(models) >= MAX_MODELS:
                break
        if data and not models:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("目录响应缺少有效的模型列表，可以手动填写模型 ID") from None
    return models


def _catalog_metadata(item: dict) -> dict:
    """只采信明确提供、形状有效的公共模型元数据。"""

    options = {}
    methods = item.get("supportedGenerationMethods")
    architecture = item.get("architecture") if isinstance(item.get("architecture"), dict) else {}
    modalities = architecture.get("output_modalities")
    kind = item.get("type")
    if isinstance(methods, list):
        options["chat"] = "generateContent" in methods
    elif kind in ("chat", "embedding", "image", "audio", "rerank"):
        options["chat"] = kind == "chat"
    elif isinstance(modalities, list):
        options["chat"] = "text" in modalities
    for key, choices, maximum in (
        ("context", ("context_length", "context_window", "inputTokenLimit"), 10_000_000),
        ("max_output", ("max_output_tokens", "outputTokenLimit"), 1_000_000),
    ):
        value = next((item[field] for field in choices if type(item.get(field)) is int and 0 < item[field] <= maximum), None)
        if value:
            options[key] = value
    if isinstance(item.get("displayName"), str):
        options["label"] = "".join(char for char in item["displayName"] if char.isprintable())[:100]
    if isinstance(architecture.get("input_modalities"), list):
        options["vision"] = "image" in architecture["input_modalities"]
    if isinstance(item.get("supported_parameters"), list):
        options["tools"] = "tools" in item["supported_parameters"]
    return options


def save_models(db: Session, provider_id: int, revision: int, models: dict[str, dict] | list[str]) -> None:
    """条件更新阻止慢刷新覆盖已经修改的连接，校验与写入不可分成两步。"""

    provider = get_provider(db, provider_id)
    names = _model_list(list(models))
    settings = decode_object(provider.connection_json)
    settings["catalog_version"] = settings.get("connection_version", "")
    settings.pop("catalog_error", None)
    rows = decode_object(provider.model_options_json)
    kept = {name: metadata for name, metadata in settings.get("catalog_metadata", {}).items()
            if name in rows and not rows[name].get("excluded") and name not in names}
    if isinstance(models, dict):
        kept.update({name: metadata for name, metadata in models.items() if metadata})
    settings["catalog_metadata"] = kept
    values = {"models_json": json.dumps(names, ensure_ascii=False), "catalog_updated_at": now_shanghai(),
              "connection_json": json.dumps(settings, ensure_ascii=False)}
    if not settings.get("follow_source", True):
        previous = candidate_models(provider)
        for name in names:
            if name not in previous and not rows.get(name, {}).get("included"):
                rows.setdefault(name, {})["excluded"] = True
        values["model_options_json"] = json.dumps(rows, ensure_ascii=False)
    _update_at_revision(db, provider_id, revision, "供应商配置已改变，请重新刷新模型", **values)


def save_catalog_error(db: Session, provider: AiProvider, revision: int, message: str) -> None:
    settings = decode_object(provider.connection_json)
    settings["catalog_error"] = message
    _update_at_revision(db, provider.id, revision, "供应商配置已改变，请重新刷新模型",
                        connection_json=json.dumps(settings, ensure_ascii=False))


def update_provider_settings(db: Session, provider: AiProvider, revision: int, settings: dict) -> None:
    _update_at_revision(db, provider.id, revision, "供应商配置已改变，请刷新后重试",
                        connection_json=json.dumps(settings, ensure_ascii=False))


def save_catalog_choices(db: Session, provider: AiProvider, revision: int, selected: set[str], follow_source: bool,
                         *, choices: dict[str, bool] | None = None) -> None:
    previous = decode_object(provider.connection_json)
    previous["follow_source"] = follow_source
    rows = decode_object(provider.model_options_json)
    candidates = candidate_models(provider)
    changes = choices if choices is not None else {name: name in selected for name in candidates}
    if not (selected | changes.keys()) <= candidates:
        raise ValueError("候选目录已变化，请重新打开管理模型")
    source = source_models(provider)
    for model, included in changes.items():
        options = rows.setdefault(model, {})
        options["excluded"] = not included
        options["included"] = included
        if included and not (options.get("context") or source.get(model, {}).get("context")):
            options.setdefault("enabled", False)
    _update_at_revision(db, provider.id, revision, "模型目录已改变，请重新打开管理模型",
        connection_json=json.dumps(previous, ensure_ascii=False), model_options_json=json.dumps(rows, ensure_ascii=False))


def save_model_options(db: Session, provider: AiProvider, revision: int, model: str, fields: dict, *, restore=False) -> None:
    rows = decode_object(provider.model_options_json)
    effective, listed = model_directory(provider)
    if model not in listed:
        raise ValueError("模型已不在目录中")
    options = rows.get(model, {})
    if restore:
        options = {key: options[key] for key in ("included", "excluded", "enabled", "requires_context") if key in options}
    elif fields.get("operation") == "enabled":
        if fields["enabled"] == "on" and effective[model].get("requires_context"):
            raise ValueError("请先填写模型的上下文窗口")
        options["enabled"] = fields["enabled"] == "on"
    else:
        source = source_models(provider).get(model, {})
        metadata = _validated_metadata(fields)
        for key, value in metadata.items():
            if key in source and source[key] == value:
                options.pop(key, None)
            else:
                options[key] = value
        replace_headers(options, fields.get("headers", ""), fields.get("clear_headers") == "on")
        patch_headers(options, fields.get("header_delta", ""))
    rows[model] = options
    _update_at_revision(db, provider.id, revision, "模型配置已改变，请重新打开模型设置",
        model_options_json=json.dumps(rows, ensure_ascii=False))


def _validated_metadata(fields: dict) -> dict:
    result = {}
    for key in ("label", "series"):
        value = fields.get(key, "").strip()
        if len(value) > 100 or any(not char.isprintable() for char in value):
            raise ValueError("显示名称和系列最多 100 个字符")
        result[key] = value
    for key, limit in (("context", 10_000_000), ("max_output", 1_000_000), ("compact_value", 10_000_000)):
        raw = fields.get(key, "").strip()
        if raw and (not raw.isascii() or not raw.isdigit() or len(raw) > 8 or not 1 <= int(raw) <= limit):
            raise ValueError("上下文、输出上限或压缩数值超出范围")
        result[key] = int(raw) if raw else None
    if result["context"] and result["max_output"] and result["max_output"] > result["context"]:
        raise ValueError("输出上限不能超过上下文窗口")
    for key in ("price_input", "price_output"):
        raw = fields.get(key, "").strip()
        try:
            price = Decimal(raw) if raw and len(raw) <= 18 else None
            if raw and (price is None or not price.is_finite() or not 0 <= price <= 100_000):
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValueError("价格须为 0 到 100000 之间的有效数字") from None
        result[key] = str(price) if price is not None else ""
    result["vision"] = fields.get("vision") == "on"
    result["supports_reasoning"] = fields.get("supports_reasoning") == "on"
    result["reasoning"] = fields.get("reasoning") or None
    result["compact_mode"] = fields.get("compact_mode", "global")
    if result["reasoning"] not in {None, "low", "medium", "high"} or result["compact_mode"] not in {"global", "reserve", "percent", "fixed"}:
        raise ValueError("所选推理档或压缩方式无效")
    if result["compact_mode"] != "global" and not result["compact_value"]:
        raise ValueError("所选压缩方式需要填写阈值")
    if result["compact_mode"] == "percent" and result["compact_value"] > 100:
        raise ValueError("压缩百分比必须在 1 到 100 之间")
    if result["compact_mode"] in {"reserve", "percent"} and not result["context"]:
        raise ValueError("这种压缩方式需要填写上下文窗口")
    if result["compact_mode"] == "reserve" and result["compact_value"] >= result["context"]:
        raise ValueError("预留量必须小于上下文窗口")
    return result


def _update_at_revision(db: Session, provider_id: int, revision: int, stale_message: str, **values) -> None:
    result = db.execute(update(AiProvider).where(AiProvider.id == provider_id, AiProvider.revision == revision)
        .values(**values, revision=revision + 1))
    if result.rowcount != 1:
        raise ValueError(stale_message)


def update_manual_models(db: Session, provider: AiProvider, revision: int, operation: str, *, original: str, entry: str) -> int:
    """只维护手动目录；接口目录和已绑定的能力配置由各自入口维护。"""

    models = set(stored_models(provider.manual_models_json))
    values = {}
    if operation == "add":
        additions = set(_model_list(entry.strip().splitlines()))
        if not additions:
            raise ValueError("请至少输入一个模型 ID")
        count = len(additions - models)
        if not count:
            raise ValueError("输入的模型已在手动目录中")
        if provider_template(provider):
            rows = decode_object(provider.model_options_json)
            for name in additions - models:
                options = rows.setdefault(name, {})
                options.setdefault("requires_context", True)
                options.setdefault("enabled", False)
            values["model_options_json"] = json.dumps(rows, ensure_ascii=False)
        models.update(additions)
    elif operation in {"edit", "remove"}:
        if original not in models:
            raise ValueError("这条手动模型已不存在，请刷新后重试")
        models.remove(original)
        if operation == "edit":
            replacement = model_name(entry)
            if not replacement:
                raise ValueError("请输入模型 ID")
            if replacement in models:
                raise ValueError("这个模型 ID 已在手动目录中")
            models.add(replacement)
        rows = decode_object(provider.model_options_json)
        if original not in stored_models(provider.models_json) and original in rows and not rows[original].get("included"):
            previous = rows.pop(original)
            if operation == "edit":
                rows.setdefault(replacement, previous)
            values["model_options_json"] = json.dumps(rows, ensure_ascii=False)
        count = 1
    else:
        raise ValueError("请选择有效的模型操作")
    _update_at_revision(db, provider.id, revision, "模型目录已改变，请重新打开模型管理",
        manual_models_json=json.dumps(_model_list(list(models)), ensure_ascii=False), **values)
    return count


def provider_references(db: Session, provider_id: int) -> tuple[list[tuple[str, str]], dict[str, int]]:
    """汇总能力选择和群内显式覆盖，包括已暂时关闭的配置。"""

    setting = db.scalar(select(TenantAiSetting).limit(1))
    capabilities = []
    if setting:
        for title, selected, model in (
            ("对话", setting.provider_id, setting.model),
            ("视觉", setting.vision_provider_id, setting.vision_model),
            ("绘图", setting.image_provider_id, setting.image_model),
        ):
            if selected == provider_id:
                capabilities.append((title, model))

    groups: dict[str, int] = {}
    for _, model in _bound_rooms(db, provider_id, setting):
        groups[model] = groups.get(model, 0) + 1
    return capabilities, groups


def _bound_rooms(db: Session, provider_id: int, setting: TenantAiSetting | None):
    rooms = select(Chatroom).options(load_only(Chatroom.extra_json)).where(Chatroom.extra_json.contains('"ai_chat"'))
    for room in db.scalars(rooms):
        try:
            override = get_override(room)
        except (AttributeError, TypeError):
            continue
        selected = override.provider_id if override.provider_id is not None else (setting.provider_id if setting else None)
        if selected == provider_id and (override.provider_id is not None or override.model):
            yield room, override.model


def delete_provider(db: Session, provider: AiProvider, *, unbind=False, revision: int | None = None) -> None:
    """用户确认解绑时，在删除凭据的同一事务中清空并关闭受影响的能力。"""

    if revision is not None:
        _update_at_revision(db, provider.id, revision, "供应商已改变，请重新确认删除")
    capabilities, groups = provider_references(db, provider.id)
    if (capabilities or groups) and not unbind:
        raise ValueError("供应商仍被 AI 助手或群使用，请先更换对应选择")
    if unbind and (capabilities or groups):
        setting = db.scalar(select(TenantAiSetting).limit(1))
        for room, _ in _bound_rooms(db, provider.id, setting):
            _, config = get_state(room, AI_CHAT)
            config.update(provider_id="", model="")
            save_state(room, AI_CHAT.key, enabled=False, config=config)
        if setting:
            for prefix, flag in (("", "chat_enabled"), ("vision_", "vision_enabled"), ("image_", "image_enabled")):
                provider_field = prefix + "provider_id"
                if getattr(setting, provider_field) == provider.id:
                    setattr(setting, provider_field, None)
                    setattr(setting, prefix + "model", "")
                    setattr(setting, flag, False)
        db.flush()
    db.delete(provider)
    db.flush()


def duplicate_provider(db: Session, provider: AiProvider) -> AiProvider:
    names = set(db.scalars(select(AiProvider.name)))
    index = 1
    while True:
        suffix = "（副本）" if index == 1 else f"（副本 {index}）"
        name = provider.name[:100 - len(suffix)] + suffix
        if name not in names:
            break
        index += 1
    copied = AiProvider(name=name, api_base=provider.api_base, enabled=provider.enabled,
        api_key_encrypted=provider.api_key_encrypted, connection_json=provider.connection_json,
        models_json=provider.models_json, manual_models_json=provider.manual_models_json,
        model_options_json=provider.model_options_json, catalog_updated_at=provider.catalog_updated_at)
    db.add(copied)
    db.flush()
    return copied


def public_catalog(db: Session) -> list[dict]:
    """浏览器只获得选择所需字段，绝不序列化 ORM 对象或加密密钥。"""

    return [{"id": provider.id, "name": provider.name, "enabled": provider.enabled,
             "models": available_models(provider)} for provider in list_providers(db)]
