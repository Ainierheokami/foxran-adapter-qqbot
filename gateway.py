from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection

from app.adapters.qqbot.client import QQBotClient, qqbot_clients
from app.adapters.qqbot.config import qqbot_config
from app.adapters.qqbot.handlers import dispatch_event
from app.logger import setup_logger

logger = setup_logger(__name__)

# 群成员进退群、入群申请；需要在开放平台授权
GROUP_MEMBER_EVENT = 1 << 24
# 网关关闭码：intents 无效 / 没有权限
_INTENT_CLOSE_CODES = {4013, 4014}
# 只有这两种断开能接着恢复会话，其余 4xxx 都要重新鉴权（官方关闭码表）
_RESUMABLE_CLOSE_CODES = {4008, 4009}
HELLO_TIMEOUT_SECONDS = 30.0
MIN_RECONNECT_DELAY = 2.0


class _GatewayConnection(ClientConnection):
    """代理在 TLS 握手完成前就断开时，websockets 会去收尾一个还没建好的连接并抛 AttributeError（到 17.4 仍是这样）。"""

    def connection_lost(self, exc: Exception | None) -> None:
        if hasattr(self, "recv_messages"):
            super().connection_lost(exc)
        else:
            self.set_connection_exc(exc)


def _describe(exc: Exception) -> str:
    """断线原因；网络异常常常没有文字，只写出来是空的，补上类型。"""
    text = str(exc).strip()
    name = type(exc).__name__
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, TimeoutError)):
        return f"{name}: {text or '连接被对方或代理断开'}（检查网络和代理节点）"
    return text or name


