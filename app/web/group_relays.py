"""企业租户「跨群聊天」后台管理工作台路由。"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.services.group_relay import (
    DEFAULT_PREFIX_TEMPLATE,
    GroupRelayError,
    create_room,
    delete_room,
    get_room,
    list_available_chatrooms,
    list_rooms,
    recent_records,
    toggle_room,
    update_room,
)
from app.services.group_relay.service import parse_member_specs
from app.services.ops import record_audit
from app.services.saas_auth import has_tenant_role
from app.web.auth_common import require_tenant_csrf
from app.web.shared.access import enforce_role, get_session, require_user
from app.web.shared.operations import _csrf_from_header
from app.web.shared.presentation import render

router = APIRouter(prefix="/chatrooms/relays", tags=["group-relays"])


def _draft_from_room(room: dict[str, Any] | None) -> dict[str, Any]:
    if room is None:
        return {
            "name": "",
            "prefix_template": DEFAULT_PREFIX_TEMPLATE,
            "relay_media": True,
            "relay_quote": True,
            "skip_commands": True,
            "show_source_group": True,
            "is_enabled": True,
            "members_map": {},
        }
    return {
        "name": room["name"],
        "prefix_template": room["prefix_template"],
        "relay_media": room["relay_media"],
        "relay_quote": room["relay_quote"],
        "skip_commands": room["skip_commands"],
        "show_source_group": room["show_source_group"],
        "is_enabled": room["is_enabled"],
        "members_map": {
            int(item["chatroom_id"]): {
                "alias": item["alias"],
                "can_send": item["can_send"],
                "can_receive": item["can_receive"],
            }
            for item in room["members"]
        },
    }


def _draft_from_form(form: Any) -> dict[str, Any]:
    selected_ids = form.getlist("chatroom_ids")
    specs = parse_member_specs(form, selected_ids)
    return {
        "name": str(form.get("name") or "").strip(),
        "prefix_template": str(form.get("prefix_template") or "").strip() or DEFAULT_PREFIX_TEMPLATE,
        "relay_media": "relay_media" in form,
        "relay_quote": "relay_quote" in form,
        "skip_commands": "skip_commands" in form,
        "show_source_group": "show_source_group" in form,
        "is_enabled": "is_enabled" in form,
        "members_map": {
            int(spec.chatroom_id): {
                "alias": spec.alias,
                "can_send": spec.can_send,
                "can_receive": spec.can_receive,
            }
            for spec in specs
        },
    }


def _render_workspace(
    request: Request,
    db,
    *,
    selected_room_id: int | None = None,
    creating_new: bool = False,
    draft_override: dict[str, Any] | None = None,
    form_error: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    user = require_user(request)
    can_edit = has_tenant_role(user, "operator")
    rooms = list_rooms(db)
    active_room = None
    if not creating_new and rooms:
        if selected_room_id is not None:
            active_room = next((item for item in rooms if item["id"] == int(selected_room_id)), None)
        if active_room is None:
            active_room = rooms[0]
    if active_room is None:
        creating_new = True
    available_groups = list_available_chatrooms(
        db,
        current_room_id=active_room["id"] if active_room is not None else None,
    )
    records = recent_records(db, active_room["id"]) if active_room is not None else []
    draft = draft_override if draft_override is not None else _draft_from_room(active_room if not creating_new else None)
    response = render(
        request,
        "group_relays.html",
        page_title="跨群聊天",
        rooms=rooms,
        active_room=active_room,
        creating_new=creating_new,
        available_groups=available_groups,
        records=records,
        draft=draft,
        form_error=form_error,
        can_edit=can_edit,
        notice=request.query_params.get("notice", ""),
    )
    response.status_code = status_code
    return response


@router.get("", response_class=HTMLResponse)
async def group_relays_page(request: Request, room_id: int = 0, new: int = 0):
    require_user(request)
    db = get_session()
    try:
        return _render_workspace(
            request,
            db,
            selected_room_id=room_id if room_id > 0 else None,
            creating_new=bool(new),
        )
    finally:
        db.close()


@router.post("")
async def create_group_relay_action(request: Request):
    user = enforce_role(request, "operator")
    form = await request.form()
    db = get_session()
    try:
        require_tenant_csrf(db, request, str(form.get("csrf_token") or _csrf_from_header(request)))
        specs = parse_member_specs(form, form.getlist("chatroom_ids"))
        try:
            room = create_room(
                db,
                name=str(form.get("name") or ""),
                prefix_template=str(form.get("prefix_template") or DEFAULT_PREFIX_TEMPLATE),
                relay_media="relay_media" in form,
                relay_quote="relay_quote" in form,
                skip_commands="skip_commands" in form,
                show_source_group="show_source_group" in form,
                is_enabled="is_enabled" in form,
                members=specs,
            )
            db.commit()
        except GroupRelayError as exc:
            db.rollback()
            return _render_workspace(
                request,
                db,
                creating_new=True,
                draft_override=_draft_from_form(form),
                form_error=str(exc),
                status_code=422,
            )
        record_audit(db, "group-relay.create", "group_relay_room", room.id, f"name={room.name};members={len(specs)};operator={user.username}")
        return RedirectResponse(url=f"/chatrooms/relays?room_id={room.id}&notice={quote('跨群房间已创建')}", status_code=303)
    finally:
        db.close()


@router.post("/{room_id}")
async def update_group_relay_action(request: Request, room_id: int):
    user = enforce_role(request, "operator")
    form = await request.form()
    db = get_session()
    try:
        require_tenant_csrf(db, request, str(form.get("csrf_token") or _csrf_from_header(request)))
        room = get_room(db, room_id)
        if room is None:
            raise HTTPException(status_code=404, detail="跨群房间不存在")
        specs = parse_member_specs(form, form.getlist("chatroom_ids"))
        try:
            update_room(
                db,
                room,
                name=str(form.get("name") or ""),
                prefix_template=str(form.get("prefix_template") or DEFAULT_PREFIX_TEMPLATE),
                relay_media="relay_media" in form,
                relay_quote="relay_quote" in form,
                skip_commands="skip_commands" in form,
                show_source_group="show_source_group" in form,
                is_enabled="is_enabled" in form,
                members=specs,
            )
            db.commit()
        except GroupRelayError as exc:
            db.rollback()
            return _render_workspace(
                request,
                db,
                selected_room_id=room.id,
                creating_new=False,
                draft_override=_draft_from_form(form),
                form_error=str(exc),
                status_code=422,
            )
        record_audit(db, "group-relay.update", "group_relay_room", room.id, f"name={room.name};members={len(specs)};operator={user.username}")
        return RedirectResponse(url=f"/chatrooms/relays?room_id={room.id}&notice={quote('跨群房间配置已保存')}", status_code=303)
    finally:
        db.close()


@router.post("/{room_id}/toggle")
async def toggle_group_relay_action(request: Request, room_id: int):
    """左侧房间列表开关：点击即保存，返回 JSON。"""

    user = enforce_role(request, "operator")
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "notice": "请求格式不正确"}, status_code=400)
    value = (body or {}).get("value")
    if not isinstance(value, bool):
        return JSONResponse({"ok": False, "notice": "请求格式不正确"}, status_code=400)
    db = get_session()
    try:
        require_tenant_csrf(db, request, _csrf_from_header(request))
        room = get_room(db, room_id)
        if room is None:
            raise HTTPException(status_code=404, detail="跨群房间不存在")
        toggle_room(db, room, value)
        db.commit()
        record_audit(db, "group-relay.toggle", "group_relay_room", room.id, f"enabled={value};operator={user.username}")
        return JSONResponse({"ok": True, "notice": f"跨群房间「{room.name}」已{'开启' if value else '暂停'}"})
    finally:
        db.close()


@router.post("/{room_id}/delete")
async def delete_group_relay_action(request: Request, room_id: int):
    user = enforce_role(request, "operator")
    form = await request.form()
    db = get_session()
    try:
        require_tenant_csrf(db, request, str(form.get("csrf_token") or _csrf_from_header(request)))
        room = get_room(db, room_id)
        if room is None:
            raise HTTPException(status_code=404, detail="跨群房间不存在")
        room_name = room.name
        delete_room(db, room)
        db.commit()
        record_audit(db, "group-relay.delete", "group_relay_room", room_id, f"name={room_name};operator={user.username}")
        return RedirectResponse(url=f"/chatrooms/relays?notice={quote(f'已删除跨群房间「{room_name}」')}", status_code=303)
    finally:
        db.close()
