"""AI 供应商管理；所有变更均受租户管理员、CSRF 和订阅边界约束。"""

import base64
import binascii
import json
from dataclasses import replace
from io import BytesIO
from threading import Lock
from time import monotonic
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from PIL import Image, UnidentifiedImageError
from sqlalchemy.exc import IntegrityError

from app.services import ai_providers
from app.services.ai_provider_catalog import GROUPS, TEMPLATES, model_series
from app.services.ai_provider_options import decode_object, resolve_env, stored_connection
from app.services.plugin_runtime.text_generation import MODEL_PROTOCOLS, PluginTextGenerationError, ProviderProbeError, protocol_endpoint
from app.services.saas_auth import has_tenant_role
from app.services.security import decrypt_secret
from app.services.tenant_admin import TenantPolicyError, require_tenant_mutation_allowed
from app.web.auth_common import require_tenant_csrf
from app.web.shared.access import enforce_role, get_session, require_user
from app.web.shared.presentation import render

router = APIRouter(prefix="/tenant/ai-providers", tags=["tenant-ai-providers"])

_REFRESH_LOCK = Lock()
_REFRESHING = set()


def _json(request: Request) -> bool:
    return request.headers.get("accept") == "application/json"


def _reply(request, message, *, provider_id=None, error=False, **payload):
    if _json(request):
        return JSONResponse({"ok": not error, "message": message, "provider_id": provider_id, **payload},
                            status_code=400 if error else 200)
    return _redirect(message, provider_id=provider_id, error=error)


def _connection_data(provider):
    settings = decode_object(provider.connection_json)
    return {"revision": provider.revision, "version": settings.get("connection_version", ""),
            "enabled": provider.enabled,
            "protocol": stored_connection(provider.connection_json).protocol,
            "ready": ai_providers.ready(provider, provider.tenant_id),
            "key_configured": bool(provider.api_key_encrypted), "key_env": settings.get("key_env", ""),
            "env_available": bool(resolve_env(provider.tenant_id, settings.get("key_env", ""))),
            "headers_configured": bool(settings.get("headers")),
            "header_names": sorted(stored_connection(provider.connection_json, reveal=True).headers)}


def _model_rows(item, db):
    options_by_name, listed = ai_providers.model_directory(item)
    source = ai_providers.source_models(item)
    manual = set(ai_providers.stored_models(item.manual_models_json))
    fetched = set(ai_providers.stored_models(item.models_json))
    capabilities, groups = ai_providers.provider_references(db, item.id)
    labels = {}
    for title, model in capabilities:
        if model:
            labels.setdefault(model, []).append(title)
    for model, count in groups.items():
        if model:
            labels.setdefault(model, []).append(f"{count} 个群")
    entries = []
    editable_source = {"label", "series", "context", "max_output", "vision", "supports_reasoning", "price_input", "price_output"}
    for model in sorted(listed | labels.keys()):
        options = dict(options_by_name.get(model, {}))
        headers = options.pop("headers", None)
        header_names = sorted(decode_object(decrypt_secret(headers))) if headers else []
        source_values = {key: value for key, value in source.get(model, {}).items() if key in editable_source}
        entries.append({"id": model, "fetched": model in fetched, "manual": model in manual,
                        "source": source_values, "overridden": any(options.get(k) != v for k, v in source_values.items()),
                        "source_missing": bool(item.catalog_updated_at and model not in fetched and model not in manual),
                        "references": labels.get(model, []), "options": options, "header_names": header_names,
                        "series": model_series(model, options), "listed": model in listed,
                        "enabled": ai_providers.model_is_enabled(options)})
    built_in = ai_providers.provider_template(item).get("models", {})
    candidates = [{"id": name, "selected": name in listed, "unknown": name not in built_in and source.get(name, {}).get("chat") is not True,
                   "name": options_by_name[name].get("label") or name, "references": labels.get(name, []),
                   "missing": bool(options_by_name[name].get("requires_context")),
                   "series": model_series(name, options_by_name[name])} for name in sorted(ai_providers.candidate_models(item))]
    return dict(models=entries, candidates=candidates, fetched_count=len(fetched), manual_count=len(manual),
                capabilities=capabilities, group_count=sum(groups.values()), unlisted_count=len(labels.keys() - listed))


