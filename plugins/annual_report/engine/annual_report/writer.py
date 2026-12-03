"""报告文案：按段并行写回忆卡，逐字核对模型摘录的原话，再结合统计写书名、人设、颁奖词和一封信。

模型只写文字，所有数字来自统计。每个字段都有不依赖模型的兜底，模型漏写或写坏某一项时页面照样完整。
"""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from itertools import groupby
from typing import Any, Iterable

from .digest import CHUNK_CHARS, LLMCallable, digest
from .stats import ReportStats, period_index, period_label, squash, timestamp
from .view import day_text, facts, tidy

logger = logging.getLogger(__name__)
WORKERS = 4
MARKS = re.compile(r"[*#`]+")
QUOTE_MARKS = "「」『』“”\"'‘’《》 　"

# 四类报告的默认侧重点提示词，调用方也可传入自定义 focus_prompt 覆盖。
DEFAULT_FOCUS = {
    "group_year": "为本群写年度回忆录，逐月梳理共同经历、热门话题与变化。",
    "person_year": "为这位成员写年度回忆录，串起每月足迹、兴趣和互动高光。",
    "group_month": "为本群写一份月度回忆录，串起每周的话题、转折和温暖瞬间。",
    "person_month": "根据这位成员的发言写个人月度回忆录，关注具体话题、互动和每周变化。",
}

BASE = """你是聊天机器人「{bot}」，正在替{whom}做一份{label}{kind}。它会做成像音乐 App、社交 App 年度报告那样一页页翻看的手机网页，每段文字都显示在一屏里，所以要短、具体、有画面感。
写作要求：
- 只根据给你的聊天材料和统计写，不编造材料里没有的事件、人物、原话和数字。材料少就写短，不要硬凑。
- {people}
- 语气轻松、真诚、带点幽默，像老朋友一起翻相册；可以玩梗和善意调侃，不嘲讽、不贬低，不复述手机号、地址、账号之类的个人信息。
- 不说“作为 AI”之类的话，不用 Markdown，不堆表情符号。
- 只输出一个 JSON 对象，不要代码块，不要 JSON 以外的文字。"""

STORY = """现在只整理其中的「{period}」（{start} 至 {end}，材料共 {count} 条发言）。每行材料是一个 JSON，含时间、群昵称和正文。
输出字段：
{{"title": "这一段的小标题，4～12 字，像一集剧的名字",
 "summary": "这一段的回顾，40～90 字，说清楚聊了什么、发生了什么、谁起的头",
 "topics": ["2～6 字的话题，最多 4 个"],
 "highlight": "这一段最好笑或最温暖的一个瞬间，15～40 字",
 "mood": "这一段的气氛，2～4 字",
 "quotes": [{{"name": "说这句话的人的群昵称", "text": "从正文里逐字复制的一句原话，4～40 字"}}]{peak}}}
quotes 最多 2 句，挑有趣或有代表性的，必须一字不差地照抄正文，不能改写或拼接。"""

PEAK = """,
 "peak_day": "{day}是{peak}（{count} 条），用 20～60 字说说那天{topic}\""""

FINAL = """下面是这份报告的真实统计、各段回顾和候选金句（JSON）。数字以统计为准，不要改动，也不要编造新数字。
输出字段：
{{"title": "给这份报告起个名字，像一本书或一张专辑的名字，4～12 字",
 "subtitle": "一句副标题，8～24 字",
 "keyword": {{"word": "最能代表这{span}的一个关键词，2～6 字", "reason": "为什么是它，20～60 字"}},
 "persona": {{"name": "{persona_whom}这{span}的人设，2～8 字", "desc": "人设说明，20～50 字"}},
 "tags": ["3～5 个 2～6 字的标签"],
 "narrative": "整体回顾，60～150 字，串起几段里最重要的事",
 "rhythm": "结合作息统计说一句，15～50 字",
 "interaction": "结合互动统计说一句，15～60 字；统计里没有互动就写空字符串",
 "awards": {{"奖项编号": "给获奖者的颁奖词，10～30 字，具体、好笑、不刻薄"}},
 "quotes": [{{"id": 候选金句编号, "comment": "一句点评，6～20 字"}}],
 "letter": "以「{bot}」的口吻写给{letter_whom}的一封短信，80～200 字，提到 2～3 件这{span}具体发生的事，结尾说说对下一{next}的期待",
 "closing": "最后一页的一句话，6～20 字"}}
awards 要给统计里「奖项」的每个编号都写一句，没有奖项就给空对象。quotes 从候选金句里挑 3～5 句最有意思的，没有候选就给空数组。"""

