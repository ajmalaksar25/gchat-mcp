"""`gchat-mcp watch --chat all`, names in `--chat`, and the `messages_wait` tool."""
# ruff: noqa: F811  # imported pytest fixtures are used by parameter name
import io
import json
from datetime import datetime, timezone

import anyio
import pytest

from gchat_mcp import chat, follow, state, triage, watch
from tests.test_follow import START, clock  # noqa: F401 (clock is an autouse fixture)
from tests.test_snap import replay, snap_on  # noqa: F401 (fixtures)
from tests.test_triage import call, dm, put, srv  # noqa: F401 (srv is a fixture)
from tests.transport import ME


def run(chats, since=START, exclude=None, include_mine=False, polls=1, expect=0, only=("reply_needed", "unclassified")):
    out = io.StringIO()
    code = anyio.run(lambda: watch.run(set(only), 0, since, 0, polls=polls, out=out, chats=chats,
                                       inbox=False, include_mine=include_mine, exclude=exclude))
    assert code == expect
    return [json.loads(x) for x in out.getvalue().splitlines()]


def ids(lines):
    return [x["message_id"].split("/messages/")[1] for x in lines if x["event"] == "message"]


def test_all_reports_a_chat_that_was_never_named(srv):
    dm(srv, "DM3")
    put(srv, "DM3", "c1", "2026-11-23T12:30:00Z", "444", "hi from someone new")
    assert ids(run(["all"])) == ["a2", "b2", "c1"]  # oldest first across conversations; my a1 is skipped


def test_all_has_no_space_cap(srv):
    for i in range(80):
        dm(srv, f"X{i:02d}")
        put(srv, f"X{i:02d}", "m", f"2026-11-23T12:{i % 60:02d}:30Z", "444", f"msg {i}")
    assert len(ids(run(["all"]))) == 82


def test_all_include_mine(srv):
    put(srv, "DM1", "a9", "2026-11-23T12:50:00Z", ME, "my own note")
    assert ids(run(["all"], include_mine=True)) == ["a2", "b2", "a9"]


def test_all_skips_my_messages_by_default(srv):
    put(srv, "DM1", "a9", "2026-11-23T12:50:00Z", ME, "my own note")
    assert ids(run(["all"])) == ["a2", "b2"]


def test_exclude_by_id_and_name(srv):
    assert ids(run(["all"], exclude=["spaces/DM2"])) == ["a2"]


def test_exclude_by_bare_id(srv):
    assert ids(run(["all"], exclude=["DM1"])) == ["b2"]


def test_exclude_by_name(srv):
    dm(srv, "SP1", kind="SPACE", name="Design Team")
    put(srv, "SP1", "s1", "2026-11-23T12:45:00Z", "444", "standup moved")
    assert ids(run(["all"], exclude=["design team"])) == ["a2", "b2"]


def test_mute_applies_to_all(srv):
    with state.store().transact(chat.me_id()) as st:
        st["settings"]["spaces"]["spaces/DM2"] = "mute"
    assert ids(run(["all"])) == ["a2"]


def test_restart_prints_only_what_arrived_in_between(srv):
    assert ids(run(["all"])) == ["a2", "b2"]
    put(srv, "DM2", "b3", "2026-11-23T16:10:00Z", "333", "while no watcher ran")
    srv.spaces[1]["lastActiveTime"] = "2026-11-23T16:10:00Z"
    dm(srv, "DM4", last_active="2026-11-23T16:20:00Z")
    put(srv, "DM4", "d1", "2026-11-23T16:20:00Z", "444", "brand new chat in the gap")
    assert ids(run(["all"], since="")) == ["b3", "d1"]
    assert run(["all"], since="") == []  # nothing twice


def test_second_poll_in_one_process_sees_only_what_moved(srv):
    f = follow.Follow(["all"], START)
    assert [x["message_id"][-2:] for x in f.step()] == ["a2", "b2"]
    assert f.step() == []
    put(srv, "DM1", "a3", "2026-11-23T15:30:00Z", "222", "later")
    srv.spaces[0]["lastActiveTime"] = "2026-11-23T15:30:00Z"
    assert [x["message_id"][-2:] for x in f.step()] == ["a3"]


def test_unreadable_chat_is_retried_and_loses_nothing(srv, monkeypatch):
    real = chat.messages

    def flaky(space, **kw):
        if space == "spaces/DM2":
            raise chat.ApiError("spaces.messages.list", 503, "try later")
        return real(space, **kw)
    monkeypatch.setattr(chat, "messages", flaky)
    f = follow.Follow(["all"], START)
    got = f.step()
    assert [(x["event"], x.get("message_id", "")[-2:]) for x in got] == [("note", ""), ("message", "a2")]
    monkeypatch.setattr(chat, "messages", real)
    assert [(x["event"], x.get("message_id", x.get("text"))[-2:]) for x in f.step()] == [
        ("note", "in"), ("message", "b2")]  # "readable again", then the message that waited


def test_quiet_hours_hold_messages_and_release_them_later(srv):
    srv.spaces[0]["lastActiveTime"] = "2026-11-23T11:00:00Z"
    with state.store().transact(chat.me_id()) as st:
        st["settings"].update(quiet_hours="20:00-21:00", tz="Asia/Kolkata")
    f = follow.Follow(["all"], START)
    assert f.step(datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)) == []  # 20:30 IST
    with state.store().transact(chat.me_id()) as st:
        st["settings"]["spaces"]["spaces/DM2"] = "important"
    g = follow.Follow(["all"], START)  # a restart in the middle of quiet hours
    assert [x["message_id"][-2:] for x in g.step(datetime(2026, 11, 23, 15, 5, tzinfo=timezone.utc))] == ["b2"]
    assert [x["message_id"][-2:] for x in g.step(datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc))] == ["a2"]