def _redirect(message: str, *, provider_id: int | None = None, error: bool = False):
    selection = f"&provider_id={provider_id}" if provider_id is not None else ""
    return RedirectResponse(
        f"/tenant/ai-providers?notice={quote(message)}&tone={'danger' if error else 'success'}{selection}",
        status_code=303,
    )


def _page(request, db, *, form=None, model_form=None, selected_provider_id=None, notice="", error=False):
    principal = require_user(request)
    can_manage = has_tenant_role(principal, "tenant_admin")
    read_only = False
    if can_manage:
        try:
            require_tenant_mutation_allowed(principal)
        except TenantPolicyError:
            can_manage, read_only = False, True
    providers = ai_providers.list_providers(db)
    overview = form is None and selected_provider_id is None and request.query_params.get("view") == "all"
    selected_id = str(form["id"]) if form is not None else str(selected_provider_id or request.query_params.get("provider_id", ""))
    selected = next((item for item in providers if str(item.id) == selected_id), None)
    if selected_provider_id is not None and selected is None:
        return _redirect("AI 供应商已不存在，请重新选择", error=True)
    if form is None and selected is None and providers and not overview:
        selected = providers[0]

    rows = []
    added = set()
    detail = None
    for item in providers:
        models = ai_providers.available_models(item)
        stored = decode_object(item.connection_json)
        template = ai_providers.provider_template(item)
        added.add(template.get("id"))
        icon = stored.get("icon", template.get("id", ""))
        row = {"id": item.id, "name": item.name, "enabled": item.enabled, "model_count": len(models),
               "icon": icon, "can_check": ai_providers.ready(item, item.tenant_id), "revision": item.revision}
        capabilities, groups = ai_providers.provider_references(db, item.id)
        row["references"] = [title for title, _ in capabilities]
        if groups:
            row["references"].append(f"{sum(groups.values())} 个群")
        if overview:
            row["models"] = [model for model in _model_rows(item, db)["models"] if model["listed"] and model["enabled"]]
        rows.append(row)
        if item is selected:
            connection = stored_connection(item.connection_json)
            detail = {**row, **_connection_data(item), "api_base": item.api_base, "connection": connection,
                      "protocol_path": protocol_endpoint(connection.protocol), "template": template,
                      "template_base": template.get("addresses", {}).get(template.get("protocol"), ""),
                      "custom_icon": "icon" in stored,
                      "catalog_updated_at": item.catalog_updated_at,
                      "catalog_stale": bool(item.catalog_updated_at and stored.get("catalog_version", "") != stored.get("connection_version", "")),
                      "catalog_error": stored.get("catalog_error", ""),
                      "follow_source": stored.get("follow_source", True)}
            if form is None:
                detail.update(_model_rows(item, db))

    return render(
        request, "tenant_ai_providers.html", page_title="AI 供应商", providers=rows, provider=detail, form=form,
        model_form=model_form, preset_groups=[(group, [row for row in TEMPLATES.values() if row["group"] == group]) for group in GROUPS],
        added_templates=added, protocols=MODEL_PROTOCOLS, overview=overview,
        can_manage=can_manage, read_only=read_only,
        notice=notice or request.query_params.get("notice", ""),
        notice_tone="danger" if error else request.query_params.get("tone", ""),
    )


@router.get("")
def providers_page(request: Request):
    require_user(request)
    with get_session() as db:
        return _page(request, db)


@router.get("/new")
def new_provider_page(request: Request, preset: str = ""):
    enforce_role(request, "tenant_admin")
    template = TEMPLATES.get(preset, {})
    protocol = template.get("protocol", "chat_completions")
    address = template.get("addresses", {}).get(protocol, "")
    with get_session() as db:
        return _page(request, db, form={"id": "", "name": template.get("name", "") if address else "", "template": preset,
                                       "api_base": address, "enabled": True,
                                       "protocol": protocol, "auth_mode": "protocol", "proxy_mode": "app"})


@router.get("/{provider_id}")
def edit_provider_page(provider_id: int, request: Request):
    enforce_role(request, "tenant_admin")
    with get_session() as db:
        try:
            provider = ai_providers.get_provider(db, provider_id)
        except ValueError as exc:
            return _redirect(str(exc), error=True)
        connection = stored_connection(provider.connection_json)
        return _page(request, db, form={"id": provider.id, "revision": provider.revision, "name": provider.name,
            "api_base": provider.api_base, "enabled": provider.enabled, "protocol": connection.protocol,
            "auth_mode": connection.auth_mode, "proxy_mode": connection.proxy_mode, "proxy_url": connection.proxy_url})


