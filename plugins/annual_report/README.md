# Annual Report

Generate a paginated, single-file HTML annual or monthly report from group chat history.
Statistics are computed deterministically; the configured language model only writes narrative copy.
A statistics-only report is available with `--no-ai`.

## Commands

- `年终总结` / `年度总结 [YYYY]` — group annual report
- `我的年终总结` / `我的年度总结 [YYYY]` — personal annual report
- `月度总结` / `我的月度总结 [YYYY-MM]` — monthly report

The default year is the current year (January and February fall back to the previous year).
The default month is the previous month.

## Configuration

- Uses the tenant AI provider by default (`use_platform_ai = true`).
- When platform AI is unavailable, configure the plugin's own OpenAI-compatible
  endpoint, model, and key as a fallback.
- Important tuning options: `workers`, `sample_limit_per_month`, `min_messages`,
  `max_messages_per_month`, `cache_hours`, and `send_cover_image`.
- Reports are cached per conversation and period; repeated commands return the cached link.

## Standalone engine

The `engine/` and `templates/` directories do not depend on Fulcrum and can generate
reports from a JSON/JSONL export:

```bash
cd engine
python3 -m annual_report.runner \
  --input ../examples/sample_messages.json \
  --output /tmp/report.html \
  --room "Test Group" \
  --year 2026 --no-ai

# With an OpenAI-compatible model
python3 -m annual_report.runner \
  --input ../examples/sample_messages.json \
  --output /tmp/report.html \
  --room "Test Group" --year 2026 \
  --api-base https://api.example.com/v1 \
  --api-key "$OPENAI_API_KEY" \
  --model gpt-4o-mini
```

Each message needs `sent_at`, `user_key`, `name`, and `text`. The runner accepts a JSON
array, a JSON object with a `messages` array, or JSONL. Keep `engine/annual_report` and
`templates/` in their current relative positions.

## Requirements and limits

- Python 3.10+; the runner only uses the standard library. `jieba` is optional and
  improves Chinese keyword extraction when installed.
- Group text messages only; private chats and non-text messages are skipped.
- At most 20,000 text messages are read per month.
- The hosted link uses the platform's `/annual-reports/` inline route, which serves
  tenant HTML inside a CSP sandbox. Deployments without that route can switch the
  plugin to the existing `/outbound-files/` attachment URL, at the cost of the report
  being downloaded instead of opened in the WeChat browser.
- Reports contain private chat content. Share links are unguessable, but should still
  be treated as internal material.

## Layout

```
annual_report/
  config.toml
  plugin.py
  engine/annual_report/   # standalone generation engine
  templates/              # report HTML/CSS/JS
  examples/               # synthetic sample input
```
