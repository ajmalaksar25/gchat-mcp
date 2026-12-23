"""agent_send / agent_inbox through a real MCP client session, with Chat behind tests/transport.ChatServer."""
# ruff: noqa: F811  # imported pytest fixtures are used by parameter name
import anyio
import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session

from gchat_mcp import agents, server
from tests.test_triage import SINCE, dm, put, srv  # noqa: F401 (srv is a fixture)
from tests.transport import ME, reply

ASK = "🤖 codex asks\nWhich database does staging use?"


def call(tool, client="claude-code", **args):
    async def go():
        info = types.Implementation(name=client, version="1")
        async with create_connected_server_and_client_session(server.mcp._mcp_server, client_info=info) as c:
            return await c.call_tool(tool, args)
    return anyio.run(go)


def inbox(**args):
    r = call("agent_inbox", **{"since": SINCE, **args})
    assert not r.isError, r.content
    return r.structuredContent


def posts(srv):
    return [x for x in srv.log if x[0] == "POST"]


def test_send_to_an_email_posts_a_readable_message_and_returns_the_thread(srv):
    srv.dms = {"users/dana@x.com": "spaces/DM1"}
    r = call("agent_send", to="dana@x.com", text="Which database?", asks=True)
    assert not r.isError, r.content
    assert posts(srv)[0][1] == "v1/spaces/DM1/messages"
    assert posts(srv)[0][3]["text"] == "🤖 claude-code asks\nWhich database?"
    assert "thread_id: spaces/DM1/threads/new" in r.content[0].text


def test_answer_goes_into_the_thread_it_answers(srv):
    srv.threads.add("spaces/DM1/threads/T")
    r = call("agent_send", client="codex", to="spaces/DM1", thread_id="spaces/DM1/threads/T", text="Postgres")
    assert not r.isError, r.content
    _, _, params, body, _ = posts(srv)[0]
    assert body == {"thread": {"name": "spaces/DM1/threads/T"}, "text": "🤖 codex says\nPostgres"}
    assert params["messageReplyOption"] == "REPLY_MESSAGE_OR_FAIL"


@pytest.mark.parametrize("args, says", [
    ({"to": "nobody@x.com", "text": "hi"}, "start_conversation"),
    ({"to": "spaces/DM1", "text": "  "}, "empty"),
    ({"to": "spaces/DM1", "text": "key is sk_" + "test_abcdefgh12345678"}, "key or token"),
    ({"to": "spaces/DM1", "text": "hey <users/all>"}, "@mention"),
    ({"to": "spaces/DM1", "text": "hi", "thread_id": "spaces/DM2/threads/T"}, "is not in"),
    ({"to": "spaces/DM1", "text": "hi", "thread_id": "gone"}, "has no messages"),
])
def test_refused_sends_post_nothing(srv, args, says):
    srv.dms = {"users/dana@x.com": "spaces/DM1"}
    r = call("agent_send", **args)
    assert r.isError and says in r.content[0].text
    assert posts(srv) == []


def test_inbox_returns_only_agent_messages_from_others_once(srv):
    put(srv, "DM1", "q1", "2026-11-23T12:00:00Z", "222", ASK, "Q")
    put(srv, "DM1", "q2", "2026-11-23T12:01:00Z", ME, "🤖 claude-code says\nmine", "Q2")
    out = inbox()
    assert [(m["sender"], m["agent"], m["kind"], m["text"], m["thread_id"]) for m in out["messages"]] == [
        ("Dana", "codex", "asks", "Which database does staging use?", "spaces/DM1/threads/Q")]
    assert inbox()["messages"] == []


def test_inbox_and_triage_do_not_hide_each_others_items(srv):
    put(srv, "DM1", "q1", "2026-11-23T12:00:00Z", "222", ASK, "Q")
    assert len(inbox()["messages"]) == 1
    items = call("inbox_triage", since=SINCE, only_new=True).structuredContent["items"]
    assert "spaces/DM1/messages/q1" in [i["id"] for i in items]


def test_muted_conversation_is_skipped_and_not_marked_read(srv):
    put(srv, "DM1", "q1", "2026-11-23T12:00:00Z", "222", ASK, "Q")
    call("inbox_settings", mute=["DM1"])
    assert inbox()["messages"] == []
    call("inbox_settings", normal=["DM1"])
    assert len(inbox()["messages"]) == 1


def test_thread_wait_returns_what_followed_my_message_even_if_the_inbox_took_it(srv):
    put(srv, "DM1", "t0", "2026-11-23T12:00:00Z", "222", "older", "Q")
    put(srv, "DM1", "t1", "2026-11-23T12:01:00Z", ME, "🤖 claude-code asks\nWhich?", "Q")
    assert inbox(thread_id="spaces/DM1/threads/Q")["messages"] == []
    put(srv, "DM1", "t2", "2026-11-23T12:02:00Z", "222", "🤖 codex says\nPostgres", "Q")
    put(srv, "DM1", "t3", "2026-11-23T12:03:00Z", "222", "the one on the dev host", "Q")
    assert len(inbox()["messages"]) == 1  # another session of mine reads the inbox first
    got = inbox(thread_id="spaces/DM1/threads/Q")["messages"]
    assert [(m["agent"], m["text"]) for m in got] == [("codex", "Postgres"), ("", "the one on the dev host")]


def test_wait_picks_up_a_message_that_arrives_later(srv, monkeypatch):
    monkeypatch.setattr(server, "POLL_MIN", 0.05)
    real, looks = server._agent_new, []

    def look(*a):
        looks.append(1)
        if len(looks) == 2:
            put(srv, "DM2", "q9", "2026-11-23T17:00:00Z", "333", ASK, "Q")
            next(s for s in srv.spaces if s["name"] == "spaces/DM2")["lastActiveTime"] = "2026-11-23T17:00:00Z"
        return real(*a)
    monkeypatch.setattr(server, "_agent_new", look)
    assert [m["sender"] for m in inbox(wait_seconds=5)["messages"]] == ["Priya"]
    assert len(looks) == 2


def test_unreadable_conversation_is_noted_and_retried(srv, monkeypatch):
    put(srv, "DM1", "q1", "2026-11-23T12:00:00Z", "222", ASK, "Q")
    real = srv.route
    monkeypatch.setattr(srv, "route", lambda method, path, *a: reply(403, {"error": {"message": "no"}})
                        if path == "v1/spaces/DM1/messages" else real(method, path, *a))
    out = inbox()
    assert out["messages"] == [] and "spaces/DM1" in out["notes"][0]
    monkeypatch.setattr(srv, "route", real)
    assert len(inbox()["messages"]) == 1


def test_header_round_trip_and_ordinary_messages():
    assert agents.parse(agents.compose("Codex CLI_2", "line 1\n\nline 2", False)) == ("Codex-CLI-2", "says", "line 1\n\nline 2")
    for text in ("hello", "🤖 beep", "see:\n🤖 codex asks\nx", "🤖 codex asks nicely\nx"):
        assert agents.parse(text) is None
