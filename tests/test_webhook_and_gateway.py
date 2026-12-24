"""webhook 验签名；网关断线后怎么恢复；ID 不能拼出别的接口路径。"""
import asyncio
import json
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.adapters.qqbot import gateway, handlers, routes, tools
from app.adapters.qqbot.client import QQBotClient

SECRET = "naOC0ocQE3shWLAfffVLB1rhYPG7"
EVENT = {"op": 0, "id": "E1", "t": "C2C_MESSAGE_CREATE", "d": {"id": "M", "author": {"user_openid": "U"}}}


@pytest.fixture
def webhook(monkeypatch):
    got = []

    async def dispatch(event_type, data, event_id, **_):
        got.append((event_type, event_id))

    config = {"id": "default", "enabled": True, "transport": "webhook", "app_id": "1", "app_secret": SECRET}
    monkeypatch.setattr(routes.qqbot_config, "get_account", lambda *_a, **_k: config)
    monkeypatch.setattr(routes, "dispatch_event", dispatch)
    app = FastAPI()
    app.include_router(routes.router)
    http = TestClient(app)

    def post(payload, *, sign=True, at=None, tamper=False):
        body = json.dumps(payload).encode()
        stamp = str(int(at or time.time()))
        headers = {}
        if sign:
            headers = {"X-Signature-Timestamp": stamp, "X-Signature-Ed25519": routes.validation_signature(SECRET, stamp, body.decode())}
        return http.post("/qqbot/webhook", content=body + b" " if tamper else body, headers=headers)

    return SimpleNamespace(post=post, got=got, config=config)


def test_only_signed_fresh_events_are_accepted(webhook):
    assert webhook.post(EVENT, sign=False).status_code == 401
    assert webhook.post(EVENT, tamper=True).status_code == 401
    assert webhook.post(EVENT, at=time.time() - 3600).status_code == 401
    assert webhook.got == []
    assert webhook.post(EVENT).json() == {"op": 12, "d": {}}
    assert webhook.got == [("C2C_MESSAGE_CREATE", "E1")]


def test_missing_secret_accepts_nothing(webhook):
    webhook.config["app_secret"] = ""
    assert webhook.post(EVENT).status_code == 401


def test_official_signature_example(monkeypatch):
    """官方「回调地址验证」示例：签的是时间戳接内容，验签用的是同一把钥匙和同一种拼法。"""
    secret, stamp, content = "DG5g3B4j9X2KOErG", "1725442341", "Arq0D5A61EgUu4OxUvOp"
    signature = (
        "87befc99c42c651b3aac0278e71ada338433ae26fcb24307bdc5ad38c1adc2d0"
        "1bcfcadc0842edac85e85205028a1132afe09280305f13aa6909ffc2d652c706"
    )
    assert routes.validation_signature(secret, stamp, content) == signature
    monkeypatch.setattr(routes.time, "time", lambda: 1725442341)
    assert routes.signature_valid(secret, stamp, content.encode(), signature)
    assert not routes.signature_valid(secret, stamp, content.encode(), "zz")
    assert not routes.signature_valid(secret, "", content.encode(), signature)


def test_callback_validation_is_not_a_signing_oracle(webhook):
    asked = {"op": 13, "d": {"plain_token": "Arq0D5A61EgUu4OxUvOp", "event_ts": "1725442341"}}
    assert webhook.post(asked, sign=False).json()["signature"] == routes.validation_signature(SECRET, "1725442341", "Arq0D5A61EgUu4OxUvOp")
    asked["d"]["plain_token"] = json.dumps(EVENT)
    assert webhook.post(asked, sign=False).status_code == 400


def test_oversized_body_is_refused(webhook):
    assert webhook.post({"op": 0, "d": {"x": "a" * (routes.MAX_WEBHOOK_BYTES + 1)}}).status_code == 413


@pytest.mark.parametrize("code, kept", [(4009, True), (4008, True), (4006, False), (4007, False), (4900, False), (1006, True), (None, True)])
def test_session_is_kept_only_when_qq_allows_resuming(code, kept):
    link = gateway.QQBotGateway("default")
    link._session_id, link._seq = "S", 7
    link._note_close_code(code, "closed")
    assert (link._session_id is not None) is kept


@pytest.mark.asyncio
async def test_heartbeat_without_ack_drops_the_connection():
    sent, closed = [], []

    class Socket:
        async def send(self, raw):
            sent.append(json.loads(raw)["op"])

        async def close(self, code):
            closed.append(code)

    link = gateway.QQBotGateway("default")
    await asyncio.wait_for(link._heartbeat(Socket(), 0.01), 2)
    assert sent == [1] and closed == [1011]


@pytest.mark.asyncio
async def test_reconnect_delay_restarts_after_a_good_connection(monkeypatch):
    link = gateway.QQBotGateway("default")
    ready = iter([False, False, True, False])
    delays = []

    async def connect():
        link._was_ready = next(ready)
        raise ConnectionError("断了")

    async def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 4:
            link._stop.set()

    monkeypatch.setattr(link, "_connect", connect)
    monkeypatch.setattr(gateway.asyncio, "sleep", sleep)
    monkeypatch.setattr(gateway.qqbot_config, "get_account", lambda *_a, **_k: {"reconnect_max_delay": 30})
    await link._run()
    assert delays == [2, 4, 2, 4]


@pytest.mark.asyncio
async def test_ids_cannot_reach_other_paths():
    called = []

    class Client(QQBotClient):
        async def api(self, *args, **_):
            called.append(args)
            return {}

    group = {"kind": "group", "id": "G"}
    bad = "../../OTHER/members/U"
    assert not (await tools.GroupManageTool().run(Client(), group, None, action="approve_join", user_ids=[bad], reason="x")).success
    assert not (await tools.GroupInfoTool().run(Client(), group, None, what="member", user_id=bad)).success
    assert called == []


@pytest.mark.asyncio
async def test_unknown_group_switch_is_looked_up_in_the_background(monkeypatch):
    asked = []

    class Client(QQBotClient):
        async def request(self, method, path, payload=None):
            asked.append(path)
            return {"allow_proactive_msg": True}

    client = Client()
    monkeypatch.setattr(handlers.qqbot_clients, "get", lambda *_: client)
    port = handlers.QQBotOutboundPort()
    assert not port.can_send_unprompted("qqbot:group:G", 7200)
    assert not port.can_send_unprompted("qqbot:group:G", 7200)
    await asyncio.sleep(0.01)
    assert port.can_send_unprompted("qqbot:group:G", 7200) and asked == ["/v2/groups/G/bot_state"]


async def test_connection_dropped_before_handshake_is_quiet_and_explained():
    """代理接受了连接、握手前就断开：不冒库里的 AttributeError，日志说得出原因。

    库里的错只在 Python 3.11+ 出现，低版本上这条只检查原因文字。
    """
    import asyncio

    import pytest
    import websockets
    from app.adapters.qqbot import gateway

    async def drop(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await reader.read(65536)
        writer.close()

    leaked = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, context: leaked.append(context))
    server = await asyncio.start_server(drop, "127.0.0.1", 0)
    proxy = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        with pytest.raises(OSError) as caught:
            async with websockets.connect(
                "wss://gateway.example/ws", proxy=proxy, create_connection=gateway._GatewayConnection
            ):
                pass
        await asyncio.sleep(0.05)
    finally:
        server.close()
    assert not leaked
    assert type(caught.value).__name__ in gateway._describe(caught.value)
    assert gateway._describe(ConnectionResetError()).startswith("ConnectionResetError")
