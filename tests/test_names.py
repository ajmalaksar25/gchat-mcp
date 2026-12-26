"""The saved table of DM and group chat names: a new process finds a conversation without reading its members again."""
import json
import types

import pytest

from gchat_mcp import auth, chat, follow, names, server, state
from tests.modes import has_mode
from tests.transport import ChatServer, ME, reply


@pytest.fixture
def srv(monkeypatch, tmp_path):
    s = ChatServer()
    s.page_size = 100
    s.spaces = []
    s.in_space = {}  # space -> user ids
    s.unreadable = set()
    s.profiles = {"222": {"name": "Priya Shah", "email": "priya@x.com"}, "333": {"name": "Dana Cole", "email": "d@x.com"}}
    inner = s.route

    def route(method, path, params, js, body):
        sid = path.removeprefix("v1/spaces/").removesuffix("/members")
        if path == f"v1/spaces/{sid}/members":
            if sid in s.unreadable:
                return reply(403, {"error": {"message": "no"}})
            return reply(200, {"memberships": [{"member": {"name": f"users/{i}", "type": "HUMAN"}} for i in s.in_space[sid]]})
        got = next((x for x in s.spaces if path == f"v1/{x['name']}"), None)
        return reply(200, got) if got else inner(method, path, params, js, body)
    monkeypatch.setattr(s, "route", route)
    monkeypatch.setattr(chat, "_acquire", lambda: (s, "grant-1"))
    monkeypatch.setattr(chat, "time", types.SimpleNamespace(sleep=lambda t: None))
    monkeypatch.setenv("GCHAT_MCP_STATE", "file")
    monkeypatch.setenv("GCHAT_MCP_STATE_DIR", str(tmp_path / "state"))
    state.reset()
    new_process()
    chatroom(s, "DMP", "222")
    chatroom(s, "DMD", "333")
    yield s
    new_process()


def chatroom(srv, sid, *others):
    srv.in_space[sid] = [ME, *others]
    srv.spaces = [x for x in srv.spaces if x["name"] != f"spaces/{sid}"] + [{
        "name": f"spaces/{sid}", "spaceType": "DIRECT_MESSAGE" if len(others) == 1 else "GROUP_CHAT",
        "membershipCount": {"joinedDirectHumanUserCount": len(others) + 1}, "lastActiveTime": "2026-11-23T16:00:00Z"}]


def new_process():
    names.reset()
    chat._people.clear()
    chat._identities.clear()


def member_reads(srv):
    n = sum(p.endswith("/members") for _, p, *_ in srv.log)
    srv.log.clear()
    return n


def saved():
    [f] = names.ROOT.glob("*.json")
    return f, json.loads(f.read_text(encoding="utf-8"))["names"]


def a_day_later(monkeypatch):
    now = names.time.time()
    monkeypatch.setattr(names, "time", types.SimpleNamespace(time=lambda: now + names.RECHECK + 60))


def test_a_new_process_finds_a_person_without_reading_members(srv):
    assert "spaces/DMP" in server.find_conversations("priya") and member_reads(srv) == 2
    new_process()
    out = server.find_conversations("priya")
    assert "spaces/DMP" in out and "spaces/DMD" not in out
    assert member_reads(srv) == 0


def test_the_file_holds_names_and_ids_only_and_is_private(srv):
    server.find_conversations("priya")
    f, table = saved()
    assert {k: v["name"] for k, v in table.items()} == {"spaces/DMP": "Priya Shah", "spaces/DMD": "Dana Cole"}
    assert set(table["spaces/DMP"]) == {"name", "members", "at"}
    assert "@" not in f.read_text(encoding="utf-8") and ME not in f.name
    assert has_mode(f, 0o600)


def test_a_group_whose_size_changed_is_read_again(srv):
    chatroom(srv, "GRP", "222", "333")
    server.find_conversations("priya")
    new_process()
    srv.profiles["444"] = {"name": "Noor Aziz", "email": "n@x.com"}
    chatroom(srv, "GRP", "222", "333", "444")
    member_reads(srv)
    assert "spaces/GRP" in server.find_conversations("noor") and member_reads(srv) == 1


def test_an_old_name_is_checked_when_it_matches_or_when_nothing_does(srv, monkeypatch):
    server.find_conversations("priya")
    new_process()
    a_day_later(monkeypatch)
    srv.profiles["222"]["name"] = "Priya Nair"
    member_reads(srv)
    assert "Priya Nair" in server.find_conversations("priya") and member_reads(srv) == 1  # only the match
    srv.profiles["333"]["name"] = "Dee Cole"
    new_process()
    assert "spaces/DMD" in server.find_conversations("dee")  # known as Dana: nothing matched, so it looked again


