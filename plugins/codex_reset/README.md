# Codex Reset Forecast

Tracks the public forecast on [codex-reset.com](https://codex-reset.com/) and pushes updates to groups where this plugin is enabled.

## Usage

1. Enable the plugin for the bot and for the target group in Fulcrum.
2. The scheduler polls `/api/forecast` and `/api/timeline` every `poll_interval_seconds` (default 1800s / 30 minutes).
3. Push messages use the `Codex重置速报` card format: event section (重置预告 / 重置已确认 / 存储重置), announcement time, planned time, type, original tweet, Chinese translation (via the tenant's platform AI when available), status and stats (累计/距上次/平均间隔). A group receives:
   - one current forecast right after it is first polled;
   - a speed report when a new timeline event / reset alert appears;
   - a warning when the 24h probability crosses `probability_alert_percent`;
   - an optional daily summary at `daily_summary_time` (Asia/Shanghai, off by default; enable `daily_summary_enabled` if you want a fixed daily message).
4. Send `重置预测` in the group to query the current forecast and latest event report immediately.
5. Personal subscription: send `订阅重置` to the bot in a direct chat to receive the same speed reports privately; send `取消订阅重置` to stop. Group chats with the plugin enabled are pushed automatically and need no subscription command.

## Data source

All data comes from `https://codex-reset.com/api/forecast` and `/api/timeline`, which aggregate the site's global or new banked reset outlook, verified reset history, cadence, confidence, latest alert and announced-event timeline. Translation uses the tenant's platform AI setting when configured; the plugin does not calculate an independent prediction.

The site's forecast is experimental and not an official schedule. Messages include the source link when `include_source_link` is enabled.
