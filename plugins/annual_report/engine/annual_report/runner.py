"""一步生成年终总结 / 月度总结 HTML 的门面函数与命令行入口。

调用方只需提供聊天记录列表和一个 AI 调用函数（或通过 CLI 指定 OpenAI 兼容接口），
即可产出完整的单文件翻页式 HTML 报告。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from .digest import CHUNK_CHARS, ContextLengthError, LLMCallable
from .page import report_page
from .stats import ReportStats, period_index, timestamp
from .view import ReportMeta, build_view
from .writer import WORKERS, report_copy


def _month_end(year: int, month: int) -> date:
    if month == 12:
        return date(year + 1, 1, 1)
    return date(year, month + 1, 1)


def infer_bounds(rows: list[dict], yearly: bool, year: int | None = None,
                 month: int | None = None) -> tuple[date, date, str]:
    """根据指定年月或首条消息推断统计时段的左闭右开日期边界与时段标签。"""
    ref = timestamp(rows[0]).date()
    y = year or ref.year
    if yearly:
        return date(y, 1, 1), date(y + 1, 1, 1), f"{y} 年"
    m = month or ref.month
    return date(y, m, 1), _month_end(y, m), f"{y} 年 {m} 月"


def generate_report(
    messages: Iterable[dict[str, Any]],
    call_llm: LLMCallable | None,
    *,
    room: str = "聊天群",
    yearly: bool = True,
    year: int | None = None,
    month: int | None = None,
    start: date | None = None,
    end: date | None = None,
    period: str = "",
    target_user_key: str = "",
    subject_name: str = "",
    subject_avatar: str = "",
    bot_name: str = "小助手",
    bot_avatar: str = "",
    recorded_since: date | None = None,
    generated_at: datetime | None = None,
    media_counts: Iterable[dict[str, Any]] = (),
    focus_prompt: str = "",
    sample_limit: int = 0,
    sample_limit_per_period: int = 0,
    budget: int = CHUNK_CHARS,
    workers: int = WORKERS,
    ttl_days: int | None = None,
    output_path: str | Path | None = None,
) -> str:
    """从聊天记录和 AI 调用函数生成完整的单文件翻页 HTML 报告。

    参数说明：
    - messages: 文字发言列表，每条至少包含 sent_at, user_key, name, text，可选 avatar, mentions。
    - call_llm: AI 文本生成函数 (system_prompt, user_content, max_tokens) -> str；
      传 None 时跳过 AI，用统计学兜底文案生成可预览的 HTML。
    - room: 群名称（或聊天主题名）。
    - yearly: True 为年终总结（按 12 个月分段），False 为月度总结（按周分段）。
    - target_user_key: 留空生成全群报告；填写某成员 user_key 生成该成员的个人报告（全群消息仍参与排名和对照）。
    - sample_limit: 交给 AI 阅读的最近消息条数上限；0 表示全量（数字统计始终基于全部消息）。
    - output_path: 若提供路径，自动以 UTF-8 写入 HTML 文件。
    """
    rows = [dict(row) for row in messages if str(row.get("text") or "").strip()]
    if not rows:
        raise ValueError("没有可用的文字发言。")
    rows.sort(key=timestamp)

    if start is None or end is None:
        inferred_start, inferred_end, inferred_label = infer_bounds(rows, yearly, year=year, month=month)
        start = start or inferred_start
        end = end or inferred_end
        period = period or inferred_label
    elif not period:
        period = f"{start.year} 年" if yearly else f"{start.year} 年 {start.month} 月"

    # 按时段边界过滤 [start, end)
    start_dt = datetime.combine(start, datetime.min.time())
    end_dt = datetime.combine(end, datetime.min.time())
    scoped = [row for row in rows if start_dt <= timestamp(row) < end_dt]
    if not scoped:
        raise ValueError(f"{period} 范围内没有可用的文字发言。")

    stats = ReportStats(target=str(target_user_key or ""), yearly=yearly)
    for row in scoped:
        stats.record(row)
    if not stats.total:
        raise ValueError("报告主体在所选时段内没有可用的文字发言。")
    if media_counts:
        stats.add_media(media_counts)

    if target_user_key:
        person = stats.subject()
        if not subject_name and person:
            subject_name = person.name
        if not subject_avatar and person:
            subject_avatar = person.avatar

    meta = ReportMeta(
        room=room,
        period=period,
        yearly=yearly,
        start=start,
        end=end,
        bot_name=bot_name,
        bot_avatar=bot_avatar,
        subject_name=subject_name if target_user_key else "",
        subject_avatar=subject_avatar if target_user_key else "",
        generated=generated_at or datetime.now(),
        recorded=recorded_since,
    )
    view = build_view(stats, meta)

    # 交给模型的材料：个人报告只给本人发言，群聊报告给全群发言；按 sample_limit 截取最近 N 条并保持时间正序
    for_ai = [row for row in scoped if str(row["user_key"]) == str(target_user_key)] if target_user_key else scoped
    if sample_limit_per_period > 0:
        # 每个时段各自保留最近 N 条，避免整年只取到最后几个月而丢掉前面的回忆卡。
        buckets: dict[int, list[dict[str, Any]]] = {}
        for row in for_ai:
            buckets.setdefault(period_index(timestamp(row), yearly), []).append(row)
        for_ai = [
            row
            for index in sorted(buckets)
            for row in buckets[index][-sample_limit_per_period:]
        ]
    if sample_limit > 0 and len(for_ai) > sample_limit:
        for_ai = for_ai[-sample_limit:]

    written = report_copy(for_ai, stats, view, call_llm, focus_prompt=focus_prompt, budget=budget, workers=workers)
    html = report_page(view, written, ttl_days=ttl_days)
    if output_path is not None:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(html, encoding="utf-8")
    return html


def make_openai_caller(api_base: str, api_key: str, model: str, *, timeout: int = 180) -> LLMCallable:
    """构造一个仅依赖标准库的 OpenAI 兼容 /chat/completions 调用函数。"""
    endpoint = api_base.rstrip("/") + "/chat/completions"

    def call(system_prompt: str, user_content: str, max_tokens: int | None = None) -> str:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.7,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")
            lower = err_body.lower()
            if exc.code == 400 and any(k in lower for k in ("context_length", "maximum context", "too many tokens", "token limit")):
                raise ContextLengthError(err_body) from exc
            raise RuntimeError(f"AI 接口返回 HTTP {exc.code}: {err_body[:400]}") from exc
        choices = data.get("choices") or []
        if not choices:
            return ""
        return str((choices[0].get("message") or {}).get("content") or "")

    return call


def _load_messages(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """支持 JSON 数组、JSON 对象({"messages": [...], "media_counts": [...]}) 或 JSONL 文件。"""
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return [], []
    if raw.startswith("{") or raw.startswith("["):
        try:
            obj = json.loads(raw)
            if isinstance(obj, list):
                return obj, []
            if isinstance(obj, dict):
                return list(obj.get("messages") or []), list(obj.get("media_counts") or [])
        except json.JSONDecodeError:
            pass
    return [json.loads(line) for line in raw.splitlines() if line.strip()], []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从聊天记录和 AI 接口生成年终总结 / 月度总结单文件 HTML 报告")
    parser.add_argument("--input", required=True, help="聊天记录文件（JSON 或 JSONL）")
    parser.add_argument("--output", required=True, help="输出的 HTML 文件路径")
    parser.add_argument("--room", default="聊天群", help="群聊或会话名称")
    parser.add_argument("--span", choices=("year", "month"), default="year", help="报告周期：year（年终总结）或 month（月度总结）")
    parser.add_argument("--year", type=int, default=None, help="指定年份（默认取首条消息年份）")
    parser.add_argument("--month", type=int, default=None, help="月度总结时指定月份（1-12）")
    parser.add_argument("--target", default="", help="个人报告时指定成员 user_key；留空生成全群报告")
    parser.add_argument("--bot-name", default="小助手", help="报告署名名称")
    parser.add_argument("--focus", default="", help="可选的自定义侧重点提示词")
    parser.add_argument("--sample-limit", type=int, default=0, help="交给 AI 的最近发言条数上限（0 表示全量）")
    parser.add_argument("--workers", type=int, default=WORKERS, help="分段并行调用 AI 的并发数")
    parser.add_argument("--no-ai", action="store_true", help="跳过 AI 调用，仅用统计学兜底文案生成预览 HTML")
    parser.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"), help="OpenAI 兼容接口地址")
    parser.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", ""), help="API Key（默认读 OPENAI_API_KEY）")
    parser.add_argument("--model", default=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"), help="模型名称")
    args = parser.parse_args(argv)

    messages, media_counts = _load_messages(Path(args.input))
    if args.no_ai:
        caller = None
    else:
        if not args.api_key:
            print("错误：未提供 --api-key 或环境变量 OPENAI_API_KEY（若仅需预览页面可加 --no-ai）", file=sys.stderr)
            return 2
        caller = make_openai_caller(args.api_base, args.api_key, args.model)

    generate_report(
        messages,
        caller,
        room=args.room,
        yearly=(args.span == "year"),
        year=args.year,
        month=args.month,
        target_user_key=args.target,
        bot_name=args.bot_name,
        media_counts=media_counts,
        focus_prompt=args.focus,
        sample_limit=args.sample_limit,
        workers=args.workers,
        output_path=args.output,
    )
    print(f"已生成报告：{args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
