from __future__ import annotations

import base64
import json
import mimetypes
import re
from collections import OrderedDict
from typing import Any

from app.adapters.base.adapter import BasePlatformAdapter
from app.logger import setup_logger
from app.message import (
    ExtensionSegment,
    Face,
    File,
    Image,
    MediaRef,
    Mention,
    MessageChain,
    Reply,
    Segment,
    Text,
    Unknown,
    Video,
    Voice,
    segment_registry,
)

logger = setup_logger(__name__)

# QQ rich media the v2 API can upload; anything else is sent as text.
MEDIA_KINDS = {Image: "image", Video: "video", Voice: "voice"}

# 消息里的 @：频道和全量群消息写 <@openid>（频道也有 <@!id>），群消息的新写法是
# <qqbot-at-user id="openid" />；@全体是 <qqbot-at-everyone />。
# 出站时这个标记只在 Markdown 消息里渲染，纯文本里会原样显示（见 client._send_v2_text）。
MENTION_PATTERN = re.compile(
    r"<@!?(?P<legacy>[^>\s]+)>"
    r"|<qqbot-at-user\s+id=\"(?P<user>[^\"]+)\"\s*/?>"
    r"|(?P<everyone><qqbot-at-everyone\s*/?>)"
)


# QQ 小黄脸：<faceType=1,faceId="13",ext="base64">，ext 解出来是 {"text":"[呲牙]"}
FACE_PATTERN = re.compile(r'<faceType=\d+,faceId="(?P<face_id>[^"]*)"(?:,ext="(?P<ext>[^"]*)")?\s*/?>')
_INBOUND_MARKUP = re.compile(f"{MENTION_PATTERN.pattern}|{FACE_PATTERN.pattern}")
# 附件在正文里的占位：<attachmentType="image/jpeg",attachmentIndex=0,description="base64">，
# description 解出来是 {"text":"[图片]"}；附件本身在 attachments 里，按序号对应。
ATTACHMENT_PATTERN = re.compile(r'<attachmentType="[^"]*",attachmentIndex=(?P<index>\d+)(?:,[^>]*)?\s*/?>')


def mention_target(match: re.Match) -> str:
    return Mention.ALL if match.group("everyone") else (match.group("legacy") or match.group("user"))


def face_text(ext: str | None) -> str | None:
    try:
        text = json.loads(base64.b64decode(ext or "", validate=True)).get("text")
    except (ValueError, AttributeError):
        return None
    name = str(text or "").strip("[]")
    return name or None


def split_mentions(content: str, names: dict[str, str] | None = None) -> list[Segment | str]:
    """Inbound text with QQ's mention and face markup turned into ``Mention`` / ``Face`` segments."""
    names = names or {}
    pieces: list[Segment | str] = []
    position = 0
    for match in _INBOUND_MARKUP.finditer(content):
        if match.start() > position:
            pieces.append(content[position:match.start()])
        if match.group("face_id") is not None:
            pieces.append(Face(id=match.group("face_id"), text=face_text(match.group("ext"))))
        else:
            target = mention_target(match)
            pieces.append(Mention(target=target, name=names.get(target)))
        position = match.end()
    if position < len(content):
        pieces.append(content[position:])
    return pieces


# openid -> 昵称：群事件只带 openid，昵称来自 @ 列表和发言人，出站 @ 时用来写「@昵称」
_KNOWN_NAMES: OrderedDict[str, str] = OrderedDict()
_MAX_KNOWN_NAMES = 4096


def remember_name(openid: str, name: str | None) -> None:
    openid, name = str(openid or ""), str(name or "").strip()
    if not openid or not name:
        return
    _KNOWN_NAMES.pop(openid, None)
    _KNOWN_NAMES[openid] = name
    while len(_KNOWN_NAMES) > _MAX_KNOWN_NAMES:
        _KNOWN_NAMES.popitem(last=False)


def short_name(openid: str) -> str:
    """没有昵称时的称呼：三十多位的 openid 取末四位，和历史里显示的发言人一致。"""
    return f"QQ用户{openid[-4:].upper()}" if len(openid) > 12 else openid


def known_name(openid: str) -> str:
    return _KNOWN_NAMES.get(openid) or short_name(openid)


