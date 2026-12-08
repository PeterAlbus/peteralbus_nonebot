import asyncio
import importlib
from datetime import datetime, timezone
from types import SimpleNamespace

import nonebot
import pytest
from multi_llm_chat.context import ContextBuildResult
from multi_llm_chat.models import ChatEvent, ConversationState, ImageResource
from multi_llm_chat.reply_tracker import OutgoingReplyTracker
from multi_llm_chat.tools import AgentRunResult
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, MessageSegment


@pytest.fixture(scope="module", autouse=True)
def isolate_handler_state(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_CHAT_STATE_DIR", str(tmp_path_factory.mktemp("handler-state")))
        yield


def make_group_event(message: Message) -> GroupMessageEvent:
    return GroupMessageEvent(
        time=1_777_000_000,
        self_id=2_436_220_150,
        post_type="message",
        sub_type="normal",
        user_id=2_997_592_724,
        message_type="group",
        message_id=123,
        message=message,
        raw_message=str(message),
        font=0,
        sender={
            "user_id": 2_997_592_724,
            "nickname": "Peter",
            "card": "",
            "role": "member",
        },
        group_id=708_695_087,
    )


def test_get_connected_bot_normalizes_onebot_self_id(monkeypatch) -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    requested_self_ids = []
    expected_bot = object()

    def fake_get_bot(self_id):
        requested_self_ids.append(self_id)
        return expected_bot

    monkeypatch.setattr(handler, "get_bot", fake_get_bot)

    assert handler._get_connected_bot(2436220150) is expected_bot
    assert requested_self_ids == ["2436220150"]


@pytest.mark.asyncio
async def test_incoming_image_is_downloaded_independently_of_model_setting(
    monkeypatch,
) -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    calls = []

    async def fake_download(url, placeholder, content_offset, media_namespace):
        calls.append((url, placeholder, content_offset, media_namespace))
        return ImageResource(
            media_key="ab/" + "a" * 64 + ".png",
            mime_type="image/png",
            size=16,
            sha256="a" * 64,
            content_offset=content_offset,
            placeholder=placeholder,
        )

    monkeypatch.setattr(handler.image_store, "download", fake_download)
    monkeypatch.setattr(
        handler,
        "config",
        SimpleNamespace(llm_chat_image_understanding=False),
    )
    message = Message(
        [
            MessageSegment.text("看看"),
            MessageSegment(
                "image",
                {
                    "file": "image.png",
                    "url": "https://multimedia.nt.qq.com.cn/image.png",
                    "summary": "测试图",
                },
            ),
        ]
    )

    content, images = await handler.ingest_message_content(message, "onebot:100:1")

    assert content == "看看[图片:测试图]"
    assert len(images) == 1
    assert calls == [
        (
            "https://multimedia.nt.qq.com.cn/image.png",
            "[图片:测试图]",
            2,
            "onebot:100:1",
        )
    ]


@pytest.mark.asyncio
async def test_expired_image_url_is_refreshed_once(monkeypatch) -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    old_url = "https://multimedia.nt.qq.com.cn/download?rkey=expired"
    new_url = "https://multimedia.nt.qq.com.cn/download?rkey=fresh"
    calls = []
    message = Message([MessageSegment("image", {"url": old_url, "file": "image"})])

    async def fake_download(url, placeholder, content_offset, media_namespace):
        calls.append(url)
        if url == old_url:
            raise handler.ImageDownloadError("下载图片失败", status_code=400)
        return ImageResource(
            media_key="ab/" + "a" * 64 + ".png",
            mime_type="image/png",
            size=16,
            sha256="a" * 64,
            content_offset=content_offset,
            placeholder=placeholder,
        )

    class FakeBot:
        async def get_msg(self, message_id):
            assert message_id == 123
            return {"message": [{"type": "image", "data": {"url": new_url}}]}

    monkeypatch.setattr(handler.image_store, "download", fake_download)
    monkeypatch.setattr(handler, "_get_connected_bot", lambda self_id: FakeBot())

    content, images = await handler.ingest_message_content(
        message, "onebot:100:123", message_id=123, self_id=456
    )

    assert content == "[图片]"
    assert len(images) == 1
    assert calls == [old_url, new_url]


def test_image_failure_log_never_contains_signed_url(monkeypatch) -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    messages = []

    class FakeLogger:
        def warning(self, template, *args):
            messages.append(template.format(*args))

    monkeypatch.setattr(handler, "logger", FakeLogger())
    handler._log_image_download_failure(
        "https://multimedia.nt.qq.com.cn/download?fileid=123&rkey=secret-signature",
        handler.ImageDownloadError("下载图片失败", status_code=400),
        handler.time.monotonic(),
    )

    assert "secret-signature" not in messages[0]
    assert "fileid=123" not in messages[0]
    assert "http_status=400" in messages[0]


def test_at_bot_between_image_and_text_is_an_immediate_message() -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    event = make_group_event(
        Message(
            [
                MessageSegment(
                    "image",
                    {
                        "file": "image.png",
                        "url": "https://multimedia.nt.qq.com.cn/image.png",
                    },
                ),
                MessageSegment.at(2_436_220_150),
                MessageSegment.text(" 看看这张图"),
            ]
        )
    )

    assert event.to_me is False
    assert handler.is_directed_at_bot(event) is True
    assert handler._mentioned_user_ids(event) == []


def test_onebot_addressing_metadata_is_extracted_from_original_message() -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    event = make_group_event(
        Message(
            [
                MessageSegment("reply", {"id": "321"}),
                MessageSegment.at(123_456_789),
                MessageSegment.text(" 你怎么看"),
            ]
        )
    )

    assert handler._mentioned_user_ids(event) == ["123456789"]
    assert handler._reply_to_message_id(event) == "321"


@pytest.mark.asyncio
async def test_general_handler_does_not_ingest_message_directed_at_bot(
    monkeypatch,
) -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    event = make_group_event(
        Message(
            [
                MessageSegment(
                    "image",
                    {
                        "file": "image.png",
                        "url": "https://multimedia.nt.qq.com.cn/image.png",
                    },
                ),
                MessageSegment.at(2_436_220_150),
            ]
        )
    )
    ingested = False

    async def fake_ingest_event(*args, **kwargs):
        nonlocal ingested
        ingested = True

    monkeypatch.setattr(handler, "_ingest_event", fake_ingest_event)

    await handler.handle_message(event, event.message)

    assert ingested is False


@pytest.mark.asyncio
async def test_other_matcher_reply_is_recorded_from_nonebot_context(
    monkeypatch,
) -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    event = make_group_event(Message(MessageSegment.text("今天中午吃什么")))
    stored_events = []

    class FakeConversationStore:
        async def append(self, event):
            stored_events.append(event)

    tracker = OutgoingReplyTracker()
    monkeypatch.setattr(handler, "conversation_store", FakeConversationStore())
    monkeypatch.setattr(handler, "reply_tracker", tracker)
    pending_passive_task = asyncio.create_task(asyncio.Event().wait())
    monkeypatch.setattr(
        handler,
        "_passive_tasks",
        {str(event.group_id): pending_passive_task},
    )
    matcher_token = handler.nonebot_current_matcher.set(
        SimpleNamespace(plugin_name="nonebot_plugin_whateat_pic")
    )
    event_token = handler.nonebot_current_event.set(event)
    try:
        task = asyncio.create_task(
            handler.track_outgoing_group_message(
                bot=object(),
                exception=None,
                api="send_group_msg",
                data={
                    "group_id": event.group_id,
                    "message": "推荐吃面",
                },
                result={"message_id": 456},
            )
        )
        await task
        await asyncio.sleep(0)
    finally:
        handler.nonebot_current_event.reset(event_token)
        handler.nonebot_current_matcher.reset(matcher_token)

    event_id = "onebot:708695087:123"
    assert tracker.has_external_reply(event_id, "multi_llm_chat")
    assert len(stored_events) == 1
    assert stored_events[0].source_event_id == event_id
    assert stored_events[0].source == "plugin:nonebot_plugin_whateat_pic"
    assert stored_events[0].role == "assistant"
    assert stored_events[0].content == "推荐吃面"
    assert stored_events[0].platform_message_id == "456"
    assert pending_passive_task.cancelled()


@pytest.mark.asyncio
async def test_incoming_event_stores_onebot_message_id(monkeypatch) -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    incoming = make_group_event(
        Message(
            [
                MessageSegment.reply(321),
                MessageSegment.text("你好"),
            ]
        )
    )
    reply_target = ChatEvent(
        event_id="onebot:708695087:321",
        platform_message_id="321",
        group_id="708695087",
        role="user",
        source="onebot",
        user_id="10001",
        content="被引用的消息",
        sent_at=datetime(2026, 8, 22, 11, 59, tzinfo=timezone.utc),
    )
    stored_events = []

    class FakeConversationStore:
        async def get(self, group_id):
            return ConversationState(
                group_id=group_id,
                recent_events=[reply_target],
            )

        async def append(self, event):
            stored_events.append(event)
            return ConversationState(
                group_id=event.group_id,
                recent_events=[reply_target, event],
            )

    class FakeRosterService:
        async def update_from_sender(self, **kwargs):
            return SimpleNamespace(card="", nickname="Peter")

        def render_member_name(self, member, user_id):
            return member.nickname

    monkeypatch.setattr(handler, "conversation_store", FakeConversationStore())
    monkeypatch.setattr(handler, "roster_service", FakeRosterService())
    monkeypatch.setattr(handler, "_ensure_roster_sync", lambda *args: None)
    monkeypatch.setattr(handler, "_ensure_conversation_maintenance", lambda *args: None)

    chat_event = await handler._ingest_event(incoming, incoming.message)

    assert chat_event.platform_message_id == "123"
    assert chat_event.reply_to_message_id == "321"
    assert chat_event.reply_to_event_id == reply_target.event_id
    assert stored_events == [chat_event]


@pytest.mark.asyncio
async def test_passive_reply_builds_context_and_runs_agent_once(monkeypatch) -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    trigger = ChatEvent(
        event_id="onebot:708695087:123",
        platform_message_id="123",
        group_id="708695087",
        role="user",
        source="onebot",
        user_id="2997592724",
        display_name="Peter",
        content="今天中午吃什么",
        sent_at=datetime(2026, 8, 22, 12, 0, tzinfo=timezone.utc),
    )
    state = ConversationState(group_id=trigger.group_id, recent_events=[trigger])
    stored_events = []
    context_calls = []
    agent_calls = []

    class FakeConversationStore:
        async def get(self, group_id):
            assert group_id == trigger.group_id
            return state

        async def append(self, event):
            stored_events.append(event)

    class FakeContextBuilder:
        async def build(self, *args, **kwargs):
            context_calls.append((args, kwargs))
            return ContextBuildResult(
                messages=[{"role": "user", "content": trigger.content}],
                readable_image_refs=(("older-image", 0),),
            )

    class FakeAgentRunner:
        async def run(self, **kwargs):
            agent_calls.append(kwargs)
            return AgentRunResult(
                action="reply",
                message=Message([MessageSegment.text("午饭 "), MessageSegment.at("10001"), MessageSegment.text(" 吃面吧")]),
                tool_steps=0,
                reply_to_event_id=trigger.event_id,
            )

    class FakeProvider:
        def image_understanding_enabled(self):
            return False

    class FakeRosterService:
        async def get_roster(self, group_id):
            assert group_id == trigger.group_id
            return SimpleNamespace(
                members={
                    "2997592724": object(),
                    "10001": object(),
                    "2436220150": object(),
                }
            )

    class FakeBot:
        def __init__(self):
            self.calls = []
            self.self_id = "2436220150"

        async def call_api(self, api, **data):
            self.calls.append((api, data))
            return {"message_id": 456}

    bot = FakeBot()
    monkeypatch.setattr(handler, "conversation_store", FakeConversationStore())
    monkeypatch.setattr(handler, "context_builder", FakeContextBuilder())
    monkeypatch.setattr(handler, "agent_runner", FakeAgentRunner())
    monkeypatch.setattr(handler, "provider", FakeProvider())
    monkeypatch.setattr(handler, "roster_service", FakeRosterService())
    monkeypatch.setattr(handler, "reply_tracker", OutgoingReplyTracker())
    monkeypatch.setattr(
        handler,
        "_passive_tasks",
        {trigger.group_id: asyncio.current_task()},
    )

    await handler._process_reply(bot=bot, trigger_event=trigger, passive=True)

    assert len(context_calls) == 1
    assert context_calls[0][1]["turn_mode"] == "passive"
    assert context_calls[0][1]["trigger_event"] is trigger
    assert context_calls[0][1]["allow_finish_without_reply"] is True
    assert len(agent_calls) == 1
    assert agent_calls[0]["turn_mode"] == "passive"
    assert agent_calls[0]["allow_finish_without_reply"] is True
    assert agent_calls[0]["replyable_event_ids"] == [trigger.event_id]
    assert agent_calls[0]["mentionable_user_ids"] == ["10001", "2997592724"]
    assert agent_calls[0]["readable_image_refs"] == (("older-image", 0),)
    expected_message = Message(
        [
            MessageSegment.reply(123),
            MessageSegment.text("午饭 "),
            MessageSegment.at("10001"),
            MessageSegment.text(" 吃面吧"),
        ]
    )
    assert bot.calls == [
        (
            "send_group_msg",
            {"group_id": 708695087, "message": expected_message},
        )
    ]
    assert len(stored_events) == 1
    assert stored_events[0].source_event_id == trigger.event_id
    assert stored_events[0].content == "午饭 @用户10001 吃面吧"
    assert stored_events[0].platform_message_id == "456"
    assert stored_events[0].reply_to_event_id == trigger.event_id
    assert stored_events[0].reply_to_message_id == "123"
    assert stored_events[0].mentioned_user_ids == ["10001"]


@pytest.mark.asyncio
async def test_daily_digest_is_sent_only_to_configured_group_and_recorded(
    monkeypatch, tmp_path,
) -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    stored_events = []
    cancelled_groups = []
    maintained = []

    class FakeBot:
        def __init__(self):
            self.calls = []

        async def call_api(self, api, **data):
            self.calls.append((api, data))
            return {"message_id": 987}

    class FakeDigestService:
        async def build_message(self, group):
            assert group.group_id == "748245950"
            return "今日日报"

    class FakeConversationStore:
        async def get(self, group_id):
            return ConversationState(group_id=group_id)

        async def append(self, event):
            stored_events.append(event)
            return ConversationState(group_id=event.group_id, recent_events=[event])

    bot = FakeBot()
    monkeypatch.setattr(handler, "get_bot", lambda: bot)
    monkeypatch.setattr(handler, "state_dir", tmp_path)
    monkeypatch.setattr(handler, "_daily_digest_locks", {})
    monkeypatch.setattr(handler, "daily_digest_service", FakeDigestService())
    monkeypatch.setattr(handler, "conversation_store", FakeConversationStore())
    monkeypatch.setattr(
        handler,
        "daily_digest_config",
        SimpleNamespace(
            timezone="Asia/Shanghai",
            groups=[
                SimpleNamespace(
                    group_id="748245950",
                    enabled=True,
                ),
                SimpleNamespace(
                    group_id="708695087",
                    enabled=False,
                ),
            ]
        ),
    )
    monkeypatch.setattr(
        handler,
        "_cancel_passive_task",
        lambda group_id: cancelled_groups.append(group_id),
    )
    monkeypatch.setattr(
        handler,
        "_ensure_conversation_maintenance",
        lambda group_id, state: maintained.append((group_id, state)),
    )
    monkeypatch.setattr(handler, "_reply_locks", {})

    await handler.send_daily_digests()

    assert bot.calls == [
        (
            "send_group_msg",
            {"group_id": 748245950, "message": "今日日报"},
        )
    ]
    assert cancelled_groups == ["748245950"]
    assert len(stored_events) == 1
    assert stored_events[0].group_id == "748245950"
    assert stored_events[0].source == "llm:daily_digest"
    assert stored_events[0].platform_message_id == "987"
    assert len(maintained) == 1


def test_direct_finish_requires_llm_reply_after_trigger() -> None:
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    trigger = ChatEvent(
        event_id="trigger",
        group_id="708695087",
        role="user",
        source="onebot",
        user_id="2997592724",
        content="",
        sent_at=datetime(2026, 8, 24, 3, 54, 44, tzinfo=timezone.utc),
        to_me=True,
    )
    user_message = ChatEvent(
        event_id="later-user",
        group_id=trigger.group_id,
        role="user",
        source="onebot",
        user_id="10001",
        content="插入的群友消息",
        sent_at=datetime(2026, 8, 24, 3, 54, 45, tzinfo=timezone.utc),
    )
    plugin_reply = ChatEvent(
        event_id="plugin-reply",
        group_id=trigger.group_id,
        role="assistant",
        source="plugin:nonebot_plugin_whateat_pic",
        content="插件回复",
        sent_at=datetime(2026, 8, 24, 3, 54, 46, tzinfo=timezone.utc),
    )
    llm_reply = ChatEvent(
        event_id="llm-reply",
        group_id=trigger.group_id,
        role="assistant",
        source="llm",
        content="小P排队期间插入的回复",
        sent_at=datetime(2026, 8, 24, 3, 54, 47, tzinfo=timezone.utc),
    )

    assert not handler._has_llm_reply_after_trigger(
        ConversationState(group_id=trigger.group_id, recent_events=[trigger]),
        trigger,
    )
    assert not handler._has_llm_reply_after_trigger(
        ConversationState(
            group_id=trigger.group_id,
            recent_events=[trigger, user_message, plugin_reply],
        ),
        trigger,
    )
    assert handler._has_llm_reply_after_trigger(
        ConversationState(
            group_id=trigger.group_id,
            recent_events=[trigger, user_message, plugin_reply, llm_reply],
        ),
        trigger,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["progress", "finished"])
async def test_codex_notification_uses_xiaop_and_discards_finished_progress(monkeypatch, kind):
    from unittest.mock import AsyncMock
    from multi_llm_chat.codex_tasks import CodexTask
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    trigger = ChatEvent(event_id="original", platform_message_id="123", group_id="100", role="user",
                        source="qq", user_id="200", content="调查", sent_at=datetime.now(timezone.utc))
    task = CodexTask(task_id="task", origin_turn_id="origin", bot_id="bot", trigger=trigger,
                     instruction="调查", context={}, status="running" if kind == "progress" else "completed",
                     result="证据")
    manager = SimpleNamespace(tasks={"task": task})
    monkeypatch.setattr(handler, "codex_tasks", manager)
    monkeypatch.setattr(handler, "config", SimpleNamespace(llm_chat_whitelist=["100"]))
    monkeypatch.setattr(handler, "_get_connected_bot", lambda _: SimpleNamespace(self_id="bot"))
    monkeypatch.setattr(handler.conversation_store, "get", AsyncMock(return_value=ConversationState(group_id="100")))
    monkeypatch.setattr(handler.context_builder, "build", AsyncMock(return_value=ContextBuildResult(messages=[], readable_image_refs=())))
    monkeypatch.setattr(handler.roster_service, "get_roster", AsyncMock(return_value=SimpleNamespace(members={})))
    async def run(**kwargs):
        assert kwargs["turn_mode"] == f"codex_{kind}"
        assert "delegation" not in kwargs
        assert "证据" in kwargs["messages"][-1]["content"]
        if kind == "progress":
            task.status = "completed"
        return AgentRunResult(action="reply", message=Message("小P整理后的结果"), tool_steps=0)
    monkeypatch.setattr(handler.agent_runner, "run", run)
    send = AsyncMock(return_value="sent")
    monkeypatch.setattr(handler, "_send_agent_reply", send)
    await handler._report_codex_task(task.model_copy(deep=True), kind)
    if kind == "progress":
        send.assert_not_called()
    else:
        assert send.await_args.kwargs["completed_task_id"] == "task"
        assert send.await_args.args[2].message.extract_plain_text() == "小P整理后的结果"


@pytest.mark.asyncio
async def test_client_approval_triggers_xiaop_review_without_forcing_chat_message(monkeypatch):
    from unittest.mock import AsyncMock
    from multi_llm_chat.codex_tasks import CodexTask
    nonebot.init()
    handler = importlib.import_module("multi_llm_chat.handler")
    trigger = ChatEvent(event_id="e", group_id="100", role="user", source="qq", user_id="200",
                        content="调查", sent_at=datetime.now(timezone.utc))
    task = CodexTask(task_id="task", origin_turn_id="o", bot_id="bot", trigger=trigger,
                     instruction="调查", context={}, status="running",
                     approvals={"a": {"status": "pending", "params": {"command": "curl"}}})
    monkeypatch.setattr(handler, "codex_tasks", SimpleNamespace(tasks={"task": task}))
    monkeypatch.setattr(handler, "config", SimpleNamespace(llm_chat_whitelist=["100"]))
    monkeypatch.setattr(handler, "_get_connected_bot", lambda _: SimpleNamespace(self_id="bot"))
    monkeypatch.setattr(handler.conversation_store, "get", AsyncMock(return_value=ConversationState(group_id="100")))
    monkeypatch.setattr(handler.context_builder, "build", AsyncMock(return_value=ContextBuildResult(messages=[], readable_image_refs=())))
    monkeypatch.setattr(handler.roster_service, "get_roster", AsyncMock(return_value=SimpleNamespace(members={})))
    runner = AsyncMock(return_value=AgentRunResult(action="skip", message=Message(), tool_steps=1, skip_reason="已批准，无须通知"))
    monkeypatch.setattr(handler.agent_runner, "run", runner)
    send = AsyncMock()
    monkeypatch.setattr(handler, "_send_agent_reply", send)
    await handler._report_codex_task(task.model_copy(deep=True), "approval")
    assert runner.await_args.kwargs["turn_mode"] == "codex_approval"
    assert runner.await_args.kwargs["allow_finish_without_reply"] is True
    assert "curl" in runner.await_args.kwargs["messages"][-1]["content"]
    send.assert_not_called()
    task.approvals["a"]["status"] = "resolved"
    runner.reset_mock()
    await handler._report_codex_task(task, "approval")
    runner.assert_not_called()
