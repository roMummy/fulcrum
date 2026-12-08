"""Prepare verifiable chat statistics and render an offline personality booklet.

Uses only the Python standard library. No model calls or network access.
"""
import argparse
import collections
import datetime as dt
import html
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STACKS = {
    "INTJ": "Ni Te Fi Se", "INTP": "Ti Ne Si Fe",
    "ENTJ": "Te Ni Se Fi", "ENTP": "Ne Ti Fe Si",
    "INFJ": "Ni Fe Ti Se", "INFP": "Fi Ne Si Te",
    "ENFJ": "Fe Ni Se Ti", "ENFP": "Ne Fi Te Si",
    "ISTJ": "Si Te Fi Ne", "ISFJ": "Si Fe Ti Ne",
    "ESTJ": "Te Si Ne Fi", "ESFJ": "Fe Si Ne Ti",
    "ISTP": "Ti Se Ni Fe", "ISFP": "Fi Se Ni Te",
    "ESTP": "Se Ti Fe Ni", "ESFP": "Se Fi Te Ni",
}
EMOJI = re.compile(r"[\U0001F000-\U0001FAFF☀-➿]|\[(?:表情|动画表情|微笑|强|赞|捂脸|笑哭|大笑|呲牙|色|流泪|鼓掌|握手|抱拳|爱心|玫瑰|偷笑|委屈|害羞|发呆|疑问|惊讶|OK)\]")
KINDS = {"text": "文字", "image": "图片", "video": "视频", "audio": "语音", "file": "文件", "emoji": "表情"}


class AnalysisSchemaError(ValueError):
    """Model analysis does not satisfy the renderer schema."""


class AnalysisEvidenceError(AnalysisSchemaError):
    """Analysis cites a message that is not valid target-speaker text evidence."""
# 高频词统计用的停用片段：只影响展示，不改变任何消息内容。
STOP_WORDS = set("""
的 了 我 你 他 她 它 我们 你们 他们 这 那 这个 那个 就 都 也 还 是 不 在 有 和 与 及 或
一个 一样 一下 一点 一句 一些 可以 可能 应该 觉得 知道 什么 怎么 为什么 因为 所以 如果 但是
然后 还是 就是 不是 没有 就是说 大家 时候 现在 今天 昨天 明天 的话 问题 东西 地方
""".split())
CJK = re.compile(r"[一-鿿]{2,4}")
TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{1,19}|\d{1,6}")
# Two-character pieces that start or end on a function character are cross-word debris.
EDGE = set("的了一是在我你他她它这那就也都还和与不有个上下去来着过呢吗吧啊把被给")
DEBRIS = re.compile(rf"^[{re.escape(''.join(EDGE))}]|[{re.escape(''.join(EDGE))}]$")


def top_words(messages, limit=14):
    """Count frequent fragments in the subject's own text messages.

    Chinese has no reliable standard-library segmenter, so this counts 2-4 character
    runs and drops stop fragments. A fragment is dropped when every occurrence is
    inside a longer fragment with the same count (it was only ever part of that longer
    phrase), which keeps "统计口径" and removes "计口径", "统计口" and the like.
    """
    counts = collections.Counter()
    for item in messages:
        if item["kind"] != "text":
            continue
        text_value = item["text"].lower()
        for run in CJK.findall(text_value):
            for size in (2, 3, 4):
                if len(run) >= size:
                    for start in range(len(run) - size + 1):
                        piece = run[start:start + size]
                        if piece not in STOP_WORDS:
                            counts[piece] += 1
        counts.update(TOKEN.findall(text_value))
    ranked = [(word, n) for word, n in counts.most_common()
              if n >= 2 and not word.isdigit() and not (len(word) == 2 and DEBRIS.search(word))]
    kept, dropped = [], set()
    for word, n in sorted(ranked, key=lambda pair: (-len(pair[0]), -pair[1])):
        if word in dropped or any(word in longer for longer, _ in kept):
            continue
        kept.append((word, n))
        # Shorter pieces that only ever occur inside this one are not words of their own.
        for size in (2, 3):
            for start in range(len(word) - size + 1):
                piece = word[start:start + size]
                if counts.get(piece) == n:
                    dropped.add(piece)
    kept.sort(key=lambda pair: -pair[1])
    return kept[:limit]
