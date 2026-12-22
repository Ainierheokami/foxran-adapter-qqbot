from __future__ import annotations

from collections import deque
from typing import Any

from typing import Optional

from app.adapters.qqbot.adapter import (
    MENTION_PATTERN,
    mention_target,
    outgoing_parts,
    parts_as_text,
    remember_name,
    short_name,
)
import asyncio
import time

from app.adapters.qqbot import union_groups
from app.adapters.qqbot.client import (
    EVENT_PREFIX,
    PASSIVE_REPLY_SECONDS,
    QQBotAPIError,
    QQBotClient,
    _v2_parts,
    qqbot_clients,
)
from app.adapters.qqbot.events import NOTICE_EVENTS, REPLIABLE_EVENTS, apply_state, notice_data
from app.adapters.qqbot.routing import (
    CHANNEL_REPLY_SECONDS,
    account_from_session_id,
    proactive_allowed,
    reply_source,
    session_target,
    target_from_session_id,
)
from app.adapters.qqbot.streaming import c2c_streams, stream_enabled, stream_interval
from app.inbound import ConversationRef, InboundEvent, PlatformFacts, Sender, SessionIdOptions
from app.inbound import pipeline
from app.logger import setup_logger
from app.message import Mention, MessageChain
from app.outbound import OutboundMessage, RecallRefused

logger = setup_logger(__name__)
MESSAGE_EVENTS = {
    "C2C_MESSAGE_CREATE",
    "GROUP_AT_MESSAGE_CREATE",
    "GROUP_MESSAGE_CREATE",
    "AT_MESSAGE_CREATE",
    "MESSAGE_CREATE",
    "DIRECT_MESSAGE_CREATE",
}
_seen_ids: deque[str] = deque(maxlen=4096)
_seen_set: set[str] = set()


def _remember(event_id: Any, account_id: str = "default") -> bool:
    value = f"{account_id}:{event_id}" if event_id else ""
    if not value:
        return True
    if value in _seen_set:
        return False
    if len(_seen_ids) == _seen_ids.maxlen:
        _seen_set.discard(_seen_ids.popleft())
    _seen_ids.append(value)
    _seen_set.add(value)
    return True


def display_name(user: dict[str, Any], user_id: str) -> str:
    """群名片优先，其次 QQ 昵称；都没给时用三十多位 openid 的末四位起个短名，完整 ID 仍是用户 ID。"""
    name = user.get("member_nickname") or user.get("username") or user.get("nickname") or user.get("member_name")
    if name:
        remember_name(user_id, str(name))
        return str(name)
    return short_name(user_id)


def target_for_event(event_type: str, data: dict[str, Any]) -> tuple[dict[str, str], str, str, str]:
    if event_type in {"GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"}:
        target = {"kind": "group", "id": str(data["group_openid"])}
        return target, "group", str(data.get("author", {}).get("member_openid") or "unknown"), target["id"]
    if event_type == "C2C_MESSAGE_CREATE":
        target = {"kind": "c2c", "id": str(data["author"]["user_openid"])}
        return target, "private", target["id"], target["id"]
    if event_type in {"AT_MESSAGE_CREATE", "MESSAGE_CREATE"}:
        target = {"kind": "channel", "id": str(data["channel_id"])}
        return target, "group", str(data.get("author", {}).get("id") or "unknown"), str(data.get("guild_id") or target["id"])
    target = {"kind": "channel", "id": str(data["channel_id"])}
    return target, "private", str(data.get("author", {}).get("id") or "unknown"), target["id"]


def mention_openids(data: dict[str, Any]) -> set[str]:
    """Extract mentioned OpenIDs from a full QQ group message payload."""
    values = {mention_target(match) for match in MENTION_PATTERN.finditer(str(data.get("content") or ""))}
    values.discard(Mention.ALL)
    mentions = data.get("mentions")
    if isinstance(mentions, list):
        for mention in mentions:
            if isinstance(mention, dict):
                value = mention.get("member_openid") or mention.get("user_openid") or mention.get("openid") or mention.get("id")
                if value:
                    values.add(str(value))
    return values


async def event_is_mention(
    event_type: str,
    data: dict[str, Any],
    client: QQBotClient,
) -> bool:
    """Return whether an event explicitly mentions this bot, including full-group events."""
    if event_type in {"GROUP_AT_MESSAGE_CREATE", "AT_MESSAGE_CREATE"}:
        return True
    if event_type != "GROUP_MESSAGE_CREATE":
        return False
    if any(isinstance(item, dict) and item.get("is_you") for item in data.get("mentions") or []):
        return True
    mentioned = mention_openids(data)
    if not mentioned:
        return False
    try:
        return await client.bot_openid() in mentioned
    except QQBotAPIError as exc:
        logger.warning("QQ Bot 无法识别全量群消息中的艾特: %s", exc)
        return False


