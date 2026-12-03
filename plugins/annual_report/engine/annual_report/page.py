"""把统计和文案装进翻页式报告网页。页面自带样式和脚本，生成的是单文件独立 HTML，不依赖外部资源。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any

from .stats import period_label
from .view import web_image

DEFAULT_TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
PLACEHOLDER = re.compile(r"\{\{(title|css|js|data|noscript)\}\}")


def asset(name: str, templates_dir: Path | None = None) -> str:
    """读取模板目录里的一个文件。"""
    base = templates_dir or DEFAULT_TEMPLATES
    return (base / name).read_text(encoding="utf-8")


def script_json(value: object) -> str:
    """放进 <script type="application/json"> 的 JSON，转义掉能提前结束标签的字符。"""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def stories_view(view: dict[str, Any], stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """回忆卡按时段顺序和统计合在一起：只列有记录的段，补上起止日期、条数和段内热词。"""
    yearly = view["span"] == "year"
    written = {story["index"]: story for story in stories}
    result = []
    for item in view["periods"]:
        story = written.get(item["index"])
        if not item["count"] and story is None:
            continue
        result.append({"label": period_label(item["index"], yearly), "from": item["from"], "to": item["to"],
                       "count": item["count"], "words": item["words"], **{key: value for key, value in (story or {}).items()
                                                                           if key not in ("index",)}})
    return result


def with_avatars(view: dict[str, Any], quotes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """金句按群昵称配上头像：从页面里已有的成员头像里找同名的第一位。"""
    known: dict[str, str] = {}
    for group in ("leaders", "awards"):
        for row in view.get(group) or []:
            known.setdefault(row.get("name", ""), row.get("avatar", ""))
    if view.get("subject"):
        known.setdefault(view["subject"]["name"], view["subject"]["avatar"])
    for key in ("first_words", "last_words", "night", "late", "dawn", "longest"):
        if view.get(key):
            known.setdefault(view[key]["name"], view[key]["avatar"])
    return [{**quote, "avatar": web_image(known.get(quote.get("name", ""), ""))} for quote in quotes]


def noscript(view: dict[str, Any], copy: dict[str, Any]) -> str:
    """脚本被禁用时显示的简版：书名和几个关键数字。"""
    totals = view["totals"]
    rows = [f"{view['room']} · {view['label']}", f"文字发言 {totals['messages']:,} 条，{totals['days']} 天有发言"]
    if view.get("peak"):
        rows.append(f"最热闹的一天 {view['peak']['date']}，{view['peak']['count']} 条")
    return (f"<h1>{escape(copy['title'])}</h1>" + "".join(f"<p>{escape(row)}</p>" for row in rows)
            + "<p>完整报告需要开启脚本后翻阅。</p>")


def report_page(view: dict[str, Any], written: dict[str, Any], *,
                ttl_days: int | None = None, templates_dir: Path | None = None) -> str:
    """生成完整的报告网页。所有外来文字都在脚本里按纯文本插入，嵌入的 JSON 已转义。

    ttl_days 为 None 时不设置过期提示（适合本地单文件 HTML）；传入正整数时在页脚展示有效期。
    """
    copy = written["copy"]
    generated = datetime.strptime(view["generated"], "%Y-%m-%d %H:%M")
    expires = (generated + timedelta(days=ttl_days)).date().isoformat() if ttl_days and ttl_days > 0 else ""
    data = {**view, "stories": stories_view(view, written["stories"]),
            "copy": {**copy, "quotes": with_avatars(view, copy.get("quotes") or [])},
            "expires": expires}
    who = view["subject"]["name"] if view["subject"] else view["room"]
    kind = "年度报告" if view["span"] == "year" else "月度报告"
    title = f"{copy['title']} · {who}的{view['label']}{kind}"
    values = {"title": escape(title), "css": asset("report.css", templates_dir), "js": asset("report.js", templates_dir),
              "data": script_json(data), "noscript": noscript(view, copy)}
    # 一次替换完：填进去的内容里即使出现 {{名字}} 也不会被再换一次
    return PLACEHOLDER.sub(lambda match: values[match.group(1)], asset("report.html", templates_dir))