def test_old_all_cursor_restarts_at_now(srv):
    f = follow.Follow(["all"])
    f.step(datetime(2026, 11, 23, 10, 0, tzinfo=timezone.utc))
    notes = f.step(datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc))
    assert [n["event"] for n in notes] == ["note"]


# --- names
def named(srv):
    dm(srv, "SPE", kind="SPACE", name="Sales East")
    dm(srv, "SPW", kind="SPACE", name="Sales West")
    dm(srv, "SPD", kind="SPACE", name="Design")
    put(srv, "SPD", "d1", "2026-11-23T12:30:00Z", "444", "new mock")
    put(srv, "SPE", "e1", "2026-11-23T12:31:00Z", "444", "east")


def test_name_resolves_like_find_conversations(srv):
    named(srv)
    assert ids(run(["design"])) == ["d1"]
    assert follow.resolve(["Sales East", "spaces/DM1", "DM2"]) == ["spaces/SPE", "spaces/DM1", "spaces/DM2"]


def test_exact_name_wins_over_a_longer_match(srv):
    named(srv)
    dm(srv, "SPX", kind="SPACE", name="Design Review")
    assert follow.resolve(["Design"]) == ["spaces/SPD"]


def test_ambiguous_name_fails_with_candidates_and_watches_nothing(srv):
    named(srv)
    put(srv, "SPW", "w1", "2026-11-23T12:32:00Z", "444", "west")
    out = io.StringIO()
    code = anyio.run(lambda: watch.run({"reply_needed"}, 0, START, 0, polls=3, out=out, chats=["Sales", "Design"],
                                       inbox=False))
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert code == 1 and [x["event"] for x in lines] == ["stopped"]  # not even the unambiguous Design chat
    for c in ("spaces/SPE", "spaces/SPW", "Sales East", "Sales West"):
        assert c in lines[0]["error"]
    with state.store().transact(chat.me_id()) as st:
        assert st["follow"] == {}  # no cursor moved


def test_unknown_name_fails(srv):
    with pytest.raises(follow.NoMatch, match="No conversation matches 'Nobody'"):
        follow.resolve(["Nobody"])


def test_cli_exclude_needs_all(srv, capsys):
    with pytest.raises(SystemExit) as e:
        watch.main(["--chat", "DM1", "--exclude", "DM2"])
    assert e.value.code == 2 and "--chat all" in capsys.readouterr().err


# --- MCP
def test_messages_wait_all_returns_new_messages_and_resumes(srv):
    first = call("messages_wait", {"conversations": ["all"], "since": START, "timeout_seconds": 0})
    assert [m["message_id"][-2:] for m in first["messages"]] == ["a2", "b2"]
    assert first["messages"][0]["sender"] == "Dana" and first["messages"][0]["text"].startswith("Can you join")
    again = call("messages_wait", {"conversations": ["all"], "timeout_seconds": 0})
    assert again["messages"] == [] and "No new message" in again["notes"][-1]


def test_messages_wait_names_and_exclude(srv):
    named(srv)
    got = call("messages_wait", {"conversations": ["Design", "Sales East"], "since": START, "timeout_seconds": 0})
    assert [m["message_id"][-2:] for m in got["messages"]] == ["d1", "e1"]


def test_messages_wait_all_with_exclude(srv):
    named(srv)
    got = call("messages_wait", {"conversations": ["all"], "exclude": ["Design", "DM1"], "since": START,
                                 "timeout_seconds": 0})
    assert [m["message_id"][-2:] for m in got["messages"]] == ["b2", "e1"]


def test_messages_wait_needs_conversations(srv):
    from mcp.shared.memory import create_connected_server_and_client_session
    from gchat_mcp import server

    async def go():
        async with create_connected_server_and_client_session(server.mcp) as c:
            return await c.call_tool("messages_wait", {"conversations": []})
    assert anyio.run(go).isError


def test_inbox_wait_is_unchanged(srv):
    res = call("inbox_wait", {"timeout_seconds": 0, "since": "2026-11-20T00:00:00Z"})
    assert "items" in res and "messages" not in res


# --- triage scope follows the watch scope
def test_all_sends_every_followed_message_to_snap_and_prints_what_needs_me(srv, replay):
    hits, _ = replay  # recorded answer: i0 reply_needed, i1 no_reply_needed
    lines = run(["all"], only=("reply_needed",))
    assert [(x["message_id"][-2:], x["category"], x["classified_by"]) for x in lines] == [("a2", "reply_needed", "snap")]
    sent = hits[0][1]["state"]["items"]
    assert [r["picked_because"] for r in sent.values()] == [triage.TRIGGERS["f"]] * 2
    assert run(["all"], since="") == []  # the no_reply_needed one was not printed, and is not printed later


def test_followed_message_snap_is_unsure_about_still_reaches_me(srv, replay):
    _, answer = replay
    answer["answers"]["i0"]["confidence"] = 0.5
    lines = run(["all"])
    assert [(x["message_id"][-2:], x["category"]) for x in lines if x["event"] == "message"] == [("a2", "unclassified")]
    assert any("below confidence" in x["text"] for x in lines if x["event"] == "note")


def test_my_own_messages_pass_unclassified_and_never_reach_snap(srv, replay):
    hits, _ = replay
    put(srv, "DM1", "a9", "2026-11-23T12:50:00Z", ME, "claude, send him the deck")
    lines = run(["all"], include_mine=True, only=("reply_needed",))
    mine = [x for x in lines if x["event"] == "message" and x["mine"]]
    assert [(x["message_id"][-2:], x.get("category")) for x in mine] == [("a9", None)]
    assert len(hits[0][1]["state"]["items"]) == 2  # only the two messages from others went to Snap
