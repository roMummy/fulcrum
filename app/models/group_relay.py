"""平台级跨群聊天（多群互联转发）数据模型。

一个跨群房间由同一租户下多个群聊组成，支持跨机器人、跨账号、跨渠道互通；
每个群同一时刻只能归属一个跨群房间，从约束层避免消息在多个房间之间级联广播。
"""

from __future__ import annotations

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base
from app.models.entities import TenantOwnedMixin, TimestampMixin


class GroupRelayRoom(Base, TenantOwnedMixin, TimestampMixin):
    """跨群聊天房间配置。"""

    __tablename__ = "group_relay_rooms"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_group_relay_rooms_tenant_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    # 转发头模板仅支持 {sender} 与 {group} 两个纯文本变量，不做 format 表达式求值。
    prefix_template: Mapped[str] = mapped_column(
        String(200),
        default="[跨群] {sender} ({group})：",
        nullable=False,
    )
    relay_media: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    relay_quote: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    skip_commands: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    show_source_group: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    members = relationship("GroupRelayMember", back_populates="room", cascade="all, delete-orphan")
    records = relationship("GroupRelayRecord", back_populates="room", cascade="all, delete-orphan")


class GroupRelayMember(Base, TenantOwnedMixin, TimestampMixin):
    """加入跨群房间的群聊成员及收发方向控制。"""

    __tablename__ = "group_relay_members"
    __table_args__ = (
        # 同一租户内一个群同一时刻只能加入一个跨群房间，杜绝多房间连锁转发。
        UniqueConstraint("tenant_id", "chatroom_id", name="uq_group_relay_members_tenant_chatroom"),
        Index("ix_group_relay_members_room_id", "room_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("group_relay_rooms.id", ondelete="CASCADE"), nullable=False)
    chatroom_id: Mapped[int] = mapped_column(ForeignKey("chatrooms.id", ondelete="CASCADE"), nullable=False)
    # 可选短群名，留空时展示群备注或群名称。
    alias: Mapped[str | None] = mapped_column(String(80), nullable=True)
    can_send: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    can_receive: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    room = relationship("GroupRelayRoom", back_populates="members")
    chatroom = relationship("Chatroom")


class GroupRelayRecord(Base, TenantOwnedMixin, TimestampMixin):
    """跨群转发流水与防环路指纹记录。"""

    __tablename__ = "group_relay_records"
    __table_args__ = (
        Index("ix_group_relay_records_room_time", "tenant_id", "room_id", "created_at"),
        Index("ix_group_relay_records_dedupe", "tenant_id", "room_id", "fingerprint", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("group_relay_rooms.id", ondelete="CASCADE"), nullable=False)
    source_chatroom_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    source_channel_id: Mapped[int] = mapped_column(Integer, nullable=False)
    source_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    message_type: Mapped[str] = mapped_column(String(30), default="text", nullable=False)
    sender_name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    summary: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    # 短时间窗防环路指纹，覆盖同房间跨账号收到转发内容后的二次回流。
    fingerprint: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    target_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    queued_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="queued", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    room = relationship("GroupRelayRoom", back_populates="records")