def mention_names(platform_data: dict) -> dict[str, str]:
    """被 @ 的人的昵称（QQ 给了才有）：openid -> 昵称。"""
    names: dict[str, str] = {}
    for item in platform_data.get("mentions") or []:
        if not isinstance(item, dict):
            continue
        openid = item.get("member_openid") or item.get("user_openid") or item.get("openid") or item.get("id")
        name = item.get("member_nickname") or item.get("nickname") or item.get("username") or item.get("member_name")
        if openid and name:
            names[str(openid)] = str(name)
            remember_name(str(openid), str(name))
    return names


def render_mention(target: str, kind: str, group_style: str = "text", everyone: bool = False) -> str:
    """How a ``("mention", openid)`` part is written for a target kind; private chats have no mentions.

    群里的 ``<qqbot-at-user id="…" />`` 只在 Markdown 消息（msg_type 2）里渲染成 @，
    纯文本消息里会原样显示，所以发纯文本时用 ``group_style="text"`` 写「@昵称」。
    """
    if target == Mention.ALL:
        # 真的 @全体 要群主授权、每群每天一次（client.can_mention_everyone），不行就只写成文字
        if everyone and kind == "group":
            return "<qqbot-at-everyone />"
        return "@全体成员" if kind != "c2c" else ""
    if kind == "group":
        if group_style == "tag":
            return f'<qqbot-at-user id="{target}" />'
        return f"@{known_name(target)}"
    if kind == "channel":
        return f"<@{target}>"
    return ""


def render_mentions(
    parts: list[tuple[str, str]], kind: str, group_style: str = "text", *, everyone: bool = False,
) -> list[tuple[str, str]]:
    rendered: list[tuple[str, str]] = []
    for index, (part, value) in enumerate(parts):
        if part != "mention":
            rendered.append((part, value))
            continue
        text = render_mention(value, kind, group_style, everyone)
        following = parts[index + 1][1] if index + 1 < len(parts) else ""
        # 文字 @ 和后面的话之间留个空格，不然「@阿霜你好」昵称和正文粘在一起
        if text.startswith("@") and following and not following[:1].isspace():
            text += " "
        rendered.append(("text", text))
    return rendered


def public_url(media: MediaRef) -> str | None:
    """A URL QQ can fetch: media without one cannot be uploaded and is sent as text."""
    for value in (media.url, media.file):
        if value and value.startswith(("http://", "https://")):
            return value
    return None


def outgoing_parts(segments: MessageChain) -> list[tuple[str, str]]:
    """Reply segments as QQ parts: ``("text", s)``, ``("link", url)``, ``("mention", openid)`` or ``(<media kind>, url)``."""
    parts: list[tuple[str, str]] = []
    for seg in segments:
        if isinstance(seg, ExtensionSegment):
            parts.extend(outgoing_parts(MessageChain(segment_registry.fallback(seg))))
        elif isinstance(seg, Text):
            parts.append(("text", seg.text))
        elif isinstance(seg, Reply):
            continue  # QQ replies are always passive replies to the triggering message
        elif isinstance(seg, Mention):
            remember_name(seg.target, seg.name)
            parts.append(("mention", seg.target))
        elif type(seg) in MEDIA_KINDS:
            url = public_url(seg.media)
            parts.append((MEDIA_KINDS[type(seg)], url) if url else ("text", seg.summary()))
        elif isinstance(seg, File):
            url = public_url(seg.media)
            parts.append(("link", url) if url else ("text", seg.summary()))
        elif isinstance(seg, Unknown):
            parts.append(("text", seg.fallback_text))
        else:
            parts.append(("text", seg.summary()))
    return parts


def _attachment_kind(attachment: dict) -> str:
    """image / video / voice / file，按 content_type 判断，缺失时按文件名猜。"""
    content_type = str(attachment.get("content_type") or "").split(";", 1)[0].strip().lower()
    if not content_type:
        from urllib.parse import urlparse

        url = str(attachment.get("url") or attachment.get("proxy_url") or "")
        for candidate in (str(attachment.get("filename") or ""), urlparse(url).path):
            content_type = mimetypes.guess_type(candidate)[0] or ""
            if content_type:
                break
    if content_type.startswith("image/"):
        return "image"
    if content_type.startswith("video/"):
        return "video"
    # QQ 语音附件的 content_type 就是 "voice"
    if content_type == "voice" or content_type.startswith("audio/"):
        return "voice"
    return "file"


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def attachment_segment(attachment: dict) -> Segment | None:
    url = attachment.get("url") or attachment.get("proxy_url")
    if not url:
        return None
    media = MediaRef(url=str(url))
    kind = _attachment_kind(attachment)
    if kind == "image":
        return Image(media=media, summary=attachment.get("filename"))
    if kind == "video":
        return Video(media=media)
    if kind == "voice":
        return Voice(media=media)
    return File(media=media, name=attachment.get("filename"), size=_int_or_none(attachment.get("size")))


