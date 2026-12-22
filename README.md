# QQ Bot OpenAPI adapter

Configure one or more entries under `accounts` in `config/qqbot.yml` with the **AppID** and **AppSecret** created at [QQ Open Platform](https://q.qq.com/), then set the account's `enabled: true`. Legacy top-level single-account configuration remains compatible as the `default` account. The Foxran console provides a dedicated QQBot account page; secrets are never returned to the browser and leaving the secret field blank preserves the stored value.

- `transport: websocket` connects to `/gateway/bot`, identifies with the configured intents, heartbeats and resumes after a reconnect; a heartbeat without an ACK drops the connection and reconnects.
- `transport: webhook` exposes `POST /qqbot/webhook/{account_id}`; the legacy `POST /qqbot/webhook` maps to the `default` account. Configure an HTTPS URL on port 80, 443, 8080, or 8443 in the QQ console. It implements opcode 13 callback validation and opcode 12 acknowledgement; every event must carry a valid `X-Signature-Ed25519` over timestamp + body, no more than 10 minutes old. Needs host 4.15.44, which lets the signed callback past the WebUI login check.
- `transport: both` enables both delivery mechanisms. Event IDs are deduplicated in-process.

The adapter supports `C2C_MESSAGE_CREATE`, `GROUP_AT_MESSAGE_CREATE`, `GROUP_MESSAGE_CREATE`, `AT_MESSAGE_CREATE`, `MESSAGE_CREATE`, and `DIRECT_MESSAGE_CREATE`. In full-group mode, QQ delivers messages as `GROUP_MESSAGE_CREATE`; the adapter compares `<@OpenID>` targets in the content with `bot_openid` so direct mentions still trigger the mention policy. Set `bot_openid` in `config/qqbot.yml` to the OpenID seen in a group message's `<@…>` tag: in some QQ scenes, `/users/@me` returns a bot ID that is not the group-message OpenID. Replies route to the matching v2 user, group, or channel endpoint and retain the triggering `msg_id` required by QQ Bot.

For group and C2C replies, `[image,url=…]`, `[video,url=…]`, and `[voice,url=…]` are uploaded through QQ's rich-media endpoint and then sent as `msg_type: 7`. Reply parts keep increasing `msg_seq` values for the same triggering message, including later sends such as an initial progress reply followed by generated media. QQ currently does not expose general file (`file_type: 4`) delivery, so `[file,url=…]` is sent as a clickable URL instead. Remote media must satisfy QQ's format and accessibility requirements: PNG/JPG images, MP4 videos, and SILK voice files reachable from QQ's servers.

Markdown replies are enabled by default with `markdown_enabled: true`. The adapter detects common Markdown constructs and sends them using QQ's `msg_type: 2` payload while leaving ordinary sentences as text. A definite QQ validation or business rejection falls back to plain text; transport and server errors are not retried to avoid duplicate replies.

Private (C2C) replies stream as they are generated, using QQ's `stream_messages` API (`c2c_stream: true`; groups and channels have no stream API and still receive whole messages). Foxran builds whose outbound sender does not forward stream events keep sending whole replies. QQ shows one stream at a time, so a reply of several messages streams them in order: each message is finished as soon as the model closes it, then the next one starts. A frame is sent at most every `c2c_stream_interval_ms` (default 600, minimum 300). A message the agent sends only after a tool or task step (`after=` in its plan) is already complete when it is sent, so it cannot stream as it is generated; with `c2c_stream_reveal: true` (default) it is revealed over at most five frames, adding about (frames − 1) × interval of delay, otherwise it appears at once. Images and other media in a streamed reply follow as separate messages; if the delivered text differs from what the stream showed, the reply is sent again as an ordinary message. The QQ client types each frame's new text out locally and stops when another message arrives, which leaves the earlier message looking cut off until the chat is reopened; so the next stream, and media following a stream, wait until the client has typed out the last text (`c2c_stream_settle_ms_per_char`, default 25 ms per character, at most 3 seconds; 0 disables). Text QQ has already shown cannot be recalled: the port reports shown drafts (`stream_drafts_shown`), so when new input arrives Foxran still delivers a reply the user already sees instead of discarding and regenerating it; when Foxran does discard a draft (a failed validation), the discarded draft stays visible. If QQ refuses to open a stream (for example the bot lacks Markdown permission), the adapter sends whole messages for the next 10 minutes. Streaming requires `markdown_enabled: true`.

Mentions: inbound `<@openid>`, `<qqbot-at-user id="openid" />` and `<qqbot-at-everyone />` become mention segments, so the agent reads `[at,id=…]` like on other platforms; the nickname is attached when QQ includes it in `mentions`. Outbound `[at,id=…]` is written as `<qqbot-at-user id="…" />` in groups, and a group message carrying it is always sent as Markdown (`msg_type 2`), because QQ renders the tag only there and shows it literally in plain text. With Markdown off, `group_mention: "text"`, or Markdown refused by QQ, the mention becomes `@nickname` text instead (nicknames come from senders and `mentions` seen earlier). Guild channels use `<@…>`; private chats drop mentions. `[at,id=all]` is written as `<qqbot-at-everyone />` only when the bot is a group admin, the owner has authorized `at_all_members`, and it has not been used in that group today; otherwise it becomes the text `@全体成员`. QQ faces (`<faceType=1,faceId="13",ext="…">`) become face segments with their name (`[表情:呲牙]`). The sender's group card (`member_nickname`) is used as the name, then `username`; a sender with neither is shown as `QQ用户` plus the last four characters of the OpenID; the full OpenID stays the user ID.

Recalling messages is the host's framework tool `delete_msg`; this adapter implements `recall` on its outbound port. In a group where the bot is an admin with the `recall_others_message` permission it can also recall ordinary members' messages, within 2 minutes of sending; QQ's error codes are turned into readable reasons.

Do not put AppSecret in source control. Grant the selected intents in the QQ console; requesting an unauthorized intent causes the gateway to close with 4014.

## 群能力（1.9.0）

**回复额度**：一条消息的被动回复 60 分钟内有效；群聊最多 5 条，单聊 4 条。机器人账号的管理员是该群群主或管理员时群聊 50 条，平台不会告知，需把群 OpenID 填进 `owner_groups`（`["*"]` 为全部）。用到最后一个名额时，后面的句子合成一条发。窗口过了或名额用完时，群里允许主动消息的改发主动消息；重启后靠聊天记录里最后一条消息继续回复。

**群事件**（`group_events`，默认开）：进退群、入群申请、管理员变更、机器人权限 / 主动消息 / 接收范围变更，作为群通知进聊天记录。进退群和入群申请属于 `GROUP_MEMBER_EVENT (1<<24)`，网关会自动加上；开放平台没授权而被拒时去掉它重连。入群申请和机器人设置变更的文字需要宿主 4.15.42。

**专属工具**：

| 工具 | 作用 | 条件 |
| --- | --- | --- |
| `qq_group_info` | 群信息、公告、成员、好友资料、禁言、入群申请、黑名单、机器人自己的身份权限 | 群聊；部分接口要平台开通 |
| `qq_group_manage` | 禁言、移出成员、审批入群、黑名单 | 群聊；机器人是群管理员，移出要群主授权 |
| `qq_send_card` | 图文卡片 | 群聊、私聊；链接和封面都要 https |
| `qq_private_reply` | 私聊回复某条群消息的发送者 | 群聊；对方是机器人好友，和群内回复共用次数 |
| `qq_suggest_replies` | 给下一句话配最多 3 个可点的建议 | 私聊 |

**多个机器人账号**：绑定了互联应用时，同一个群在各账号下的 `union_group_openid` 相同，据此自动绑成同一个群（可在身份页撤销）。

## 📦 Python 依赖

`requirements.txt` 列出本适配器自己用到的库（`websockets>=14`、`cryptography`），插件市场安装和更新时会自动 `pip install`。手动安装时在宿主的 Python 环境里执行 `pip install -r requirements.txt`。

## 🖥 WebUI 账户设置

账户设置页随适配器一起发布：`web/` 是源码，构建产物是根目录的 `index.umd.js`（`foxran.yaml` 中的 `adapter.frontend_bundle`）。WebUI 启动时加载它，页面通过 `settingsPanels` 出现在“设置 → 适配器”里，并复用宿主提供的 `window.Foxran.api` 与 `window.Foxran.ui` 组件。需要宿主 4.0.0 及以上。

修改 `web/` 后重新构建：

```bash
cd web && npm install && npm run build
```

## 流式草稿修复（1.8.2）

计划修复需要替换已显示的私聊草稿时，先停止发送并等待在途请求取得消息 ID，再调用撤回接口；撤回成功后才发送新版本。撤回失败会保留旧 ID 并停止本轮替换，避免重复回复。用户发来下一条消息后，撤回失败的旧草稿就放下，不再拦后面的回复，也不会每次重试都再撤一遍（1.8.3）。正文未改变时，支持该能力的宿主会直接复用原草稿。实际撤回能否成功仍取决于 QQ 对该消息、账号权限和撤回时限的判断。

独立源码测试（使用宿主 foxran 环境；不会向 QQ 发请求）：

```powershell
$env:FOXRAN_HOST_ROOT="D:\myfoxbot\foxran_agent"
conda run --no-capture-output -n foxran python -m pytest --confcutdir=tests --rootdir=tests tests --asyncio-mode=auto -q
```

## 图片收发（1.8.4）

收到的消息正文里，QQ 会在图片原来的位置写一个附件占位标记（`<attachmentType="image/jpeg",attachmentIndex=0,description="...">`）。现在这个标记会换成对应序号的附件，放回它在原文里的位置，不再作为文字出现在历史和 WebUI 里；正文里没有占位的附件照旧追加在末尾。

发图时，如果图片就在本服务上（例如宿主媒体缓存里生成的图），改为通过本机地址读取内容，用 `file_data` 直接上传给 QQ，不再让 QQ 回头拉公网地址：大图经家宽上行十几秒传不完，QQ 会报「富媒体文件上传超时」。超过 1MB 的图片先压成 JPEG（最长边 2048）。读取失败时仍按原来的方式交给 QQ 拉取地址；视频和语音不变。压缩用宿主环境自带的 Pillow。