# 活跃时段的称呼。只按最活跃整点归类，不解读作息或生活习惯。
PERSONA_TIME = {
    "morning": {"key": "morning", "label": "早鸟型选手", "line": "上午的发言最集中"},
    "afternoon": {"key": "afternoon", "label": "下午茶选手", "line": "下午的发言最集中"},
    "evening": {"key": "evening", "label": "夜聊型选手", "line": "晚饭后的发言最集中"},
    "night": {"key": "night", "label": "深夜档选手", "line": "夜里的发言最集中"},
}
ROLE_HINTS = ["最自然的思维与行动引擎", "平衡主导功能的得力搭档", "放松状态下冒出的可爱一面", "压力大时容易露怯的成长区"]
# 认知功能条只按类型理论顺序示意：主导 > 辅助 > 第三 > 劣势，同一类型人人相同，不是测量值。
THEORY_BARS = [90, 76, 58, 40]
SHADOW_ROLES = ["对立功能", "批评家功能", "盲点功能", "魔鬼功能"]
ENGLISH_NAMES = {"INTJ": "Architect", "INTP": "Logician", "ENTJ": "Commander", "ENTP": "Debater",
                 "INFJ": "Advocate", "INFP": "Mediator", "ENFJ": "Protagonist", "ENFP": "Campaigner",
                 "ISTJ": "Logistician", "ISFJ": "Defender", "ESTJ": "Executive", "ESFJ": "Consul",
                 "ISTP": "Virtuoso", "ISFP": "Adventurer", "ESTP": "Entrepreneur", "ESFP": "Entertainer"}


