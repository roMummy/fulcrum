"""多平台链接解析的统一中间结构。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping


@dataclass(frozen=True)
class LinkMedia:
    """一条待发送的媒体；url 必须是 http/https 地址。"""

    kind: str
    url: str
    cover_url: str = ""
    duration: float = 0.0
    title: str = ""
    file_name: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LinkParseResult:
    """平台解析结果；插件层再把它转换成 Fulcrum 回复。"""

    platform: str
    display_name: str
    title: str = ""
    text: str = ""
    author: str = ""
    avatar_url: str = ""
    url: str = ""
    timestamp: int | None = None
    media: tuple[LinkMedia, ...] = ()
    extra_text: str = ""