AWARD_LINES = {
    "night": "{value} 条深夜发言，月亮都比你早睡", "dawn": "{value} 条清晨发言，比闹钟还准时",
    "essay": "平均一条 {value} 字，键盘都为你冒烟", "laugh": "哈哈了 {value} 次，群里的快乐有你一半",
    "ask": "{value} 个问题，好奇心永不下线", "pet": "被 @ 了 {value} 次，大家都离不开你",
    "social": "@ 了别人 {value} 次，人人都被你点过名", "ice": "{value} 次打破冷场，沉默克星就是你",
    "echo": "复读 {value} 次，人类的本质被你看透了", "meme": "{value} 张图和表情，斗图从没输过",
    "voice": "{value} 条语音，打字是不可能打字的", "share": "{value} 次分享，群里的冲浪向导",
    "reply": "{value} 次秒接话，从不让话掉在地上", "attend": "{value} 天都在，全勤到让人感动",
}


def evidence_line(row: dict) -> str:
    """只让模型读取时间、显示名和正文。"""
    return json.dumps({"时间": str(row["sent_at"]), "群昵称": row.get("name") or "群成员", "正文": row["text"]},
                      ensure_ascii=False)


def parse_json(text: str) -> dict[str, Any] | None:
    """从模型回答里取出 JSON 对象：去掉代码块，截取第一对花括号，容忍结尾多余的逗号。"""
    clean = (text or "").strip()
    start, end = clean.find("{"), clean.rfind("}")
    if start < 0 or end <= start:
        return None
    body = clean[start:end + 1]
    for candidate in (body, re.sub(r",\s*([}\]])", r"\1", body)):
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        return value if isinstance(value, dict) else None
    return None


def clip(value: Any, limit: int) -> str:
    """把模型给的一项整理成纯文字：去掉 Markdown 记号和首尾空白，超长截断。"""
    text = MARKS.sub("", str(value or "")).strip() if isinstance(value, (str, int, float)) else ""
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def words(value: Any, limit: int, size: int) -> list[str]:
    """模型给的短语数组：只留非空字符串，限制个数和长度。"""
    if not isinstance(value, list):
        return []
    result = [clip(item, size) for item in value if isinstance(item, str)]
    return [item for item in result if item][:limit]


def verify(quotes: Any, rows: list[dict], limit: int = 2) -> list[dict[str, str]]:
    """只保留在材料里逐字出现过的原话，发言人和时间以材料为准。"""
    result = []
    if not isinstance(quotes, list):
        return result
    for quote in quotes:
        if not isinstance(quote, dict):
            continue
        text = str(quote.get("text") or "").strip().strip(QUOTE_MARKS)
        needle = squash(text)
        if len(needle) < 2 or len(text) > 80:
            continue
        claimed = str(quote.get("name") or "")
        matches = [row for row in rows if needle in squash(str(row.get("text") or ""))]
        if not matches:
            continue
        row = next((row for row in matches if row.get("name") == claimed), matches[0])
        moment = timestamp(row)
        if any(item["text"] == tidy(text, 48) for item in result):
            continue
        result.append({"name": str(row.get("name") or "群成员"), "text": tidy(text, 48),
                       "date": moment.date().isoformat(), "time": moment.strftime("%H:%M")})
        if len(result) >= limit:
            break
    return result