def load(path):
    with Path(path).open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def save(path, content):
    target = Path(path)
    if target.exists():
        raise ValueError(f"Refusing to overwrite existing file: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def text(value, field, maximum=1000):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise AnalysisSchemaError(f"{field}: expected nonempty text, at most {maximum} characters")
    return value


def sequence(value, field, minimum, maximum):
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise AnalysisSchemaError(f"{field}: expected {minimum}..{maximum} items")
    return value


def timestamp(value):
    if value is None:
        return None
    text(value, "timestamp", 40)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?", value):
        raise ValueError("Timestamp needs a full date and time; use null for absent/incomplete timestamps")
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def prepare(chat):
    subject = text(chat.get("subject"), "subject", 60)
    room = chat.get("room", "")
    if not isinstance(room, str) or len(room) > 100:
        raise ValueError("room: expected text, at most 100 characters")
    is_group = chat.get("is_group", False)
    if not isinstance(is_group, bool):
        raise ValueError("is_group: expected boolean")
    messages = sequence(chat.get("messages"), "messages", 1, 1000000)
    ids, selected, timeline, offsets = set(), [], [], set()
    for number, item in enumerate(messages, 1):
        ident = item.get("id", f"m{number}")
        if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", ident) or ident in ids:
            raise ValueError(f"Invalid or duplicate message id: {ident!r}")
        ids.add(ident)
        sender = text(item.get("sender"), f"{ident}.sender", 100)
        content = item.get("text", "")
        if not isinstance(content, str):
            raise ValueError(f"{ident}.text: expected string")
        kind = item.get("kind", "text")
        if kind not in KINDS:
            raise ValueError(f"{ident}.kind: choose one of {list(KINDS)}")
        stamp = timestamp(item.get("timestamp"))
        if stamp is not None:
            offsets.add(stamp.utcoffset())
        normalized = {"id": ident, "sender": sender, "text": content,
                      "kind": kind, "timestamp": stamp.isoformat(sep=" ") if stamp else None}
        timeline.append((normalized, stamp))
        if sender == subject:
            selected.append((normalized, stamp))
    if not selected:
        raise ValueError(f"No messages matched subject {subject!r}")
    if len(offsets) > 1:
        raise ValueError("Mixed timezones/UTC offsets: normalize to one declared timezone before statistics")
    stamps = [stamp for _, stamp in selected if stamp is not None]
    complete = len(stamps) == len(selected)
    all_complete = all(stamp is not None for _, stamp in timeline)
    total = len(selected)
    texts = [item["text"] for item, _ in selected if item["kind"] == "text"]
    chars = sum(len(value) for value in texts)
    rate = lambda count, base=total: round(100 * count / base, 1) if base else None
    hours = [sum(stamp.hour == h for stamp in stamps) for h in range(24)] if complete else None
    burst = None
    if all_complete:
        ordered = sorted(timeline, key=lambda pair: pair[1])
        burst = rate(sum(
            item["sender"] == subject and previous["sender"] == subject
            and 0 <= (stamp - prior).total_seconds() <= 60
            for (previous, prior), (item, stamp) in zip(ordered, ordered[1:])
        ))
    media = collections.Counter(KINDS[item["kind"]] for item, _ in selected if item["kind"] != "text")
    emoji = collections.Counter()
    for item, _ in selected:
        emoji.update(m.group(0) for m in EMOJI.finditer(item["text"]))
        if item["kind"] == "emoji" and item["text"].strip():
            emoji[item["text"].strip()[:12]] += 1
    peak = hours.index(max(hours)) if hours else None
    persona = PERSONA_TIME.get(
        "night" if peak in (0, 1, 2, 3, 4, 5) else "morning" if peak in (6, 7, 8, 9, 10) else
        "afternoon" if peak in (11, 12, 13, 14, 15, 16) else "evening", PERSONA_TIME["evening"])
    known_range = sorted(stamps)
    note = ("发言数含非文字消息；字/条仅算文字消息，按 Unicode 码点计数；提问率为含 ?/？ 的消息占比；"
            "表情标记率按常见 Emoji/表情标记识别；连发率为相邻同人且间隔≤60秒的后续消息数/目标发言数。"
            "时间戳不完整时不计算作息/发言天数；全体时间戳不完整时不计算连发率。")
    # 手册 CSP 只允许 data:/blob: 图片，外部头像必须由插件转成 data URI 后传入。
    subject_avatar = str(chat.get("subject_avatar") or "").strip()
    if not re.match(r"^data:image/(?:png|jpeg|webp|gif|svg\+xml);base64,", subject_avatar, re.I):
        subject_avatar = ""
    view = {
        "subject": {"name": subject, "avatar": subject_avatar}, "room": room, "is_group": is_group,
        "bot": {"name": "聊天记录解读", "avatar": ""},
        "generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "sampled": total, "timestamp_count": len(stamps), "stat_note": note,
        "range": {"first_date": known_range[0].date().isoformat() if complete else "未知",
                  "last_date": known_range[-1].date().isoformat() if complete else "未知"},
        "totals": {"messages": total, "chars": chars,
                   "avg_chars": round(chars / len(texts), 1) if texts else None,
                   "days": len({stamp.date() for stamp in stamps}) if complete else None,
                   "question_rate": rate(sum("?" in item["text"] or "？" in item["text"] for item, _ in selected)),
                   "emoji_rate": rate(sum(bool(EMOJI.search(item["text"])) or item["kind"] == "emoji" for item, _ in selected)),
                   "burst_rate": burst,
                   "night_rate": rate(sum(stamp.hour < 6 for stamp in stamps)) if complete else None,
                   "media": dict(media)},
        "hours": hours, "persona_time": {**persona, "peak_hour": peak},
        "words": top_words([item for item, _ in selected]), "emoji": emoji.most_common(4),
    }
    return {"view": view, "messages": [item for item, _ in selected],
            "context_message_count": len(messages),
            "warnings": ["这是聊天行为解读，不是心理测评或诊断。"] + ([] if complete else ["时间戳不完整，时间相关统计保持未知。"])}


def assemble(chat, analysis):
    prepared = prepare(chat)
    catalog = load(ROOT / "assets" / "catalog.json")
    people = {item["code"]: item for item in catalog["family"]}
    mbti = analysis.get("mbti")
    if mbti not in STACKS:
        raise AnalysisSchemaError("mbti: expected one of the 16 uppercase type codes")
    variant = analysis.get("variant")
    if variant not in (None, "A", "T"):
        raise AnalysisSchemaError("variant: expected null, A or T")
    result = {"mbti": mbti, "variant": variant or "", "full_code": mbti + ("-" + variant if variant else "")}
    for key, limit in {"nickname": 16, "headline": 40, "summary": 240, "voice_line": 80, "letter": 300}.items():
        result[key] = text(analysis.get(key), key, limit)
    basis_note = text(analysis.get("basis_note"), "basis_note", 140)
    result["keywords"] = [text(word, "keyword", 10) for word in sequence(analysis.get("keywords"), "keywords", 3, 6)]
    messages = {item["id"]: item for item in prepared["messages"]}

    def quotes(ids):
        out = []
        for ident in sequence(ids, "evidence ids", 0, 2):
            if not isinstance(ident, str) or ident not in messages:
                raise AnalysisEvidenceError(f"Evidence id not in target speaker's messages: {ident!r}")
            item = messages[ident]
            if item["kind"] != "text" or not item["text"].strip():
                raise AnalysisEvidenceError(f"Evidence must reference nonempty text: {ident}")
            stamp = timestamp(item["timestamp"])
            out.append({"id": ident, "text": item["text"],
                        "date": stamp.date().isoformat() if stamp else "时间未知",
                        "time": stamp.strftime("%H:%M") if stamp else ""})
        return out

    result["axes"] = {}
    for key in catalog["axis_order"]:
        raw = analysis.get("axes", {}).get(key, {})
        axis = dict(catalog["axes_meta"][key])
        pct = raw.get("left_pct")
        if pct is not None and (type(pct) is not int or not 15 <= pct <= 85 or pct % 5):
            raise AnalysisSchemaError(f"{key}.left_pct: use null or a five-point step between 15 and 85")
        supporting, opposing = quotes(raw.get("for", [])), quotes(raw.get("against", []))
        if pct is not None and not supporting:
            raise AnalysisEvidenceError(f"{key}: numerical interpretation requires a supporting source message")
        expected = variant if key == "AT" else next(ch for ch in mbti if ch in key)
        if key == "AT" and not variant and pct is not None:
            raise AnalysisSchemaError("AT must remain unknown when variant is null")
        if pct is not None and pct != 50 and (axis["left"] if pct > 50 else axis["right"]) != expected:
            raise AnalysisSchemaError(f"{key}: axis direction conflicts with the type code")
        side = expected or axis["left"]
        other = axis["right"] if side == axis["left"] else axis["left"]
        side_name = axis["left_name"] if side == axis["left"] else axis["right_name"]
        other_name = axis["right_name"] if side == axis["left"] else axis["left_name"]
        axis.update(axis=key, side=side, other=other, side_name=side_name if pct is not None else "未知",
                    other_name=other_name, left_pct=pct if pct is not None else 50, known=pct is not None,
                    score=max(pct, 100 - pct) if pct is not None else 50,
                    label=text(raw.get("label", "材料不足"), f"{key}.label", 16),
                    reason=text(raw.get("reason", "现有材料不足以支持这一维度的判断。"), f"{key}.reason", 180),
                    **{"for": supporting, "against": opposing})
        result["axes"][key] = axis
    coverage = sum(bool(result["axes"][key]["for"]) for key in catalog["axis_order"])
    result["confidence"] = coverage * 20
    result["confidence_title"] = "原话依据覆盖"
    result["confidence_note"] = f"{coverage}/5 维有原话支持，非结论正确率。{basis_note}"
    closest = min(catalog["axis_order"][:4], key=lambda key: abs(result["axes"][key]["left_pct"] - 50))
    alt = mbti.replace(result["axes"][closest]["side"], result["axes"][closest]["other"])
    result["runner_up"] = {"type": alt, "name": people[alt]["name"], "axis": closest,
                           "score": result["axes"][closest]["score"]}
    person = people[mbti]
    group = catalog["groups"][person["group"]]
    roles = ["主导功能", "辅助功能", "第三功能", "劣势功能"]
    stack = [{**catalog["functions"][code], "role": roles[i], "role_hint": ROLE_HINTS[i]}
             for i, code in enumerate(STACKS[mbti].split())]
    shadow = [{**catalog["functions"][fn["code"][0] + ("i" if fn["code"][1] == "e" else "e")],
               "role": SHADOW_ROLES[i]} for i, fn in enumerate(stack)]
    profile = {"code": mbti, "name": person["name"], "english": ENGLISH_NAMES.get(mbti, ""), "temperament": person["group"],
               "temperament_name": group["name"], "temperament_en": group["en"], "temperament_tag": group["tag"],
               "theme": group["theme"], "motto": person["motto"],
               "brief": person["brief"], "stack": stack, "shadow": shadow}
    insights = analysis.get("function_insights", {})
    result["functions"] = [{**fn, "score": THEORY_BARS[i],
                            "insight": text(insights.get(fn["code"], f"这是 {mbti} 类型理论中的{fn['role']}，记录中没有可核对的强度证据。"), "function insight", 140)}
                           for i, fn in enumerate(stack)]
    persona = analysis.get("persona", {})
    result["persona"] = {key: text(persona.get(key), f"persona.{key}", 100 if key != "role" else 24)
                         for key in ("role", "style", "charge", "drain")}
    for key, count in (("strengths", 3), ("blindspots", 2)):
        result[key] = [{"title": text(item.get("title"), key + ".title", 12),
                        "detail": text(item.get("detail"), key + ".detail", 90)}
                       for item in sequence(analysis.get(key), key, count, count)]
    result["guide"] = [text(item, "guide", 100) for item in sequence(analysis.get("guide"), "guide", 3, 3)]
    result["relationships"] = {}
    for key in ("soulmate", "spark", "careful"):
        raw = analysis.get("relationships", {}).get(key, {})
        code = raw.get("type")
        if code not in people:
            raise AnalysisSchemaError(f"relationships.{key}.type: expected MBTI type code")
        result["relationships"][key] = {"type": code, "name": people[code]["name"],
                                        "reason": text(raw.get("reason"), f"relationships.{key}.reason", 100)}
    result["samples"] = []
    return {**{key: catalog[key] for key in ("axes_meta", "axis_order", "groups", "family")},
            "view": prepared["view"], "result": result, "profile": profile, "custom": {}, "expires": "不设过期"}


def render(chat, analysis):
    data = assemble(chat, analysis)
    source = (ROOT / "assets" / "personality-book.html").read_text(encoding="utf-8")
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    for char, escape in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e"), (" ", "\\u2028"), (" ", "\\u2029")):
        encoded = encoded.replace(char, escape)
    replacements = {
        "__REPORT_DATA_JSON__": encoded,
        "__REPORT_TITLE__": html.escape(f'{data["view"]["subject"]["name"]}的聊天人格手册 · 暂定 {data["result"]["full_code"]}'),
        "__REPORT_THEME__": data["profile"]["theme"],
    }
    # One-pass substitution: marker-like text inside a quote must never be reinterpreted.
    for marker in replacements:
        if source.count(marker) != 1:
            raise ValueError(f"Template placeholder missing or duplicated: {marker}")
    return re.sub("|".join(map(re.escape, replacements)), lambda match: replacements[match.group()], source)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("--chat", required=True)
    prep.add_argument("--output", required=True)
    build = commands.add_parser("build")
    build.add_argument("--chat", required=True)
    build.add_argument("--analysis", required=True)
    build.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        chat = load(args.chat)
        if args.command == "prepare":
            save(args.output, json.dumps(prepare(chat), ensure_ascii=False, indent=2) + "\n")
        else:
            save(args.output, render(chat, load(args.analysis)))
    except (ValueError, KeyError, TypeError, OSError) as error:
        parser.exit(1, f"Error: {error}\n")
    print(f"Created: {args.output}")


if __name__ == "__main__":
    main()
