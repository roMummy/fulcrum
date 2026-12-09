# SoulBot 灵魂人格

从 AstrBot `astrbot_plugin_soulbot` 移植到 Fulcrum 的群友人设插件。

## 功能

- 四维情绪：快乐/平静/活力/自信，随互动与时间衰减，影响语气和脏话密度
- 8 级关系阶梯：死敌 → 恋人，记录好感度、黑历史与口头禅
- 智能过滤：关键词粗筛 + 模型二次判断 + 冷却 + 话题轮次衰减 + 随机插话
- 闭嘴检测：非 @ 时静音 10 分钟，@ 可唤醒
- 阴阳复读机：多人复读同一句时概率阴阳复读
- CP 感知：追踪近期高频互动的两人，吃醋/调侃/围观
- 记忆回闪：概率带上与该人的历史印象
- 口头禅模仿：好感达到朋友后概率模仿对方高频词
- 贴图系统：按关键词权重选图，回复后概率追加
- 管理员命令：心情、关系、查档、贴图、群聊开关、重置心情
- 人设文件：`SOUL.md`，可直接编辑
- 群聊/私聊观察，默认只回复管理员私聊

## 命令

- `心情` / `心情数值`
- `人际关系 [名字]`
- `查 XX`
- `贴图 [关键词]`
- `重置心情`（管理员）
- `开启聊天` / `关闭聊天` / `聊天状态`（管理员）

## 与 AstrBot 版本的差异

- 使用 Fulcrum 平台 AI（`use_platform_ai=true`）或插件自己的模型配置，不再依赖 AstrBot LLM 提供商
- 去掉了 AstrBot 专属的 TTS 骂人语音、stocks/group_members/music Skill、联网搜索和 5 秒批量合并
- 状态保存在 Fulcrum 插件状态表中，按租户和插件绑定隔离
- 贴图资源从原插件 `stickers/` 完整迁移；没有 `stickers.json` 时按随机权重选择

## 配置

主要配置项：

- `group_reply_mode`：`all` 智能过滤 / `at` 仅 @ / `off` 关闭
- `keywords`：关键词粗筛
- `cooldown_ms`、`topic_ttl_ms`、`recent_reply_suppress_ms`
- `random_reply_chance`、`sticker_chance`、`dismiss_with_sticker_chance`
- `enable_mood_system`、`enable_grudge_system`、`enable_echo`、`enable_cp_detect`
- `admin_sender_ids`、`master_sender_id`
- `use_platform_ai` 或 `llm_api_base/llm_api_key/llm_model`

## 安全

- 只处理群聊/私聊文本消息
- 群聊关闭状态、私聊管理员限制、忽略前缀和链接消息都会跳过
- 状态按租户和插件绑定隔离，单条状态受平台 64KB 限制
- 不读取其他群、不导出群成员列表
