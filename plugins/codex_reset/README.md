# Codex / Gemini Reset Forecast

Tracks the public forecasts on [codex-reset.com](https://codex-reset.com/) (Codex/GPT) and [gemini-resets.com](https://gemini-resets.com/) (Google Gemini / Antigravity), and pushes updates to groups where this plugin is enabled.

## Usage

1. Enable the plugin for the bot and for the target group in Fulcrum.
2. The scheduler polls `/api/forecast` and `/api/timeline` every `poll_interval_seconds` (default 1800s / 30 minutes).
3. Push messages use the `Codex重置速报` card format: event section (重置预告 / 重置已确认 / 存储重置), announcement time, planned time, type, original tweet, Chinese translation (via the tenant's platform AI when available), status and stats (累计/距上次/平均间隔). A group receives:
   - one current forecast right after it is first polled;
   - a speed report when a new timeline event / reset alert appears;
   - a warning when the 24h probability crosses `probability_alert_percent`;
   - an optional daily summary at `daily_summary_time` (Asia/Shanghai, off by default; enable `daily_summary_enabled` if you want a fixed daily message).
4. Send `重置预测` (or `codex重置` / `gpt重置`) in the group to query the current Codex forecast and latest event report immediately; send `gemini重置` (or `gemini预测`, `重置预测 gemini`) to query the Gemini 7-day probability forecast and latest Gemini reset/policy event.
5. Personal subscription: send `订阅重置` to the bot in a direct chat to receive Codex speed reports privately; send `订阅重置 gemini` (or `gemini订阅重置`) for Gemini. Stop with `取消订阅重置` / `取消订阅重置 gemini`. Group chats with the plugin enabled receive both Codex and Gemini pushes automatically (Gemini can be turned off with `gemini_auto_push_enabled`).

## Data source

All data comes from `https://codex-reset.com/api/forecast` and `/api/timeline`, which aggregate the site's global or new banked reset outlook, verified reset history, cadence, confidence, latest alert and announced-event timeline. Translation uses the tenant's platform AI setting when configured; the plugin does not calculate an independent prediction.

The site's forecast is experimental and not an official schedule. Messages include the source link when `include_source_link` is enabled.


## Gemini data source

Gemini tracking uses the public read-only API on `https://gemini-resets.com/`:

- `/api/v1/status?locale=zh-CN`: latest reset, active watch / scheduled reset hints, 7-day reset probability forecast (`forecast.claim`), and aggregate stats.
- `/api/v1/resets?kind=all&limit=50`: verified reset and policy announcements.

Gemini messages use the `Gemini重置速报` card format and show the 7-day probability, forecast deadline, latest reset, active watch / scheduled reset when present, stats, and a source link with attribution (`数据来自 Gemini Resets（CC BY 4.0）`). Gemini events are reported when a new announcement appears; the probability warning uses the 7-day claim against `probability_alert_percent`.