class QQBotGateway:
    def __init__(self, account_id: str) -> None:
        self.account_id = account_id
        self.client: QQBotClient = qqbot_clients.get(account_id)
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._session_id: str | None = None
        self._seq: int | None = None
        self.state = "stopped"
        self.last_error = ""
        # 开放平台没授权群成员事件时去掉它再连，直到重新启动网关
        self._member_events_refused = False
        self._identified_with_member_events = False
        self._was_ready = False
        self._ack_pending = False

    def _intents(self, cfg: dict[str, Any]) -> int:
        intents = int(cfg.get("intents") or 0)
        wanted = bool(cfg.get("group_events", True)) and not self._member_events_refused
        self._identified_with_member_events = wanted and not intents & GROUP_MEMBER_EVENT
        return intents | GROUP_MEMBER_EVENT if wanted else intents

    def _refused(self, reason: str) -> None:
        """鉴权被拒：先怀疑额外加的群成员事件没授权，去掉再试；会话也作废，下次重新鉴权。"""
        self._session_id = None
        self._seq = None
        if self._identified_with_member_events:
            self._member_events_refused = True
            logger.warning("QQ Bot 网关拒绝了订阅（%s），去掉群成员事件后重连：account=%s", reason, self.account_id)

    async def start(self) -> None:
        cfg = qqbot_config.get_account(self.account_id)
        if not cfg.get("enabled"):
            self.state = "disabled"
            logger.info("QQ Bot 网关未启动：account=%s 适配器已禁用", self.account_id)
            return
        if cfg.get("transport") not in {"websocket", "both"}:
            self.state = "webhook"
            logger.info("QQ Bot 网关未启动：account=%s transport=%s", self.account_id, cfg.get("transport"))
            return
        if self._task:
            logger.debug("QQ Bot 网关已在运行")
            return
        self._stop.clear()
        self.state = "connecting"
        self._task = asyncio.create_task(self._run(), name=f"qqbot-gateway-{self.account_id}")
        logger.info("QQ Bot 网关启动中：account=%s intents=%s", self.account_id, cfg.get("intents"))

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None
        self.state = "stopped"
        logger.info("QQ Bot 网关已停止：account=%s", self.account_id)

    async def _run(self) -> None:
        delay = MIN_RECONNECT_DELAY
        while not self._stop.is_set():
            self._was_ready = False
            try:
                await self._connect()
                delay = MIN_RECONNECT_DELAY
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self._note_close_code(getattr(getattr(exc, "rcvd", None), "code", None), str(exc))
                if self._was_ready:
                    delay = MIN_RECONNECT_DELAY  # 连上过再断的，不接着上次的等待时间翻倍
                self.state = "retrying"
                self.last_error = _describe(exc)
                logger.warning("QQ Bot 网关连接已断开：account=%s error=%s；%.1f 秒后重试", self.account_id, self.last_error, delay)
            await asyncio.sleep(delay)
            cfg = qqbot_config.get_account(self.account_id)
            delay = min(delay * 2, float(cfg.get("reconnect_max_delay") or 30))

    def _note_close_code(self, code: int | None, reason: str) -> None:
        if code in _INTENT_CLOSE_CODES:
            self._refused(reason)
        elif code is not None and 4000 <= code < 5000 and code not in _RESUMABLE_CLOSE_CODES:
            self._session_id = None
            self._seq = None

    async def _connect(self) -> None:
        self.state = "connecting"
        logger.info("QQ Bot 正在获取 Gateway 地址：account=%s", self.account_id)
        url = await self.client.gateway_url()
        logger.info("QQ Bot 正在连接 Gateway：account=%s url=%s", self.account_id, url)
        async with websockets.connect(url, ping_interval=None, create_connection=_GatewayConnection) as ws:
            self.state = "connected"
            self.last_error = ""
            logger.info("QQ Bot Gateway WebSocket 已连接：account=%s", self.account_id)
            hello = json.loads(await asyncio.wait_for(ws.recv(), HELLO_TIMEOUT_SECONDS))
            interval = float(hello["d"]["heartbeat_interval"]) / 1000
            token = f"QQBot {await self.client.access_token()}"
            cfg = qqbot_config.get_account(self.account_id)
            if self._session_id is not None and self._seq is not None:
                logger.info("QQ Bot 正在恢复 Gateway 会话：seq=%s", self._seq)
                await ws.send(json.dumps({"op": 6, "d": {"token": token, "session_id": self._session_id, "seq": self._seq}}))
            else:
                intents = self._intents(cfg)
                logger.info("QQ Bot 正在鉴权 Gateway：intents=%s", intents)
                await ws.send(json.dumps({"op": 2, "d": {"token": token, "intents": intents, "shard": [0, max(1, int(cfg.get("shards") or 1))], "properties": {"$os": "windows", "$browser": "foxran", "$device": "foxran"}}}))
            self._ack_pending = False
            heartbeat = asyncio.create_task(self._heartbeat(ws, interval))
            try:
                async for raw in ws:
                    payload = json.loads(raw)
                    if payload.get("s") is not None:
                        self._seq = int(payload["s"])
                    if payload.get("op") == 11:
                        self._ack_pending = False
                    if payload.get("t") in ("READY", "RESUMED"):
                        self._was_ready = True
                    if payload.get("t") == "READY":
                        self._session_id = payload.get("d", {}).get("session_id")
                        logger.info("QQ Bot Gateway 鉴权成功，已就绪：account=%s session=%s", self.account_id, self._session_id)
                    elif payload.get("t") == "RESUMED":
                        logger.info("QQ Bot Gateway 会话恢复成功：seq=%s", self._seq)
                    if payload.get("op") == 0:
                        event_type = str(payload.get("t") or "")
                        logger.debug("QQ Bot Gateway 收到事件：type=%s id=%s seq=%s", event_type, payload.get("id"), self._seq)
                        await dispatch_event(event_type, payload.get("d") or {}, payload.get("id"), account_id=self.account_id, client=self.client)
                    if payload.get("op") == 9:
                        if self._session_id is None:
                            self._refused("op 9")
                        else:
                            logger.info("QQ Bot Gateway 会话已失效，重新鉴权")
                            self._session_id = None
                            self._seq = None
                        return
                    if payload.get("op") == 7:
                        logger.info("QQ Bot Gateway 要求重新连接")
                        return
            finally:
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError, websockets.ConnectionClosed):
                    await heartbeat
                if not self._stop.is_set():
                    self.state = "retrying"
                logger.info("QQ Bot Gateway WebSocket 已关闭：account=%s", self.account_id)

    async def _heartbeat(self, ws: Any, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            if self._ack_pending:
                # 上次心跳没有回应：连接多半已经断了，只是本机还不知道；主动断开去重连
                logger.warning("QQ Bot Gateway 心跳没有回应，断开重连：account=%s", self.account_id)
                await ws.close(code=1011)
                return
            self._ack_pending = True
            await ws.send(json.dumps({"op": 1, "d": self._seq}))


class QQBotGatewayManager:
    def __init__(self) -> None:
        self._gateways: dict[str, QQBotGateway] = {}

    async def start(self) -> None:
        accounts = qqbot_config.get_accounts(force_reload=True)
        wanted = {str(account["id"]): account for account in accounts}
        for account_id in list(self._gateways):
            if account_id not in wanted:
                await self._gateways.pop(account_id).stop()
        qqbot_clients.prune(set(wanted))
        for account_id in wanted:
            gateway = self._gateways.setdefault(account_id, QQBotGateway(account_id))
            await gateway.start()

    async def stop(self) -> None:
        for gateway in list(self._gateways.values()):
            await gateway.stop()
        self._gateways.clear()
        qqbot_clients.clear()

    def status(self) -> dict[str, dict[str, str]]:
        return {
            account_id: {"state": gateway.state, "last_error": gateway.last_error}
            for account_id, gateway in self._gateways.items()
        }


qqbot_gateway = QQBotGatewayManager()
