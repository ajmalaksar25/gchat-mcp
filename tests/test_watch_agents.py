"""`gchat-mcp watch --agents`: colleagues' agents and ended decisions as watcher lines, and nothing else changed."""
# ruff: noqa: F811  # imported pytest fixtures are used by parameter name
import io
import json
import time

import anyio
import pytest

from gchat_mcp import decisions, server, watch
from tests.test_decisions import ask, home  # noqa: F401 (home is an autouse fixture)
from tests.test_decisions import call as call_tool
from tests.test_follow import START, clock  # noqa: F401 (clock is an autouse fixture)
from tests.test_triage import put, srv  # noqa: F401 (srv is a fixture)

ASKS = "🤖 codex asks\nWhich database does staging use?"


@pytest.fixture(autouse=True)
def recent(monkeypatch):
    since = server._since
    monkeypatch.setattr(server, "_since", lambda s, days: since(s or START, days))


def run(polls=1, agents=True, poll=0, expect=0, **k):
    out = io.StringIO()
    k = {"chats": None, "inbox": False, **k}
    code = anyio.run(lambda: watch.run({"reply_needed", "unclassified"}, poll, START, 0, polls=polls, out=out,
                                       agents=agents, **k))
    assert code == expect
    return [json.loads(x) for x in out.getvalue().splitlines()]


def ended(d, ago=10.0, **k):
    """`d`, answered `ago` seconds ago."""
    decisions.end(d, decisions.ANSWERED, via="terminal", **k)
    p = decisions.root() / f"{d.id}.end.json"
    p.write_text(json.dumps({**json.loads(p.read_text()), "at": time.time() - ago}))


def test_agent_message_is_one_line_with_the_text_and_where_to_answer(srv):
    put(srv, "DM1", "g1", "2026-11-23T12:45:00Z", "222", ASKS)
    [e] = run()
    assert (e["event"], e["agent"], e["kind"]) == ("agent", "codex", "asks")
    assert e["text"] == "Which database does staging use?" and "truncated" not in e
    assert e["conversation_id"] == "spaces/DM1" and e["message_id"] == "spaces/DM1/messages/g1" and e["thread_id"]
    assert run() == []  # a restarted watcher does not repeat it


def test_people_are_not_agent_lines(srv):
    assert run() == []  # the fixture's chats hold only people's messages


def test_long_message_says_it_was_cut(srv):
    put(srv, "DM1", "g1", "2026-11-23T12:45:00Z", "222", "🤖 codex says\n" + "x" * 5000)
    [e] = run()
    assert len(e["text"]) == watch.AGENT_CAP and e["truncated"] is True


def test_not_printed_twice_next_to_chats_and_inbox(srv):
    put(srv, "DM1", "g1", "2026-11-23T12:45:00Z", "222", ASKS)
    lines = run(chats=["all"], inbox=True)
    assert [e["event"] for e in lines if e.get("message_id", "").endswith("/g1")] == ["agent"]
    assert any(e["event"] == "message" for e in lines)  # people's messages still come through


def test_a_wrong_chat_name_takes_no_agent_message(srv):
    put(srv, "DM1", "g1", "2026-11-23T12:45:00Z", "222", ASKS)
    assert [e["event"] for e in run(chats=["No Such Person"], expect=1)] == ["stopped"]
    assert [e["event"] for e in run()] == ["agent"]


def test_without_the_flag_nothing_changes(srv):
    put(srv, "DM1", "g1", "2026-11-23T12:45:00Z", "222", ASKS)
    ended(decisions.save(ask()), choice="Postgres")
    lines = run(agents=False, chats=["all"])
    assert {e["event"] for e in lines} == {"message"}
    assert any(e["message_id"].endswith("/g1") for e in lines)  # an ordinary message, as before


def test_local_answer_is_printed_once_and_not_after_a_restart(srv):
    d = decisions.save(ask())
    assert run() == []
    ended(d, choice="Postgres", note="keep backups")
    [e] = run()
    assert e == {"event": "decision", "decision_id": d.id, "status": "answered", "question": "Which database?",
                 "choice": "Postgres", "note": "keep backups", "answered_by": "you", "via": "terminal", "asked_to": ""}
    assert run() == []


def test_answer_the_tool_already_returned_is_not_printed(srv):
    d = decisions.save(ask())
    ended(d, choice="Postgres")
    assert call_tool("get_decision", decision_id=d.id)["choice"] == "Postgres"
    assert run() == []


def test_fresh_answer_is_left_for_the_waiting_tool_then_printed(srv):
    d = decisions.save(ask())
    ended(d, ago=0, choice="Postgres")
    seen = set()
    assert decisions.untold(seen, 0) == ([], True)
    assert [x.id for x in decisions.untold(seen, 0, settle=0)[0]] == [d.id]


