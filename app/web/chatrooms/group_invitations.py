"""微桥 / 咕嘎助手后台入群邀请收件箱与查询/同意加群操作路由。"""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.services.ops import record_audit
from app.services.saas_auth import has_tenant_role
from app.services.guga_agent import service as guga_service
from app.services.wechat_webridge import group_invitations, service as webridge_service, wakeup
from app.web.auth_common import require_tenant_csrf
from app.web.shared.access import enforce_role, get_session
from app.web.shared.operations import _csrf_from_header, _queued_operation_response
from app.web.shared.presentation import render
from app.web.shared.urls import safe_return_to

router = APIRouter()


def _current_invitations_url(channel_id: int, status: str, page: int, return_to: str) -> str:
    params: dict[str, object] = {}
    if channel_id:
        params["channel_id"] = int(channel_id)
    if status:
        params["status"] = status
    if page and page > 1:
        params["page"] = int(page)
    if return_to:
        params["return_to"] = return_to
    query = urlencode(params)
    return f"/chatrooms/invitations?{query}" if query else "/chatrooms/invitations"


@router.get("/chatrooms/invitations", response_class=HTMLResponse)
def group_invitations_inbox(
    request: Request,
    channel_id: int = 0,
    status: str = "",
    page: int = 1,
    return_to: str = "",
):
    user = enforce_role(request, "readonly")
    can_edit = has_tenant_role(user, "operator")
    back_href = safe_return_to(return_to, "/chatrooms")
    with get_session() as db:
        # 手机离线时不会触发 poll 维护，打开收件箱前主动回收本租户超时命令，避免长期停留在进行中。
        reaped = 0
        for ch in group_invitations.active_webridge_channels(db, user.tenant_id):
            if channel_id and int(ch.id) != int(channel_id):
                continue
            if ch.channel_type == "wechat_gugatool":
                reaped += guga_service.reap_stale_commands(db, ch)
            else:
                reaped += webridge_service.reap_stale_commands(db, ch)
        if reaped:
            db.commit()
        view = group_invitations.build_invitations_page(
            db,
            tenant_id=user.tenant_id,
            channel_id=channel_id,
            status=status,
            page=page,
            can_edit=can_edit,
        )
        current_list_url = _current_invitations_url(
            view["channel_id"],
            view["status"],
            int(view["paging"]["page"]),
            return_to if return_to and back_href == return_to else "",
        )
        return render(
            request,
            "group_invitations.html",
            page_title="入群邀请",
            rows=view["rows"],
            channels=view["channels"],
            channel_id=view["channel_id"],
            status=view["status"],
            counts=view["counts"],
            paging=view["paging"],
            can_edit=can_edit,
            back_href=back_href,
            current_list_url=current_list_url,
            notice=request.query_params.get("notice", ""),
        )


def _handle_invitation_action(
    request: Request,
    *,
    channel_id: int,
    invitation_id: int,
    action: str,
    csrf_token: str,
    return_to: str,
    url_prefix: str = "wechat-webridge",
):
    user = enforce_role(request, "ops")
    audit_action = (
        f"channel.{url_prefix}.group-invitation-query"
        if action == "query"
        else f"channel.{url_prefix}.group-invitation-accept"
    )
    redirect_url = safe_return_to(return_to, "/chatrooms/invitations")
    with get_session() as db:
        require_tenant_csrf(db, request, csrf_token or _csrf_from_header(request))
        try:
            channel, row, job = group_invitations.enqueue_invitation_action(
                db,
                tenant_id=user.tenant_id,
                channel_id=channel_id,
                invitation_id=invitation_id,
                action=action,
            )
            record_audit(
                db,
                audit_action,
                "webridge_group_invitation",
                row.id,
                f"channel={channel.id} message_id={row.message_id} job={job.id} action={action}",
                actor=user.username,
            )
            db.commit()
        except group_invitations.InvitationActionError as exc:
            db.rollback()
            record_audit(
                db,
                audit_action,
                "webridge_group_invitation",
                invitation_id,
                f"rejected status={exc.status_code} channel={channel_id} reason={exc.message}",
                actor=user.username,
            )
            db.commit()
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        wakeup.notify(int(channel.id))
        return _queued_operation_response(request, db, channel, [job], redirect_url)


@router.post("/channels/{channel_id}/wechat-webridge/invitations/{invitation_id}/query")
def query_group_invitation_action(
    request: Request,
    channel_id: int,
    invitation_id: int,
    csrf_token: str = Form(""),
    return_to: str = Form(""),
):
    return _handle_invitation_action(
        request,
        channel_id=channel_id,
        invitation_id=invitation_id,
        action="query",
        csrf_token=csrf_token,
        return_to=return_to,
    )


@router.post("/channels/{channel_id}/wechat-webridge/invitations/{invitation_id}/accept")
def accept_group_invitation_action(
    request: Request,
    channel_id: int,
    invitation_id: int,
    csrf_token: str = Form(""),
    return_to: str = Form(""),
):
    return _handle_invitation_action(
        request,
        channel_id=channel_id,
        invitation_id=invitation_id,
        action="accept",
        csrf_token=csrf_token,
        return_to=return_to,
    )


@router.post("/channels/{channel_id}/wechat-gugatool/invitations/{invitation_id}/query")
def query_gugatool_invitation_action(
    request: Request,
    channel_id: int,
    invitation_id: int,
    csrf_token: str = Form(""),
    return_to: str = Form(""),
):
    return _handle_invitation_action(
        request,
        channel_id=channel_id,
        invitation_id=invitation_id,
        action="query",
        csrf_token=csrf_token,
        return_to=return_to,
        url_prefix="wechat-gugatool",
    )


@router.post("/channels/{channel_id}/wechat-gugatool/invitations/{invitation_id}/accept")
def accept_gugatool_invitation_action(
    request: Request,
    channel_id: int,
    invitation_id: int,
    csrf_token: str = Form(""),
    return_to: str = Form(""),
):
    return _handle_invitation_action(
        request,
        channel_id=channel_id,
        invitation_id=invitation_id,
        action="accept",
        csrf_token=csrf_token,
        return_to=return_to,
        url_prefix="wechat-gugatool",
    )
