"""One inbox for iPad, WeBridge and GugaTool friend requests."""

from fastapi import APIRouter, Form, HTTPException, Request
from sqlalchemy import func, select, tuple_

from app.models.entities import Channel, IpadFriendRequest as Row
from app.services.account_identity import account_identity
from app.services.directory_pages import PAGE_SIZE, _page
from app.services.ops import record_audit
from app.services.saas_auth import has_tenant_role
from app.services.guga_agent import service as guga_agent_service
from app.services.wechat_ipad.operations.friend_requests import (
    LABELS,
    accept as accept_ipad,
    active_channels as active_ipad_channels,
)
from app.services.wechat_webridge import (
    friend_requests as webridge_friend_requests,
    group_invitations as webridge_group_invitations,
    service as webridge_service,
    wakeup as webridge_wakeup,
)
from app.web.auth_common import require_tenant_csrf
from app.web.shared.access import enforce_role, get_session
from app.web.shared.operations import (
    _completed_operation_response,
    _csrf_from_header,
    _queued_operation_response,
)
from app.web.shared.presentation import render
from app.web.shared.urls import safe_return_to


router = APIRouter()


@router.get("/contacts/requests")
def inbox(request: Request, channel_id: int = 0, page: int = 1, return_to: str = ""):
    user = enforce_role(request, "readonly")
    can_edit = has_tenant_role(user, "operator")
    with get_session() as db:
        ipad_channels = list(db.scalars(active_ipad_channels(user.tenant_id).order_by(Channel.id)))
        webridge_channels = list(db.scalars(webridge_friend_requests.active_channels(user.tenant_id).order_by(Channel.id)))
        # 手机离线时不会触发 poll 维护，打开申请列表前顺手回收微桥超时命令。
        reaped = 0
        for ch in webridge_channels:
            if channel_id and int(ch.id) != int(channel_id):
                continue
            if ch.channel_type == "wechat_gugatool":
                reaped += guga_agent_service.reap_stale_commands(db, ch)
            else:
                reaped += webridge_service.reap_stale_commands(db, ch)
        if reaped:
            db.commit()

        channels = sorted([*ipad_channels, *webridge_channels], key=lambda c: int(c.id))
        channel_by_id = {c.id: c for c in channels}
        channel_types = {c.id: c.channel_type for c in channels}

        owners: dict[int, str] = {}
        enabled: set[int] = set()
        webridge_meta: dict[int, dict[str, bool]] = {}
        for c in channels:
            is_remote = c.channel_type in {"wechat_webridge", "wechat_gugatool"}
            owner = (
                webridge_group_invitations.channel_owner_account_id(c)
                if is_remote
                else account_identity(c)["external_id"]
            )
            if not channel_id or c.id == channel_id:
                owners[c.id] = owner
            if is_remote:
                is_enabled = bool(c.is_enabled and c.bot is not None and c.bot.is_enabled)
                is_online = webridge_group_invitations.channel_is_online(c)
                supports_accept = (
                    webridge_friend_requests.CMD_ACCEPT_FRIEND
                    in webridge_group_invitations.channel_capabilities(c)
                )
                webridge_meta[c.id] = {
                    "enabled": is_enabled,
                    "online": is_online,
                    "supports_accept": supports_accept,
                }
                if is_enabled and is_online and supports_accept and owner:
                    enabled.add(c.id)
            else:
                if c.is_enabled and c.bot is not None and c.bot.is_enabled and c.api_base:
                    enabled.add(c.id)

        owner_pairs = [(cid, owner) for cid, owner in owners.items() if owner]
        if owner_pairs:
            # Only presentation fields enter the template, never credential material.
            stmt = select(Row.id, Row.channel_id, Row.applicant, Row.nickname, Row.status, Row.received_at).where(
                Row.tenant_id == user.tenant_id,
                tuple_(Row.channel_id, Row.owner_wxid).in_(owner_pairs),
            )
            paging = _page(db.scalar(select(func.count()).select_from(stmt.subquery())), page)
            rows = db.execute(
                stmt.order_by((Row.status == "pending").desc(), Row.id.desc())
                .limit(PAGE_SIZE)
                .offset(paging["offset"])
            ).all()
        else:
            paging = _page(0, page)
            rows = []

        accept_actions: dict[int, str] = {}
        disabled_reasons: dict[int, str] = {}
        for r in rows:
            ctype = channel_types.get(r.channel_id, "")
            if ctype in {"wechat_webridge", "wechat_gugatool"}:
                prefix = webridge_group_invitations.inbox_url_prefix(ctype)
                accept_actions[r.id] = f"/channels/{r.channel_id}/{prefix}/requests/{r.id}/accept"
                meta = webridge_meta.get(r.channel_id, {})
                reason = webridge_friend_requests.disabled_reason(
                    r.status,
                    can_edit=can_edit,
                    enabled=bool(meta.get("enabled")),
                    online=bool(meta.get("online")),
                    supports_accept=bool(meta.get("supports_accept")),
                    channel_type=ctype,
                )
                if reason:
                    disabled_reasons[r.id] = reason
            else:
                accept_actions[r.id] = f"/channels/{r.channel_id}/wechat-ipad/requests/{r.id}/accept"
                if r.status == "unavailable":
                    disabled_reasons[r.id] = "申请凭据不可用"
                elif r.status == "pending":
                    if not can_edit:
                        disabled_reasons[r.id] = "当前为只读权限，无操作权限"
                    elif r.channel_id not in enabled:
                        ch = channel_by_id.get(r.channel_id)
                        disabled_reasons[r.id] = "账号已停用或未就绪" if ch else "账号不可用"

        return render(
            request,
            "friend_requests.html",
            page_title="好友申请",
            rows=rows,
            paging=paging,
            labels=LABELS,
            channels=channels,
            channel_id=channel_id,
            names={c.id: c.name for c in channels},
            enabled=enabled,
            channel_types=channel_types,
            accept_actions=accept_actions,
            disabled_reasons=disabled_reasons,
            can_edit=can_edit,
            back_href=safe_return_to(return_to, "/contacts"),
            notice=request.query_params.get("notice", ""),
        )


