"""search_messages: Google's message search, and the scan of recent messages when it is refused."""
import types
from datetime import datetime, timedelta, timezone

import pytest

from gchat_mcp import chat, server
from tests.transport import ChatServer, scope_denied

SP = "spaces/AAA"


@pytest.fixture
def srv(monkeypatch):
    s = ChatServer()
    s.spaces[0]["lastActiveTime"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr(chat, "_acquire", lambda: (s, "grant-1"))
    monkeypatch.setattr(chat, "time", types.SimpleNamespace(sleep=lambda t: None))
    chat._identities.clear()
    monkeypatch.setattr(chat, "label", lambda sp: "Team")
    monkeypatch.setattr(chat, "who", lambda u: "Priya")
    monkeypatch.setattr(chat, "person", lambda u: {"name": "Priya", "email": "priya@x.com"})
    return s


def msg(n, text, days_ago=1.0):
    at = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return {"name": f"{SP}/messages/m{n}", "sender": {"name": "users/222", "type": "HUMAN"}, "text": text,
            "createTime": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "thread": {"name": f"{SP}/threads/t{n}"}}


def searches(srv):
    return [body for method, path, _, body, _ in srv.log if path.endswith("messages:search")]


def scans(srv):
    return [p for method, path, p, _, _ in srv.log if method == "GET" and path == f"v1/{SP}/messages"]


def test_the_whole_history_is_searched_by_google(srv):
    srv.found = [msg(1, "the launch plan", days_ago=400)]
    out = server.search_messages(["launch"])
    assert searches(srv) == [{"filter": '"launch"', "pageSize": 100}]
    assert "1 match(es), showing 1" in out and f"Team | `{SP}` | thread `t1`" in out and "the launch plan" in out
    assert "muted" in out and "Partial" not in out  # what Google's search leaves out is said


def test_the_last_days_are_also_read_and_matched_exactly(srv):
    """Google finds whole words only and skips muted conversations and app messages."""
    both = msg(1, "the launch plan", days_ago=1)
    srv.messages = {m["name"]: m for m in [both, msg(2, "relaunched it", days_ago=2)]}
    srv.found = [both, msg(3, "old launch", days_ago=90)]
    out = server.search_messages(["launch"])
    assert "3 match(es), showing 3" in out
    assert out.index("the launch plan") < out.index("relaunched it") < out.index("old launch")


def test_the_filters_google_gets_right_go_to_google(srv):
    server.search_messages(["launch plan", 'say "go"'], conversation_id="AAA",
                           sender_email="priya@x.com", before="2026-02-03T00:00:00+00:00")
    assert searches(srv)[0]["filter"] == (
        '"launch plan" "say go" AND create_time < "2026-02-03T00:00:00Z"'
        f' AND space.name = "{SP}" AND sender.name = "users/priya@x.com"')
    assert not scans(srv)  # nothing of the last days was asked for


def test_since_is_applied_here_and_ends_the_paging(srv):
    srv.found = [msg(n, f"launch {n}", days_ago=20 * n) for n in range(1, 8)]
    since = (datetime.now(timezone.utc) - timedelta(days=50)).isoformat()
    out = server.search_messages(["launch"], since=since)
    assert "create_time" not in searches(srv)[0]["filter"] and len(searches(srv)) == 2
    assert "2 match(es), showing 2" in out and "launch 2" in out and "launch 3" not in out


def test_other_senders_google_lets_through_are_dropped(srv, monkeypatch):
    monkeypatch.setattr(chat, "person", lambda u: {"email": "priya@x.com" if u["name"] == "users/222" else "sam@x.com"})
    srv.found = [msg(1, "launch hers"), {**msg(2, "launch his"), "sender": {"name": "users/333", "type": "HUMAN"}}]
    out = server.search_messages(["launch"], sender_email="Priya@x.com")
    assert "launch hers" in out and "launch his" not in out


def test_pages_are_followed_up_to_the_limit(srv):
    srv.found = [msg(n, f"launch {n}", days_ago=10 + n) for n in range(5)]
    out = server.search_messages(["launch"], limit=3)
    assert len(searches(srv)) == 2 and searches(srv)[1]["pageToken"] == "2"
    assert "3 match(es) shown, newest first; more exist" in out and "launch 2" in out and "launch 3" not in out


def test_a_search_that_stops_early_says_where(srv, monkeypatch):
    monkeypatch.setattr(server, "SEARCH_PAGES", 2)
    monkeypatch.setattr(chat, "person", lambda u: {"email": "sam@x.com"})
    srv.found = [msg(n, f"launch {n}", days_ago=10 + n) for n in range(9)]
    out = server.search_messages(["launch"], sender_email="priya@x.com")
    assert out.startswith("No matching messages.") and "Stopped after 2 pages" in out


def test_nothing_found_still_says_what_is_left_out(srv):
    out = server.search_messages(["launch"])
    assert out.startswith("No matching messages.") and "muted" in out


@pytest.mark.parametrize("refusal", [403, 404, "scope"])
def test_a_refused_search_scans_recent_messages_and_says_so(srv, refusal):
    if refusal == "scope":
        srv.deny.add("POST messages:search")
        assert scope_denied().status_code == 403
    else:
        srv.search_status = refusal
    srv.messages = {m["name"]: m for m in [msg(1, "launch today"), msg(2, "launch last month", days_ago=30)]}
    out = server.search_messages(["launch"])
    assert out.startswith("Partial search: Google's message search was refused")
    assert "launch today" in out and "launch last month" not in out
    assert server.search_messages(["absent"]).startswith("Partial search:")


def test_the_scan_honours_before(srv):
    srv.search_status = 403
    srv.messages = {m["name"]: m for m in [msg(1, "launch new", days_ago=1), msg(2, "launch old", days_ago=22)]}
    before = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    out = server.search_messages(["launch"], before=before)  # the 7 days before `before`, not before now
    assert "launch old" in out and "launch new" not in out


def test_any_other_refusal_is_an_error(srv):
    srv.search_status = 400
    with pytest.raises(chat.ApiError):
        server.search_messages(["launch"])
    assert not scans(srv)