@router.post("/save")
def save_provider_action(request: Request, provider_id: str = Form(""), name: str = Form(""), api_base: str = Form(""),
                         api_key: str = Form(""), enabled: str = Form(""), manual_models: str | None = Form(None),
                         clear_key: str = Form(""), csrf_token: str = Form(""), revision: int | None = Form(None),
                         protocol: str = Form(""), auth_mode: str = Form("protocol"), proxy_mode: str = Form("app"),
                         proxy_url: str = Form(""), headers: str = Form(""), clear_headers: str = Form(""),
                         template: str = Form(""), region: str = Form(""), inline: str = Form(""), header_delta: str = Form("")):
    principal = enforce_role(request, "tenant_admin")
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token)
        require_tenant_mutation_allowed(principal)
        try:
            preset = TEMPLATES.get(template) if not provider_id else None
            if preset and preset["reason"]:
                raise ValueError(preset["reason"])
            if preset and not name and preset["addresses"]:
                existing = {item.name for item in ai_providers.list_providers(db)}
                name = preset["name"]
                index = 2
                while name in existing:
                    name = f"{preset['name']} {index}"
                    index += 1
            if preset and preset["addresses"] and not api_base:
                protocol = preset["protocol"]
                api_base = preset["regions"].get(region) or preset["addresses"][protocol]
                auth_mode = "none" if preset["keyless"] else "protocol"
            if inline == "name":
                existing_provider = ai_providers.get_provider(db, int(provider_id))
                api_base, enabled = existing_provider.api_base, "on" if existing_provider.enabled else ""
            provider = ai_providers.save_provider(db, provider_id=int(provider_id) if provider_id else None, name=name,
                api_base=api_base, api_key=api_key, enabled=enabled == "on", manual_models=manual_models,
                clear_key=clear_key == "on", expected_revision=revision,
                connection_values={"protocol": protocol, "auth_mode": auth_mode, "proxy_mode": proxy_mode,
                    "proxy_url": proxy_url, "headers": headers, "clear_headers": clear_headers,
                    "header_delta": header_delta} if protocol else None,
                template_id=template, allow_unconfigured=bool(preset or inline))
            saved_id = provider.id
            connection = _connection_data(provider)
            db.commit()
        except (ValueError, IntegrityError) as exc:
            db.rollback()
            message = str(exc) if isinstance(exc, ValueError) else "供应商名称已存在，请刷新后重试"
            if _json(request):
                return _reply(request, message, error=True)
            return _page(request, db, form={"id": provider_id, "revision": revision,
                "name": name, "api_base": api_base, "enabled": enabled == "on", "clear_key": clear_key == "on",
                "protocol": protocol, "auth_mode": auth_mode, "proxy_mode": proxy_mode, "proxy_url": proxy_url,
                "template": template}, notice=message, error=True)
    return _reply(request, "AI 供应商已保存", provider_id=saved_id, connection=connection, name=name)


@router.get("/status/snapshot")
def provider_snapshot(request: Request):
    require_user(request)
    with get_session() as db:
        return JSONResponse({"providers": {str(item.id): {"revision": item.revision,
            "connection_version": decode_object(item.connection_json).get("connection_version", "")}
            for item in ai_providers.list_providers(db)}}, headers={"Cache-Control": "no-store"})


@router.get("/{provider_id}/icon")
def provider_icon(provider_id: int, request: Request):
    require_user(request)
    with get_session() as db:
        try:
            provider = ai_providers.get_provider(db, provider_id)
        except ValueError:
            return Response(status_code=404)
        uploaded = decode_object(provider.connection_json).get("icon_png")
        if not uploaded:
            return Response(status_code=404)
    return Response(base64.b64decode(uploaded), media_type="image/png", headers={"Cache-Control": "private, no-store"})


