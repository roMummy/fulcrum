# rCodex TaskBot Bridge Plugin

A self-contained Fulcrum directory plugin that connects group chats to external **rCodex TaskBots** via Scoped Bot Hook tokens without introducing platform-level dependencies.

## Capabilities

- **Requirement & Bug Backlog**: Group admins quote chat messages and reply `记需求` or `记bug` to collect items per group.
- **Automated Triage & Planning**: Admins trigger `研发分析` to combine the backlog with recent group history (including quoted replies) and submit a read-only planning task to the bound rCodex TaskBot.
- **Human-in-the-Loop Confirmation**: Once rCodex finishes planning, the periodic `poll_tasks` schedule posts the priority table and technical plan back to the group. Admins confirm with `确认执行 [task_id] [notes]`, request a revision with `重新分析`, cancel with `取消任务`, or approve guarded operations with `允许审批` / `拒绝审批`.
- **Multi-Group Routing**: `rcodex_base_url` and `hook_token` are stored encrypted at the bot binding level (`hook_token` supports either a single `tbk_...` token or `bot_id=tbk_...` mappings). Each group can override `bot_id` and `admin_sender_ids`.