@router.post("/channels/{channel_id}/wechat-ipad/requests/{request_id}/accept")
def accept_request(request: Request, channel_id: int, request_id: int, csrf_token: str = Form(""),
                   return_to: str = Form("")):
    user = enforce_role(request, "ops")
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token)
        result = accept_ipad(db, user.tenant_id, channel_id, request_id)
        if result is None:
            raise HTTPException(404, "当前账号下未找到可操作的申请")
        ok, summary = result
        record_audit(db, "channel.wechat-ipad.friend-request", "ipad_friend_request", request_id, summary, actor=user.username)
        return _completed_operation_response(request, summary, safe_return_to(return_to, "/contacts/requests"), ok=ok)


def _accept_remote_request(
    request: Request,
    *,
    channel_id: int,
    request_id: int,
    csrf_token: str,
    return_to: str,
    url_prefix: str,
):
    user = enforce_role(request, "ops")
    redirect_url = safe_return_to(return_to, "/contacts/requests")
    audit_action = f"channel.{url_prefix}.friend-request"
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token or _csrf_from_header(request))
        try:
            channel, row, job = webridge_friend_requests.accept(db, user.tenant_id, channel_id, request_id)
            record_audit(
                db,
                audit_action,
                "ipad_friend_request",
                row.id,
                f"channel={channel.id} applicant={row.applicant} job={job.id}",
                actor=user.username,
            )
            db.commit()
        except webridge_friend_requests.FriendRequestActionError as exc:
            db.rollback()
            record_audit(
                db,
                audit_action,
                "ipad_friend_request",
                request_id,
                f"rejected status={exc.status_code} channel={channel_id} reason={exc.message}",
                actor=user.username,
            )
            db.commit()
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        webridge_wakeup.notify(int(channel.id))
        return _queued_operation_response(request, db, channel, [job], redirect_url)


@router.post("/channels/{channel_id}/wechat-webridge/requests/{request_id}/accept")
def accept_webridge_request(
    request: Request,
    channel_id: int,
    request_id: int,
    csrf_token: str = Form(""),
    return_to: str = Form(""),
):
    return _accept_remote_request(
        request, channel_id=channel_id, request_id=request_id,
        csrf_token=csrf_token, return_to=return_to, url_prefix="wechat-webridge",
    )


@router.post("/channels/{channel_id}/wechat-gugatool/requests/{request_id}/accept")
def accept_gugatool_request(
    request: Request,
    channel_id: int,
    request_id: int,
    csrf_token: str = Form(""),
    return_to: str = Form(""),
):
    return _accept_remote_request(
        request, channel_id=channel_id, request_id=request_id,
        csrf_token=csrf_token, return_to=return_to, url_prefix="wechat-gugatool",
    )
