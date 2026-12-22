"""1.9.0：回复额度和窗口、群身份、群事件、@全体、撤回别人、专属工具、自动建议。"""

import io
import time
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from app.adapters.qqbot import events, gateway, handlers, routing, streaming, tools
from app.adapters.qqbot.adapter import QQBotAdapter
from app.adapters.qqbot.client import QQBotAPIError, QQBotClient
from app.inbound import ConversationRef
from app.outbound import OutboundMessage, RecallRefused

ADMIN = {
    "member_openid": "BOT", "member_role": "admin", "allow_proactive_msg": True,
    "admin_permissions": [
        {"permission": "remove_member", "group_authorized": True},
        {"permission": "recall_others_message", "group_authorized": True},
        {"permission": "at_all_members", "group_authorized": True},
    ],
}


class Client(QQBotClient):
    def __init__(self, state=None, **config):
        super().__init__("default")
        self.calls, self.state, self.errors = [], state, {}
        self.cfg = {"markdown_enabled": True, "app_id": "APP", **config}

    def config(self, force_reload=False):
        return self.cfg

    async def request(self, method, path, payload=None):
        if path.endswith("/bot_state"):
            if self.state is None:
                raise QQBotAPIError("没开通", 11253)
            return self.state
        self.calls.append((method, path, payload))
        for part, error in self.errors.items():
            if part in path:
                raise error
        return {"id": f"P{len(self.calls)}"}


@pytest.fixture
def use(monkeypatch):
    def install(client):
        monkeypatch.setattr(handlers.qqbot_clients, "get", lambda account_id="default": client)
        return client
    return install


def session(kind="group", target="G", msg_id="M", age=0.0, **extra):
    return SimpleNamespace(
        session_id=f"qqbot:{kind}:{target}", history=[],
        conversation=ConversationRef(platform="qqbot", scope="group" if kind == "group" else "private", id=target, account_id="default"),
        platform_state={"qqbot_target": {"kind": kind, "id": target}, "qqbot_msg_id": msg_id, "qqbot_msg_at": time.time() - age},
        **extra,
    )


async def say(ctx, text="嗨", parts=None):
    message = OutboundMessage(text=text, payload=parts or [("text", text)])
    return await handlers.QQBotOutboundPort().deliver(ctx, ctx.conversation, message, None)


def test_reply_limits_per_chat_kind():
    client = Client(owner_groups=["OWNED"])
    assert client.reply_limit({"kind": "group", "id": "G"}) == 5
    assert client.reply_limit({"kind": "group", "id": "OWNED"}) == 50
    assert client.reply_limit({"kind": "c2c", "id": "U"}) == 4


async def test_private_chat_merges_from_the_fourth_reply(use, monkeypatch):
    client = use(Client())
    monkeypatch.setattr(handlers, "REPLY_TAIL_QUIET_SECONDS", 0.01)
    ctx = session("c2c", "U")
    for index in range(1, 7):
        await say(ctx, f"第{index}句")
    await handlers.reply_tails.wait_idle()
    assert [call[2]["content"] for call in client.calls] == ["第1句", "第2句", "第3句", "第4句\n第5句\n第6句"]


async def test_expired_message_is_sent_proactively_or_refused(use):
    client = use(Client(ADMIN))
    await client.bot_state("G")
    await say(session(age=3500))
    assert "msg_id" not in client.calls[0][2] and client.calls[0][2]["content"] == "嗨"
    client.update_bot_state("G", allow_proactive_msg=False)
    with pytest.raises(QQBotAPIError):
        await say(session(age=3500))
    await say(session(age=600))
    assert client.calls[-1][2]["msg_id"] == "M"


async def test_after_a_restart_the_reply_source_comes_from_history(use):
    client = use(Client())
    ctx = session()
    ctx.platform_state = {}
    ctx.history = [SimpleNamespace(role="user", platform_message_id="OLD", timestamp=time.time() - 60)]
    await say(ctx)
    assert client.calls[0][1] == "/v2/groups/G/messages" and client.calls[0][2]["msg_id"] == "OLD"


def test_can_send_unprompted_follows_window_and_group_switch(use):
    client = use(Client())
    port = handlers.QQBotOutboundPort()
    assert port.can_send_unprompted("qqbot:group:G", 1800)
    assert not port.can_send_unprompted("qqbot:group:G", 7200)
    client.update_bot_state("G", allow_proactive_msg=True)
    assert port.can_send_unprompted("qqbot:main:group:G", 7200)
    assert not port.can_send_unprompted("qqbot:channel:C", 1800)
    assert routing.account_from_session_id("qqbot:main:group:G") == "main"


async def test_everyone_tag_needs_permission_and_is_used_once_a_day(use):
    parts = [("mention", "all"), ("text", "开会了")]
    client = use(Client(ADMIN))
    await say(session(), "@all开会了", parts)
    await say(session(), "@all开会了", parts)
    assert client.calls[0][2]["markdown"]["content"].startswith("<qqbot-at-everyone />")
    assert client.calls[1][2]["content"] == "@全体成员 开会了"
    unknown = use(Client())
    await say(session(), "@all开会了", parts)
    assert unknown.calls[0][2]["content"] == "@全体成员 开会了"


