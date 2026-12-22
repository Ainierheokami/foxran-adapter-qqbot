"""群事件 → 宿主的群通知（notice 消息段），并更新机器人在群里的状态。"""

from __future__ import annotations

from typing import Any

from app.adapters.qqbot.client import QQBotClient

PERMISSION_LABELS = {
    "remove_member": "移除群成员", "recall_others_message": "撤回别人的消息", "at_all_members": "@全体成员",
}
RECV_SCOPE_LABELS = {"all": "群里所有消息", "only_mention": "只有 @ 你的消息", "mention_and_context": "@ 你的消息和它的上下文"}
NOTICE_EVENTS = {
    "GROUP_MEMBER_ADD", "GROUP_MEMBER_REMOVE", "GROUP_JOIN_REQUEST", "GROUP_MEMBER_ROLE_CHANGE",
    "GROUP_BOT_PERMISSION_CHANGE", "GROUP_BOT_PROACTIVE_MSG_CHANGE", "GROUP_BOT_RECV_SCOPE_CHANGE",
    "GROUP_ADD_ROBOT", "GROUP_DEL_ROBOT",
}
# 事件 ID 能当被动回复来源的群事件
REPLIABLE_EVENTS = {"GROUP_ADD_ROBOT", "GROUP_BOT_RECV_SCOPE_CHANGE"}


def apply_state(event_type: str, data: dict[str, Any], client: QQBotClient) -> None:
    """事件里说清楚了的状态直接记下，不等缓存过期。"""
    group = str(data.get("group_openid") or "")
    if event_type == "GROUP_MEMBER_ROLE_CHANGE" and _is_bot(data, client):
        client.update_bot_state(
            group, member_role=data.get("member_role"), admin_permissions=data.get("admin_permissions") or [],
        )
    elif event_type == "GROUP_BOT_PERMISSION_CHANGE":
        client.update_bot_permissions(group, _changes(data))
    elif event_type == "GROUP_BOT_PROACTIVE_MSG_CHANGE":
        client.update_bot_state(group, allow_proactive_msg=bool(data.get("allow_proactive_msg")))
    elif event_type == "GROUP_BOT_RECV_SCOPE_CHANGE":
        client.update_bot_state(group, recv_msg_setting=data.get("recv_msg_setting"))
    elif event_type in ("GROUP_ADD_ROBOT", "GROUP_DEL_ROBOT"):
        client.forget_bot_state(group)
    elif event_type == "GROUP_JOIN_REQUEST" and data.get("join_request_id"):
        client.remember_join_request(group, str(data.get("member_openid") or ""), str(data["join_request_id"]))


def notice_data(event_type: str, data: dict[str, Any], client: QQBotClient, bot_id: str) -> dict[str, Any] | None:
    """notice 段的数据；宿主还没有 ``detail`` 字段（低于 4.15.42）时，只给它认识的那几种。"""
    detailed = _host_supports_detail()
    if detailed is None:
        return None
    member = _text(data, "member_openid")
    operator = _text(data, "op_member_openid")
    notice: dict[str, Any]
    if event_type == "GROUP_MEMBER_ADD":
        notice = {"kind": "group_increase", "user_id": member}
    elif event_type == "GROUP_MEMBER_REMOVE":
        notice = {"kind": "group_decrease", "user_id": member}
    elif event_type == "GROUP_ADD_ROBOT":
        notice = {"kind": "group_increase", "sub_type": "invite", "user_id": bot_id, "operator_id": operator}
    elif event_type == "GROUP_DEL_ROBOT":
        notice = {"kind": "group_decrease", "sub_type": "kick_me", "user_id": bot_id, "operator_id": operator}
    elif event_type == "GROUP_MEMBER_ROLE_CHANGE":
        role = str(data.get("member_role") or "")
        notice = {
            "kind": "group_admin", "sub_type": {"admin": "set", "owner": "owner"}.get(role, "unset"),
            "user_id": bot_id if _is_bot(data, client) else member, "operator_id": operator,
        }
    elif not detailed:
        return None
    elif event_type == "GROUP_JOIN_REQUEST":
        notice = {
            "kind": "group_request", "sub_type": "approved" if data.get("auto_approved") else "",
            "user_id": member, "user_name": _text(data, "username"), "operator_id": _text(data, "invited_by"),
            "detail": _verify_text(data.get("verify_info")),
        }
    else:
        notice = {"kind": "bot_setting", "user_id": bot_id, "operator_id": operator, "detail": _setting_text(event_type, data)}
    return {key: value for key, value in notice.items() if value not in (None, "")}


def _setting_text(event_type: str, data: dict[str, Any]) -> str:
    if event_type == "GROUP_BOT_PROACTIVE_MSG_CHANGE":
        return "允许你主动发消息了" if data.get("allow_proactive_msg") else "不让你主动发消息了，只能回复别人"
    if event_type == "GROUP_BOT_RECV_SCOPE_CHANGE":
        scope = str(data.get("recv_msg_setting") or "")
        return f"改了你能收到的消息：{RECV_SCOPE_LABELS.get(scope, scope)}"
    return "，".join(
        f"{'给了' if enabled else '收回了'}你「{PERMISSION_LABELS.get(name, name)}」的权限"
        for name, enabled in _changes(data).items()
    )


def _verify_text(info: Any) -> str:
    if not isinstance(info, dict):
        return ""
    answers = [
        f"{item.get('question')} 答：{item.get('answer')}"
        for item in info.get("review_qa_list") or [] if isinstance(item, dict)
    ]
    return "；".join(answers) or str(info.get("verify_message") or "")


def _changes(data: dict[str, Any]) -> dict[str, bool]:
    return {
        str(item.get("permission")): bool(item.get("enabled"))
        for item in data.get("changes") or [] if isinstance(item, dict)
    }


def _is_bot(data: dict[str, Any], client: QQBotClient) -> bool:
    """被改身份的是不是机器人自己：带权限快照的一定是，否则比对已知的机器人 openid。"""
    member = str(data.get("member_openid") or "")
    known = {
        str(client.cached_bot_state(str(data.get("group_openid") or "")).get("member_openid") or ""),
        str(client.config().get("bot_openid") or ""),
    } - {""}
    return bool(data.get("admin_permissions")) or member in known


def _text(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    return str(value) if value not in (None, "") else None


def _host_supports_detail() -> bool | None:
    try:
        from app.message import Notice  # 宿主 4.15.4 起
    except ImportError:
        return None
    return "detail" in Notice.model_fields