def test_a_conversation_i_left_is_forgotten(srv):
    server.find_conversations("priya")
    srv.spaces = [x for x in srv.spaces if x["name"] != "spaces/DMP"]
    new_process()
    assert server.find_conversations("priya") == "No conversations found."
    assert list(saved()[1]) == ["spaces/DMD"]


def test_two_processes_add_to_one_file(srv):
    server.find_conversations("priya")
    f, table = saved()
    f.write_text(json.dumps({"names": {"spaces/DMD": table["spaces/DMD"]}}), encoding="utf-8")
    chatroom(srv, "GRP", "222", "333")
    names.put(ME, "spaces/GRP", "Priya Shah, Dana Cole", 3)
    names.save()
    assert set(saved()[1]) == {"spaces/DMD", "spaces/GRP"}  # merged with what the other one wrote


@pytest.mark.parametrize("content", ["{broken", "[1]", '{"names": {"spaces/DMP": {"name": 5}}}'])
def test_a_damaged_file_only_costs_a_lookup(srv, content):
    server.find_conversations("priya")
    saved()[0].write_text(content, encoding="utf-8")
    new_process()
    assert "spaces/DMP" in server.find_conversations("priya")
    assert saved()[1]["spaces/DMP"]["name"] == "Priya Shah"


def test_a_profile_that_failed_to_load_is_not_saved(srv):
    del srv.profiles["333"]
    server.find_conversations("priya")
    assert list(saved()[1]) == ["spaces/DMP"]


def test_unreadable_members_are_reported_not_taken_as_no_match(srv):
    srv.unreadable = {"DMP"}
    out = server.find_conversations("priya")
    assert "No conversations found." in out and "1 DMs/group chats could not be name-checked" in out


def test_more_than_one_call_can_check_is_said_and_the_next_call_goes_on(srv, monkeypatch):
    monkeypatch.setattr(server, "MAX_SPACES", 1)
    assert "1 DMs/group chats were not name-checked yet" in server.find_conversations("dana")
    assert "spaces/DMD" in server.find_conversations("dana")


def test_nothing_is_written_for_other_people(srv, monkeypatch):
    monkeypatch.setattr(auth, "_remote_source", lambda: None)
    assert "spaces/DMP" in server.find_conversations("priya")
    assert not names.ROOT.exists()


def test_memory_state_writes_no_file(srv, monkeypatch):
    monkeypatch.setenv("GCHAT_MCP_STATE", "memory")
    state.reset()
    assert "spaces/DMP" in server.find_conversations("priya")
    assert not names.ROOT.exists()


# --- reading by name
def say(srv, sid, text):
    srv.messages[f"spaces/{sid}/messages/m"] = {
        "name": f"spaces/{sid}/messages/m", "createTime": "2026-11-23T11:00:00Z", "text": text,
        "sender": {"name": "users/222", "type": "HUMAN"}, "thread": {"name": f"spaces/{sid}/threads/T"}}


@pytest.mark.parametrize("ref", ["Priya Shah", "priya", "priya@x.com", "spaces/DMP", "DMP", "https://chat.google.com/dm/DMP"])
def test_a_conversation_is_read_by_name_email_link_or_id(srv, ref):
    say(srv, "DMP", "the deck is ready")
    srv.dms = {"users/priya@x.com": "spaces/DMP"}
    out = server.read_conversation(ref)
    assert "the deck is ready" in out and "Priya Shah (`spaces/DMP`)" in out


def test_a_name_that_fits_several_conversations_reads_none(srv):
    chatroom(srv, "GRP", "222", "333")
    say(srv, "DMP", "private")
    with pytest.raises(follow.NoMatch, match="matches 2 conversations") as e:
        server.read_conversation("priya")
    assert "spaces/DMP" in str(e.value) and "spaces/GRP" in str(e.value)


def test_a_name_not_found_says_what_was_not_checked(srv, monkeypatch):
    monkeypatch.setattr(server, "MAX_SPACES", 1)
    with pytest.raises(follow.NoMatch, match="1 DMs/group chats were not name-checked yet"):
        server.read_conversation("dana")


def test_search_and_members_take_a_name(srv):
    say(srv, "DMP", "the deck is ready")
    srv.search_status = 403
    assert "the deck is ready" in server.search_messages(["deck"], since="2026-11-20T00:00:00Z", conversation_id="Priya Shah")
    assert "Priya Shah <priya@x.com>" in server.list_members("Priya Shah")


def test_sending_still_needs_an_id(srv):
    with pytest.raises(ValueError, match="Not a conversation id"):
        server.send_message("Priya Shah", "hi")
    assert not any(m == "POST" for m, *_ in srv.log)
