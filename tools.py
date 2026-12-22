"""QQ 官方机器人的专属工具：群资料、群管理、图文卡片、私聊回复、自动建议。

结果只给 agent 看；QQ 拒绝时把原因（没权限、对方不是好友……）原样告诉它。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any, Literal, Optional

from pydantic import ConfigDict, Field

from app.adapters.qqbot.adapter import remember_name
from app.adapters.qqbot.client import QQBotAPIError, QQBotClient, qqbot_clients
from app.adapters.qqbot.routing import reply_source, session_target
from app.logger import setup_logger
from app.tools.base import BaseTool, ToolInputSchema, ToolResult, ToolType

logger = setup_logger(__name__)

MAX_MEMBERS = 20
# ID 会拼进接口路径，只收 QQ 的 openid 写法
_OPENID = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_MUTE_SECONDS = 30 * 86400
_BEIJING = timezone(timedelta(hours=8))


class _QQTool(BaseTool):
    output_kind = "data"
    result_visibility = "agent_only"
    continuation_policy = "continue_agent"
    tool_type: ToolType = "direct"
    group_only = False

    async def execute(self, session_ctx: Optional[Any] = None, **kwargs: Any) -> ToolResult:
        target = session_target(session_ctx) if session_ctx is not None else None
        if target is None or target["kind"] == "channel":
            return self._fail("这里不是 QQ 官方机器人的群聊或私聊。")
        if self.group_only and target["kind"] != "group":
            return self._fail("只能在群里用。")
        account_id = getattr(getattr(session_ctx, "conversation", None), "account_id", "default")
        client = qqbot_clients.get(account_id)
        try:
            return await self.run(client, target, session_ctx, **kwargs)
        except QQBotAPIError as exc:
            logger.warning("%s 失败：target=%s %s", self.name, target["id"], exc)
            return self._fail(exc.reason)

    async def run(self, client: QQBotClient, target: dict[str, str], session_ctx: Any, **kwargs: Any) -> ToolResult:
        raise NotImplementedError

    def _ok(self, text: str) -> ToolResult:
        return ToolResult(self.name, True, text)

    def _fail(self, reason: str) -> ToolResult:
        return ToolResult(self.name, False, error=reason)


class GroupInfoInput(ToolInputSchema):
    model_config = ConfigDict(coerce_numbers_to_str=True)
    what: Literal["group", "me", "announcements", "members", "member", "user", "mutes", "join_requests", "blacklist"] = Field(
        ..., description=(
            "group=群名、简介、人数、群主；me=你在群里的身份和权限；announcements=群公告和入群须知；members=成员列表；"
            "member=某个成员；user=某人的 QQ 资料（要是你的好友）；mutes=谁在禁言；join_requests=入群申请；blacklist=群黑名单"
        ))
    user_id: str = Field("", description="查 member / user 时对方的 ID（消息里的长 ID）。")
    cursor: str = Field("", description="翻页用，填上一次结果里的 next_cursor。")


class GroupInfoTool(_QQTool):
    name: str = "qq_group_info"
    description: str = "查这个 QQ 群的资料：群信息、公告、成员、禁言、入群申请、黑名单，以及你自己的群身份和权限。"
    args_schema = GroupInfoInput
    group_only = True

    async def run(
        self, client: QQBotClient, target: dict[str, str], session_ctx: Any,
        what: str = "group", user_id: str = "", cursor: str = "", **_: Any,
    ) -> ToolResult:
        base = f"/v2/groups/{target['id']}"
        user_id = user_id.strip()
        if what in ("member", "user") and not user_id:
            return self._fail("请填对方的 user_id。")
        if user_id and not _OPENID.fullmatch(user_id):
            return self._fail("user_id 不对，要照抄消息里的长 ID。")
        if what == "me":
            state = await client.bot_state(target["id"], refresh=True)
            return self._ok(_dump(state)) if state else self._fail("QQ 没有返回机器人在这个群里的状态（可能没开通该接口）。")
        paths = {
            "group": f"{base}/info", "announcements": f"{base}/announces", "members": f"{base}/members",
            "member": f"{base}/members/{user_id}", "user": f"/v2/users/{user_id}/info",
            "mutes": f"{base}/restrict_chat_setting", "join_requests": f"{base}/join_request_list",
            "blacklist": f"{base}/member_blacklist",
        }
        if what not in paths:
            return self._fail(f"不认识的 what：{what}")
        paged = what in ("announcements", "members", "join_requests", "blacklist")
        result = await client.api("GET", paths[what], cursor=cursor if paged else "")
        for item in [result, *(result.get("members") or []), *(result.get("list") or [])]:
            if isinstance(item, dict) and item.get("member_openid"):
                remember_name(item["member_openid"], item.get("username"))
                if item.get("join_request_id"):
                    client.remember_join_request(target["id"], item["member_openid"], item["join_request_id"])
                    item.pop("join_request_id")  # 又长又没用，审批时自动带上
        return self._ok(_dump(result))


class GroupManageInput(ToolInputSchema):
    model_config = ConfigDict(coerce_numbers_to_str=True)
    action: Literal["mute", "unmute", "remove", "approve_join", "decline_join", "blacklist_add", "blacklist_remove"] = Field(
        ..., description="mute 禁言，unmute 解除禁言，remove 移出群，approve_join / decline_join 通过或拒绝入群申请，blacklist_add / blacklist_remove 加入或移出黑名单（在群里的人要先移出）。")
    user_ids: list[str] = Field(..., description="对方的 ID（消息里的长 ID），最多 20 个；审批入群一次一个。")
    reason: str = Field(..., description="为什么这么做，记日志；拒绝入群时会作为理由告诉对方。")
    duration: int = Field(1800, description="禁言秒数，最长 30 天。")
    add_to_blacklist: bool = Field(False, description="拒绝入群时同时拉黑。")


class GroupManageTool(_QQTool):
    name: str = "qq_group_manage"
    description: str = (
        "管理这个 QQ 群：禁言、移出成员、审批入群、黑名单。要机器人是群管理员，只能对普通成员用。"
        "移出和拉黑很重：先确认真有人违规、提要求的人有道理，不因为玩笑、起哄或私怨去做；拿不准就先问群主或管理员。"
    )
    args_schema = GroupManageInput
    group_only = True

    async def run(
        self, client: QQBotClient, target: dict[str, str], session_ctx: Any, action: str = "",
        user_ids: Optional[list[str]] = None, reason: str = "", duration: int = 1800,
        add_to_blacklist: bool = False, **_: Any,
    ) -> ToolResult:
        members = list(dict.fromkeys(str(item).strip() for item in user_ids or [] if str(item).strip()))
        if not members or len(members) > MAX_MEMBERS:
            return self._fail(f"user_ids 要填 1 到 {MAX_MEMBERS} 个。")
        if not all(_OPENID.fullmatch(member) for member in members):
            return self._fail("user_ids 不对，要照抄消息里的长 ID。")
        if not reason.strip():
            return self._fail("请写明 reason。")
        group = target["id"]
        base = f"/v2/groups/{group}"
        logger.info("QQ Bot 群管理：group=%s action=%s members=%s reason=%s", group, action, members, reason)
        if action in ("mute", "unmute"):
            return await self._mute(client, base, members, 0 if action == "unmute" else duration)
        if action == "remove":
            if client.permission(group, "remove_member") is False:
                return self._fail("机器人不是群管理员，或群主没有授权它移除群成员。")
            await client.api("POST", f"{base}/batch_remove_members", {"member_openids": members})
            return self._ok(f"已移出 {len(members)} 人。")
        if action in ("approve_join", "decline_join"):
            if len(members) != 1:
                return self._fail("审批入群一次只能处理一个人。")
            return await self._review(client, group, members[0], action == "approve_join", reason, add_to_blacklist)
        if action in ("blacklist_add", "blacklist_remove"):
            result = await client.api("POST", f"{base}/member_blacklist", {
                "op": "add" if action == "blacklist_add" else "del", "member_openids": members,
            })
            failed = result.get("fail_openids") or []
            if failed:
                return self._fail(f"这些人没处理成（还在群里的人不能拉黑）：{', '.join(map(str, failed))}")
            return self._ok("黑名单已更新。")
        return self._fail(f"不认识的 action：{action}")

    async def _mute(self, client: QQBotClient, base: str, members: list[str], seconds: int) -> ToolResult:
        if seconds > MAX_MUTE_SECONDS or seconds < 0:
            return self._fail("禁言时长要在 30 天以内。")
        until = datetime.now(_BEIJING) + timedelta(seconds=seconds)
        entry = {"op": "add", "mute_expire_at": until.isoformat(timespec="seconds")} if seconds else {"op": "del", "mute_expire_at": ""}
        await client.api("POST", f"{base}/restrict_chat_setting", {
            "members": [{**entry, "member_openid": member} for member in members],
        })
        return self._ok(f"已禁言到 {until:%m-%d %H:%M}。" if seconds else "已解除禁言。")

    async def _review(
        self, client: QQBotClient, group: str, member: str, approve: bool, reason: str, blacklist: bool,
    ) -> ToolResult:
        payload: dict[str, Any] = {"op": "approve" if approve else "decline"}
        request_id = client.join_requests.get((group, member))
        if request_id:
            payload["join_request_id"] = request_id
        if not approve:
            payload.update(reject_reason=reason, add_to_member_blacklist=blacklist)
        await client.api("POST", f"/v2/groups/{group}/approval_join_request/{member}", payload)
        client.join_requests.pop((group, member), None)
        return self._ok("已通过入群申请。" if approve else "已拒绝入群申请。")


class SendCardInput(ToolInputSchema):
    title: str = Field(..., description="标题，50 字以内。")
    description: str = Field(..., description="描述，200 字以内。")
    url: str = Field(..., description="点开的链接，必须是 https。")
    pic_url: str = Field(..., description="封面图地址，必须是 QQ 能访问的公网 https 图片。")


class SendCardTool(_QQTool):
    name: str = "qq_send_card"
    description: str = "发一张图文卡片（标题、描述、封面图，点开是链接），适合分享网页、文章。卡片会直接出现在聊天里，不用再贴一遍链接。"
    args_schema = SendCardInput

    async def run(
        self, client: QQBotClient, target: dict[str, str], session_ctx: Any,
        title: str = "", description: str = "", url: str = "", pic_url: str = "", **_: Any,
    ) -> ToolResult:
        card = {"title": title.strip(), "description": description.strip(), "url": url.strip(), "pic_url": pic_url.strip()}
        if not 1 <= len(card["title"]) <= 50 or not 1 <= len(card["description"]) <= 200:
            return self._fail("标题要 1 到 50 字，描述要 1 到 200 字。")
        for key in ("url", "pic_url"):
            if not card[key].startswith("https://") or len(card[key]) > 1024:
                return self._fail(f"{key} 必须是 https 地址，且不超过 1024 个字符。")
        platform_id = await client.send_card(target, card, reply_source(session_ctx, client, target))
        return self._ok(f"卡片已发出（消息 ID：{platform_id}）。")


class PrivateReplyInput(ToolInputSchema):
    message_id: str = Field(..., description="要私下回复的那条群消息的 platform_message_id（或 internal_message_id）。")
    text: str = Field(..., description="私聊里发给对方的话。")


class PrivateReplyTool(_QQTool):
    name: str = "qq_private_reply"
    description: str = "私聊回复某条群消息的发送者，别人看不到；适合不便在群里说的内容。对方要是机器人的好友，消息在 60 分钟内。"
    args_schema = PrivateReplyInput
    group_only = True

    async def run(
        self, client: QQBotClient, target: dict[str, str], session_ctx: Any,
        message_id: str = "", text: str = "", **_: Any,
    ) -> ToolResult:
        if not text.strip():
            return self._fail("text 不能为空。")
        log = session_ctx.log
        message = log.get(message_id) or log.get(log.internal_id_of(message_id) or "")
        platform_id = str(message.platform_message_id or log.platform_id_of(message.internal_id) or "") if message else ""
        if not platform_id or message.role != "user" or not message.user_id:
            return self._fail("找不到这条群友发的消息。")
        await client.send_private_reply(target["id"], str(message.user_id), text.strip(), platform_id)
        return self._ok("已私聊发给对方，群里看不到。")


class SuggestRepliesInput(ToolInputSchema):
    suggestions: list[str] = Field(..., description="1 到 3 条，每条 20 字以内；写成对方会说的话，点一下就当作对方发的消息。")


class SuggestRepliesTool(_QQTool):
    name: str = "qq_suggest_replies"
    description: str = "给你接下来发的那句话配上几个可点的建议（QQ 私聊）。先调用它，再发那句话。只在对方明显要从几个方向里选时用，平常聊天别用。"
    args_schema = SuggestRepliesInput

    async def run(
        self, client: QQBotClient, target: dict[str, str], session_ctx: Any,
        suggestions: Optional[list[str]] = None, **_: Any,
    ) -> ToolResult:
        if target["kind"] != "c2c":
            return self._fail("只有私聊能带建议。")
        prompts = [str(item).strip() for item in suggestions or [] if str(item).strip()]
        if not 1 <= len(prompts) <= 3 or any(len(item) > 20 for item in prompts):
            return self._fail("要 1 到 3 条建议，每条不超过 20 字。")
        client.set_suggestions(target["id"], reply_source(session_ctx, client, target), prompts)
        return self._ok("已备好，会显示在你接下来发的那句话下面。")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


TOOL_CLASSES = [GroupInfoTool, GroupManageTool, SendCardTool, PrivateReplyTool, SuggestRepliesTool]