async def test_recall_of_others_messages(use):
    port, ctx = handlers.QQBotOutboundPort(), session()
    client = use(Client(ADMIN))
    await port.recall(ctx, ctx.conversation, "X", own=False)
    assert client.calls == [("DELETE", "/v2/groups/G/messages/X", None)]
    client.errors["/messages/"] = QQBotAPIError("HTTP 400", 40064004)
    with pytest.raises(RecallRefused, match="2 分钟"):
        await port.recall(ctx, ctx.conversation, "X", own=False)
    use(Client({**ADMIN, "member_role": "member"}))
    with pytest.raises(RecallRefused, match="不是群管理员"):
        await port.recall(ctx, ctx.conversation, "X", own=False)


@pytest.fixture
def submitted(monkeypatch):
    seen = []

    async def submit(event):
        seen.append(event)

    monkeypatch.setattr(handlers.pipeline, "submit", submit)
    handlers._seen_ids.clear()
    handlers._seen_set.clear()
    return seen


async def test_group_message_carries_role_card_and_is_you(submitted):
    await handlers.handle_event("GROUP_MESSAGE_CREATE", {
        "id": "1", "group_openid": "G", "content": "<@BOTX> 在吗",
        "author": {"member_openid": "U", "username": "小明", "member_nickname": "群里的小明", "member_role": "owner"},
        "mentions": [{"member_openid": "BOTX", "is_you": True}],
    }, client=Client())
    event = submitted[0]
    assert (event.sender.name, event.sender.role, event.facts.mentions_self) == ("群里的小明", "owner", True)


async def test_group_events_become_notices_and_update_state(submitted):
    client = Client()
    base = {"group_openid": "G", "op_member_openid": "OP"}
    await handlers.handle_event("GROUP_MEMBER_ADD", {**base, "member_openid": "U"}, "e1", client=client)
    await handlers.handle_event("GROUP_MEMBER_ADD", {**base, "member_openid": "U"}, "e1", client=client)
    await handlers.handle_event("GROUP_MEMBER_ROLE_CHANGE", {
        **base, "member_openid": "BOT", "member_role": "admin", "admin_permissions": ADMIN["admin_permissions"],
    }, "e2", client=client)
    await handlers.handle_event("GROUP_BOT_PERMISSION_CHANGE", {
        **base, "changes": [{"permission": "remove_member", "enabled": False}],
    }, "e3", client=client)
    await handlers.handle_event("GROUP_JOIN_REQUEST", {
        "group_openid": "G", "member_openid": "N", "username": "新人", "join_request_id": "R",
        "verify_info": {"method": "verify_message", "verify_message": "我是老王"},
    }, "e4", client=client)
    assert [event.kind for event in submitted] == ["notice"] * 4
    texts = [QQBotAdapter().from_platform_format(event.raw_content)[0].describe() for event in submitted]
    assert texts[0] == "U 进群了" and "被设为管理员" in texts[1]
    assert texts[2] == "OP 收回了你「移除群成员」的权限"
    assert texts[3] == "新人(N) 申请进群，等管理员审批，验证消息：「我是老王」"
    assert client.permission("G", "remove_member") is False and client.permission("G", "at_all_members") is True
    assert client.join_requests[("G", "N")] == "R"


def test_notice_keeps_a_fresh_message_as_reply_source():
    ctx = session()
    handlers.QQBotBinding({"kind": "group", "id": "G"}, "event:E", "default", notice=True).on_conversation(ctx)
    assert ctx.platform_state["qqbot_msg_id"] == "M"
    ctx = session(age=4000)
    handlers.QQBotBinding({"kind": "group", "id": "G"}, "event:E", "default", notice=True).on_conversation(ctx)
    assert ctx.platform_state["qqbot_msg_id"] == "event:E"


async def test_event_source_is_sent_as_event_id(use):
    client = use(Client())
    await say(session(msg_id="event:E"))
    assert client.calls[0][2]["event_id"] == "E" and "msg_id" not in client.calls[0][2]


async def test_manage_tool(use):
    client = use(Client(ADMIN))
    tool, ctx = tools.GroupManageTool(), session()
    client.remember_join_request("G", "N", "R")
    for action in ("mute", "unmute", "remove", "approve_join"):
        result = await tool.execute(session_ctx=ctx, action=action, user_ids=["N"], reason="刷屏", duration=60)
        assert result.success, result.error
    mute, unmute, remove, approve = client.calls
    assert mute[1] == "/v2/groups/G/restrict_chat_setting" and mute[2]["members"][0]["op"] == "add"
    assert mute[2]["members"][0]["mute_expire_at"].endswith("+08:00")
    assert unmute[2]["members"][0] == {"op": "del", "mute_expire_at": "", "member_openid": "N"}
    assert remove[1:] == ("/v2/groups/G/batch_remove_members", {"member_openids": ["N"]})
    assert approve[1:] == ("/v2/groups/G/approval_join_request/N", {"op": "approve", "join_request_id": "R"})
    assert not (await tool.execute(session_ctx=ctx, action="remove", user_ids=["N"], reason=" ")).success
    assert not (await tool.execute(session_ctx=session("c2c", "U"), action="mute", user_ids=["N"], reason="x")).success


