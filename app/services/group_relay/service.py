"""跨群聊天房间的管理查询与增删改服务。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.tenant_context import require_tenant_id
from app.models.entities import Bot, Channel, Chatroom
from app.models.group_relay import GroupRelayMember, GroupRelayRecord, GroupRelayRoom
from app.services.group_relay.anti_loop import DEFAULT_PREFIX_TEMPLATE


class GroupRelayError(ValueError):
    """跨群房间参数校验或归属冲突错误，直接向前端展示可读中文说明。"""


@dataclass(frozen=True)
class MemberSpec:
    chatroom_id: int
    alias: str = ""
    can_send: bool = True
    can_receive: bool = True


def _normalize_name(name: str) -> str:
    cleaned = " ".join(str(name or "").strip().split())
    if not cleaned:
        raise GroupRelayError("请填写跨群房间名称")
    if len(cleaned) > 100:
        raise GroupRelayError("跨群房间名称不能超过 100 个字符")
    return cleaned


def _normalize_prefix(prefix_template: str) -> str:
    cleaned = str(prefix_template or "").strip()
    if not cleaned:
        return DEFAULT_PREFIX_TEMPLATE
    if len(cleaned) > 200:
        raise GroupRelayError("转发前缀模板不能超过 200 个字符")
    return cleaned


def _validate_members(
    db: Session,
    tenant_id: int,
    member_specs: Sequence[MemberSpec],
    *,
    exclude_room_id: int | None = None,
) -> list[tuple[Chatroom, MemberSpec]]:
    deduped: list[MemberSpec] = []
    seen_ids: set[int] = set()
    for spec in member_specs:
        cid = int(spec.chatroom_id)
        if cid <= 0 or cid in seen_ids:
            continue
        seen_ids.add(cid)
        deduped.append(spec)
    if len(deduped) < 2:
        raise GroupRelayError("跨群房间至少需要选择 2 个群聊")

    chatrooms = {
        int(item.id): item
        for item in db.scalars(
            select(Chatroom)
            .join(Channel, Channel.id == Chatroom.channel_id)
            .where(
                Chatroom.tenant_id == tenant_id,
                Channel.tenant_id == tenant_id,
                Channel.deleted_at.is_(None),
                Chatroom.id.in_(seen_ids),
            )
        ).all()
    }
    if len(chatrooms) != len(seen_ids):
        raise GroupRelayError("包含无效或无权访问的群聊，请刷新页面后重试")

    # 检查是否有群已归属其他跨群房间，防止跨房间级联广播。
    conflict_stmt = (
        select(GroupRelayMember, GroupRelayRoom.name)
        .join(GroupRelayRoom, GroupRelayRoom.id == GroupRelayMember.room_id)
        .where(
            GroupRelayMember.tenant_id == tenant_id,
            GroupRelayMember.chatroom_id.in_(seen_ids),
        )
    )
    if exclude_room_id is not None:
        conflict_stmt = conflict_stmt.where(GroupRelayMember.room_id != int(exclude_room_id))
    conflicts = db.execute(conflict_stmt).all()
    if conflicts:
        member_row, other_room_name = conflicts[0]
        group_obj = chatrooms.get(int(member_row.chatroom_id))
        group_name = (group_obj.remark or group_obj.name or group_obj.external_id) if group_obj else f"#{member_row.chatroom_id}"
        raise GroupRelayError(f"群「{group_name}」已加入房间「{other_room_name}」，一个群同时只能属于一个跨群房间")

    validated: list[tuple[Chatroom, MemberSpec]] = []
    for spec in deduped:
        if not spec.can_send and not spec.can_receive:
            group_obj = chatrooms[int(spec.chatroom_id)]
            group_name = group_obj.remark or group_obj.name or group_obj.external_id
            raise GroupRelayError(f"群「{group_name}」至少需要允许发送或接收中的一项")
        validated.append((chatrooms[int(spec.chatroom_id)], spec))
    return validated


def list_rooms(db: Session) -> list[dict[str, Any]]:
    """列出当前租户的全部跨群房间及成员群摘要。"""

    tenant_id = require_tenant_id()
    rooms = db.scalars(
        select(GroupRelayRoom)
        .where(GroupRelayRoom.tenant_id == tenant_id)
        .order_by(GroupRelayRoom.id.desc())
    ).all()
    if not rooms:
        return []
    room_ids = [int(r.id) for r in rooms]
    member_rows = db.execute(
        select(GroupRelayMember, Chatroom, Channel, Bot)
        .join(Chatroom, Chatroom.id == GroupRelayMember.chatroom_id)
        .join(Channel, Channel.id == Chatroom.channel_id)
        .join(Bot, Bot.id == Channel.bot_id)
        .where(
            GroupRelayMember.tenant_id == tenant_id,
            GroupRelayMember.room_id.in_(room_ids),
            Channel.deleted_at.is_(None),
        )
        .order_by(GroupRelayMember.id.asc())
    ).all()
    members_by_room: dict[int, list[dict[str, Any]]] = {rid: [] for rid in room_ids}
    for member, chatroom, channel, bot in member_rows:
        members_by_room[int(member.room_id)].append(
            {
                "id": int(member.id),
                "chatroom_id": int(chatroom.id),
                "name": str(chatroom.remark or chatroom.name or chatroom.external_id),
                "raw_name": str(chatroom.name or chatroom.external_id),
                "alias": str(member.alias or ""),
                "can_send": bool(member.can_send),
                "can_receive": bool(member.can_receive),
                "channel_id": int(channel.id),
                "channel_name": str(channel.name or f"账号 #{channel.id}"),
                "channel_type": str(channel.channel_type or ""),
                "bot_id": int(bot.id),
                "bot_name": str(bot.name or f"机器人 #{bot.id}"),
                "is_active": bool(chatroom.is_active) and chatroom.status != "left" and bool(channel.is_enabled),
                "is_left": chatroom.status == "left",
            }
        )
    result: list[dict[str, Any]] = []
    for room in rooms:
        members = members_by_room.get(int(room.id), [])
        channel_ids = {item["channel_id"] for item in members}
        result.append(
            {
                "id": int(room.id),
                "name": room.name,
                "is_enabled": bool(room.is_enabled),
                "prefix_template": room.prefix_template,
                "relay_media": bool(room.relay_media),
                "relay_quote": bool(room.relay_quote),
                "skip_commands": bool(room.skip_commands),
                "show_source_group": bool(room.show_source_group),
                "members": members,
                "member_count": len(members),
                "cross_account": len(channel_ids) > 1,
                "created_at": room.created_at,
                "updated_at": room.updated_at,
            }
        )
    return result


def get_room(db: Session, room_id: int) -> GroupRelayRoom | None:
    tenant_id = require_tenant_id()
    room = db.get(GroupRelayRoom, int(room_id))
    if room is None or int(room.tenant_id) != tenant_id:
        return None
    return room


def list_available_chatrooms(db: Session, *, current_room_id: int | None = None) -> list[dict[str, Any]]:
    """按账号/机器人列出当前租户所有未退出的群聊，标注已占用状态以便页面安全选择。"""

    tenant_id = require_tenant_id()
    rows = db.execute(
        select(Chatroom, Channel, Bot)
        .join(Channel, Channel.id == Chatroom.channel_id)
        .join(Bot, Bot.id == Channel.bot_id)
        .where(
            Chatroom.tenant_id == tenant_id,
            Channel.tenant_id == tenant_id,
            Channel.deleted_at.is_(None),
            Chatroom.status != "left",
        )
        .order_by(Channel.id.asc(), Chatroom.is_active.desc(), Chatroom.name.asc(), Chatroom.id.asc())
    ).all()

    occupied_rows = db.execute(
        select(GroupRelayMember.chatroom_id, GroupRelayMember.room_id, GroupRelayRoom.name)
        .join(GroupRelayRoom, GroupRelayRoom.id == GroupRelayMember.room_id)
        .where(GroupRelayMember.tenant_id == tenant_id)
    ).all()
    occupied: dict[int, tuple[int, str]] = {
        int(chatroom_id): (int(room_id), str(room_name))
        for chatroom_id, room_id, room_name in occupied_rows
    }

    groups_by_channel: dict[int, dict[str, Any]] = {}
    for chatroom, channel, bot in rows:
        cid = int(channel.id)
        bucket = groups_by_channel.setdefault(
            cid,
            {
                "channel_id": cid,
                "channel_name": str(channel.name or f"账号 #{cid}"),
                "channel_type": str(channel.channel_type or ""),
                "bot_name": str(bot.name or f"机器人 #{bot.id}"),
                "channel_enabled": bool(channel.is_enabled),
                "chatrooms": [],
            },
        )
        occ = occupied.get(int(chatroom.id))
        occupied_by_other = occ is not None and (current_room_id is None or occ[0] != int(current_room_id))
        bucket["chatrooms"].append(
            {
                "id": int(chatroom.id),
                "name": str(chatroom.remark or chatroom.name or chatroom.external_id),
                "external_id": str(chatroom.external_id),
                "member_count": int(chatroom.member_count or 0),
                "is_active": bool(chatroom.is_active),
                "occupied_by_other": occupied_by_other,
                "occupied_room_name": occ[1] if occupied_by_other else "",
            }
        )
    return list(groups_by_channel.values())


def create_room(
    db: Session,
    *,
    name: str,
    prefix_template: str = DEFAULT_PREFIX_TEMPLATE,
    relay_media: bool = True,
    relay_quote: bool = True,
    skip_commands: bool = True,
    show_source_group: bool = True,
    is_enabled: bool = True,
    members: Sequence[MemberSpec],
) -> GroupRelayRoom:
    tenant_id = require_tenant_id()
    cleaned_name = _normalize_name(name)
    cleaned_prefix = _normalize_prefix(prefix_template)
    existing = db.scalar(
        select(GroupRelayRoom.id).where(
            GroupRelayRoom.tenant_id == tenant_id,
            GroupRelayRoom.name == cleaned_name,
        )
    )
    if existing is not None:
        raise GroupRelayError(f"跨群房间「{cleaned_name}」已存在，请换一个名称")
    validated_members = _validate_members(db, tenant_id, members)

    room = GroupRelayRoom(
        tenant_id=tenant_id,
        name=cleaned_name,
        is_enabled=bool(is_enabled),
        prefix_template=cleaned_prefix,
        relay_media=bool(relay_media),
        relay_quote=bool(relay_quote),
        skip_commands=bool(skip_commands),
        show_source_group=bool(show_source_group),
    )
    db.add(room)
    db.flush()
    for chatroom, spec in validated_members:
        db.add(
            GroupRelayMember(
                tenant_id=tenant_id,
                room_id=int(room.id),
                chatroom_id=int(chatroom.id),
                alias=str(spec.alias or "").strip()[:80] or None,
                can_send=bool(spec.can_send),
                can_receive=bool(spec.can_receive),
            )
        )
    db.flush()
    return room


def update_room(
    db: Session,
    room: GroupRelayRoom,
    *,
    name: str,
    prefix_template: str,
    relay_media: bool,
    relay_quote: bool,
    skip_commands: bool,
    show_source_group: bool,
    is_enabled: bool,
    members: Sequence[MemberSpec],
) -> GroupRelayRoom:
    tenant_id = require_tenant_id()
    if int(room.tenant_id) != tenant_id:
        raise GroupRelayError("跨群房间不存在")
    cleaned_name = _normalize_name(name)
    cleaned_prefix = _normalize_prefix(prefix_template)
    duplicate = db.scalar(
        select(GroupRelayRoom.id).where(
            GroupRelayRoom.tenant_id == tenant_id,
            GroupRelayRoom.name == cleaned_name,
            GroupRelayRoom.id != int(room.id),
        )
    )
    if duplicate is not None:
        raise GroupRelayError(f"跨群房间「{cleaned_name}」已存在，请换一个名称")
    validated_members = _validate_members(db, tenant_id, members, exclude_room_id=int(room.id))

    room.name = cleaned_name
    room.prefix_template = cleaned_prefix
    room.relay_media = bool(relay_media)
    room.relay_quote = bool(relay_quote)
    room.skip_commands = bool(skip_commands)
    room.show_source_group = bool(show_source_group)
    room.is_enabled = bool(is_enabled)

    existing_members = {
        int(m.chatroom_id): m
        for m in db.scalars(
            select(GroupRelayMember).where(
                GroupRelayMember.tenant_id == tenant_id,
                GroupRelayMember.room_id == int(room.id),
            )
        ).all()
    }
    keep_ids: set[int] = set()
    for chatroom, spec in validated_members:
        cid = int(chatroom.id)
        keep_ids.add(cid)
        member = existing_members.get(cid)
        if member is None:
            db.add(
                GroupRelayMember(
                    tenant_id=tenant_id,
                    room_id=int(room.id),
                    chatroom_id=cid,
                    alias=str(spec.alias or "").strip()[:80] or None,
                    can_send=bool(spec.can_send),
                    can_receive=bool(spec.can_receive),
                )
            )
        else:
            member.alias = str(spec.alias or "").strip()[:80] or None
            member.can_send = bool(spec.can_send)
            member.can_receive = bool(spec.can_receive)
    for cid, member in existing_members.items():
        if cid not in keep_ids:
            db.delete(member)
    db.flush()
    return room


def toggle_room(db: Session, room: GroupRelayRoom, enabled: bool) -> GroupRelayRoom:
    tenant_id = require_tenant_id()
    if int(room.tenant_id) != tenant_id:
        raise GroupRelayError("跨群房间不存在")
    room.is_enabled = bool(enabled)
    db.flush()
    return room


def delete_room(db: Session, room: GroupRelayRoom) -> None:
    tenant_id = require_tenant_id()
    if int(room.tenant_id) != tenant_id:
        raise GroupRelayError("跨群房间不存在")
    db.delete(room)
    db.flush()


def recent_records(db: Session, room_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
    """查询指定跨群房间最近的转发记录，附带来源群可读名称。"""

    tenant_id = require_tenant_id()
    rows = db.scalars(
        select(GroupRelayRecord)
        .where(
            GroupRelayRecord.tenant_id == tenant_id,
            GroupRelayRecord.room_id == int(room_id),
        )
        .order_by(GroupRelayRecord.id.desc())
        .limit(limit)
    ).all()
    if not rows:
        return []
    chatroom_ids = {int(item.source_chatroom_id) for item in rows}
    chatroom_names = {
        int(c.id): str(c.remark or c.name or c.external_id)
        for c in db.scalars(
            select(Chatroom).where(
                Chatroom.tenant_id == tenant_id,
                Chatroom.id.in_(chatroom_ids),
            )
        ).all()
    }
    type_labels = {
        "text": "文字",
        "quote": "引用回复",
        "image": "图片",
        "video": "视频",
        "voice": "语音",
        "emoji": "表情",
        "file": "文件",
        "link": "链接卡片",
    }
    status_labels = {
        "queued": ("已入队", "chip-success"),
        "waiting_media": ("拉取媒体中", "chip-info"),
        "partial": ("部分入队", "chip-warning"),
        "failed": ("失败", "badge-error"),
        "skipped": ("已跳过", "chip-muted"),
    }
    result: list[dict[str, Any]] = []
    for row in rows:
        label, chip_class = status_labels.get(row.status, (row.status, "chip-muted"))
        result.append(
            {
                "id": int(row.id),
                "source_group_name": chatroom_names.get(int(row.source_chatroom_id), f"群 #{row.source_chatroom_id}"),
                "sender_name": row.sender_name or "群成员",
                "message_type": row.message_type,
                "type_label": type_labels.get(row.message_type, row.message_type),
                "summary": row.summary,
                "target_count": int(row.target_count or 0),
                "queued_count": int(row.queued_count or 0),
                "status": row.status,
                "status_label": label,
                "status_class": chip_class,
                "error_message": row.error_message or "",
                "created_at": row.created_at,
            }
        )
    return result


def parse_member_specs(form: Mapping[str, Any], selected_ids: Sequence[str]) -> list[MemberSpec]:
    """把表单提交的勾选群列表、方向开关和自定义别名解析为 MemberSpec 列表。"""

    specs: list[MemberSpec] = []
    for raw_id in selected_ids:
        try:
            cid = int(str(raw_id).strip())
        except (TypeError, ValueError):
            continue
        if cid <= 0:
            continue
        alias = str(form.get(f"alias_{cid}") or "").strip()
        can_send = f"send_{cid}" in form
        can_receive = f"recv_{cid}" in form
        specs.append(MemberSpec(chatroom_id=cid, alias=alias, can_send=can_send, can_receive=can_receive))
    return specs
