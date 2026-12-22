"""回复发到哪、回的是哪条：触发消息、事件，还是不带来源的主动消息。"""

from __future__ import annotations

import time
from typing import Any

from app.adapters.qqbot.client import PASSIVE_REPLY_SECONDS, QQBotClient

# 频道的被动回复窗口仍是 5 分钟
CHANNEL_REPLY_SECONDS = 240


def target_from_session_id(session_id: str) -> dict[str, str] | None:
    """``qqbot:[账户:]group:<openid>`` → 目标；重启后还没收到消息的会话靠它找回目标。"""
    parts = str(session_id or "").split(":")
    if parts[0] != "qqbot" or len(parts) < 3 or parts[-2] not in ("group", "c2c", "channel"):
        return None
    return {"kind": parts[-2], "id": parts[-1]}


def account_from_session_id(session_id: str) -> str:
    parts = str(session_id or "").split(":")
    return parts[1] if len(parts) == 4 else "default"


def session_target(session: Any) -> dict[str, str] | None:
    target = (getattr(session, "platform_state", None) or {}).get("qqbot_target")
    if isinstance(target, dict):
        return target
    found = target_from_session_id(getattr(session, "session_id", ""))
    conversation = getattr(session, "conversation", None)
    if found and found["kind"] == "group" and conversation is not None and conversation.id != found["id"]:
        # 群里每人一个会话时，会话 ID 里是人不是群
        return {"kind": "group", "id": conversation.id}
    # 频道会话 ID 里是频道服务器，不是子频道，认不出发到哪
    return found if found and found["kind"] != "channel" else None


def latest_inbound(session: Any) -> tuple[str, float]:
    """聊天记录里最后一条平台消息：(消息 ID, 时间)；重启后被动回复靠它。"""
    for message in reversed(list(getattr(session, "history", None) or [])):
        if getattr(message, "role", "") == "user" and getattr(message, "platform_message_id", None):
            return str(message.platform_message_id), float(getattr(message, "timestamp", 0) or 0)
    return "", 0.0


def reply_source(session: Any, client: QQBotClient, target: dict[str, str]) -> str:
    """这次发送带的来源 ID；返回空串表示按主动消息发。

    窗口过了、或回复名额用完而群里允许主动消息时，改发主动消息；能不能发由 QQ 判断。
    """
    state = getattr(session, "platform_state", None) or {}
    msg_id, at = str(state.get("qqbot_msg_id") or ""), state.get("qqbot_msg_at")
    if not msg_id:
        msg_id, at = latest_inbound(session)
    if not msg_id or target["kind"] == "channel":
        return msg_id
    if at is not None and time.time() - float(at) > PASSIVE_REPLY_SECONDS:
        return ""
    if client.replies_left(target, msg_id) == 0 and proactive_allowed(client, target):
        return ""
    return msg_id


def proactive_allowed(client: QQBotClient, target: dict[str, str]) -> bool | None:
    """群里允不允许机器人主动发消息；不知道返回 None。"""
    if target["kind"] != "group":
        return None
    return client.cached_bot_state(target["id"]).get("allow_proactive_msg")
