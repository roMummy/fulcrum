# 多平台链接解析

统一解析多个内容平台链接，输出文字摘要、链接卡片和媒体。

## 当前平台

- B 站：视频、专栏 `cv`、Opus（Opus 接口失败时降级为链接卡片）。
- 小红书：`xhslink.com` / `xhslink.cn` 短链、`explore`、`discovery/item`。
- 快手：`v.kuaishou.com`、`kuaishou.com`、`chenzhongtech.com`。
- 微信视频号：`finderFeed` 卡片和 `weixin.qq.com/sph/...` 短链；咕嘎渠道通过 `get_finder_share_url` 换短链。

抖音继续由现有 `douyin_parser` 处理，本插件不重复解析。

## 配置

- `enabled_platforms`：启用哪些平台，默认 `bilibili`、`xhs`、`kuaishou`、`wechat_channel`。
- `bilibili_cookies` / `xhs_cookies` / `kuaishou_cookies`：各平台 Cookie，选填。
- `wechat_channel_parse_api_url` / `wechat_channel_parse_api_secret`：视频号解析接口和旧 dudunas AppSecret。
- `user_agent`、`timeout_seconds`：请求头和单次解析超时。
- `send_text` / `send_link_card`：是否发送文字摘要和链接卡片。
- `max_images`、`max_image_size_mb`：图片数量和单张体积上限。
- `max_video_size_mb`：需要下载的视频大小上限，超过只发卡片。
- `force_download_video`：强制下载视频后再发送，适合需要 Referer 的平台。

Cookie 支持 `name=value; name2=value2` 形式，也支持 Netscape Cookie 文件文本。

## 发送策略

1. 文字摘要：平台、作者、标题和正文。
2. 链接卡片：来源链接，优先带封面。
3. 图片：下载后以 base64 发送，超过数量或体积上限时跳过。
4. 视频：能直接访问的远程地址直接发送；带 Referer 等请求头的视频先下载再发送，超过上限只保留卡片。
5. 解析失败只返回一条简短文本提示，不暴露 Cookie 或内部接口。

## 限制

- 微信视频号的 `finderFeed` 换短链依赖咕嘎手机端命令；其他渠道只能处理现成的 `sph` 短链。
- 平台反爬、登录态和 Cookie 会影响成功率。
- B 站 Opus 公开接口不稳定，失败时会降级为链接卡片。
- 首版不包含 AstrBot 的 HTML 渲染卡片、合并转发和下载缓存。
