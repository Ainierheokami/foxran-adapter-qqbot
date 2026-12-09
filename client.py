from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from io import BytesIO
import json
import re
import time
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app.logger import setup_logger
from app.adapters.qqbot.config import qqbot_config

logger = setup_logger(__name__)


class QQBotAPIError(RuntimeError):
    pass


_MEDIA_FILE_TYPES = {"image": 1, "video": 2, "voice": 3}
# 本服务上的图片直接把内容传给 QQ（file_data）：让 QQ 回头拉公网地址时，大图经家宽上行
# 十来秒传不完，QQ 报「富媒体文件上传超时」。超过这个大小先压成 JPEG。
_INLINE_IMAGE_MAX_BYTES = 1024 * 1024
_INLINE_IMAGE_MAX_SIDE = 2048
_INLINE_IMAGE_QUALITY = 85
# QQ 富媒体只收 png / jpg / gif，别的格式（表情包常见的 webp）报「富媒体文件格式不支持」
_QQ_IMAGE_FORMATS = {"PNG", "JPEG", "GIF"}
_CONVERT_SUFFIXES = (".webp", ".avif", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".ico")


def _local_fetch_url(url: str) -> str | None:
    """本服务公网地址换成本机地址，读取不绕公网；不是本服务的地址返回 None。"""
    try:
        from app.config.web_api_config import get_internal_base_url, get_public_base_url
        from app.media.cache_store import is_self_hosted_url
    except Exception:
        return None
    if not is_self_hosted_url(url):
        return None
    try:  # 宿主 4.14.1 起：换过域名时旧地址的链接先换成现在的地址
        from app.config.web_api_config import rebase_former_url

        url = rebase_former_url(url)
    except Exception:
        pass
    public = get_public_base_url().rstrip("/")
    if public and url.startswith(public + "/"):
        return get_internal_base_url().rstrip("/") + url[len(public):]
    return url


# 动图不压成 JPEG（会变成静图）：缩小边长重编 GIF，放宽到这个大小。
_INLINE_ANIMATION_MAX_BYTES = 3 * 1024 * 1024
_ANIMATION_SIDES = (512, 400, 320, 240, 180)


def _is_animated(image: Any) -> bool:
    return getattr(image, "n_frames", 1) > 1


def _encode_gif(image: Any, max_side: int | None = None) -> bytes:
    """逐帧重编 GIF，保留每帧时长和透明；max_side 给了就等比缩小。"""
    from PIL import ImageFile

    # 尾巴缺几个字节的 GIF 浏览器照放；Pillow 默认解到最后一帧报错。
    tolerant, ImageFile.LOAD_TRUNCATED_IMAGES = ImageFile.LOAD_TRUNCATED_IMAGES, True
    try:
        return _encode_frames(image, max_side)
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = tolerant


def _encode_frames(image: Any, max_side: int | None) -> bytes:
    from PIL import Image, ImageSequence

    frames, durations = [], []
    default_duration = image.info.get("duration") or 100
    for frame in ImageSequence.Iterator(image):
        durations.append(frame.info.get("duration") or default_duration)
        frame = frame.convert("RGBA")
        if max_side and max(frame.size) > max_side:
            frame.thumbnail((max_side, max_side), Image.LANCZOS)
        frames.append(frame)
    buffer = BytesIO()
    frames[0].save(
        buffer, format="GIF", save_all=True, append_images=frames[1:], duration=durations,
        loop=image.info.get("loop", 0), disposal=2, optimize=True,
    )
    return buffer.getvalue()


def _shrink_animation(content: bytes, image: Any) -> bytes:
    if len(content) <= _INLINE_ANIMATION_MAX_BYTES:
        return content
    smallest = content
    for side in _ANIMATION_SIDES:
        if side >= max(image.size):
            continue
        try:
            smaller = _encode_gif(image, side)
        except Exception:
            # 解不开就原样发：动图总比静图好。
            logger.debug("动图缩小失败，原样发送", exc_info=True)
            return smallest
        if len(smaller) < len(smallest):
            smallest = smaller
        if len(smaller) <= _INLINE_ANIMATION_MAX_BYTES:
            break
    return smallest


