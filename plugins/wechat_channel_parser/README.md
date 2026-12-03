# 微信视频号解析

识别微信群聊/私聊中的微信视频号分享，解析后发送链接卡片，并在可确认视频大小时追加视频。

## 触发方式

- 微信视频号卡片（`finderFeed`，`objectId` / `objectNonceId`）。
- 消息中的 `https://weixin.qq.com/sph/...` 短链。
- 部分渠道的 JSON `objectId` / `objectNonceId` 文本。

`finderFeed` 换短链依赖咕嘎手机端命令 `get_finder_share_url`，因此只有 `wechat_gugatool` 渠道支持；其他渠道只能处理现成的 `sph` 短链。

## 配置

- `parse_api_url`：解析接口地址。
  - 旧 dudunas：`https://api.dudunas.top/api/sphshortlink`
  - 自建 parse_sph：`http://127.0.0.1:2022/api/channels/parse_sph`
- `parse_api_secret`：旧 dudunas 的 AppSecret；新接口留空。
- `send_video`：是否在卡片之后发送视频。
- `max_video_size_mb`：视频大小上限，默认 80。
- `timeout_seconds`：解析和下载的总超时。

## 回复策略

1. 先发链接卡片：
   - 标题：`微信视频号 - 作者 | 标题前20字`
   - 描述：完整标题
   - 链接：解析后的视频直链
   - 封面：解析结果里的封面地址
2. 满足以下条件时追加视频：
   - `send_video = true`
   - 视频地址合法
   - HEAD 请求能拿到 `Content-Length` 且不超过 `max_video_size_mb`
3. 解析失败时返回一条简短文本提示，不发送 `sph` 短链，也不暴露接口或密钥。

## 依赖

- 咕嘎手机端支持 `get_finder_share_url` 命令。
- 可用的 dudunas 或 parse_sph 解析服务。
- 解析服务返回视频直链、封面、标题和作者；插件兼容旧 dudunas 与新的 `data.feedInfo` 结构。

## 限制

- 第三方解析服务不可用时无法解析。
- 发送视频需要服务器先下载视频再走渠道发送，大视频可能较慢；默认只发卡片。
- 非咕嘎渠道的 `finderFeed` 没有换短链能力，只会静默跳过。