def report_words(view: dict[str, Any]) -> dict[str, str]:
    """各段提示词共用的称呼：报告对象、报告种类、时段单位。"""
    yearly = view["span"] == "year"
    person = view["subject"]["name"] if view["subject"] else ""
    return {"bot": view["bot"]["name"], "label": view["label"],
            "kind": "个人报告" if person else "群聊报告",
            "whom": f"群「{view['room']}」里的{person}" if person else f"群「{view['room']}」",
            "people": (f"这是{person}的个人报告，用「你」称呼{person}，提到其他成员用群昵称。" if person else
                       "这是全群的报告，可以用「大家」「群友们」称呼，提到成员用群昵称。"),
            "span": "一年" if yearly else "个月", "whole": "整年" if yearly else "整个月", "next": "年" if yearly else "个月",
            "persona_whom": "你" if person else "这个群", "letter_whom": "你" if person else "全体群友"}


def default_focus(view: dict[str, Any]) -> str:
    """根据报告类型返回默认侧重点提示词。"""
    key = f"{view['kind']}_{view['span']}"
    return DEFAULT_FOCUS.get(key, DEFAULT_FOCUS["group_year"])


def _focus_line(prompt: str) -> str:
    prompt = (prompt or "").strip()
    return f"本次报告的侧重点：{prompt}" if prompt else ""


def build_story_prompt(view: dict[str, Any], index: int, rows: list[dict], focus_prompt: str = "") -> str:
    """组装一段回忆卡的系统提示词：公共规则、侧重点、本段范围和输出格式。"""
    names = report_words(view)
    item = next((period for period in view["periods"] if period["index"] == index), None)
    start = item["from"] if item else timestamp(rows[0]).date().isoformat()
    end = item["to"] if item else timestamp(rows[-1]).date().isoformat()
    peak = view.get("peak")
    extra = ""
    if peak and start <= peak["date"] <= end:
        person = view["subject"] is not None
        extra = PEAK.format(day=day_text(peak["date"]), count=peak["count"],
                            peak=f"你{names['whole']}发言最多的一天" if person else f"群里{names['whole']}最热闹的一天",
                            topic="你在聊什么、和谁聊" if person else "大家在聊什么")
    focus = focus_prompt if focus_prompt is not None else default_focus(view)
    return "\n".join(part for part in (
        BASE.format(**names),
        _focus_line(focus),
        STORY.format(period=period_label(index, view["span"] == "year"), start=start, end=end, count=len(rows), peak=extra),
    ) if part)


def build_final_prompt(view: dict[str, Any], focus_prompt: str = "") -> str:
    """组装终稿点睛文案的系统提示词：公共规则、侧重点和输出格式。"""
    names = report_words(view)
    focus = focus_prompt if focus_prompt is not None else default_focus(view)
    return "\n".join(part for part in (
        BASE.format(**names),
        _focus_line(focus),
        FINAL.format(**names),
    ) if part)


def write_story(view: dict[str, Any], index: int, rows: list[dict], call: LLMCallable,
                budget: int, focus_prompt: str = "") -> dict[str, Any]:
    """写一段回忆卡并清洗：标题、回顾、话题、高光、气氛、核对过的原话和最热闹那天的说明。"""
    system = build_story_prompt(view, index, rows, focus_prompt=focus_prompt)
    answer = digest(system, map(evidence_line, rows), call, budget=budget)
    data = parse_json(answer) or {"summary": answer}
    story = {"index": index, "title": clip(data.get("title"), 14), "summary": clip(data.get("summary"), 120),
             "topics": words(data.get("topics"), 4, 8), "highlight": clip(data.get("highlight"), 60),
             "mood": clip(data.get("mood"), 6), "quotes": verify(data.get("quotes"), rows),
             "peak_day": clip(data.get("peak_day"), 80)}
    if not story["summary"]:
        story["summary"] = clip(answer, 120)
    return story


def _fallback_story(view: dict[str, Any], index: int, count: int) -> dict[str, Any]:
    """模型写作失败时保留这一段的统计占位，避免整份报告失败。"""

    label = period_label(index, view["span"] == "year")
    return {
        "index": index,
        "title": f"{label}回顾",
        "summary": f"这一段共有 {count} 条发言。模型这次没能写出回顾，先用统计结果占位。",
        "topics": [],
        "highlight": "",
        "mood": "",
        "quotes": [],
        "peak_day": "",
    }