@router.post("/{provider_id}/icon")
def set_provider_icon(provider_id: int, request: Request, revision: int = Form(...), icon: str = Form(""),
                      image: str = Form(""), csrf_token: str = Form("")):
    principal = enforce_role(request, "tenant_admin")
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token)
        require_tenant_mutation_allowed(principal)
        try:
            provider = ai_providers.get_provider(db, provider_id)
            encoded = ""
            if icon == "upload":
                if len(image) > 100_000 or not image.startswith("data:image/png;base64,"):
                    raise ValueError("请选择可转换为 PNG 的图片")
                try:
                    data = base64.b64decode(image.split(",", 1)[1], validate=True)
                    with Image.open(BytesIO(data), formats=["PNG"]) as picture:
                        if max(picture.size) > 128:
                            raise ValueError("图标边长不能超过 128 像素")
                        output = BytesIO()
                        picture.convert("RGBA").save(output, format="PNG")
                    encoded = base64.b64encode(output.getvalue()).decode("ascii")
                except (binascii.Error, UnidentifiedImageError, OSError, Image.DecompressionBombError):
                    raise ValueError("无法读取 PNG 图标") from None
                if len(encoded) > 90_000:
                    raise ValueError("图标转换后仍然太大")
            elif icon not in {"restore", "initial"} and icon not in TEMPLATES:
                raise ValueError("请选择有效的内置图标")
            settings = decode_object(provider.connection_json)
            settings.pop("icon", None)
            settings.pop("icon_png", None)
            if icon != "restore":
                settings["icon"] = icon
            if encoded:
                settings["icon_png"] = encoded
            ai_providers.update_provider_settings(db, provider, revision, settings)
            db.commit()
        except ValueError as exc:
            return _reply(request, str(exc), provider_id=provider_id, error=True)
    return _reply(request, "图标已更新", provider_id=provider_id)


@router.post("/{provider_id}/manual-models")
def edit_manual_models(provider_id: int, request: Request, operation: str = Form(""), revision: int = Form(...),
                       original: str = Form(""), entry: str = Form(""), csrf_token: str = Form("")):
    principal = enforce_role(request, "tenant_admin")
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token)
        require_tenant_mutation_allowed(principal)
        try:
            provider = ai_providers.get_provider(db, provider_id)
        except ValueError as exc:
            return _redirect(str(exc), error=True)
        try:
            count = ai_providers.update_manual_models(db, provider, revision, operation, original=original, entry=entry)
            db.commit()
        except ValueError as exc:
            db.rollback()
            if operation in {"add", "edit"}:
                return _page(request, db, selected_provider_id=provider_id, model_form={
                    "operation": operation, "original": original, "entry": entry[:50_500], "revision": revision, "error": str(exc),
                })
            return _redirect(str(exc), provider_id=provider_id, error=True)
    message = {"add": f"已添加 {count} 个手动模型", "edit": "手动模型 ID 已更新", "remove": "手动模型已移除"}[operation]
    return _redirect(message, provider_id=provider_id)


@router.post("/{provider_id}/check")
def check_provider(provider_id: int, request: Request, model: str = Form(""), kind: str = Form("catalog"),
                   csrf_token: str = Form(""), protocol: str = Form(""), version: str | None = Form(None),
                   listed_only: str = Form("")):
    principal = enforce_role(request, "tenant_admin")
    path = ""
    tested_version = ""
    started = None
    snippet = ""
    try:
        with get_session() as db:
            require_tenant_csrf(db, request, csrf_token)
            require_tenant_mutation_allowed(principal)
            provider = ai_providers.get_provider(db, provider_id)
            if kind not in {"catalog", "chat", "protocol"} or (kind == "protocol" and protocol not in MODEL_PROTOCOLS):
                raise ValueError("请选择有效的测试方式")
            checked_model = ai_providers.model_name(model) if kind != "catalog" else "models-catalog"
            if not checked_model:
                raise ValueError("请输入要测试的模型 ID")
            tested_version = decode_object(provider.connection_json).get("connection_version", "")
            if kind == "protocol" and version is not None and tested_version != version:
                raise ValueError("配置已改，请重新检测")
            if listed_only and checked_model not in ai_providers.available_models(provider):
                raise ValueError("模型已停用或从列表移出")
            config = ai_providers.snapshot(provider, principal.tenant_id, checked_model, allow_disabled_model=kind == "protocol",
                                           catalog=kind == "catalog")
            if config is None:
                raise ValueError("请先启用供应商并保存有效的密钥")
            revision = provider.revision
            api_base = provider.api_base
        started = monotonic()
        if kind != "catalog":
            if kind == "protocol":
                config = replace(config, api_base=api_base, connection=replace(config.connection, protocol=protocol))
            path = "/" + protocol_endpoint(config.connection.protocol, config.model)
            result = config.client().generate(user_prompt="请只回复：ok", timeout_seconds=45, max_tokens=512, max_redirects=0,
                                              diagnostics=True)
            message = "模型已返回文本"
            if result.token_usage:
                message += f" · {result.token_usage} tokens"
        else:
            models = ai_providers.fetch_models(config)
            message = f"模型目录连接成功，返回 {len(models)} 个有效模型"
        elapsed_ms = round((monotonic() - started) * 1000)
        if kind != "protocol":
            with get_session() as db:
                if ai_providers.get_provider(db, provider_id).revision != revision:
                    raise ValueError("供应商配置已改变，请重新测试")
        message += f" · {elapsed_ms} ms"
        ok = True
    except ProviderProbeError as exc:
        message, ok = str(exc), False
        snippet = exc.snippet
    except (ValueError, PluginTextGenerationError) as exc:
        message, ok = str(exc), False
    # 浏览器只收到明确列出的短诊断字段，不接收原始响应或请求头。
    return _reply(request, message, provider_id=provider_id, error=not ok, path=path, snippet=snippet,
                  version=tested_version, attempted=started is not None)


