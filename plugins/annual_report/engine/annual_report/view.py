"""把统计整理成报告网页用的数据，以及交给模型参考的事实摘要。

网页只读这里给出的字段，所有外来文字（昵称、原话）都会在页面脚本里按纯文本插入。
原话展示前会遮掉网址、手机号、邮箱和长串数字，截到固定长度。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from .stats import HOLIDAYS, MEDIA_KINDS, Moment, ReportStats, period_index, period_label, time_persona

PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
DIGITS = re.compile(r"\d{8,}")
LINK = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
SPACE = re.compile(r"\s+")
WEEKDAYS = "一二三四五六日"
MEDIA_NAMES = {"image": "图片", "sticker": "表情包", "voice": "语音", "video": "视频", "link": "链接",
               "music": "音乐", "file": "文件", "forward": "聊天记录"}


@dataclass
class ReportMeta:
    """报告的身份信息：群名、时段、对象和生成者署名。

    start、end 是时段的左闭右开日期；recorded 是最早有记录的日期，不知道时为 None，按本期第一条发言估计。
    """

    room: str
    period: str
    yearly: bool
    start: date
    end: date
    bot_name: str = "小助手"
    bot_avatar: str = ""
    subject_name: str = ""
    subject_avatar: str = ""
    generated: datetime | None = None
    recorded: date | None = None


def tidy(text: str, limit: int = 60) -> str:
    """原话展示用：合并空白，遮掉网址和联系方式，超长截断加省略号。"""
    clean = SPACE.sub(" ", text or "").strip()
    clean = LINK.sub("[链接]", clean)
    clean = EMAIL.sub("[邮箱]", clean)
    clean = PHONE.sub("[手机号]", clean)
    clean = DIGITS.sub(lambda match: match.group(0)[:2] + "****", clean)
    return clean if len(clean) <= limit else clean[:limit - 1].rstrip() + "…"


def web_image(url: str) -> str:
    """只保留 http(s) 图片地址，其他一律当作没有。"""
    try:
        return url if url and urlsplit(url).scheme in ("http", "https") else ""
    except ValueError:
        return ""


def clock(moment: datetime) -> str:
    """时刻写成 03:41。"""
    return moment.strftime("%H:%M")


def day_text(day: str | date) -> str:
    """日期写成「11 月 23 日」。"""
    value = date.fromisoformat(day) if isinstance(day, str) else day
    return f"{value.month} 月 {value.day} 日"


def who(stats: ReportStats, key: str) -> dict[str, str]:
    """成员的显示名和头像。"""
    person = stats.people.get(key)
    return {"name": (person.name if person else "") or "群成员", "avatar": web_image(person.avatar if person else "")}


def moment_view(stats: ReportStats, moment: Moment | None, limit: int = 60) -> dict[str, Any] | None:
    """一条特别时刻的展示数据：日期、时刻、发言人和遮挡后的原文。"""
    if moment is None:
        return None
    return {"date": moment.at.date().isoformat(), "time": clock(moment.at), "text": tidy(moment.text, limit),
            "chars": len(moment.text), **who(stats, moment.who)}


def duration_text(span: timedelta) -> str:
    """把一段时长说成「3 天 4 小时」「5 小时」。"""
    hours = int(span.total_seconds() // 3600)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days} 天" + (f" {hours} 小时" if hours else "")
    return f"{max(1, hours)} 小时"


def periods(meta: ReportMeta) -> list[dict[str, Any]]:
    """时段内的全部分段（年报 12 个月、月报 4～5 周），带起止日期。"""
    result = []
    day = meta.start
    while day < meta.end:
        index = period_index(datetime.combine(day, datetime.min.time()), meta.yearly)
        if not result or result[-1]["index"] != index:
            result.append({"index": index, "label": period_label(index, meta.yearly), "from": day.isoformat(), "to": day.isoformat()})
        result[-1]["to"] = day.isoformat()
        day += timedelta(days=1)
    return result


def data_start(meta: ReportMeta, group_days: list[str]) -> str:
    """页面从哪天起算「有记录」：最早记录和本期开头取较晚的；不知道最早记录时用本期第一条发言的日期。"""
    if meta.recorded:
        return max(meta.start, meta.recorded).isoformat()
    return group_days[0] if group_days else meta.start.isoformat()


def build_view(stats: ReportStats, meta: ReportMeta) -> dict[str, Any]:
    """整理页面要用的全部数字和时刻。没有数据的项给空值，由页面决定跳过哪一页。"""
    person = stats.subject()
    media = stats.media()
    peak_day, peak_count = stats.peak()
    streak, streak_from, streak_to = stats.streak()
    speakers = stats.speakers()
    group_days = sorted({day for day, _ in stats.day_people})
    view: dict[str, Any] = {
        "kind": "person" if meta.subject_name else "group",
        "span": "year" if meta.yearly else "month",
        "period": meta.period,
        "label": f"{meta.start.year} 年" if meta.yearly else f"{meta.start.year} 年 {meta.start.month} 月",
        "short": f"{meta.start.year}" if meta.yearly else f"{meta.start.month} 月",
        "room": meta.room,
        "bot": {"name": meta.bot_name, "avatar": web_image(meta.bot_avatar)},
        "subject": {"name": meta.subject_name, "avatar": web_image(meta.subject_avatar)} if meta.subject_name else None,
        "start": meta.start.isoformat(),
        "end": (meta.end - timedelta(days=1)).isoformat(),
        "data_start": data_start(meta, group_days),
        "generated": (meta.generated or datetime.now()).strftime("%Y-%m-%d %H:%M"),
        "range": {"first": stats.first.at.strftime("%Y-%m-%d %H:%M") if stats.first else "",
                  "last": stats.last.at.strftime("%Y-%m-%d %H:%M") if stats.last else ""},
        "sampled": stats.sampled,
        "totals": {"messages": stats.total, "chars": stats.chars, "days": len(stats.days),
                   "members": len(speakers), "group_messages": stats.group_total,
                   "media": {kind: media[kind] for kind in MEDIA_KINDS if media[kind]}},
        "calendar": dict(sorted(stats.days.items())),
        "streak": {"days": streak, "from": streak_from, "to": streak_to} if streak > 1 else None,
        "hours": list(stats.hours),
        "weekdays": list(stats.weekdays),
        "persona_time": time_persona(stats.hours),
        "night": moment_view(stats, stats.night),
        "late": moment_view(stats, stats.late) if stats.night is None else None,
        "dawn": moment_view(stats, stats.dawn),
        "first_words": moment_view(stats, stats.first, 80),
        "last_words": moment_view(stats, stats.last, 80),
        "longest": moment_view(stats, stats.longest, 70),
        "words": stats.words.most_common(36),
        "catchphrase": None,
        "emoji": [[name, count] for name, count in stats.emoji.most_common(5)],
        "periods": [],
        "peak": None,
    }
    if stats.catch:
        phrase, times = stats.catch.most_common(1)[0]
        if times >= 2:
            view["catchphrase"] = {"text": tidy(phrase, 14), "count": times}
    top_words = [word for word, _ in stats.words.most_common(8)]
    for item in periods(meta):
        counter = stats.trends.get(item["index"])
        item["count"] = sum(count for day, count in stats.days.items() if item["from"] <= day <= item["to"])
        item["words"] = [word for word, _ in counter.most_common(5)] if counter else []
        item["trend"] = {word: counter[word] for word in top_words if counter and counter[word]} if counter else {}
        view["periods"].append(item)
    if peak_day:
        peak = date.fromisoformat(peak_day)
        view["peak"] = {"date": peak_day, "count": peak_count, "weekday": WEEKDAYS[peak.weekday()],
                        "holiday": HOLIDAYS.get((peak.month, peak.day), ""),
                        "hours": [stats.day_hours[peak_day, hour] for hour in range(24)],
                        "top": [{**who(stats, key), "count": count} for (day, key), count in
                                sorted(stats.day_people.items(), key=lambda item: -item[1]) if day == peak_day][:3]}
    if person is None:
        view["leaders"] = [{**who(stats, p.key), "count": p.count, "share": round(p.count / max(1, stats.group_total), 4)}
                           for p in speakers[:10]]
        view["awards"] = [award_view(stats, award) for award in stats.awards()]
        if stats.silence is not None and stats.silence[0] >= timedelta(hours=6):
            gap, before, after = stats.silence
            view["silence"] = {"text": duration_text(gap), "hours": round(gap.total_seconds() / 3600, 1),
                               "from": before.at.strftime("%Y-%m-%d %H:%M"), "breaker": moment_view(stats, after)}
        if stats.chain is not None and stats.chain[1] >= 3:
            text, length, at = stats.chain
            view["echo"] = {"text": tidy(text, 16), "people": length, "date": at.date().isoformat()}
        view["style"] = stats.style()
    else:
        view["share"] = round(stats.total / max(1, stats.group_total), 4)
        view["rank"] = stats.rank()
        view["ranked"] = len(speakers)
        view["group_hours"] = list(stats.group_hours)
        view["style"] = stats.style(person)
        view["group_style"] = stats.style()
        view["badges"] = stats.badges()
        view["awards"] = [award_view(stats, award) for award in stats.awards() if award["who"] == stats.target]
        if person.gap >= timedelta(days=2) and person.gap_back is not None:
            view["absence"] = {"days": person.gap.days, "from": person.gap_from.date().isoformat(),
                               "back": moment_view(stats, person.gap_back)}
        view["friends"] = friends(stats)
    pairs = []
    for left, right, mentions, replies in stats.best_pairs():
        if right == stats.target:
            # 个人报告里本人总放在 a，页面靠位置而不是昵称找「另一个人」
            left, right = right, left
        pairs.append({"a": who(stats, left), "b": who(stats, right), "mentions": mentions, "replies": replies})
    view["pairs"] = pairs
    if person is None:
        view["network"] = network(stats, speakers)
    return view


def award_view(stats: ReportStats, award: dict[str, Any]) -> dict[str, Any]:
    """奖项的展示数据：把成员标识换成昵称和头像，不把内部账号写进页面。"""
    shown = {key: value for key, value in award.items() if key not in ("who", "lead")}
    return {**shown, **who(stats, award["who"])}


def friends(stats: ReportStats) -> dict[str, Any]:
    """个人报告的四个方向：最常 @ 谁、谁最常 @ 你、你最常接谁的话、谁最常接你的话。"""
    me = stats.target
    result = {}
    for name, counter, mine in (("mention_out", stats.pairs, 0), ("mention_in", stats.pairs, 1),
                                ("reply_to", stats.replies, 0), ("reply_from", stats.replies, 1)):
        best = [(pair[1 - mine], count) for pair, count in counter.items() if pair[mine] == me]
        if best:
            key, count = max(best, key=lambda item: item[1])
            result[name] = {**who(stats, key), "count": count}
    return result


def network(stats: ReportStats, speakers: list) -> dict[str, Any] | None:
    """群聊关系网：发言最多的至多 8 人和他们之间的互动强度（@ 算两分，接话算一分）。"""
    nodes = speakers[:8]
    if len(nodes) < 2:
        return None
    index = {person.key: number for number, person in enumerate(nodes)}
    weights: dict[tuple[int, int], int] = {}
    for counter, weight in ((stats.pairs, 2), (stats.replies, 1)):
        for (left, right), count in counter.items():
            if left in index and right in index:
                pair = tuple(sorted((index[left], index[right])))
                weights[pair] = weights.get(pair, 0) + weight * count
    if not weights:
        return None
    return {"nodes": [{**who(stats, person.key), "count": person.count} for person in nodes],
            "edges": [[left, right, weight] for (left, right), weight in sorted(weights.items(), key=lambda item: -item[1])[:16]]}


def facts(view: dict[str, Any]) -> dict[str, Any]:
    """交给模型的事实摘要：只放算好的数字和少量原话，名字用群昵称。"""
    totals = view["totals"]
    result: dict[str, Any] = {
        "文字发言": totals["messages"], "总字数": totals["chars"], "有发言的天数": totals["days"],
        "非文字消息": {MEDIA_NAMES[kind]: count for kind, count in totals["media"].items()},
        "作息": f"最活跃在 {view['persona_time']['peak_hour']} 点，作息人设「{view['persona_time']['label']}」",
        "热词": [word for word, _ in view["words"][:15]],
    }
    if view["kind"] == "group":
        result["发过言的成员"] = totals["members"]
        result["话痨榜"] = [f"{row['name']} {row['count']} 条" for row in view.get("leaders", [])[:5]]
    else:
        result["本群同期发言"] = totals["group_messages"]
        result["个人占比"] = f"{view['share']:.0%}"
        result["群内排名"] = f"第 {view['rank']} 名（共 {view['ranked']} 人发言）"
        result["已解锁成就"] = [badge["title"] for badge in view.get("badges", []) if badge["earned"]]
    if view.get("peak"):
        peak = view["peak"]
        result["最热闹的一天"] = f"{day_text(peak['date'])}（周{peak['weekday']}）{peak['count']} 条" + (f"，那天是{peak['holiday']}" if peak["holiday"] else "")
    if view.get("streak"):
        result["最长连续发言"] = f"{view['streak']['days']} 天"
    for key, label in (("night", "深夜之最"), ("late", "最晚的一条"), ("dawn", "清晨之最")):
        if view.get(key):
            moment = view[key]
            result[label] = f"{moment['time']} {moment['name']}：{moment['text']}"
    if view.get("catchphrase"):
        result["口头禅"] = f"「{view['catchphrase']['text']}」{view['catchphrase']['count']} 次"
    if view.get("emoji"):
        result["最常用的表情"] = f"{view['emoji'][0][0]} {view['emoji'][0][1]} 次"
    if view.get("awards"):
        result["奖项"] = [{"编号": award["id"], "奖项": award["title"], "获奖者": award["name"],
                         "数据": f"{award['value']:g} {award['unit']}"} for award in view["awards"]]
    if view.get("pairs"):
        result["互动最多"] = [f"{pair['a']['name']} 和 {pair['b']['name']}：@ {pair['mentions']} 次，接话 {pair['replies']} 次"
                          for pair in view["pairs"][:3]]
    if view.get("silence"):
        breaker = view["silence"]["breaker"]
        result["最长冷场"] = f"{view['silence']['text']}，由 {breaker['name']} 打破：{breaker['text']}"
    if view.get("echo"):
        result["最长复读"] = f"「{view['echo']['text']}」被 {view['echo']['people']} 个人接力"
    if view.get("absence"):
        result["最长消失"] = f"{view['absence']['days']} 天"
    return result
