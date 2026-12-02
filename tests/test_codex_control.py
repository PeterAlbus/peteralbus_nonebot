import asyncio
import json
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from multi_llm_chat.codex_runtime import CodexRuntime
from multi_llm_chat.codex_tasks import CodexTask, CodexTasks
from multi_llm_chat.models import ChatEvent


async def until(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(0.01)


def fake_codex(tmp_path, method, request_id):
    script = tmp_path / "codex"
    script.write_text(
        f"#!{sys.executable}\nMETHOD={method!r}\nREQUEST_ID={request_id!r}\n"
        + """import json, sys

def send(value):
    print(json.dumps(value), flush=True)
def terminal(status):
    send({'method': 'turn/completed', 'params': {'threadId': 'thread', 'turn': {'id': 'turn', 'status': status, 'items': [{'type': 'agentMessage', 'id': 'result', 'text': '结果', 'phase': 'final_answer'}]}}})
for line in sys.stdin:
    req = json.loads(line)
    with open('wire.jsonl', 'a') as f:
        f.write(json.dumps(req) + '\\n')
    method = req.get('method')
    if method == 'initialize':
        result = {}
    elif method == 'initialized':
        continue
    elif method == 'thread/start':
        result = {'thread': {'id': 'thread'}}
    elif method == 'turn/start':
        send({'method': 'item/started', 'params': {'threadId': 'thread', 'turnId': 'turn', 'item': {'type': 'fileChange', 'id': 'item', 'changes': [{'path': 'a.py', 'diff': '+code'}]}}})
        send({'id': REQUEST_ID, 'method': METHOD, 'params': {'threadId': 'thread', 'turnId': 'turn', 'itemId': 'item', 'command': 'curl https://example.com', 'permissions': {'network': {'enabled': True}}, 'availableDecisions': ['accept', 'decline'], 'reason': '获取任务资料'}})
        result = {'turn': {'id': 'turn'}}
    elif method == 'turn/steer':
        assert req['params']['expectedTurnId'] == 'turn'
        result = {'turnId': 'turn'}
    elif method == 'turn/interrupt':
        send({'id': req['id'], 'result': {}})
        terminal('interrupted')
        continue
    elif method is None and req['id'] == REQUEST_ID:
        send({'method': 'serverRequest/resolved', 'params': {'threadId': 'thread', 'requestId': REQUEST_ID}})
        terminal('completed')
        continue
    send({'id': req['id'], 'result': result})
"""
    )
    script.chmod(0o700)
    return script


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method",
    [
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/permissions/requestApproval",
    ],
)
@pytest.mark.parametrize(
    "action,request_id", [("approve", "server-request"), ("deny", 99)]
)
async def test_steer_and_approval_share_live_connection(
    tmp_path, method, action, request_id
):
    script = fake_codex(tmp_path, method, request_id)
    runtime = CodexRuntime(str(script), tmp_path, timeout=5)
    approvals = {}

    async def approval(key, request):
        approvals[key] = request

    task = asyncio.create_task(
        runtime.run("task", "调查", {}, [], AsyncMock(), AsyncMock(), "123", approval)
    )
    try:
        await until(lambda: bool(approvals))
        key = next(iter(approvals))
        assert approvals[key]["item"]["changes"][0]["diff"] == "+code"
        assert await runtime.control("task", "send", "仅分析，不改动", "456") == {
            "status": "delivered"
        }
        await runtime.control("task", action, "依据原请求判断", "123", key)
        with pytest.raises(ValueError):
            await runtime.control("task", action, "重复决定", "123", key)
        result = await task
        assert result.status == "completed"
        assert approvals[key] is None
        wire = [
            json.loads(line)
            for line in (tmp_path / "wire.jsonl").read_text().splitlines()
        ]
        steer = next(item for item in wire if item.get("method") == "turn/steer")
        body = json.loads(steer["params"]["input"][0]["text"])
        assert body["sender_user_id"] == "456"
        actor = steer["params"]["additionalContext"]["xiaop_followup_actor"]
        assert actor["kind"] == "application"
        assert json.loads(actor["value"])["sender_user_id"] == "456"
        assert body["instruction"] == "仅分析，不改动"
        reply = next(
            item for item in wire if "method" not in item and item["id"] == request_id
        )
        if method == "item/permissions/requestApproval":
            assert reply["result"] == {
                "permissions": {"network": {"enabled": True}}
                if action == "approve"
                else {},
                "scope": "turn",
            }
        else:
            assert reply["result"] == {
                "decision": "accept" if action == "approve" else "decline"
            }
        with pytest.raises(ValueError):
            await runtime.control("task", "send", "too late", "123")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_interrupt_while_waiting_for_approval(tmp_path):
    runtime = CodexRuntime(
        str(fake_codex(tmp_path, "item/commandExecution/requestApproval", "r")),
        tmp_path,
        timeout=5,
    )
    received = asyncio.Event()

    async def approval(*args):
        received.set()

    task = asyncio.create_task(
        runtime.run("task", "调查", {}, [], AsyncMock(), AsyncMock(), "123", approval)
    )
    try:
        await asyncio.wait_for(received.wait(), 4)
        assert await runtime.control("task", "interrupt", "停止", "123") == {
            "status": "interrupt_requested"
        }
        assert (await task).status == "interrupted"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def make_task():
    return CodexTask(
        task_id="task",
        origin_turn_id="origin",
        bot_id="bot",
        instruction="调查",
        context={},
        status="running",
        turn_id="turn",
        trigger=ChatEvent(
            event_id="e",
            group_id="group",
            role="user",
            source="qq",
            user_id="123",
            content="调查",
            sent_at=datetime.now(timezone.utc),
        ),
    )