def test_every_running_watcher_prints_it_and_a_later_one_does_not(srv):
    a, b = watch.Agents(), watch.Agents()
    a.since = b.since = time.time() - 60
    ended(decisions.save(ask()), choice="Postgres")
    assert len(a.ended()) == len(b.ended()) == 1 and a.ended(True) == b.ended(True) == []
    assert run() == []


def test_listing_does_not_take_the_line_away(srv):
    ended(decisions.save(ask()), choice="Postgres")
    call_tool("list_decisions", include_settled=True)
    assert [e["event"] for e in run()] == ["decision"]


def test_a_local_problem_is_a_note_not_an_outage(srv, monkeypatch):
    d = ask(asked_to="Dana")
    d.space, d.message, d.thread = "spaces/DM1", "spaces/DM1/messages/q", "spaces/DM1/threads/T"
    decisions.save(d)
    monkeypatch.setattr(decisions, "refresh", lambda d: (_ for _ in ()).throw(ValueError("The folder /x does not exist.")))
    lines = run(polls=4)
    assert [e["event"] for e in lines] == ["note"] and "/x" in lines[0]["text"]


def test_expired_request_is_printed(srv):
    d = ask()
    d.created, d.expires = time.time() - 100, time.time() - 50
    decisions.save(d)
    assert [e["status"] for e in run()] == ["expired"]


def test_answer_between_polls_is_printed_without_waiting_for_the_next(srv, monkeypatch):
    d, naps = decisions.save(ask()), []

    async def nap(s):
        naps.append(s)
        if len(naps) == 3:
            ended(d, choice="Postgres")
    monkeypatch.setattr(watch.anyio, "sleep", nap)
    ag_calls = []
    poll = watch.Agents.poll
    monkeypatch.setattr(watch.Agents, "poll", lambda self: ag_calls.append(len(naps)) or poll(self))
    looks = []
    monkeypatch.setattr(watch, "emit", lambda e, out: looks.append((len(naps), e["event"])))
    run(polls=2, poll=30)
    assert looks == [(3, "decision")] and ag_calls == [0, 30]  # the poll interval itself is unchanged


def test_colleague_answer_in_the_thread_is_printed(srv):
    d = ask(asked_to="Dana")
    d.space, d.message, d.thread = "spaces/DM1", "spaces/DM1/messages/q", "spaces/DM1/threads/T"
    decisions.save(d)
    put(srv, "DM1", "q", "2026-11-23T12:44:00Z", "111", decisions.ask_text(d), thread="T")
    put(srv, "DM1", "r", "2026-11-23T12:45:00Z", "222", "1", thread="T")
    decisions.refresh(decisions.get(d.id))
    p = decisions.root() / f"{d.id}.end.json"
    p.write_text(json.dumps({**json.loads(p.read_text()), "at": time.time() - 10}))
    [e] = run()
    assert (e["event"], e["choice"], e["via"], e["asked_to"]) == ("decision", "Postgres", "chat", "Dana")


def test_unreadable_thread_does_not_silence_agents(srv, monkeypatch):
    d = ask(asked_to="Dana")
    d.space, d.message, d.thread = "spaces/GONE", "spaces/GONE/messages/q", "spaces/GONE/threads/T"
    decisions.save(d)
    put(srv, "DM1", "g1", "2026-11-23T12:45:00Z", "222", ASKS)
    monkeypatch.setattr(decisions, "refresh", lambda d: (_ for _ in ()).throw(RuntimeError("503")))
    assert [e["event"] for e in run()] == ["agent"]


def test_a_conversation_that_is_gone_is_a_note_then_expires(srv, monkeypatch):
    d = ask(asked_to="Dana")
    d.space, d.message, d.thread = "spaces/GONE", "spaces/GONE/messages/q", "spaces/GONE/threads/T"
    decisions.save(d)
    real = watch.chat.messages
    monkeypatch.setattr(watch.chat, "messages", lambda s, *a, **k: real(s, *a, **k) if s != "spaces/GONE" else
                        (_ for _ in ()).throw(watch.chat.ApiError("messages", 404, "not found")))
    assert [e["event"] for e in run(polls=4)] == ["note"]
    d.expires = time.time() - 50
    decisions.save(d)
    assert run() == []  # settled just now: left a moment for a tool that may be waiting for it
    p = decisions.root() / f"{d.id}.end.json"
    p.write_text(json.dumps({**json.loads(p.read_text()), "at": time.time() - 10}))
    [e] = run()
    assert (e["event"], e["status"]) == ("decision", "expired")


def test_flag_alone_does_not_turn_the_inbox_on(monkeypatch):
    got = {}

    async def fake(*a, **k):
        got.update(k)
        return 0
    monkeypatch.setattr(watch, "run", fake)
    for argv, inbox, agents in ([], True, False), (["--agents"], False, True), (["--agents", "--inbox"], True, True), \
            (["--chat", "all"], False, False):
        watch.main(argv)
        assert (got["inbox"], got["agents"]) == (inbox, agents), argv