@router.post("/{provider_id}/catalog-choices")
def save_catalog_choices(provider_id: int, request: Request, revision: int = Form(...), selected: list[str] = Form([]),
                         follow_source: str = Form(""), csrf_token: str = Form(""), selection_delta: str = Form("")):
    principal = enforce_role(request, "tenant_admin")
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token)
        require_tenant_mutation_allowed(principal)
        try:
            provider = ai_providers.get_provider(db, provider_id)
            choices = None
            if selection_delta:
                if len(selection_delta) > 180_000:
                    raise ValueError("模型选择超过长度限制")
                choices = json.loads(selection_delta)
                if not isinstance(choices, dict) or any(not isinstance(choice, bool) for choice in choices.values()):
                    raise ValueError("模型选择格式无效")
            ai_providers.save_catalog_choices(db, provider, revision, set(selected), follow_source == "on", choices=choices)
            updated_revision = provider.revision
            db.commit()
        except ValueError as exc:
            return _reply(request, str(exc), provider_id=provider_id, error=True)
    return _reply(request, "模型目录选择已保存", provider_id=provider_id, revision=updated_revision)


@router.post("/{provider_id}/model-options")
def update_model_options(provider_id: int, request: Request, model: str = Form(...), revision: int = Form(...),
    operation: str = Form("save"), enabled: str = Form(""), label: str = Form(""), series: str = Form(""),
    context: str = Form(""), max_output: str = Form(""), vision: str = Form(""), reasoning: str = Form(""),
    price_input: str = Form(""), price_output: str = Form(""), compact_mode: str = Form("global"),
    compact_value: str = Form(""), headers: str = Form(""), clear_headers: str = Form(""), csrf_token: str = Form(""),
    supports_reasoning: str = Form(""), header_delta: str = Form("")):
    principal = enforce_role(request, "tenant_admin")
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token)
        require_tenant_mutation_allowed(principal)
        try:
            provider = ai_providers.get_provider(db, provider_id)
            ai_providers.save_model_options(db, provider, revision, model, {
                "operation": operation, "enabled": enabled, "label": label, "series": series, "context": context,
                "max_output": max_output, "vision": vision, "reasoning": reasoning, "price_input": price_input,
                "price_output": price_output, "compact_mode": compact_mode, "compact_value": compact_value,
                "headers": headers, "clear_headers": clear_headers, "header_delta": header_delta,
                "supports_reasoning": supports_reasoning,
            }, restore=operation == "restore")
            updated_revision = provider.revision
            db.commit()
        except ValueError as exc:
            return _reply(request, str(exc), provider_id=provider_id, error=True)
    return _reply(request, "模型设置已保存", provider_id=provider_id, revision=updated_revision)