def write_stories(rows: Iterable[dict], stats: ReportStats, view: dict[str, Any], call: LLMCallable,
                  budget: int, workers: int = WORKERS, focus_prompt: str = "") -> list[dict[str, Any]]:
    """按段并行写回忆卡；单段失败时回退到统计占位，不让整份报告失败。"""
    yearly = view["span"] == "year"
    stories: list[dict[str, Any]] = []
    meta: dict[Future, tuple[int, int]] = {}
    finished: list[Future] = []
    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="annual-report") as pool:
        running: set[Future] = set()
        for index, records in groupby(rows, lambda row: period_index(timestamp(row), yearly)):
            batch = list(records)
            stats.sampled += len(batch)
            while len(running) >= max(1, workers):
                done, running = wait(running, return_when=FIRST_COMPLETED)
                finished.extend(done)
            future = pool.submit(write_story, view, index, batch, call, budget, focus_prompt)
            running.add(future)
            meta[future] = (index, len(batch))
        done, _ = wait(running)
        finished.extend(done)
    for future in finished:
        index, count = meta[future]
        try:
            stories.append(future.result())
        except Exception:  # noqa: BLE001 - 单段失败降级为统计占位
            logger.warning("annual report story generation failed", exc_info=True)
            stories.append(_fallback_story(view, index, count))
    return sorted(stories, key=lambda story: story["index"])