async def test_info_tool_pages_and_explains_refusals(use):
    client = use(Client())
    tool, ctx = tools.GroupInfoTool(), session()
    assert (await tool.execute(session_ctx=ctx, what="announcements", cursor="a b")).success
    assert client.calls[0][1] == "/v2/groups/G/announces?cursor=a+b"
    client.errors["/members"] = QQBotAPIError("HTTP 403", 11253)
    result = await tool.execute(session_ctx=ctx, what="members")
    assert not result.success and "没有给这个机器人开通" in result.error


async def test_card_and_private_reply(use):
    client = use(Client())
    card = {"title": "标题", "description": "描述", "url": "https://example.com", "pic_url": "https://example.com/a.png"}
    assert (await tools.SendCardTool().execute(session_ctx=session(), **card)).success
    assert client.calls[0][2]["msg_type"] == 8 and client.calls[0][2]["card"]["content"] == card
    assert not (await tools.SendCardTool().execute(session_ctx=session(), **{**card, "url": "http://example.com"})).success

    message = SimpleNamespace(role="user", user_id="U", platform_message_id="M", internal_id="i")
    log = SimpleNamespace(get=lambda key: message if key == "i" else None, internal_id_of={"M": "i"}.get, platform_id_of=lambda _: "M")
    assert (await tools.PrivateReplyTool().execute(session_ctx=session(log=log), message_id="M", text="悄悄说")).success
    assert client.calls[1][1] == "/v2/users/U/messages" and client.calls[1][2]["msg_id"] == "M"
    # 和群内回复共用名额：卡片 1 条 + 私聊 1 条
    assert client.replies_left({"kind": "group", "id": "G"}, "M") == 3


async def test_suggestions_ride_on_the_next_private_message(use):
    client = use(Client())
    ctx = session("c2c", "U")
    assert (await tools.SuggestRepliesTool().execute(session_ctx=ctx, suggestions=["讲个笑话"])).success
    await say(ctx, "想聊什么")
    await say(ctx, "嗯？")
    assert client.calls[0][2]["suggest_prompt"] == [{"text": "讲个笑话"}] and "suggest_prompt" not in client.calls[1][2]


@pytest.mark.parametrize("refused", [False, True])
async def test_stream_finishes_with_suggestions(refused):
    frames = []

    class Stream(Client):
        async def send_c2c_stream_frame(self, openid, **frame):
            if refused and frame["state"] == streaming.STATE_COMPLETE:
                raise QQBotAPIError("不支持")
            frames.append((frame["state"], frame.get("suggestions")))
            return {"id": "S"}

    client = Stream(c2c_stream_reveal=False)
    client.set_suggestions("U", "M", ["好啊"])
    draft = streaming.C2CStreamDraft(client, "U", "M", 0.01)
    await draft._finish("说完了")
    last = (streaming.STATE_DONE, None) if refused else (streaming.STATE_COMPLETE, ["好啊"])
    assert frames == [(streaming.STATE_GENERATING, None), last] and draft.done_text == "说完了"


def test_gateway_drops_member_events_only_when_refused():
    link = gateway.QQBotGateway("default")
    cfg = {"intents": 1 << 25, "group_events": True}
    assert link._intents(cfg) == (1 << 25) | (1 << 24)
    link._refused("4014")
    assert link._intents(cfg) == 1 << 25
    assert gateway.QQBotGateway("default")._intents({**cfg, "group_events": False}) == 1 << 25


def test_platform_tools_by_chat_and_role(use):
    client = use(Client())
    adapter = QQBotAdapter()
    assert "qq_group_manage" in adapter.get_platform_tools(session())
    client.update_bot_state("G", member_role="member")
    assert "qq_group_manage" not in adapter.get_platform_tools(session())
    assert adapter.get_platform_tools(session("c2c", "U")) == ["qq_send_card", "qq_suggest_replies"]
    assert events.notice_data("GROUP_DEL_ROBOT", {"group_openid": "G"}, client, "BOT")["sub_type"] == "kick_me"


@pytest.mark.parametrize("body, reason", [
    ('{"message":"应用无接口访问权限","code":11253,"err_code":40012010}', "没有给这个机器人开通该接口"),
    ('{"message":"机器人不是群管理员","code":11703,"err_code":40011030}', "要先是群管理员"),
])
@pytest.mark.asyncio
async def test_real_refusals_have_readable_reasons(monkeypatch, body, reason):
    """QQ 的真实响应同时带 code 和 err_code，取到的是 err_code。"""
    def refuse(request, timeout):
        raise HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(body.encode()))

    monkeypatch.setattr("app.adapters.qqbot.client.urlopen", refuse)
    with pytest.raises(QQBotAPIError) as caught:
        await QQBotClient()._request_json("https://example.com/x", method="GET")
    assert reason in caught.value.reason and "HTTP" not in caught.value.reason