@pytest.mark.asyncio
async def test_control_scoped_to_conversation_and_records_actor(tmp_path):
    runtime = SimpleNamespace(control=AsyncMock(return_value={"status": "approved"}))
    manager = CodexTasks(tmp_path, runtime, AsyncMock(), Mock())
    task = make_task()
    task.approvals["approval"] = {"status": "pending", "params": {"command": "curl"}}
    manager.tasks[task.task_id] = task
    assert manager.active("other", "bot") == []
    assert manager.active("group", "other") == []
    kwargs = dict(
        task_id="task",
        action="approve",
        instruction="允许查询资料",
        approval_id="approval",
        group_id="group",
        bot_id="bot",
        sender_user_id="456",
    )
    with pytest.raises(ValueError):
        await manager.control(**{**kwargs, "group_id": "other"})
    runtime.control.assert_not_called()
    await manager.control(**kwargs)
    assert task.approvals["approval"]["status"] == "approved"
    assert task.controls[-1]["sender_user_id"] == "456"
    persisted = CodexTask.model_validate_json(
        (tmp_path / "task" / "task.json").read_text()
    )
    assert persisted.controls == task.controls
    with pytest.raises(ValueError):
        await manager.control(**kwargs)
    runtime.control.assert_awaited_once()


@pytest.mark.asyncio
async def test_approval_event_wakes_xiaop_before_progress_interval(tmp_path):
    received = asyncio.Event()
    gate = asyncio.Event()
    reports = []

    async def run(*args, on_approval, **kwargs):
        await on_approval(
            "a", {"method": "item/fileChange/requestApproval", "params": {}}
        )
        received.set()
        await gate.wait()
        from multi_llm_chat.codex_runtime import CodexResult

        return CodexResult("completed", "done", "t", "u")

    async def report(task, kind):
        reports.append(kind)
        if kind == "approval":
            assert task.approvals["a"]["status"] == "pending"
            gate.set()
        return "message"

    manager = CodexTasks(tmp_path, SimpleNamespace(run=run), report, Mock(), 60)
    await manager.start()
    try:
        submitted = manager.submit(
            origin_turn_id="origin",
            bot_id="bot",
            trigger=make_task().trigger,
            instruction="work",
            context={},
            image_paths=[],
        )
        await received.wait()
        assert not reports
        manager.release_turn("origin")
        await until(lambda: manager.tasks[submitted["task_id"]].notification == "sent")
        assert reports == ["approval", "finished"]
        assert manager.tasks[submitted["task_id"]].approvals["a"]["status"] == "expired"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_cancel_queued_task_never_executes(tmp_path):
    runtime = SimpleNamespace(run=AsyncMock(), control=AsyncMock())
    manager = CodexTasks(tmp_path, runtime, AsyncMock(), Mock())
    await manager.start()
    try:
        submitted = manager.submit(
            origin_turn_id="o",
            bot_id="bot",
            trigger=make_task().trigger,
            instruction="work",
            context={},
            image_paths=[],
        )
        result = await manager.control(
            task_id=submitted["task_id"],
            action="interrupt",
            instruction="停止",
            approval_id="",
            group_id="group",
            bot_id="bot",
            sender_user_id="123",
        )
        assert result == {"status": "interrupted"}
        await asyncio.wait_for(manager.queue.join(), 2)
        runtime.run.assert_not_called()
        runtime.control.assert_not_called()
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_restart_expires_pending_approval(tmp_path):
    manager = CodexTasks(tmp_path, Mock(), AsyncMock(), Mock())
    task = make_task()
    task.approvals = {"a": {"status": "pending"}, "b": {"status": "approved"}}
    manager.save(task)
    await manager.start()
    try:
        loaded = manager.tasks["task"]
        assert loaded.status == "interrupted"
        assert loaded.approvals["a"]["status"] == "expired"
        assert loaded.approvals["b"]["status"] == "approved"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_approval_question_is_not_repeated_while_waiting(tmp_path):
    report = AsyncMock(return_value="message")
    manager = CodexTasks(tmp_path, Mock(), report, Mock(), 0.01)
    await manager.start()
    try:
        task = make_task()
        task.approvals["a"] = {"status": "pending"}
        manager.tasks[task.task_id] = task
        manager.release_turn("origin")
        await until(lambda: report.await_count == 1 and not manager.reporting)
        manager.wake.set()
        await asyncio.sleep(0.05)
        assert report.await_count == 1
        assert task.approvals["a"]["status"] == "pending"
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_interrupt_completion_before_rpc_ack_is_confirmed(tmp_path):
    script = fake_codex(tmp_path, "item/commandExecution/requestApproval", "r")
    source = script.read_text().replace(
        "send({'id': req['id'], 'result': {}})\n        terminal('interrupted')",
        "terminal('interrupted')",
    )
    script.write_text(source)
    runtime = CodexRuntime(str(script), tmp_path, timeout=5)
    ready = asyncio.Event()

    async def approval(*args):
        ready.set()

    task = asyncio.create_task(
        runtime.run("task", "调查", {}, [], AsyncMock(), AsyncMock(), "123", approval)
    )
    try:
        await asyncio.wait_for(ready.wait(), 4)
        result = await asyncio.wait_for(
            runtime.control("task", "interrupt", "停止", "123"), 2
        )
        assert result == {"status": "interrupted"}
        assert (await task).status == "interrupted"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_server_resolved_request_cannot_be_answered(tmp_path):
    script = fake_codex(tmp_path, "item/commandExecution/requestApproval", "r")
    source = script.read_text().replace(
        "result = {'turnId': 'turn'}",
        "send({'method': 'serverRequest/resolved', 'params': {'threadId': 'thread', 'requestId': REQUEST_ID}})\n        result = {'turnId': 'turn'}",
    )
    script.write_text(source)
    runtime = CodexRuntime(str(script), tmp_path, timeout=5)
    approvals = {}

    async def approval(key, request):
        approvals[key] = request

    task = asyncio.create_task(
        runtime.run("task", "调查", {}, [], AsyncMock(), AsyncMock(), "123", approval)
    )
    try:
        await until(lambda: bool(approvals))
        key = next(iter(approvals))
        await runtime.control("task", "send", "新信息", "123")
        await until(lambda: approvals[key] is None)
        with pytest.raises(ValueError, match="失效"):
            await runtime.control("task", "approve", "已失效", "123", key)
        await runtime.control("task", "interrupt", "停止", "123")
        await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
