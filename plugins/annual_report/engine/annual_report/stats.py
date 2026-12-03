"""报告的确定性统计：一次遍历时段内的全部文字发言，算出群聊或个人视角的数字、时刻、关系和奖项。

所有数字都来自提供的聊天记录，模型只负责写文案。个人报告也会统计全群，用来算排名、占比和对照。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable

try:
    import jieba
except ImportError:  # pragma: no cover
    jieba = None

STOPWORDS = frozenset("""
我们 你们 他们 她们 它们 自己 大家 一个 一下 一些 一样 一点 有点 不是 就是 还是 但是 不过 所以 因为 如果 然后 而且 或者
虽然 可以 没有 不会 不能 不要 怎么 什么 为什么 这样 那样 这个 那个 这些 那些 这种 那种 这里 那里 这么 那么 哪里 现在 今天
明天 昨天 刚才 时候 已经 应该 可能 感觉 觉得 知道 真的 其实 只是 好像 还有 东西 问题 出来 起来 过来 回来 下来 上来 哈哈
哈哈哈 哈哈哈哈 嘿嘿 呵呵 嗯嗯 啊啊 图片 表情 引用 链接 视频 语音 文件 消息 一起 我们 一直 还在 是不是 有没有 要不 不用
""".split())
WORDS = re.compile(r"[\w-]{2,}")
URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
MENTION = re.compile(r"@[^\s@]{1,24}")
BRACKET = re.compile(r"\[([^\[\]\s]{1,6})\]")
EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿⭐]")
LAUGH = re.compile(r"哈哈|嘿嘿|嘻嘻|hhh|233|笑死|xswl|绷不住", re.IGNORECASE)
SPACES = re.compile(r"\s+")
# 聊天文字里常见的表情代码，只数这些，免得把「[位置]」「[应用消息]」这类占位当成表情。
FACES = frozenset("""
微笑 撇嘴 色 发呆 得意 流泪 害羞 闭嘴 睡 大哭 尴尬 发怒 调皮 呲牙 惊讶 难过 囧 抓狂 吐 偷笑 愉快 白眼 傲慢 困 惊恐 憨笑 悠闲
咒骂 疑问 嘘 晕 衰 骷髅 敲打 再见 擦汗 抠鼻 鼓掌 坏笑 左哼哼 右哼哼 哈欠 鄙视 委屈 快哭了 阴险 亲亲 可怜 笑脸 生病 脸红
破涕为笑 恐惧 失望 无语 嘿哈 捂脸 奸笑 机智 皱眉 耶 吃瓜 加油 汗 天啊 Emm 社会社会 旺柴 好的 打脸 哇 翻白眼 666 让我看看
叹气 苦涩 裂开 嘴唇 爱心 心碎 拥抱 强 弱 握手 胜利 抱拳 勾引 拳头 OK 合十 啤酒 咖啡 蛋糕 玫瑰 凋谢 菜刀 炸弹 便便 月亮
太阳 庆祝 礼物 红包 發 福 烟花 爆竹 猪头 跳跳 发抖 转圈 doge 狗头 斜眼笑 泪奔 托腮 喷血 无奈 卖萌 小纠结 我最美 吃 点赞
""".split())
REPLY_GAP = timedelta(minutes=3)
ECHO_GAP = timedelta(minutes=10)
ICE_GAP = timedelta(hours=3)
# 固定日期的节日，最热闹的一天碰上时在页面上点一句。
HOLIDAYS = {(1, 1): "元旦", (2, 14): "情人节", (3, 8): "妇女节", (4, 1): "愚人节", (5, 1): "劳动节", (5, 20): "520",
            (6, 1): "儿童节", (9, 10): "教师节", (10, 1): "国庆节", (10, 31): "万圣夜", (11, 11): "双十一",
            (12, 24): "平安夜", (12, 25): "圣诞节", (12, 31): "跨年夜"}
# 按发言最多的时段给作息人设：(起始小时, 结束小时, 标识, 名字, 一句话)
TIME_PERSONAS = (
    (0, 5, "night", "夜猫子", "月亮不睡，你们不睡"),
    (5, 9, "dawn", "早起鸟", "比闹钟还准时"),
    (9, 12, "forenoon", "上午冲浪手", "上午的精神头全用在聊天上"),
    (12, 14, "noon", "午休摸鱼党", "午饭配聊天，越聊越香"),
    (14, 18, "afternoon", "下午茶选手", "下午三点，最适合唠两句"),
    (18, 21, "evening", "下班话痨", "下班以后才是正经时间"),
    (21, 24, "late", "夜聊派", "睡前不聊两句睡不着"),
)


def _as_list(value: Any) -> list[Any]:
    """把列表、元组或 JSON 字符串转为列表，不合法时返回空列表。"""
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return list(value) if isinstance(value, (list, tuple)) else []


def timestamp(row: dict) -> datetime:
    """读取发言时刻（datetime 或 ISO 时间字符串，如 '2026-03-15 21:30:00'）。"""
    value = row["sent_at"]
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed


def squash(text: str) -> str:
    """去掉全部空白，用于判断复读和口头禅。"""
    return SPACES.sub("", text or "").casefold()


def keywords(text: str) -> Iterable[str]:
    """按中文分词数热词：先去掉网址、@ 和表情代码，再忽略停用词、纯数字和单字。"""
    clean = BRACKET.sub(" ", MENTION.sub(" ", URL.sub(" ", text or ""))).casefold()
    if jieba is not None:
        tokens = jieba.cut(clean)
    else:
        tokens = WORDS.findall(clean)
    return (word for word in tokens
            if WORDS.fullmatch(word) and not word.isdigit() and word not in STOPWORDS)


def emojis(text: str) -> Iterable[str]:
    """取出文字里的表情：表情代码只认常见名字，另外数 Unicode 表情。"""
    for name in BRACKET.findall(text or ""):
        if name in FACES:
            yield f"[{name}]"
    yield from EMOJI.findall(text or "")


def catchable(text: str) -> bool:
    """够短、带字或数字的整句才算口头禅候选。"""
    return 0 < len(text) <= 12 and any(char.isalnum() for char in text)


def period_index(moment: datetime, yearly: bool) -> int:
    """年报按自然月、月报从一日起每七天分段，返回从 0 开始的段号。"""
    return moment.month - 1 if yearly else (moment.day - 1) // 7


def period_label(index: int, yearly: bool) -> str:
    """段号对应的显示名。"""
    return f"{index + 1} 月" if yearly else f"第 {index + 1} 周"


def time_persona(hours: list[int]) -> dict[str, Any]:
    """按发言最多的连续时段给出作息人设和最活跃的整点。"""
    peak = max(range(24), key=lambda hour: (hours[hour], -hour)) if any(hours) else 21
    bands = [(sum(hours[start:end]) / (end - start), key, name, line) for start, end, key, name, line in TIME_PERSONAS]
    _, key, name, line = max(bands, key=lambda band: band[0])
    return {"key": key, "label": name, "line": line, "peak_hour": peak}


@dataclass
class Moment:
    """一条值得在页面上单独展示的发言：时刻、发言人和原文。"""

    at: datetime
    who: str
    text: str


@dataclass
class Person:
    """一位成员在本时段的发言习惯和互动计数，个人报告用它和全群作对照。"""

    key: str
    name: str = ""
    avatar: str = ""
    count: int = 0
    chars: int = 0
    days: set = field(default_factory=set)
    night: int = 0
    dawn: int = 0
    laugh: int = 0
    question: int = 0
    exclaim: int = 0
    short: int = 0
    mention_out: int = 0
    mention_in: int = 0
    reply_out: int = 0
    reply_in: int = 0
    echo: int = 0
    icebreak: int = 0
    media: Counter = field(default_factory=Counter)
    first: Moment | None = None
    last_at: datetime | None = None
    gap: timedelta = timedelta(0)
    gap_from: datetime | None = None
    gap_back: Moment | None = None

    def rate(self, value: int) -> float:
        """某项计数占本人文字发言的比例。"""
        return value / self.count if self.count else 0.0


# 群聊奖项：(标识, 名字, 图标, 取值, 单位, 最低门槛)。取值函数只看一位成员的计数。
AWARDS: tuple[tuple[str, str, str, Any, str, float], ...] = (
    ("night", "夜猫子奖", "moon", lambda p: p.night, "条深夜发言", 3),
    ("dawn", "早起鸟奖", "sun", lambda p: p.dawn, "条清晨发言", 3),
    ("essay", "小作文奖", "pen", lambda p: round(p.chars / p.count, 1) if p.count >= 8 else 0, "字一条", 18),
    ("laugh", "快乐源泉奖", "smile", lambda p: p.laugh, "次哈哈", 3),
    ("ask", "十万个为什么", "ask", lambda p: p.question, "个问题", 3),
    ("pet", "团宠奖", "heart", lambda p: p.mention_in, "次被 @", 2),
    ("social", "社交达人奖", "at", lambda p: p.mention_out, "次 @ 别人", 3),
    ("ice", "破冰王", "ice", lambda p: p.icebreak, "次打破沉默", 2),
    ("echo", "人类复读机", "echo", lambda p: p.echo, "次复读", 2),
    ("meme", "斗图之王", "image", lambda p: p.media["sticker"] + p.media["image"], "张图和表情", 5),
    ("voice", "语音达人", "mic", lambda p: p.media["voice"], "条语音", 3),
    ("share", "分享达人", "link", lambda p: p.media["link"] + p.media["music"] + p.media["video"], "次分享", 3),
    ("reply", "最佳捧哏", "reply", lambda p: p.reply_out, "次秒接话", 5),
    ("attend", "全勤奖", "calendar", lambda p: len(p.days), "天有发言", 3),
)
MEDIA_KINDS = ("image", "sticker", "voice", "video", "link", "music", "file", "forward")


@dataclass
class ReportStats:
    """一次遍历统计时段全量文字发言。target 为空时是群聊报告，否则是这位成员的个人报告。"""

    target: str = ""
    yearly: bool = False
    total: int = 0
    chars: int = 0
    group_total: int = 0
    group_chars: int = 0
    sampled: int = 0
    first: Moment | None = None
    last: Moment | None = None
    days: Counter = field(default_factory=Counter)
    hours: list = field(default_factory=lambda: [0] * 24)
    weekdays: list = field(default_factory=lambda: [0] * 7)
    group_hours: list = field(default_factory=lambda: [0] * 24)
    day_hours: Counter = field(default_factory=Counter)
    day_people: Counter = field(default_factory=Counter)
    people: dict = field(default_factory=dict)
    words: Counter = field(default_factory=Counter)
    trends: dict = field(default_factory=dict)
    catch: Counter = field(default_factory=Counter)
    emoji: Counter = field(default_factory=Counter)
    longest: Moment | None = None
    night: Moment | None = None
    late: Moment | None = None
    dawn: Moment | None = None
    pairs: Counter = field(default_factory=Counter)
    replies: Counter = field(default_factory=Counter)
    silence: tuple | None = None
    chain: tuple | None = None
    _prev: Moment | None = None
    _prev_norm: str = ""
    _run: list = field(default_factory=list)

    def person(self, key: str, name: str = "", avatar: str = "") -> Person:
        """取一位成员的计数，第一次出现时登记昵称和头像，之后用最新的非空值。"""
        person = self.people.get(key)
        if person is None:
            person = self.people[key] = Person(key)
        person.name = name or person.name or "群成员"
        person.avatar = avatar or person.avatar
        return person

    def mine(self, who: str) -> bool:
        """这条发言是否属于报告主体：群聊报告是全部，个人报告只算本人。"""
        return not self.target or who == self.target

    def record(self, row: dict) -> None:
        """按时间正序读入一条文字发言，更新全群计数、互动关系和报告主体的明细。"""
        moment = timestamp(row)
        who = str(row["user_key"])
        text = str(row.get("text") or "").strip()
        if not text:
            return
        norm = squash(text)
        person = self.person(who, str(row.get("name") or ""), str(row.get("avatar") or ""))
        self.group_total += 1
        self.group_chars += len(text)
        self.group_hours[moment.hour] += 1
        self.day_people[moment.date().isoformat(), who] += 1
        person.count += 1
        person.chars += len(text)
        person.days.add(moment.date().isoformat())
        person.night += moment.hour < 5
        person.dawn += 5 <= moment.hour < 8
        person.laugh += bool(LAUGH.search(text))
        person.question += any(mark in text for mark in "?？")
        person.exclaim += any(mark in text for mark in "!！")
        person.short += len(text) <= 6
        person.first = person.first or Moment(moment, who, text)
        if person.last_at is not None and moment - person.last_at > person.gap:
            person.gap, person.gap_from, person.gap_back = moment - person.last_at, person.last_at, Moment(moment, who, text)
        person.last_at = moment
        self._mentions(row, who)
        self._neighbours(moment, who, text, norm, person)
        if self.mine(who):
            self._subject(moment, who, text, norm)

    def _mentions(self, row: dict, who: str) -> None:
        """读结构化的 @，记录谁提到了谁；@所有人和提到自己不算。

        同时兼容两种字段格式：
        - mentions: [{"user_key": "...", "name": "..."}]
        - segments: [{"kind": "mention", "identity": {"user_id": "...", "name": "..."}}]
        """
        for item in _as_list(row.get("mentions")):
            if not isinstance(item, dict) or item.get("everyone"):
                continue
            peer = str(item.get("user_key") or item.get("user_id") or "")
            if not peer or peer == who:
                continue
            self.pairs[who, peer] += 1
            self.people[who].mention_out += 1
            self.person(peer, str(item.get("name") or "")).mention_in += 1
        for segment in _as_list(row.get("segments")):
            if not isinstance(segment, dict) or segment.get("kind") != "mention" or segment.get("everyone"):
                continue
            identity = segment.get("identity") or {}
            peer = str(identity.get("user_id") or identity.get("user_key") or "")
            if not peer or peer == who:
                continue
            self.pairs[who, peer] += 1
            self.people[who].mention_out += 1
            self.person(peer, str(identity.get("name") or "")).mention_in += 1

    def _neighbours(self, moment: datetime, who: str, text: str, norm: str, person: Person) -> None:
        """和上一条发言比较：几分钟内换人说话算接话，相同内容算复读，隔了几小时算破冰。"""
        prev = self._prev
        if prev is not None:
            gap = moment - prev.at
            if prev.who != who and gap <= REPLY_GAP:
                self.replies[who, prev.who] += 1
                person.reply_out += 1
                self.people[prev.who].reply_in += 1
            if gap >= ICE_GAP:
                person.icebreak += 1
            if not self.target and (self.silence is None or gap > self.silence[0]):
                self.silence = (gap, prev, Moment(moment, who, text))
            if norm and norm == self._prev_norm and prev.who != who and gap <= ECHO_GAP:
                person.echo += 1
                if who not in self._run:
                    self._run.append(who)
                if len(self._run) >= 2 and (self.chain is None or len(self._run) > self.chain[1]):
                    self.chain = (text, len(self._run), moment)
            else:
                self._run = [who]
        else:
            self._run = [who]
        self._prev, self._prev_norm = Moment(moment, who, text), norm

    def _subject(self, moment: datetime, who: str, text: str, norm: str) -> None:
        """只为报告主体记录日历、作息、热词、口头禅、表情和几个特别的时刻。"""
        self.total += 1
        self.chars += len(text)
        here = Moment(moment, who, text)
        self.first = self.first or here
        self.last = here
        day = moment.date().isoformat()
        self.days[day] += 1
        self.day_hours[day, moment.hour] += 1
        self.hours[moment.hour] += 1
        self.weekdays[moment.weekday()] += 1
        minute = moment.hour * 60 + moment.minute
        if moment.hour < 5 and (self.night is None or minute >= self.night.at.hour * 60 + self.night.at.minute):
            self.night = here
        if moment.hour >= 21 and (self.late is None or minute >= self.late.at.hour * 60 + self.late.at.minute):
            self.late = here
        if 5 <= moment.hour < 8 and (self.dawn is None or minute < self.dawn.at.hour * 60 + self.dawn.at.minute):
            self.dawn = here
        if self.longest is None or len(text) > len(self.longest.text):
            self.longest = here
        if catchable(norm):
            self.catch[norm] += 1
        self.emoji.update(emojis(text))
        trend = self.trends.setdefault(period_index(moment, self.yearly), Counter())
        for word in keywords(text):
            self.words[word] += 1
            trend[word] += 1

    def add_media(self, rows: Iterable[dict]) -> None:
        """并入各成员的非文字消息条数（图片、表情、语音、链接等）。"""
        for row in rows:
            kind = str(row.get("kind") or "")
            if kind not in MEDIA_KINDS:
                continue
            key = str(row["user_key"])
            person = self.people.get(key) or self.person(key, str(row.get("name") or ""))
            person.media[kind] += int(row.get("n") or row.get("count") or 0)

    # ---------------- 汇总 ----------------

    def subject(self) -> Person | None:
        """个人报告的本人；群聊报告返回 None。"""
        return self.people.get(self.target) if self.target else None

    def speakers(self) -> list[Person]:
        """本时段发过文字的成员，按条数从多到少。"""
        return sorted((person for person in self.people.values() if person.count),
                      key=lambda person: (-person.count, person.first.at if person.first else datetime.max))

    def media(self) -> Counter:
        """报告主体的非文字消息合计。"""
        if self.target:
            person = self.subject()
            return Counter(person.media) if person else Counter()
        total = Counter()
        for person in self.people.values():
            total.update(person.media)
        return total

    def rank(self) -> int:
        """个人报告里本人按文字条数在群里的名次，从 1 开始，并列取同一名。"""
        return 1 + sum(person.count > self.total for person in self.people.values())

    def streak(self) -> tuple[int, str, str]:
        """报告主体连续有发言的最长天数和起止日期。"""
        best, start, end = 0, "", ""
        run, run_start, previous = 0, None, None
        for day in sorted(date.fromisoformat(key) for key in self.days):
            run = run + 1 if previous is not None and day - previous == timedelta(days=1) else 1
            run_start = day if run == 1 else run_start
            if run > best:
                best, start, end = run, run_start.isoformat(), day.isoformat()
            previous = day
        return best, start, end

    def peak(self) -> tuple[str, int]:
        """报告主体发言最多的一天和条数，并列时取更早的一天。"""
        if not self.days:
            return "", 0
        return min(self.days.items(), key=lambda item: (-item[1], item[0]))

    def awards(self) -> list[dict[str, Any]]:
        """群聊颁奖：每项取第一名，过门槛才颁；按领先第二名的幅度排序，最多八项。"""
        result = []
        people = self.speakers()
        for key, title, icon, metric, unit, minimum in AWARDS:
            ranked = sorted(((metric(person), person) for person in people), key=lambda item: -item[0])
            if not ranked or ranked[0][0] < minimum:
                continue
            value, winner = ranked[0]
            runner = ranked[1][0] if len(ranked) > 1 else 0
            result.append({"id": key, "title": title, "icon": icon, "who": winner.key, "value": value, "unit": unit,
                           "lead": value / runner if runner else float(value) + 1})
        result.sort(key=lambda award: -award["lead"])
        return result[:8]

    def badges(self) -> list[dict[str, Any]]:
        """个人成就：门槛按本人条数和全群对照算，没达到的也列出来，页面上显示成未解锁。"""
        me = self.subject()
        if me is None:
            return []
        group = self.group_total or 1
        average = self.group_chars / group
        span_days = max(1, len({day for day, _ in self.day_people}))
        rows = (
            ("top", "群里话最多", "crown", self.rank() == 1 and len(self.speakers()) > 1, f"全群第 {self.rank()} 名"),
            ("night", "夜猫子", "moon", me.night >= max(3, me.count * 0.05), f"{me.night} 条深夜发言"),
            ("dawn", "早起鸟", "sun", me.dawn >= 3, f"{me.dawn} 条清晨发言"),
            ("attend", "全勤选手", "calendar", len(me.days) >= max(3, span_days * 0.6), f"{len(me.days)} 天有发言"),
            ("essay", "小作文家", "pen", me.count >= 5 and me.chars / me.count >= max(20, average * 1.5),
             f"平均 {me.chars / max(1, me.count):.0f} 字一条"),
            ("meme", "表情包大户", "image", me.media["sticker"] + me.media["image"] >= 10,
             f"{me.media['sticker'] + me.media['image']} 张图和表情"),
            ("ask", "好奇宝宝", "ask", me.question >= max(5, me.count * 0.15), f"{me.question} 个问题"),
            ("laugh", "快乐源泉", "smile", me.laugh >= max(5, me.count * 0.1), f"{me.laugh} 次哈哈"),
            ("pet", "团宠", "heart", me.mention_in >= 3, f"被 @ 了 {me.mention_in} 次"),
            ("social", "社交达人", "at", me.mention_out >= 5, f"@ 了别人 {me.mention_out} 次"),
            ("echo", "人类复读机", "echo", me.echo >= 2, f"复读 {me.echo} 次"),
            ("ice", "破冰者", "ice", me.icebreak >= 2, f"{me.icebreak} 次打破沉默"),
        )
        return [{"id": key, "title": title, "icon": icon, "earned": bool(earned), "detail": detail}
                for key, title, icon, earned, detail in rows]

    def style(self, person: Person | None = None) -> dict[str, float]:
        """说话风格的几个比例：给出 person 时算本人，否则算全群。"""
        if person is None:
            people = list(self.people.values())
            count = sum(p.count for p in people) or 1
            return {"avg": self.group_chars / count, "short": sum(p.short for p in people) / count,
                    "question": sum(p.question for p in people) / count, "exclaim": sum(p.exclaim for p in people) / count,
                    "laugh": sum(p.laugh for p in people) / count}
        return {"avg": person.chars / max(1, person.count), "short": person.rate(person.short),
                "question": person.rate(person.question), "exclaim": person.rate(person.exclaim),
                "laugh": person.rate(person.laugh)}

    def best_pairs(self, limit: int = 6) -> list[tuple[str, str, int, int]]:
        """互动最多的两人组合：@ 一次算两分、几分钟内接话算一分，返回（甲、乙、@ 次数、接话次数）。"""
        scores: Counter = Counter()
        mentions: Counter = Counter()
        replies: Counter = Counter()
        for (left, right), count in self.pairs.items():
            pair = tuple(sorted((left, right)))
            mentions[pair] += count
            scores[pair] += 2 * count
        for (left, right), count in self.replies.items():
            pair = tuple(sorted((left, right)))
            replies[pair] += count
            scores[pair] += count
        if self.target:
            scores = Counter({pair: score for pair, score in scores.items() if self.target in pair})
        return [(left, right, mentions[left, right], replies[left, right]) for (left, right), _ in scores.most_common(limit)]