def parts_as_text(parts: list[tuple[str, str]]) -> str:
    """Plain text with media inlined as URLs and mentions as ``@openid`` (for logs and history)."""
    return "".join(f"@{value}" if kind == "mention" else value for kind, value in parts).strip()


class QQBotAdapter(BasePlatformAdapter):
    """Convert QQ OpenAPI messages to Foxran's portable message segments."""

    # Foxran streams reply drafts to the outbound port; it renders them as C2C
    # stream messages (groups and channels still get whole messages).
    supports_streaming_output = True

    def __init__(self) -> None:
        super().__init__()
        self._register_platform_tools()

    @staticmethod
    def _register_platform_tools() -> None:
        try:
            from app.adapters.qqbot.tools import TOOL_CLASSES
            from app.tools.registry import tool_registry

            for tool_class in TOOL_CLASSES:
                tool_registry.register_tool_class(tool_class)
        except Exception as exc:
            logger.warning("QQ Bot 专属工具注册失败: %s", exc)

    def get_platform_tools(self, session_ctx: Any) -> list[str]:
        """群管理只在机器人是群管理员（或查不到身份）时给；频道没有这些接口。"""
        from app.adapters.qqbot.client import qqbot_clients
        from app.adapters.qqbot.routing import session_target

        target = session_target(session_ctx) or {}
        if target.get("kind") == "c2c":
            return ["qq_send_card", "qq_suggest_replies"]
        if target.get("kind") != "group":
            return []
        names = ["qq_group_info", "qq_send_card", "qq_private_reply"]
        account_id = getattr(getattr(session_ctx, "conversation", None), "account_id", "default")
        role = qqbot_clients.get(account_id).cached_bot_state(target["id"]).get("member_role")
        if role != "member":
            names.append("qq_group_manage")
        return names

    def from_platform_format(self, platform_data: Any) -> MessageChain:
        if isinstance(platform_data, dict) and isinstance(platform_data.get("notice"), dict):
            from app.message import Notice

            return MessageChain([Notice(**platform_data["notice"])])
        if isinstance(platform_data, dict):
            content = str(platform_data.get("content") or "")
            attachments = platform_data.get("attachments") or []
        else:
            content, attachments = str(platform_data or ""), []
        names = mention_names(platform_data) if isinstance(platform_data, dict) else {}
        segments = [
            attachment_segment(item) if isinstance(item, dict) else None
            for item in attachments
        ]
        placed: set[int] = set()
        pieces: list[Segment | str] = []
        for piece in split_mentions(content, names) if content else []:
            if not isinstance(piece, str):
                pieces.append(piece)
                continue
            position = 0
            for match in ATTACHMENT_PATTERN.finditer(piece):
                pieces.append(piece[position:match.start()])
                index = int(match.group("index"))
                if index < len(segments) and segments[index] is not None and index not in placed:
                    pieces.append(segments[index])
                    placed.add(index)
                position = match.end()
            pieces.append(piece[position:])
        result = MessageChain([piece for piece in pieces if not isinstance(piece, str) or piece])
        for index, segment in enumerate(segments):
            if segment is not None and index not in placed:
                result.append(segment)
        return result

    def to_platform_format(self, internal_data: Any) -> str:
        if isinstance(internal_data, Segment):
            internal_data = MessageChain([internal_data])
        if isinstance(internal_data, MessageChain):
            return parts_as_text(outgoing_parts(internal_data))
        return str(internal_data or "")

    def get_platform_prompts(self, session_ctx: Any) -> str:
        return (
            "当前通过 QQ 机器人开放平台回复。支持 Markdown；每条触发消息能回的条数有限（群聊一般 5 条，私聊 4 条，超出的发不出去），要说的多就合成几条、别拆成很多短句；支持通过 URL 发送图片、MP4 视频和 SILK 语音，普通文件会降级为链接。"
            "群里要 @ 某人时写 [at,id=对方的 id]（就是消息里的长 ID）；真有要通知所有人的事才写 [at,id=all]，每群每天只能一次，没有权限时只显示成文字。私聊里不用 @。"
        )