def _shrink_image(content: bytes) -> bytes:
    if len(content) <= _INLINE_IMAGE_MAX_BYTES:
        return content
    from PIL import Image

    with Image.open(BytesIO(content)) as image:
        if _is_animated(image):
            return _shrink_animation(content, image)
        image.thumbnail((_INLINE_IMAGE_MAX_SIDE, _INLINE_IMAGE_MAX_SIDE))
        if image.mode in ("RGBA", "LA", "P"):
            image = image.convert("RGBA")
            background = Image.new("RGB", image.size, (255, 255, 255))
            background.paste(image, mask=image.getchannel("A"))
            image = background
        elif image.mode != "RGB":
            image = image.convert("RGB")
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=_INLINE_IMAGE_QUALITY, optimize=True)
    shrunk = buffer.getvalue()
    return shrunk if len(shrunk) < len(content) else content


def _to_supported_image(content: bytes) -> bytes:
    """QQ 不收的图片格式转成 PNG，动图转 GIF；本来就支持的原样返回。"""
    from PIL import Image

    with Image.open(BytesIO(content)) as image:
        if image.format in _QQ_IMAGE_FORMATS:
            return content
        if _is_animated(image):
            try:
                return _encode_gif(image)
            except Exception:
                logger.debug("动图转 GIF 失败，改发第一帧", exc_info=True)
                image.seek(0)
        buffer = BytesIO()
        if image.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            image = image.convert("RGBA")
        image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _needs_conversion(url: str) -> bool:
    return url.split("?", 1)[0].split("#", 1)[0].lower().endswith(_CONVERT_SUFFIXES)


_SILK_RATE = 24000


def _is_silk(content: bytes) -> bool:
    # QQ 的 silk 开头多一个 0x02，标准 silk 直接是 #!SILK_V3
    return content[:10].lstrip(b"\x02").startswith(b"#!SILK_V3")


def _to_silk(content: bytes) -> bytes:
    """QQ 语音只收 silk：任意音频解码成 24kHz 单声道 16 位 PCM，再编码成 QQ 用的 silk。"""
    if _is_silk(content):
        return content
    import os
    import tempfile

    import av
    import pilk

    pcm = bytearray()
    with av.open(BytesIO(content)) as container:
        stream = next(s for s in container.streams if s.type == "audio")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=_SILK_RATE)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                pcm.extend(out.to_ndarray().tobytes())
        for out in resampler.resample(None):
            pcm.extend(out.to_ndarray().tobytes())
    if not pcm:
        raise ValueError("音频里没有可解码的声音")
    with tempfile.TemporaryDirectory() as tmp:
        pcm_path = os.path.join(tmp, "voice.pcm")
        silk_path = os.path.join(tmp, "voice.silk")
        with open(pcm_path, "wb") as handle:
            handle.write(pcm)
        pilk.encode(pcm_path, silk_path, pcm_rate=_SILK_RATE, tencent=True)
        with open(silk_path, "rb") as handle:
            return handle.read()


def _read_local(url: str) -> bytes:
    with urlopen(Request(url), timeout=15) as response:
        return response.read()
_MARKDOWN_MARKERS = re.compile(
    r"(?m)(?:^\s{0,3}(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s+|```)|"
    r"\*\*[^*\n]+\*\*|__[^_\n]+__|`[^`\n]+`|\[[^\]\n]+\]\([^\s)]+\))"
)
_MAX_REPLY_SEQUENCE_KEYS = 4096
# QQ 群聊 / 单聊：一条消息最多被动回复 5 条，第 6 条起报 40034128
PASSIVE_REPLY_LIMIT = 5


def _v2_parts(parts: list[tuple[str, str]]) -> tuple[str, list[tuple[str, str]]]:
    """Text (files as links) and the rich media the v2 API uploads separately.

    Mentions must already be rendered for the target (``render_mentions``); any
    left over are dropped, as in private chats where QQ has no mentions.
    """
    media = [(kind, value) for kind, value in parts if kind in _MEDIA_FILE_TYPES]
    text = "".join(value for kind, value in parts if kind not in _MEDIA_FILE_TYPES and kind != "mention")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, media


def _looks_like_markdown(content: str) -> bool:
    return bool(_MARKDOWN_MARKERS.search(content))


