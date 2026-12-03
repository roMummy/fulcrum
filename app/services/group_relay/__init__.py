"""平台级跨群聊天（多群互联转发）服务包。"""

from app.services.group_relay.anti_loop import (
    DEFAULT_PREFIX_TEMPLATE,
    RELAY_PREFIXES,
    is_relay_echo,
)
from app.services.group_relay.forwarder import (
    GROUP_RELAY_MEDIA_JOB,
    dispatch_group_relay,
    process_group_relay_media_job,
)
from app.services.group_relay.service import (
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

__all__ = [
    "DEFAULT_PREFIX_TEMPLATE",
    "GROUP_RELAY_MEDIA_JOB",
    "GroupRelayError",
    "RELAY_PREFIXES",
    "create_room",
    "delete_room",
    "dispatch_group_relay",
    "get_room",
    "is_relay_echo",
    "list_available_chatrooms",
    "list_rooms",
    "process_group_relay_media_job",
    "recent_records",
    "toggle_room",
    "update_room",
]