def quote_id(value: Any) -> int | None:
    """模型回填的金句编号：整数或纯数字字符串都认，其他一律当作无效。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def candidates(stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """各段核对过的原话编上号，作为最后一次调用挑金句的候选；不同段摘到同一句话时只留第一次。"""
    result = []
    seen: set[str] = set()
    for story in stories:
        for quote in story["quotes"]:
            if squash(quote["text"]) in seen:
                continue
            seen.add(squash(quote["text"]))
            result.append({"id": len(result) + 1, **quote})
    return result


def fallback_copy(view: dict[str, Any]) -> dict[str, Any]:
    """模型没写或写坏时用的文案，全部由统计拼出来。"""
    totals = view["totals"]
    person = view["subject"]["name"] if view["subject"] else ""
    yearly = view["span"] == "year"
    span = "这一年" if yearly else "这个月"
    top = view["words"][0][0] if view["words"] else ""
    persona = view["persona_time"]
    peak = view.get("peak")
    title = f"{person}的 {view['short']}" if person else (f"{view['room']}年鉴" if yearly else f"{view['room']}月刊")
    if person:
        letter = (f"{person}，{span}你在群里说了 {totals['messages']:,} 句话，有 {totals['days']} 天都在。"
                  + (f"{day_text(peak['date'])}那天你最能聊，一口气发了 {peak['count']} 条。" if peak else "")
                  + "谢谢你让这个群一直有声音，下次见面也请多说两句。")
    else:
        letter = (f"{span}，大家一起说了 {totals['messages']:,} 句话，{totals['members']} 位群友轮流登场。"
                  + (f"{day_text(peak['date'])}最热闹，{peak['count']} 条消息刷屏。" if peak else "")
                  + "谢谢每一个冒泡的你，接下来也请继续热闹。")
    awards = {award["id"]: AWARD_LINES.get(award["id"], "{value}").format(value=f"{award['value']:g}")
              for award in view.get("awards", [])}
    return {"title": title, "subtitle": f"{span}，{totals['messages']:,} 句话的回忆",
            "keyword": {"word": top, "reason": f"{span}出现了 {view['words'][0][1]} 次，想不注意都难。" if top else ""},
            "persona": {"name": persona["label"], "desc": persona["line"]}, "tags": [word for word, _ in view["words"][:4]],
            "narrative": "", "rhythm": "", "interaction": "", "awards": awards, "quotes": [], "letter": letter,
            "closing": "下一年，继续热闹" if view["span"] == "year" else "下个月，接着聊"}


def write_final(view: dict[str, Any], stories: list[dict[str, Any]], pool: list[dict[str, Any]],
                call: LLMCallable, budget: int, focus_prompt: str = "") -> dict[str, Any]:
    """最后一次调用：给统计、各段回顾和候选金句，取回点睛文案，逐项清洗并补上兜底。"""
    material = json.dumps({"统计": facts(view),
                           "各段回顾": [{"时段": period_label(story["index"], view["span"] == "year"), "标题": story["title"],
                                     "回顾": story["summary"], "高光": story["highlight"]} for story in stories],
                           "候选金句": [{"编号": quote["id"], "群昵称": quote["name"], "原话": quote["text"],
                                     "日期": quote["date"]} for quote in pool]}, ensure_ascii=False)
    system = build_final_prompt(view, focus_prompt=focus_prompt)
    answer = digest(system, [material], call, budget=budget)
    data = parse_json(answer) or {}
    base = fallback_copy(view)
    keyword = data.get("keyword") if isinstance(data.get("keyword"), dict) else {}
    persona = data.get("persona") if isinstance(data.get("persona"), dict) else {}
    copy = {
        "title": clip(data.get("title"), 16) or base["title"],
        "subtitle": clip(data.get("subtitle"), 30) or base["subtitle"],
        "keyword": {"word": clip(keyword.get("word"), 8) or base["keyword"]["word"],
                    "reason": clip(keyword.get("reason"), 80) or base["keyword"]["reason"]},
        "persona": {"name": clip(persona.get("name"), 10) or base["persona"]["name"],
                    "desc": clip(persona.get("desc"), 64) or base["persona"]["desc"]},
        "tags": words(data.get("tags"), 5, 8) or base["tags"],
        "narrative": clip(data.get("narrative"), 180) or (answer.strip()[:180] if not data else ""),
        "rhythm": clip(data.get("rhythm"), 64), "interaction": clip(data.get("interaction"), 80),
        "letter": clip(data.get("letter"), 260) or base["letter"],
        "closing": clip(data.get("closing"), 24) or base["closing"],
    }
    lines = data.get("awards") if isinstance(data.get("awards"), dict) else {}
    copy["awards"] = {award["id"]: clip(lines.get(award["id"]), 40) or AWARD_LINES.get(award["id"], "{value}").format(value=f"{award['value']:g}")
                      for award in view.get("awards", [])}
    chosen = []
    picked: set[int] = set()
    by_id = {quote["id"]: quote for quote in pool}
    for item in data.get("quotes") if isinstance(data.get("quotes"), list) else []:
        number = quote_id(item.get("id")) if isinstance(item, dict) else None
        if number in by_id and number not in picked:
            picked.add(number)
            chosen.append({**by_id[number], "comment": clip(item.get("comment"), 24)})
    if not chosen:
        chosen = [{**quote, "comment": ""} for quote in pool[:4]]
    copy["quotes"] = [{key: value for key, value in quote.items() if key != "id"} for quote in chosen[:5]]
    return copy


def report_copy(rows: Iterable[dict], stats: ReportStats, view: dict[str, Any], call: LLMCallable | None,
                *, focus_prompt: str = "", budget: int = CHUNK_CHARS, workers: int = WORKERS) -> dict[str, Any]:
    """生成整份报告的文案：先并行写各段回忆卡，再写点睛文案。

    call 为 None 时仅使用统计学兜底文案（不调用 AI），适合快速预览页面结构。
    """
    if call is None:
        view["sampled"] = 0
        return {"stories": [], "copy": fallback_copy(view)}
    focus = focus_prompt if focus_prompt else default_focus(view)
    stories = write_stories(rows, stats, view, call, budget, workers, focus_prompt=focus)
    if not stories:
        raise ValueError("所选范围内没有可用的文字发言。")
    view["sampled"] = stats.sampled
    try:
        copy = write_final(view, stories, candidates(stories), call, budget, focus_prompt=focus)
    except Exception:  # noqa: BLE001 - 终稿失败时用统计兜底文案
        logger.warning("annual report final copy generation failed", exc_info=True)
        copy = fallback_copy(view)
    return {"stories": stories, "copy": copy}
