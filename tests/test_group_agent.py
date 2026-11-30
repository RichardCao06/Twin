import datetime as dt
import json
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dws_agent.cli.main import main
from dws_agent.group_agent import runtime as runtime_module
from dws_agent.group_agent.ingress import Account, IngressError, digest, poll
from dws_agent.group_agent.processor import ClaudeTextAgent
from dws_agent.group_agent.runtime import ACK, INTERRUPTED, GroupSender, Runtime
from dws_agent.group_agent.store import TaskStore
from dws_agent.policy.gate import PolicyGate
from dws_agent.store.state_db import open_state_db

GROUP = "test-group"
SCOPE = digest("test-corp", "test-user", GROUP)
NOW = dt.datetime(2026, 11, 30, 4, 0, 0, tzinfo=dt.timezone.utc)
ACCOUNT = Account("test-corp", "test-user", "self-open-id", "测试员")


def message(mid="mention-1", **attrs):
    return {"openMessageId": mid, "openConversationId": GROUP, "sendType": "user",
            "senderOpenDingTalkId": "colleague", "createTime": "2026-11-30 12:00:00",
            "content": "@测试员 总结：交付 A，等待 B。", **attrs}


def conversation(*messages, group=GROUP, direct=False):
    return {"openConversationId": group, "singleChat": direct, "messages": list(messages)}


def page(*conversations, cursor=None):
    return {"success": True, "result": {"conversationMessagesList": list(conversations),
                                       "hasMore": cursor is not None, "nextCursor": cursor}}


def fake_claude(status="completed", text="已交付 A；B 尚未完成。", reason="end_turn"):
    client = Mock()
    response = SimpleNamespace(stop_reason=reason, content=[SimpleNamespace(
        type="text", text=json.dumps({"status": status, "text": text}, ensure_ascii=False))])
    client.beta.messages.stream.return_value = nullcontext(SimpleNamespace(get_final_message=lambda: response))
    return client


def test_paginated_mentions_execute_and_reply_once_across_restart(home, monkeypatch, mock_calls):
    monkeypatch.setattr(runtime_module, "now", lambda: NOW)
    monkeypatch.setenv("MOCK_BOT_RESPONSE", '{"success":true,"result":{"processQueryKey":"test-receipt"}}')
    unrelated = conversation(message("other-group"), group="other-group")
    direct = conversation(message("dm"), direct=True)
    first = page(conversation(message(), message("self", senderOpenDingTalkId=ACCOUNT.sender),
                              message("bot", sendType="robot"), message("old", createTime="2026-11-30 11:00:00")),
                 unrelated, direct, cursor="second-page")
    second = page(conversation(message()))
    reader = Mock()
    reader.chat_mentions_page.side_effect = [first, second, first, second]
    gate = PolicyGate(paths=home)
    client = fake_claude()
    agent, sender = ClaudeTextAgent(client), GroupSender(home, gate, GROUP, "test-robot")
    report = Mock()
    with closing(open_state_db(home)) as conn:
        store = TaskStore(conn, SCOPE, b"x" * 32)
        runtime = Runtime(store, gate)
        assert runtime.ingest(reader, ACCOUNT, GROUP) == 1
        task = store.next_task()
        assert b"test-group" not in task["request"]
        assert task["request"] != "总结：交付 A，等待 B。".encode()
        assert runtime.step(agent, sender, report)  # ack + execute; deliberately interrupt before feedback
        assert store.status()[0]["work"] == "completed"
        assert store.status()[0]["feedback"] == "pending"
    with closing(open_state_db(home)) as conn:
        store = TaskStore(conn, SCOPE, b"x" * 32)
        store.recover(INTERRUPTED)
        runtime = Runtime(store, gate)
        assert runtime.ingest(reader, ACCOUNT, GROUP) == 0
        assert runtime.step(agent, sender, report)
        assert not runtime.step(agent, sender, report)
        row = conn.execute("SELECT * FROM group_agent_task").fetchone()
        assert row["request"] is None and row["ack_receipt"] == row["feedback_receipt"] == "test-receipt"
        assert (row["work"], row["ack"], row["feedback"]) == ("completed", "accepted", "accepted")
    assert [call.kwargs["cursor"] for call in reader.chat_mentions_page.call_args_list] == ["0", "second-page"] * 2
    assert client.beta.messages.stream.call_count == 1
    provider_args = client.beta.messages.stream.call_args.kwargs
    assert "tools" not in provider_args
    assert json.loads(provider_args["messages"][0]["content"]) == {"operation": "总结", "material": "交付 A，等待 B。"}
    calls = mock_calls()
    assert len(calls) == 2
    for call in calls:
        argv = call["argv"]
        assert argv[:3] == ["chat", "message", "send-by-bot"]
        assert argv[argv.index("--group") + 1] == GROUP
        assert "由 AI 发送" in argv[argv.index("--text") + 1]
        assert not call["had_gate_token"]
    assert ACK in " ".join(calls[0]["argv"])
    assert "B 尚未完成" in " ".join(calls[1]["argv"])
    records = [json.loads(path.read_text()) for path in home.pending_dir.glob("AI-*.json")]
    assert len(records) == 2 and all(record["used"] for record in records)
    audit = "".join(f.read_text() for f in home.audit_dir.glob("*.jsonl"))
    assert "shim_invoke" in audit and "B 尚未完成" not in audit
    report.assert_not_called()