class QQBotClient:
    def __init__(self, account_id: str = "default") -> None:
        self.account_id = account_id
        self._token = ""
        self._expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self._bot_openid = ""
        self._bot_openid_lock = asyncio.Lock()
        self._reply_sequences: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._reply_sequence_lock = asyncio.Lock()

    async def access_token(self) -> str:
        async with self._token_lock:
            if self._token and time.time() < self._expires_at - 60:
                return self._token
            cfg = self.config()
            app_id, secret = str(cfg.get("app_id") or ""), str(cfg.get("app_secret") or "")
            if not app_id or not secret:
                raise QQBotAPIError("qqbot.yml 缺少 app_id 或 app_secret")
            data = await self._request_json(str(cfg["token_url"]), {"appId": app_id, "clientSecret": secret})
            token = str(data.get("access_token") or "")
            if not token:
                raise QQBotAPIError(f"获取 Access Token 失败: {data}")
            self._token = token
            self._expires_at = time.time() + max(60, int(data.get("expires_in") or 7200))
            return token

    async def gateway_url(self) -> str:
        result = await self.request("GET", "/gateway/bot")
        url = result.get("url")
        if not url:
            raise QQBotAPIError(f"网关地址缺失: {result}")
        return str(url)

    async def bot_openid(self) -> str:
        """Return the current bot's OpenID for full-group mention matching."""
        configured = str(self.config().get("bot_openid") or "").strip()
        if configured:
            return configured
        if self._bot_openid:
            return self._bot_openid
        async with self._bot_openid_lock:
            if self._bot_openid:
                return self._bot_openid
            profile = await self.request("GET", "/users/@me")
            value = str(
                profile.get("user_openid")
                or profile.get("openid")
                or profile.get("id")
                or ""
            ).strip()
            if not value:
                raise QQBotAPIError(f"无法从当前机器人资料获取 OpenID: {profile}")
            self._bot_openid = value
            logger.info("QQ Bot 已获取机器人 OpenID，用于全量群消息艾特识别")
            return value

    async def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = self.config()
        token = await self.access_token()
        url = str(cfg["api_base_url"]).rstrip("/") + path
        return await self._request_json(url, payload, method=method, headers={"Authorization": f"QQBot {token}"})

    def config(self, force_reload: bool = False) -> dict[str, Any]:
        cfg = qqbot_config.get_account(self.account_id, force_reload=force_reload)
        if not cfg:
            raise QQBotAPIError(f"QQ Bot 账户不存在: {self.account_id}")
        return cfg

    async def recall_message(self, target: dict[str, str], message_id: str) -> None:
        """Recall a message the bot sent to ``target`` (QQ only lets bots recall their own messages)."""
        kind, target_id = target["kind"], target["id"]
        message_paths = {
            "group": f"/v2/groups/{target_id}/messages/{message_id}",
            "c2c": f"/v2/users/{target_id}/messages/{message_id}",
            "channel": f"/channels/{target_id}/messages/{message_id}",
        }
        if kind not in message_paths:
            raise QQBotAPIError(f"不支持的消息目标类型: {kind}")
        result = await self.request("DELETE", message_paths[kind])
        if result.get("err_code") or result.get("code"):
            raise QQBotAPIError(f"撤回失败 {result.get('err_code') or result.get('code')}: {result.get('message')}")

    async def send_message(self, target: dict[str, str], parts: list[tuple[str, str]], msg_id: str) -> str | None:
        """Send reply ``parts`` (see ``adapter.outgoing_parts``) as a passive reply to ``msg_id``."""
        kind, target_id = target["kind"], target["id"]
        message_paths = {
            "group": f"/v2/groups/{target_id}/messages",
            "c2c": f"/v2/users/{target_id}/messages",
            "channel": f"/channels/{target_id}/messages",
        }
        if kind not in message_paths:
            raise QQBotAPIError(f"不支持的消息目标类型: {kind}")
        # 导入放这里：client.py 不依赖 adapter，测试里也能单独加载
        from app.adapters.qqbot.adapter import render_mentions

        rendered = render_mentions(parts, kind, self._group_mention_style())

        if kind == "channel":
            # Guild channels use the legacy message API rather than v2 rich media.
            channel_content = "".join(value for _kind, value in rendered).strip()
            return self._message_id(await self._send_channel_text(
                message_paths[kind], channel_content, msg_id
            ))

        text, media_items = _v2_parts(rendered)
        # @ 标记只在 Markdown 消息里渲染；纯文本或 Markdown 被拒时改发「@昵称」
        plain_text, _ = _v2_parts(render_mentions(parts, kind, "text"))
        if not media_items:
            sequence = await self._reserve_reply_sequences(message_paths[kind], msg_id, 1)
            return self._message_id(await self._send_v2_text(
                message_paths[kind], text, msg_id, sequence, plain_text=plain_text
            ))

        file_path = (
            f"/v2/groups/{target_id}/files"
            if kind == "group"
            else f"/v2/users/{target_id}/files"
        )
        part_count = len(media_items) + bool(text)
        sequence = await self._reserve_reply_sequences(message_paths[kind], msg_id, part_count)
        platform_id: str | None = None
        if text:
            platform_id = self._message_id(await self._send_v2_text(
                message_paths[kind], text, msg_id, sequence, plain_text=plain_text
            ))
            sequence += 1

        for media_kind, url in media_items:
            uploaded = await self.request("POST", file_path, await self._upload_payload(media_kind, url))
            file_info = uploaded.get("file_info") or (uploaded.get("media") or {}).get("file_info")
            if not file_info:
                raise QQBotAPIError(f"QQ Bot {media_kind} 上传成功但响应缺少 file_info: {uploaded}")
            logger.info("QQ Bot 富媒体上传完成：target=%s type=%s", target_id, media_kind)
            platform_id = self._message_id(await self._send_v2_payload(
                message_paths[kind],
                {
                    "msg_type": 7,
                    "media": {"file_info": file_info},
                    "msg_id": msg_id,
                    "msg_seq": sequence,
                },
            ))
            sequence += 1
        return platform_id

    async def _upload_payload(self, media_kind: str, url: str) -> dict[str, Any]:
        payload: dict[str, Any] = {"file_type": _MEDIA_FILE_TYPES[media_kind], "srv_send_msg": False}
        # 本服务上的图片直接传内容；别处的图片只有 QQ 不收的格式才先下载转换
        source = (_local_fetch_url(url) or (url if _needs_conversion(url) else None)) if media_kind == "image" else None
        if source:
            try:
                content = await asyncio.to_thread(_read_local, source)
                content = await asyncio.to_thread(_to_supported_image, content)
                content = await asyncio.to_thread(_shrink_image, content)
                payload["file_data"] = base64.b64encode(content).decode("ascii")
                return payload
            except Exception as exc:
                logger.warning("QQ Bot 读取图片失败，改让 QQ 拉取地址：%s (%s)", url, exc)
        if media_kind == "voice":
            # QQ 只收 silk 语音：mp3 等先下载转码，内容直接传；转不了（缺 pilk 等）才交地址让 QQ 自己拉
            try:
                content = await asyncio.to_thread(_read_local, _local_fetch_url(url) or url)
                payload["file_data"] = base64.b64encode(await asyncio.to_thread(_to_silk, content)).decode("ascii")
                return payload
            except Exception as exc:
                logger.warning("QQ Bot 语音转 silk 失败，改让 QQ 拉取地址：%s (%s)", url, exc)
        payload["url"] = url
        return payload

    async def reserve_c2c_sequence(self, openid: str, msg_id: str) -> int:
        """One msg_seq for a C2C stream: every frame of the stream shares it."""
        return await self._reserve_reply_sequences(f"/v2/users/{openid}/messages", msg_id, 1)

    async def send_c2c_stream_frame(
        self,
        openid: str,
        *,
        content: str,
        state: int,
        msg_id: str,
        msg_seq: int,
        index: int,
        stream_msg_id: str | None = None,
    ) -> dict[str, Any]:
        """One frame of a C2C stream message (replace mode: ``content`` is the full text so far).

        ``state`` is 1 while generating and 10 for the final frame; ``index``
        starts at 0 and grows by one per frame. Only C2C supports streaming.
        """
        payload: dict[str, Any] = {
            "input_mode": "replace",
            "input_state": state,
            "content_type": "markdown",
            "content_raw": content,
            "event_id": msg_id,
            "msg_id": msg_id,
            "msg_seq": msg_seq,
            "index": index,
        }
        if stream_msg_id:
            payload["stream_msg_id"] = stream_msg_id
        return await self._send_v2_payload(f"/v2/users/{openid}/stream_messages", payload)

    def replies_left(self, target: dict[str, str], msg_id: str) -> int | None:
        """这条触发消息还能被动回复几条；频道消息不按这个数限制，返回 None。"""
        paths = {"group": "/v2/groups/{}/messages", "c2c": "/v2/users/{}/messages"}
        template = paths.get(target.get("kind", ""))
        if template is None:
            return None
        used = self._reply_sequences.get((template.format(target["id"]), msg_id), 1) - 1
        return max(0, PASSIVE_REPLY_LIMIT - used)

    async def _reserve_reply_sequences(self, path: str, msg_id: str, count: int) -> int:
        """Reserve unique msg_seq values across separate replies to one QQ message."""
        key = (path, msg_id)
        async with self._reply_sequence_lock:
            first = self._reply_sequences.pop(key, 1)
            self._reply_sequences[key] = first + count
            while len(self._reply_sequences) > _MAX_REPLY_SEQUENCE_KEYS:
                self._reply_sequences.popitem(last=False)
            return first

    def _markdown_enabled(self) -> bool:
        return bool(self.config().get("markdown_enabled", True))

    def _group_mention_style(self) -> str:
        """群里 @ 的写法：auto 在能发 Markdown 时用 QQ 的 @ 标记，否则（或配置为 text）写「@昵称」。"""
        style = str(self.config().get("group_mention") or "auto")
        return "tag" if style == "auto" and self._markdown_enabled() else "text"

    async def _send_channel_text(self, path: str, text: str, msg_id: str) -> dict[str, Any]:
        if self._markdown_enabled() and _looks_like_markdown(text):
            try:
                return await self.request("POST", path, {
                    "markdown": {"content": text}, "msg_id": msg_id,
                })
            except QQBotAPIError as exc:
                if not self._can_fallback_markdown(exc):
                    raise
                logger.warning("QQ Bot Markdown 被拒绝，降级为纯文本：%s", exc)
        return await self.request("POST", path, {"content": text, "msg_id": msg_id})

    async def _send_v2_text(
        self,
        path: str,
        text: str,
        msg_id: str,
        msg_seq: int,
        plain_text: str | None = None,
    ) -> dict[str, Any]:
        """``plain_text`` 是同一条消息不带 @ 标记的写法；两者不同说明有 @，必须走 Markdown 才能渲染。"""
        plain_text = text if plain_text is None else plain_text
        has_mention_tag = plain_text != text
        if self._markdown_enabled() and (has_mention_tag or _looks_like_markdown(text)):
            try:
                return await self._send_v2_payload(path, {
                    "msg_type": 2,
                    "markdown": {"content": text},
                    "msg_id": msg_id,
                    "msg_seq": msg_seq,
                })
            except QQBotAPIError as exc:
                if not self._can_fallback_markdown(exc):
                    raise
                logger.warning("QQ Bot Markdown 被拒绝，降级为纯文本：%s", exc)
        return await self._send_v2_payload(path, {
            "content": plain_text,
            "msg_type": 0,
            "msg_id": msg_id,
            "msg_seq": msg_seq,
        })

    @staticmethod
    def _can_fallback_markdown(exc: QQBotAPIError) -> bool:
        detail = str(exc)
        return "HTTP 400" in detail or detail.startswith("发送失败 ")

    async def _send_v2_payload(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = await self.request("POST", path, payload)
        if result.get("err_code"):
            raise QQBotAPIError(f"发送失败 {result.get('err_code')}: {result.get('message')} trace={result.get('trace_id')}")
        return result

    @staticmethod
    def _message_id(result: dict[str, Any]) -> str | None:
        return str(result.get("id")) if result.get("id") else None

    async def _request_json(self, url: str, payload: dict[str, Any] | None = None, *, method: str = "POST", headers: dict[str, str] | None = None) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
        request = Request(url, data=body, method=method, headers={"Content-Type": "application/json", **(headers or {})})
        def execute() -> dict[str, Any]:
            try:
                with urlopen(request, timeout=15) as response:
                    return json.loads(response.read().decode() or "{}")
            except HTTPError as exc:
                detail = exc.read().decode(errors="replace").strip()
                raise QQBotAPIError(
                    f"QQ Bot HTTP {method} {url} 失败: HTTP {exc.code} {exc.reason}; "
                    f"response={detail[:1000] or '<empty>'}"
                ) from exc
            except Exception as exc:
                raise QQBotAPIError(f"QQ Bot HTTP {method} {url} 失败: {exc}") from exc
        return await asyncio.to_thread(execute)


class QQBotClientManager:
    def __init__(self) -> None:
        self._clients: dict[str, QQBotClient] = {}

    def get(self, account_id: str = "default") -> QQBotClient:
        account_id = str(account_id or "default")
        return self._clients.setdefault(account_id, QQBotClient(account_id))

    def prune(self, account_ids: set[str]) -> None:
        for account_id in list(self._clients):
            if account_id not in account_ids:
                self._clients.pop(account_id, None)

    def clear(self) -> None:
        self._clients.clear()


qqbot_clients = QQBotClientManager()