@router.post("/{provider_id}/copy")
def copy_provider(provider_id: int, request: Request, csrf_token: str = Form("")):
    principal = enforce_role(request, "tenant_admin")
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token)
        require_tenant_mutation_allowed(principal)
        try:
            copied = ai_providers.duplicate_provider(db, ai_providers.get_provider(db, provider_id))
            copied_id = copied.id
            db.commit()
        except (ValueError, IntegrityError) as exc:
            db.rollback()
            return _redirect(str(exc) if isinstance(exc, ValueError) else "名称已被使用，请重试", provider_id=provider_id, error=True)
    return RedirectResponse(f"/tenant/ai-providers?provider_id={copied_id}&focus=name", status_code=303)


@router.post("/{provider_id}/adopt-protocol")
def adopt_protocol(provider_id: int, request: Request, revision: int | None = Form(None), protocol: str = Form(...),
                   csrf_token: str = Form(""), version: str | None = Form(None)):
    principal = enforce_role(request, "tenant_admin")
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token)
        require_tenant_mutation_allowed(principal)
        try:
            provider = ai_providers.get_provider(db, provider_id)
            connection = stored_connection(provider.connection_json)
            if version is not None and version != decode_object(provider.connection_json).get("connection_version", ""):
                return _reply(request, "配置已改，请重新检测", provider_id=provider_id, error=True, stale=True)
            ai_providers.save_provider(db, provider_id=provider_id, name=provider.name, api_base=provider.api_base,
                api_key="", enabled=provider.enabled, expected_revision=revision, connection_values={
                    "protocol": protocol, "auth_mode": connection.auth_mode,
                    "proxy_mode": connection.proxy_mode, "proxy_url": connection.proxy_url,
                }, allow_unconfigured=True)
            updated = _connection_data(provider)
            db.commit()
        except ValueError as exc:
            return _reply(request, str(exc), provider_id=provider_id, error=True)
    return _reply(request, "接口协议已更新", provider_id=provider_id, connection=updated)


@router.post("/{provider_id}/refresh")
def refresh_provider_models(provider_id: int, request: Request, csrf_token: str = Form("")):
    principal = enforce_role(request, "tenant_admin")
    lock_key = (principal.tenant_id, provider_id)
    acquired = False
    try:
        with get_session() as db:
            require_tenant_csrf(db, request, csrf_token)
            require_tenant_mutation_allowed(principal)
            provider = ai_providers.get_provider(db, provider_id)
            config = ai_providers.snapshot(provider, principal.tenant_id, "models-catalog", catalog=True)
            if config is None:
                raise ValueError("请先启用供应商并保存密钥")
            revision = provider.revision
        with _REFRESH_LOCK:
            if lock_key in _REFRESHING:
                return _reply(request, "正在拉取模型列表", provider_id=provider_id, pending=True)
            _REFRESHING.add(lock_key)
            acquired = True
        try:
            models = ai_providers.fetch_models(config)
        except ValueError as exc:
            with get_session() as db:
                ai_providers.save_catalog_error(db, ai_providers.get_provider(db, provider_id), revision, str(exc))
                db.commit()
            return _reply(request, str(exc), provider_id=provider_id, error=True, updated=True)
        # 请求在数据库会话关闭后执行，回来必须确认地址和密钥未被另一个管理员改变。
        with get_session() as db:
            ai_providers.save_models(db, provider_id, revision, models)
            db.commit()
    except ValueError as exc:
        return _reply(request, str(exc), provider_id=provider_id, error=True)
    finally:
        if acquired:
            with _REFRESH_LOCK:
                _REFRESHING.discard(lock_key)
    return _reply(request, f"已同步 {len(models)} 个接口模型", provider_id=provider_id, updated=True)


@router.post("/{provider_id}/delete")
def delete_provider_action(provider_id: int, request: Request, csrf_token: str = Form(""), unbind: str = Form(""),
                           revision: int | None = Form(None)):
    principal = enforce_role(request, "tenant_admin")
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token)
        require_tenant_mutation_allowed(principal)
        try:
            if unbind and revision is None:
                raise ValueError("供应商已改变，请重新确认删除")
            ai_providers.delete_provider(db, ai_providers.get_provider(db, provider_id), unbind=unbind == "on", revision=revision)
            db.commit()
        except (ValueError, IntegrityError) as exc:
            db.rollback()
            message = str(exc) if isinstance(exc, ValueError) else "供应商的绑定发生了变化，请刷新后重试"
            return _reply(request, message, provider_id=provider_id, error=True)
    return _reply(request, "AI 供应商已删除")