def test_ambiguous_delivery_and_crashed_attempt_are_not_retried(home, monkeypatch, mock_calls):
    monkeypatch.setattr(runtime_module, "now", lambda: NOW)
    monkeypatch.setenv("MOCK_BOT_RESPONSE", '{"success":true,"result":{}}')
    gate = PolicyGate(paths=home)
    reader = Mock()
    reader.chat_mentions_page.return_value = page(conversation(message()))
    client, report = fake_claude(reason="max_tokens"), Mock()
    with closing(open_state_db(home)) as conn:
        store = TaskStore(conn, SCOPE, b"x" * 32)
        runtime = Runtime(store, gate)
        runtime.ingest(reader, ACCOUNT, GROUP)
        key = store.next_task()["key"]
        assert store.begin_send(key, "ack")
        store.recover(INTERRUPTED)  # crash after invoking DWS, before persisting its receipt
        sender, agent = GroupSender(home, gate, GROUP, "test-robot"), ClaudeTextAgent(client)
        while runtime.step(agent, sender, report):
            pass
        assert len(mock_calls()) == 1
        row = store.status()[0]
        assert (row["work"], row["ack"], row["feedback"]) == ("failed", "unknown", "unknown")
        assert "处理失败" in " ".join(mock_calls()[0]["argv"])


def test_ingress_failure_preserves_checkpoint_and_never_enqueues_partial_page(home, monkeypatch):
    monkeypatch.setattr(runtime_module, "now", lambda: NOW)
    reader = Mock()
    reader.chat_mentions_page.side_effect = [page(conversation(message()), cursor="0")]
    with closing(open_state_db(home)) as conn:
        store = TaskStore(conn, SCOPE, b"x" * 32)
        before = NOW - dt.timedelta(minutes=1)
        store.window(before)
        with pytest.raises(IngressError, match="repeated"):
            Runtime(store, PolicyGate(paths=home)).ingest(reader, ACCOUNT, GROUP)
        assert store.status() == []
        assert store.window(NOW)[1] == before


def test_secrets_and_unprefixed_mentions_do_not_reach_provider():
    reader = Mock()
    reader.chat_mentions_page.return_value = page(conversation(message(content="总结：Bearer fixture-secret-token-12345")))
    item, = poll(reader, ACCOUNT, GROUP, NOW, NOW)
    assert item.sensitive
    client = fake_claude()
    agent = ClaudeTextAgent(client)
    assert agent.run(item.request, sensitive=item.sensitive).status == "blocked"
    assert agent.run("你好").status == "needs_input"
    client.beta.messages.stream.assert_not_called()


def test_kill_switch_and_unarmed_run_cannot_send(home, mock_calls):
    assert main(["group-agent", "run", "--group", GROUP, "--user-id", "test-user", "--robot-code", "test-robot"]) == 2
    gate = PolicyGate(paths=home)
    gate._kill_switch_path().touch()
    assert GroupSender(home, gate, GROUP, "test-robot").send("a" * 64, "接单", ACK) == ("blocked", None)
    assert mock_calls() == []


def test_official_sdk_stream_parses_final_deliverable():
    anthropic = pytest.importorskip("anthropic", minversion="2.14")
    import httpx2

    result = json.dumps({"status": "completed", "text": "The export is ready."})
    events = [
        {"type": "message_start", "message": {"id": "msg_fixture", "type": "message",
         "role": "assistant", "model": "claude-opus-5-5", "content": [], "stop_reason": None,
         "stop_sequence": None, "usage": {"input_tokens": 12, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": result}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 12}},
        {"type": "message_stop"},
    ]

    def handler(request):
        sent = json.loads(request.content)
        assert request.url.path == "/v1/messages"
        assert sent["stream"] and sent["fallbacks"] == "default"
        assert sent["output_config"]["format"]["type"] == "json_schema"
        assert "tools" not in sent
        body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    transport = httpx2.MockTransport(handler)
    with anthropic.Anthropic(api_key="fixture", base_url="https://api.anthropic.example", max_retries=0,
                             http_client=httpx2.Client(transport=transport)) as client:
        delivered = ClaudeTextAgent(client).run("翻译：把‘导出已就绪’译成英语")
    assert delivered.status == "completed"
    assert delivered.text == "The export is ready."