def _current_session(session: Any) -> str:
    """Session id, after dropping unrecallable drafts of earlier user messages."""
    session_id = str(getattr(session, "session_id", "") or "")
    state = getattr(session, "platform_state", None) or {}
    c2c_streams.release_failed_recalls(session_id, str(state.get("qqbot_msg_id") or ""))
    return session_id


# 开口前查自己的群身份最多等这么久
BOT_STATE_WAIT_SECONDS = 3.0
# 最后一个名额等这么久没有新的一句再发
REPLY_TAIL_QUIET_SECONDS = 0.8


class ReplyTails:
    """一条触发消息的最后一个回复名额：后面的句子攒到一起，合成一条发出去。

    QQ 一条消息能被动回复的条数有限（群聊 5 条，单聊 4 条，见 client.reply_limit）。她一轮常拆成七八句（11-08 群里 1 句进度 + 7 句结论，
    后 3 句全被拒收 40034128，结论缺了尾巴）。宿主是一句发完才递下一句，所以用到最后一个
    名额时先不发、立刻返回，短暂安静后把攒下的几句用换行连成一条。
    """

    def __init__(self) -> None:
        self._parts: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
        # 攒着的每一句属于哪个会话的哪条消息：发不出去时要逐句告诉宿主
        self._sources: dict[tuple[str, str, str], list[tuple[Any, Optional[str]]]] = {}
        self._tasks: dict[tuple[str, str, str], asyncio.Task] = {}

    def pending(self, client: QQBotClient, target: dict[str, str], msg_id: str) -> bool:
        return (client.account_id, target["id"], msg_id) in self._parts

    def add(
        self,
        client: QQBotClient,
        target: dict[str, str],
        msg_id: str,
        parts: list[tuple[str, str]],
        *,
        session: Any = None,
        message_id: Optional[str] = None,
    ) -> None:
        key = (client.account_id, target["id"], msg_id)
        self._sources.setdefault(key, []).append((session, message_id))
        held = self._parts.setdefault(key, [])
        if held:
            held.append(("text", "\n"))
        held.extend(parts)
        task = self._tasks.get(key)
        if task is not None:
            task.cancel()
        self._tasks[key] = asyncio.create_task(self._flush_later(key, client, dict(target), msg_id))

    async def _flush_later(self, key: tuple[str, str, str], client: QQBotClient, target: dict[str, str], msg_id: str) -> None:
        await asyncio.sleep(REPLY_TAIL_QUIET_SECONDS)
        parts = self._parts.pop(key, [])
        sources = self._sources.pop(key, [])
        self._tasks.pop(key, None)
        if not parts:
            return
        try:
            platform_id = await client.send_message(target, parts, msg_id)
        except Exception as exc:
            logger.error("QQ Bot 回复失败（合并发送的最后一条，共 %d 句）: %s", len(sources), exc)
            # deliver 早就返回了，宿主以为发出去了：逐句标成没发出去，她下一轮才知道对方没看到
            for session, message_id in sources:
                report = getattr(session, "mark_late_send_failed", None)
                if report is not None:
                    report(message_id, str(exc))
            return
        logger.info("QQ Bot 回复发送成功（最后一个名额，合并发送）：target=%s platform_message_id=%s", target.get("id"), platform_id)

    async def wait_idle(self) -> None:
        """等攒着的都发完（测试用）。"""
        tasks = list(self._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


reply_tails = ReplyTails()


class QQBotBinding:
    """How the framework pipeline reaches back into QQBot for one event."""

    def __init__(self, target: dict[str, str], msg_id: str, account_id: str, *, notice: bool = False) -> None:
        self.target = target
        self.msg_id = msg_id
        self.account_id = account_id
        self.notice = notice

    def on_conversation(self, session: Any) -> None:
        # QQ replies are passive: they go to the channel/group/user of the latest
        # message and must quote its id.
        state = session.platform_state
        state["qqbot_target"] = self.target
        if self.notice:
            # 群通知不是消息：之前那条消息还能回就继续用它，回不了才用事件 ID（能回的事件才有）
            fresh = state.get("qqbot_msg_id") and time.time() - float(state.get("qqbot_msg_at") or 0) < PASSIVE_REPLY_SECONDS
            if fresh or not self.msg_id:
                return
        state["qqbot_msg_id"] = self.msg_id
        state["qqbot_msg_at"] = time.time()

    async def before_agent(self, session: Any) -> None:
        # 开口前查好自己在群里的身份和权限（有缓存），决定给不给群管理工具、能不能主动发
        if self.target["kind"] == "group":
            lookup = asyncio.ensure_future(qqbot_clients.get(self.account_id).bot_state(self.target["id"]))
            await asyncio.wait({lookup}, timeout=BOT_STATE_WAIT_SECONDS)  # 慢了不等，查到后下一轮用

    async def on_command(self, session: Any, result: Any) -> None:
        pass

    async def fetch_message(self, session: Any, platform_message_id: str) -> Any:
        return None

    def log_message(self, segments: Any) -> None:
        pass

    def on_self_message(self, session: Any) -> None:
        pass


class QQBotOutboundPort:
    """Foxran outbound port for the QQ Bot OpenAPI (core-refactor R5a)."""

    # Replies streamed as drafts are finalized through ``deliver(stream_id=...)``.
    supports_stream_drafts = True

    def encode(self, session: Any, segments: MessageChain) -> OutboundMessage:
        parts = outgoing_parts(segments)
        return OutboundMessage(text=parts_as_text(parts), payload=parts)

    def stream_drafts_shown(self, session: Any, stream_ids: Any = None) -> bool:
        """A shown draft counts as sent until an explicit recall succeeds."""
        return c2c_streams.shown(_current_session(session), stream_ids)

    async def discard_stream_drafts(self, session: Any, conversation: Any) -> None:
        await c2c_streams.discard_session(_current_session(session))

    async def on_stream_event(self, session: Any, conversation: Any, event: dict[str, Any]) -> None:
        """Render Foxran's streamed reply drafts as QQ C2C stream messages."""
        session_id = str(getattr(session, "session_id", "") or "")
        kind = event.get("type")
        if kind == "history_sync":
            # Also supports older callers that dispatch this event directly.
            await self.discard_stream_drafts(session, conversation)
            return
        stream_id = str(event.get("stream_id") or "")
        if not session_id or not stream_id:
            return
        if kind == "content_start":
            if event.get("role") == "thought":
                return
            target = session.platform_state.get("qqbot_target")
            msg_id = session.platform_state.get("qqbot_msg_id")
            if not isinstance(target, dict) or target.get("kind") != "c2c" or not msg_id:
                return
            client = qqbot_clients.get(conversation.account_id)
            if not reply_source(session, client, target):
                return  # 回复窗口已过，整条按主动消息发
            if not stream_enabled(client):
                return
            c2c_streams.create(session_id, stream_id, client, str(target["id"]), str(msg_id), stream_interval(client))
        elif kind == "content_token":
            draft = c2c_streams.get(session_id, stream_id)
            if draft is not None:
                draft.feed(str(event.get("token") or ""))
        elif kind == "content_end":
            draft = c2c_streams.get(session_id, stream_id)
            if draft is not None:
                draft.end()

    async def deliver(
        self,
        session: Any,
        conversation: Any,
        message: OutboundMessage,
        message_id: Optional[str],
        stream_id: Optional[str] = None,
    ) -> Optional[str]:
        target = session_target(session)
        session_id = _current_session(session)
        c2c_streams.assert_delivery_allowed(session_id, str(session.platform_state.get("qqbot_msg_id") or ""))
        draft = c2c_streams.get(session_id, stream_id) if stream_id else None
        if not message.text:
            if draft is not None:
                await draft.discard_and_recall()
                c2c_streams.pop(session_id, stream_id)
            return None
        if target is None:
            logger.warning("QQ Bot 回复丢弃：找不到要发到哪个会话")
            return None
        client = qqbot_clients.get(conversation.account_id)
        msg_id = reply_source(session, client, target)
        if not msg_id and proactive_allowed(client, target) is False:
            raise QQBotAPIError("没有可回复的消息（超过 60 分钟），群里也没有允许机器人主动发消息")
        parts = message.payload
        try:
            if draft is not None:
                text, media = _v2_parts(parts)
                platform_id = await draft.finalize(text)
                c2c_streams.pop(session_id, stream_id)
                if platform_id is not None:
                    logger.info("QQ Bot 流式回复完成：target=%s platform_message_id=%s 字数=%d", target.get("id"), platform_id, len(text))
                    if not media:
                        return platform_id
                    # The stream carried the text; media follows as its own messages,
                    # once the client has typed the text out (it would cut it short).
                    await draft.wait_settled()
                    parts = media
            if draft is None and (
                reply_tails.pending(client, target, msg_id) or client.replies_left(target, msg_id) == 1
            ):
                logger.info("QQ Bot 这条消息只剩最后一个回复名额，攒着合并发送：target=%s content=%s", target.get("id"), message.text[:200])
                reply_tails.add(client, target, msg_id, list(parts), session=session, message_id=message_id)
                return None
            logger.info("QQ Bot 正在发送回复：target=%s msg_id=%s content=%s", target.get("id"), msg_id or "（主动消息）", message.text[:200])
            platform_id = await client.send_message(target, parts, draft.msg_id if draft is not None else msg_id)
        except QQBotAPIError as exc:
            # 抛给宿主：它会把这句标成没发出去，她下一轮才知道对方没看到
            logger.error("QQ Bot 回复失败: %s", exc)
            raise
        logger.info("QQ Bot 回复发送成功：target=%s platform_message_id=%s", target.get("id"), platform_id)
        return platform_id

    async def recall(self, session: Any, conversation: Any, platform_message_id: str, *, own: bool) -> None:
        """Recall a message (framework tool ``delete_msg``); others' messages only as a group admin."""
        target = session_target(session)
        if target is None:
            raise RecallRefused("找不到这条消息所在的 QQ 会话")
        client = qqbot_clients.get(conversation.account_id)
        if not own:
            if target["kind"] != "group":
                raise RecallRefused("这里只能撤回机器人自己发出的消息")
            await client.bot_state(target["id"])
            if client.permission(target["id"], "recall_others_message") is False:
                raise RecallRefused("机器人不是群管理员，或群主没有授权它撤回别人的消息")
        try:
            await client.recall_message(target, platform_message_id)
        except QQBotAPIError as exc:
            raise RecallRefused(exc.reason) from exc

    def can_send_unprompted(self, session_id: str, quiet_seconds: float) -> bool:
        """这么久没人说话了，现在开口发不发得出去：还在回复窗口里，或群里允许主动消息。"""
        target = target_from_session_id(session_id)
        if target is None:
            return False
        if target["kind"] == "channel":
            return quiet_seconds <= CHANNEL_REPLY_SECONDS
        if quiet_seconds <= PASSIVE_REPLY_SECONDS:
            return True
        client = qqbot_clients.get(account_from_session_id(session_id))
        allowed = proactive_allowed(client, target)
        if allowed is None:
            client.refresh_bot_state(target["id"])  # 刚重启还没查过：后台查一下，下次就知道了
        return allowed is True

    async def send_action(self, account_id: str, action: str, params: dict[str, Any], echo: Optional[str] = None) -> bool:
        logger.warning("QQ Bot 不支持平台动作: %s", action)
        return False


qqbot_outbound_port = QQBotOutboundPort()


async def handle_event(
    event_type: str,
    data: dict[str, Any],
    event_id: Any = None,
    *,
    account_id: str = "default",
    client: QQBotClient | None = None,
) -> None:
    client = client or qqbot_clients.get(account_id)
    if event_type in NOTICE_EVENTS and isinstance(data, dict) and data.get("group_openid"):
        await _handle_group_event(event_type, data, event_id, account_id, client)
        return
    if event_type not in MESSAGE_EVENTS:
        logger.debug("QQ Bot 忽略非消息事件：type=%s", event_type)
        return
    if not isinstance(data, dict):
        logger.warning("QQ Bot 忽略格式错误的消息事件：type=%s", event_type)
        return
    if not _remember(event_id or data.get("id"), account_id):
        logger.debug("QQ Bot 忽略重复事件：type=%s id=%s", event_type, event_id or data.get("id"))
        return
    try:
        target, message_type, user_id, conversation_id = target_for_event(event_type, data)
    except KeyError:
        logger.warning("QQ Bot 事件缺少目标字段: %s", event_type)
        return
    is_mention = await event_is_mention(event_type, data, client)
    cfg = client.config()
    bot_id = _bot_id(cfg, account_id)
    content = str(data.get("content") or "")
    user = data.get("author") or {}
    message_id = str(data.get("id") or event_id or "")
    # Session ids keep the format already stored in history.
    account_part = "" if account_id == "default" else f"{account_id}:"
    session_id = f"qqbot:{account_part}{target['kind']}:{conversation_id if cfg.get('use_group_as_session', True) else user_id}"
    logger.info(
        "QQ Bot 收到消息：account=%s type=%s target=%s user=%s role=%s mention=%s content=%s",
        account_id, event_type, target["id"], user_id, user.get("member_role") or "-", is_mention, content[:200],
        extra={"session_id": session_id},
    )
    if target["kind"] == "group":
        union_groups.note(str(data.get("union_group_openid") or ""), session_id)
    try:
        await pipeline.submit(InboundEvent(
            kind="message",
            conversation=ConversationRef(
                platform="qqbot",
                scope="group" if message_type == "group" else "private",
                id=conversation_id,
                account_id=account_id,
                self_id=bot_id,
            ),
            sender=Sender(id=user_id, name=display_name(user, user_id), role=_member_role(user)),
            raw_content=data,
            raw_text=content,
            binding=QQBotBinding(target, message_id, account_id),
            session_options=SessionIdOptions(prefix="qqbot", include_bot_id=False),
            session_id=session_id,
            platform_message_id=message_id or None,
            facts=PlatformFacts(mentions_self=is_mention, mentioned_ids=tuple(sorted(mention_openids(data)))),
            raw_event=data,
        ))
    except Exception:
        logger.exception("处理 QQ Bot 事件失败 type=%s", event_type)


def _bot_id(cfg: dict[str, Any], account_id: str) -> str:
    return str(cfg.get("bot_openid") or cfg.get("app_id") or account_id)


def _member_role(user: dict[str, Any]) -> Optional[str]:
    """群里的身份（owner / admin / member）；私聊和频道没有。"""
    role = str(user.get("member_role") or "").lower()
    return role if role in ("owner", "admin", "member") else None


async def _handle_group_event(
    event_type: str, data: dict[str, Any], event_id: Any, account_id: str, client: QQBotClient,
) -> None:
    """群事件：更新机器人在群里的状态，再作为群通知记进群聊天记录。"""
    if event_id and not _remember(event_id, account_id):
        return
    apply_state(event_type, data, client)
    cfg = client.config()
    group = str(data["group_openid"])
    logger.info("QQ Bot 群事件：account=%s type=%s group=%s", account_id, event_type, group)
    # 群里每人一个会话时，群通知没有该归到谁的会话
    if not cfg.get("group_events", True) or not cfg.get("use_group_as_session", True):
        return
    bot_id = _bot_id(cfg, account_id)
    notice = notice_data(event_type, data, client, bot_id)
    if notice is None:
        return
    session_id = f"qqbot:{'' if account_id == 'default' else account_id + ':'}group:{group}"
    union_groups.note(str(data.get("union_group_openid") or ""), session_id)
    source = f"{EVENT_PREFIX}{event_id}" if event_id and event_type in REPLIABLE_EVENTS else ""
    try:
        await pipeline.submit(InboundEvent(
            kind="notice",
            notice_type=notice["kind"],
            conversation=ConversationRef(platform="qqbot", scope="group", id=group, account_id=account_id, self_id=bot_id),
            sender=Sender(id=NOTICE_SENDER_ID, name="群通知"),
            raw_content={"notice": notice},
            raw_text="",
            binding=QQBotBinding({"kind": "group", "id": group}, source, account_id, notice=True),
            session_options=SessionIdOptions(prefix="qqbot", include_bot_id=False),
            session_id=session_id,
            raw_event=data,
        ))
    except Exception:
        logger.exception("处理 QQ Bot 群事件失败 type=%s", event_type)


# 群通知的发送人：平台事实，不算在任何群友头上
NOTICE_SENDER_ID = "notice"


try:
    from app.inbound.dispatch import OrderedDispatcher

    _dispatcher: Optional[OrderedDispatcher] = OrderedDispatcher("QQ Bot")
except ImportError:  # 宿主低于 4.8.43：退回逐个处理
    _dispatcher = None


def _event_key(event_type: str, data: Any, account_id: str) -> str:
    try:
        if event_type in NOTICE_EVENTS:
            return f"{account_id}:group:{data['group_openid']}"
        target, _, _, _ = target_for_event(event_type, data)
        return f"{account_id}:{target['kind']}:{target['id']}"
    except Exception:
        return f"{account_id}:other"


async def dispatch_event(
    event_type: str,
    data: dict[str, Any],
    event_id: Any = None,
    *,
    account_id: str = "default",
    client: QQBotClient | None = None,
) -> None:
    """Hand the event off so the gateway keeps reading (and the webhook ACKs at once).

    Events of one conversation still run in order; a long command in one group
    no longer holds up every other conversation of the account.
    """
    if _dispatcher is None or event_type not in MESSAGE_EVENTS | NOTICE_EVENTS or not isinstance(data, dict):
        await handle_event(event_type, data, event_id, account_id=account_id, client=client)
        return
    _dispatcher.submit(
        _event_key(event_type, data, account_id),
        lambda: handle_event(event_type, data, event_id, account_id=account_id, client=client),
    )

