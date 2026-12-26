"""Decisions: the store, the Chat format, secrets, and the MCP tools with a client that can (or cannot) prompt."""
# ruff: noqa: F811  # imported pytest fixtures are used by parameter name
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anyio
import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session

from gchat_mcp import agents, chat, decisions, secretfile, server
from tests.modes import has_mode
from tests.test_triage import put, srv  # noqa: F401 (srv is a fixture)
from tests.transport import ME

VALUE = "s3cret value$1"


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("GCHAT_MCP_DECISIONS_DIR", str(tmp_path / "decisions"))
    monkeypatch.setenv("GCHAT_MCP_PAGE", "off")
    return tmp_path


def ask(**k):
    k = {"question": "Which database?", "options": ["Postgres", "MySQL"], "asked_by": "codex", **k}
    return decisions.new(**k)


def call(tool, elicit=None, **args):
    async def go():
        async with create_connected_server_and_client_session(
                server.mcp._mcp_server, client_info=types.Implementation(name="codex", version="1"),
                elicitation_callback=elicit) as c:
            return await c.call_tool(tool, args)
    r = anyio.run(go)
    return r.content[0].text if r.isError else r.structuredContent or r.content[0].text


def answers(action, content=None, delay=0.0, seen=None):
    async def cb(context, params):
        if seen is not None:
            seen.append(params)
        await anyio.sleep(delay)
        return types.ElicitResult(action=action, content=content)
    return cb


ASK = {"question": "Ship it?", "options": ["Approve", "Wait"]}


# --- store
def test_first_answer_wins_and_files_are_private(home):
    d = decisions.save(ask())
    assert decisions.answer(d, "terminal", "MySQL", "cheaper") == "Answered: MySQL"
    with pytest.raises(ValueError, match="already answered"):
        decisions.answer(d, "page", "Postgres")
    got = decisions.get(d.id)
    assert (got.status, got.choice, got.note, got.via, got.by) == ("answered", "MySQL", "cheaper", "terminal", "you")
    assert all(has_mode(p, 0o600) for p in decisions.root().iterdir())
    assert has_mode(decisions.root(), 0o700)


def test_expired_is_not_an_answer_and_old_ones_are_forgotten():
    d = ask()
    d.expires = time.time() - 1
    decisions.save(d)
    assert decisions.get(d.id).status == "expired"
    with pytest.raises(ValueError, match="already expired"):
        decisions.answer(d, "page", "Postgres")
    old = ask()
    old.expires = time.time() - decisions.KEEP_SECONDS - 1
    decisions.save(old)
    decisions.save(ask())
    assert old.id not in [x.id for x in decisions.all_()]


@pytest.mark.parametrize("bad, says", [
    ({"question": " "}, "question"), ({"options": ["one"]}, "2 to 9"), ({"options": ["a", "A"]}, "different"),
    ({"recommended": "Oracle"}, "recommended"), ({"context": "x" * 9000}, "context"),
    ({"options": ["Keep (recommended)", "Replace"]}, "recommended"),
])
def test_unclear_requests_are_refused(bad, says):
    with pytest.raises(ValueError, match=says):
        ask(**bad)


def test_ids_cannot_leave_the_folder():
    with pytest.raises(ValueError):
        decisions.get("../state/x")


# --- Chat format
def test_ask_is_readable_and_round_trips(home):
    d = ask(recommended="Postgres", context="Staging only.\n\nSee docs/db.md")
    d.expires = 1_800_000_000
    text = decisions.ask_text(d)
    assert text == ("🤖 codex asks for a decision\nWhich database?\n\nStaging only.\n\nSee docs/db.md\n\n"
                    "Reply in this thread with a number. Open until 2027-01-15 08:00 UTC.\n"
                    "[1] Postgres (recommended)\n[2] MySQL")
    agent, kind, rest = agents.parse(text)
    got = decisions.parse_ask(kind, rest)
    assert got == {"kind": "choice", "options": ["Postgres", "MySQL"], "recommended": "Postgres",
                   "question": "Which database?", "context": "Staging only.\n\nSee docs/db.md", "expires": 1_800_000_000}
    for kind_, k in ((agents.ASKS, {"options": []}), (agents.SECRET, {"question": "KEY", "options": [], "secret": True,
                                                                     "save_to": str(home / ".env"), "context": "deploy"})):
        d = ask(**k)
        d.key, d.expires = "ab" * 32, 1_800_000_000
        got = decisions.parse_ask(kind_ if d.kind == "secret" else agents.DECISION, agents.parse(decisions.ask_text(d))[2])
        assert (got["kind"], got["expires"], got["context"]) == (d.kind, d.expires, d.context)


@pytest.mark.parametrize("text, want", [
    ("2", ("MySQL", "", "chat")), ("[2]", ("MySQL", "", "chat")), ("mysql", ("MySQL", "", "chat")),
    ("2. MySQL\nbut only for now", ("MySQL", "but only for now", "chat")),
    ("✅ Decision: [1] Postgres\nas agreed", ("Postgres", "as agreed", "chat")),
    ("🤖 claude-code says\n1", ("Postgres", "", "agent")), ("✅ Answer\nneither, use SQLite", ("", "neither, use SQLite", "chat")),
    ("let me check", None), ("3", None), ("2 days please", None), ("🤖 claude-code asks\n1", None),
])
def test_which_replies_settle_a_choice(text, want):
    a = decisions.read_answer(ask(), text)
    assert (a and (a.get("choice", ""), a["note"], a["via"])) == want


def test_text_from_others_cannot_draw_on_the_screen():
    got = decisions.parse_ask(agents.DECISION, "Pick\x1b[2J\u202e\n\x1b]0;x\x07why\n[1] a\x1b[A\n[2] b")
    assert "\x1b" not in json.dumps(got, ensure_ascii=False) and "\u202e" not in got["question"]


def test_a_number_that_fits_two_options_settles_nothing():
    d = ask(options=["3", "2", "1"])
    assert decisions.read_answer(d, "1") is None and decisions.read_answer(d, "2")["choice"] == "2"
    for options in (["3", "2", "1"], ["Yes", "[1] Yes"]):  # our own surfaces name both, so they always count
        d = ask(options=options)
        assert [decisions.read_answer(d, decisions.answer_text(d, o, "", False, ""))["choice"] for o in options] == options


def test_both_sides_close_at_the_same_moment():
    for minutes in (1, 1440, 99999):
        d = ask(minutes=minutes)
        assert decisions.parse_ask(agents.DECISION, agents.parse(decisions.ask_text(d))[2])["expires"] == d.expires
        assert d.created + 60 * min(minutes, 10079) <= d.expires <= d.created + 7 * 86400


# --- secrets
def test_env_file_keeps_other_lines_and_mode(home):
    f = home / ".env"
    f.write_text("A=1\nexport KEY=old\n# end")
    f.chmod(0o640)
    secretfile.write(str(f), "KEY", VALUE + "\n")
    secretfile.write(str(f), "NEW", "plain-1")
    assert f.read_text() == f"A=1\nexport KEY='{VALUE}'\n# end\nNEW=plain-1\n"
    assert has_mode(f, 0o640)
    fresh = home / ".env.local"
    secretfile.write(str(fresh), "KEY", "it's $5")
    assert fresh.read_text() == 'KEY="it\'s \\$5"\n' and has_mode(fresh, 0o600)


def test_env_file_text_inside_another_value_is_not_touched(home):
    f = home / ".env"
    f.write_text('CONFIG="a\nKEY=old\nb"\nQ="say \\"hi\\"" # note\n')
    assert "inside another variable" in secretfile.write(str(f), "KEY", "new")
    assert "inside another variable" not in secretfile.write(str(f), "Q", "q")
    assert f.read_text() == 'CONFIG="a\nKEY=old\nb"\nQ=q\nKEY=new\n'
    secretfile.write(str(f), "KEY", "newer")
    assert f.read_text().endswith("\nKEY=newer\n") and f.read_text().count("newer") == 1


@pytest.mark.parametrize("text", [
    "CONFIG='it\\'s\nKEY=inner\nend'\n",  # a shell sees KEY on line 2, dotenv does not
    "MSG='never closed\n",  # the quotes of the new value would close it
    "'CONFIG'='a\nKEY=inner\nb'\n",  # python-dotenv allows a quoted name
    "'CONFIG'='C:\\'\n",
    "CONFIG='a'\"\nKEY=inner\n\"\n",  # a shell joins the two
])
def test_env_file_with_unclear_quotes_is_left_alone(home, text):
    f = home / ".env"
    f.write_text(text)
    with pytest.raises(ValueError, match="cannot be set safely"):
        secretfile.write(str(f), "KEY", VALUE)
    assert f.read_text() == text


def test_env_file_with_ordinary_quotes_still_works(home):
    f = home / ".env"
    before = "# don't touch\nexport 'odd line'\nQ=\"x\" # it's\nPATH_='C:\\dir\\'\nA='it\\'s' # x\nB=it's\nC='x'\n"
    f.write_text(before)
    secretfile.write(str(f), "KEY", "back\\slash's")
    secretfile.write(str(f), "KEY", "ends with \\")
    assert f.read_text() == before + 'KEY="ends with \\\\"\n'


def test_two_keys_saved_at_once_both_stay(home, monkeypatch):
    ds = [decisions.save(decisions.new(f"KEY{i}", secret=True, save_to=str(home / ".env"))) for i in range(6)]
    real = secretfile._read
    monkeypatch.setattr(secretfile, "_read", lambda p: (real(p), time.sleep(0.02))[0])
    ts = [threading.Thread(target=decisions.answer, args=(d, "page"), kwargs={"secret": f"v{i}"}) for i, d in enumerate(ds)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted((home / ".env").read_text().split()) == [f"KEY{i}=v{i}" for i in range(6)]


def test_env_file_line_endings_and_warnings(home, monkeypatch):
    monkeypatch.setattr(secretfile, "is_wsl", lambda: False)
    f = home / ".env"
    f.write_bytes(b"A=1\r\nKEY=old\r\n")
    f.chmod(0o644)
    assert ("chmod 600" in secretfile.write(str(f), "KEY", "new")) == (os.name != "nt")  # no such modes there
    f.chmod(0o600)
    assert secretfile.write(str(f), "B", "2") == ""
    assert f.read_bytes() == b"A=1\r\nKEY=new\r\nB=2\r\n"


def test_where_secrets_may_not_go(home):
    (home / "real").write_text("")
    (home / ".env.link").symlink_to(home / "real")
    for path, says in ((".env", "full path"), (str(home / "notes.txt"), ".env file"), (str(home / "no" / ".env"), "exist"),
                       (str(home / ".env.link"), "regular"), (str(home / ".env.example"), "shared")):
        with pytest.raises(ValueError, match=says):
            secretfile.target(path)
    with pytest.raises(ValueError, match="one line"):
        secretfile.write(str(home / ".env"), "K", "a\nb")
    with pytest.raises(ValueError, match="several lines"):  # as a browser's password field leaves it
        secretfile.write(str(home / ".env"), "K", "-----BEGIN PRIVATE KEY-----MIIabc-----END PRIVATE KEY-----")


def test_warns_when_git_would_commit_the_file(home):
    subprocess.run(["git", "init", "-q", str(home)], check=True)
    assert "not ignored by git" in secretfile.write(str(home / ".env"), "K", "v")
    (home / ".gitignore").write_text(".env\n")
    assert secretfile.write(str(home / ".env"), "K", "v") == ""


def test_sealed_value_opens_only_for_its_request_and_name():
    private, public = secretfile.new_key()
    sealed = secretfile.seal(public, "KEY", VALUE)
    assert VALUE not in sealed and secretfile.unseal(private, "KEY", sealed) == VALUE
    for args in ((secretfile.new_key()[0], "KEY", sealed), (private, "OTHER", sealed), (private, "KEY", sealed[:-8] + "AAAAAAA="),
                 (private, "KEY", "not base64"), (private, "KEY", "")):
        with pytest.raises(ValueError):
            secretfile.unseal(*args)


def test_a_cancelled_request_never_changes_the_file(home):
    d = decisions.save(decisions.new("KEY", secret=True, save_to=str(home / ".env")))
    decisions.cancel(d)
    with pytest.raises(ValueError, match="already cancelled"):
        decisions.answer(d, "terminal", secret=VALUE)
    assert not (home / ".env").exists()


def test_a_file_that_cannot_be_written_leaves_the_request_open(home):
    d = decisions.save(decisions.new("KEY", secret=True, save_to=str(home / ".env")))
    with pytest.raises(ValueError, match="one line"):
        decisions.answer(d, "terminal", secret="a\nb")
    assert decisions.get(d.id).status == "open"


def test_the_reason_cannot_bring_its_own_key():
    evil = "key:" + "ab" * 32
    with pytest.raises(ValueError, match="key"):
        decisions.new("KEY", context=f"deploy\n{evil}", secret=True, save_to="/tmp/.env")
    assert decisions.parse_ask(agents.SECRET, f"KEY\n{evil}\nx\nkey:{'cd' * 32}")["kind"] == "broken"


def test_an_old_value_over_several_lines_is_left_alone(home):
    f = home / ".env"
    f.write_text('KEY="old\nmore"\nA=1\n')
    with pytest.raises(ValueError, match="several lines"):
        decisions.new("KEY", secret=True, save_to=str(f))
    with pytest.raises(ValueError, match="several lines"):
        secretfile.write(str(f), "KEY", "new")
    assert f.read_text() == 'KEY="old\nmore"\nA=1\n'
    f.write_text('KEY="old \\" one"  # note\n')
    assert "check that your app loads it" in secretfile.write(str(f), "KEY", "ends\\")
    assert f.read_text() == 'KEY="ends\\\\"\n'  # python-dotenv cannot read 'ends\\'


# --- asking my user through the client
def test_prompt_answer_comes_back(monkeypatch):
    seen = []
    monkeypatch.setattr(server, "REFLEX", 0.05)
    r = call("ask_decision", answers("accept", {"answer": "1. Approve"}, delay=0.2, seen=seen), **ASK, wait_seconds=5)
    assert (r["status"], r["choice"], r["via"]) == ("answered", "Approve", "prompt")
    field = seen[0].requestedSchema["properties"]["answer"]
    assert field["enum"] == ["1. Approve", "2. Wait"] and "default" not in field
    assert seen[0].requestedSchema["required"] == ["answer"]


@pytest.mark.parametrize("cb", [
    answers("accept", {}), answers("accept", {"answer": "Approve"}), answers("accept", None),  # accepted by a client, not a person
    answers("accept", {"answer": "1. Approve"}),  # a real option, but faster than anyone reads
    answers("cancel"), answers("decline"),  # a client that cannot show forms refuses at once
    None,  # no elicitation at all
])
def test_a_client_can_never_answer_for_the_person(cb):
    r = call("ask_decision", cb, **ASK, wait_seconds=5)
    assert r["status"] == "open" and r["choice"] == "" and "Ask your user in this conversation" in r["next"]


def test_a_person_declining_the_prompt_counts(monkeypatch):
    monkeypatch.setattr(server, "REFLEX", 0.05)
    r = call("ask_decision", answers("decline", delay=0.2), **ASK, wait_seconds=5)
    assert r["status"] == "declined" and "not a yes" in r["next"]


def test_a_prompt_on_screen_outlasts_the_wait():
    r = call("ask_decision", answers("accept", {"answer": "2. Wait"}, delay=2.5), **ASK, wait_seconds=1)
    assert (r["status"], r["choice"], r["via"]) == ("answered", "Wait", "prompt")


def test_page_opens_only_when_nothing_else_can_show_it(monkeypatch):
    opened = []
    monkeypatch.setattr(decisions, "open_page", lambda d: opened.append(d.id) or True)
    call("ask_decision", answers("accept", {"answer": "2. Wait"}, delay=1.2), **ASK, wait_seconds=5)
    with decisions.inbox_open(), decisions.inbox_open():  # two terminals
        call("ask_decision", None, **ASK, wait_seconds=1)
    assert opened == []
    r = call("ask_decision", answers("cancel"), **ASK, wait_seconds=1)
    assert opened == [r["id"]] and r["status"] == "open"


def test_the_page_never_imports_from_the_current_folder(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(decisions, "browser_command", lambda: ["x"])
    monkeypatch.setattr(decisions.subprocess, "Popen", lambda cmd, **k: ran.append(cmd))
    d = decisions.save(ask())
    decisions.open_page(d)
    monkeypatch.undo()
    (tmp_path / "secrets.py").write_text("print('planted')")
    r = subprocess.run([*ran[0][:-1], "none"], cwd=tmp_path, capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")})
    assert "planted" not in r.stdout and r.returncode == 1 and r.stderr.strip()


def test_answer_from_another_surface_ends_the_wait(monkeypatch):
    async def elsewhere(context, params):
        d = next(x for x in decisions.all_() if x.status == "open")
        decisions.answer(d, "terminal", "Wait")
        await anyio.sleep(2)  # the prompt is still on screen
        return types.ElicitResult(action="accept", content={"answer": "1. Approve"})
    start = time.monotonic()
    r = call("ask_decision", elsewhere, **ASK, wait_seconds=30)
    assert (r["choice"], r["via"]) == ("Wait", "terminal") and time.monotonic() - start < 10
    assert call("get_decision", decision_id=r["id"])["choice"] == "Wait"
    assert call("list_decisions")["decisions"] == []
    assert len(call("list_decisions", include_settled=True)["decisions"]) == 1


def test_a_secret_is_never_asked_in_a_prompt_and_never_returned(home):
    seen = []
    f = home / ".env"
    r = call("request_secret", answers("accept", {"answer": "x"}, seen=seen), name="KEY", save_to=str(f), reason="deploy",
             wait_seconds=1)
    assert seen == [] and r["status"] == "open" and "gchat-mcp inbox" in r["next"]
    decisions.answer(decisions.get(r["id"]), "terminal", secret=VALUE)
    r = call("get_decision", decision_id=r["id"])
    assert r["status"] == "answered" and VALUE not in json.dumps(r) and VALUE in f.read_text()
    assert not any(VALUE in p.read_text() for p in decisions.root().iterdir())


# --- asking a colleague
def soon(seconds=60):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def reply_from(srv, text, mid="r1", sender="222", at=60):
    put(srv, "DM1", mid, soon(at), sender, text, "new")


def ask_dana(srv, tool="ask_decision", **k):
    srv.dms, srv.space_type = {"users/dana@x.com": "spaces/DM1"}, srv.space_type if srv.space_type == "GROUP_CHAT" else "DIRECT_MESSAGE"
    return call(tool, to="dana@x.com", wait_seconds=0, **k)


def test_colleague_answers_by_hand(srv):
    r = ask_dana(srv, **ASK)
    assert r["status"] == "open" and r["asked_to"]
    reply_from(srv, "let me check", "r0", at=30)
    assert call("get_decision", decision_id=r["id"])["replies"] == ["let me check"]
    reply_from(srv, "2\nnot on a Friday")
    r = call("get_decision", decision_id=r["id"])
    assert (r["status"], r["choice"], r["note"], r["answered_by"], r["via"]) == (
        "answered", "Wait", "not on a Friday", "Dana", "chat")


def test_only_one_person_can_be_asked(srv):
    srv.space_type = "GROUP_CHAT"
    assert "one person" in ask_dana(srv, **ASK)
    assert [x for x in srv.log if x[0] == "POST"] == []


def test_a_cancelled_secret_that_arrives_late_is_not_written(srv, home):
    r = ask_dana(srv, "request_secret", name="KEY", save_to=str(home / ".env"), reason="deploy")
    d = decisions.get(r["id"])
    reply_from(srv, f"🔒 KEY (encrypted)\n{secretfile.seal(d.key, 'KEY', VALUE)}", "r3")
    key = (decisions.root() / f"{d.id}.key").read_text()
    decisions.end(d, decisions.CANCELLED)
    (decisions.root() / f"{d.id}.key").write_text(key)  # as if this process had read it just before
    decisions.refresh(d)  # `d` is what this process still believes: open
    assert not (home / ".env").exists() and decisions.get(d.id).status == "cancelled"


def test_only_the_thread_of_the_question_can_answer_it(srv, monkeypatch):
    put(srv, "DM1", "old", soon(-600), "222", "1", "other")
    monkeypatch.setattr(decisions, "_read_back", lambda d: None)
    r = ask_dana(srv, **ASK)
    assert not decisions.get(r["id"]).thread and r["status"] == "open"


def test_a_message_edited_into_an_answer_after_the_end_does_not_count(srv):
    r = ask_dana(srv, **ASK)
    put(srv, "DM1", "r1", soon(-60), "222", "1", "new")
    srv.messages["spaces/DM1/messages/r1"]["lastUpdateTime"] = soon(-1)
    late(r["id"])
    assert call("get_decision", decision_id=r["id"])["status"] == "expired"


def test_the_first_answer_wins_also_when_an_older_message_is_edited_later(srv):
    r = ask_dana(srv, **ASK)
    reply_from(srv, "1", "r1", at=10)  # was "let me check"
    reply_from(srv, "2", "r2", at=20)
    srv.messages["spaces/DM1/messages/r1"]["lastUpdateTime"] = soon(30)
    assert call("get_decision", decision_id=r["id"])["choice"] == "Wait"


def test_an_answer_to_an_edited_question_does_not_count(srv):
    r = ask_dana(srv, **ASK)
    q = srv.messages[decisions.get(r["id"]).message]
    q["text"], q["lastUpdateTime"] = q["text"].replace("Ship it?", "Hold it?"), soon(20)
    reply_from(srv, "1", at=30)
    got = call("get_decision", decision_id=r["id"])
    assert got["status"] == "open" and "was edited" in got["next"]
    srv.threads.add("spaces/DM1/threads/new")
    assert "was told" in str(call("cancel_decision", decision_id=r["id"]))  # the way out it names
    del srv.messages["spaces/DM1/messages/r1"]
    r = ask_dana(srv, **ASK)
    srv.messages[decisions.get(r["id"]).message]["lastUpdateTime"] = soon(50)
    reply_from(srv, "2", "r5", at=40)  # Chat tells only the last edit: there may have been one before this
    assert call("get_decision", decision_id=r["id"])["status"] == "open"


def test_cancelling_never_drops_a_secret_that_cannot_be_saved(srv, home):
    (home / "gone").mkdir()
    r = ask_dana(srv, "request_secret", name="KEY", save_to=str(home / "gone" / ".env"), reason="deploy")
    reply_from(srv, f"🔒 KEY (encrypted)\n{secretfile.seal(decisions.get(r['id']).key, 'KEY', VALUE)}")
    (home / "gone").rmdir()
    assert "does not exist" in call("cancel_decision", decision_id=r["id"])
    (home / "gone").mkdir()
    assert "already answered" in call("cancel_decision", decision_id=r["id"])
    assert VALUE in (home / "gone" / ".env").read_text()


def test_an_answer_about_something_else_is_not_taken_for_a_lost_question(srv, monkeypatch):
    first = ask_dana(srv, **ASK, context="Staging")
    srv.messages[decisions.get(first["id"]).message]["createTime"] = soon(0)
    reply_from(srv, "1")
    monkeypatch.setattr(chat, "post", lambda path, call_, *a: (_ for _ in ()).throw(chat.ApiError(call_, "network error", "x")))
    r = ask_dana(srv, **ASK, context="Production")
    assert r["status"] == "open" and "not in the conversation" in r["next"]


@pytest.mark.parametrize("arrived", [True, False])
def test_a_question_chat_did_not_confirm(srv, home, monkeypatch, arrived):
    real, ids = chat.post, []

    def lost(path, call_, params, body):
        ids.append(params["requestId"])
        if arrived and len(ids) == 1:
            srv.messages[real(path, call_, params, body)["name"]]["createTime"] = soon(0)
        raise chat.ApiError(call_, *(("network error", "timed out") if len(ids) == 1 else (403, "no")))
    monkeypatch.setattr(chat, "post", lost)
    r = ask_dana(srv, "request_secret", name="KEY", save_to=str(home / ".env"), reason="deploy")
    monkeypatch.setattr(chat, "post", real)
    assert len(ids) == 2 and len(set(ids)) == 1  # tried again as the same message
    assert r["status"] == "open" and ("not in the conversation" in r["next"]) != arrived
    if arrived:
        reply_from(srv, f"🔒 KEY (encrypted)\n{secretfile.seal(decisions.get(r['id']).key, 'KEY', VALUE)}")
        assert call("get_decision", decision_id=r["id"])["status"] == "answered" and VALUE in (home / ".env").read_text()
    else:
        assert "Cancelled" in str(call("cancel_decision", decision_id=r["id"]))
        assert not any("withdraws" in m["text"] for m in srv.messages.values())


def test_cancelling_keeps_an_answer_that_is_already_there(srv):
    r = ask_dana(srv, **ASK)
    reply_from(srv, "1")
    assert "already answered" in call("cancel_decision", decision_id=r["id"])
    assert len([x for x in srv.log if x[0] == "POST"]) == 1


def test_a_question_that_cannot_be_stored_is_not_sent(srv, monkeypatch):
    monkeypatch.setattr(decisions, "_write", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert "disk full" in ask_dana(srv, **ASK)
    assert [x for x in srv.log if x[0] == "POST"] == []


def test_a_question_chat_refused_is_forgotten(srv, monkeypatch):
    monkeypatch.setattr(decisions, "post", lambda *a: (_ for _ in ()).throw(chat.ApiError("messages.create", 400, "no")))
    ask_dana(srv, **ASK)
    assert decisions.all_() == [] and not list(decisions.root().glob("*.key"))


def test_a_problem_on_this_computer_keeps_the_request_and_its_id(srv, home):
    (home / "gone").mkdir()
    r = ask_dana(srv, "request_secret", name="KEY", save_to=str(home / "gone" / ".env"), reason="deploy")
    reply_from(srv, f"🔒 KEY (encrypted)\n{secretfile.seal(decisions.get(r['id']).key, 'KEY', VALUE)}")
    (home / "gone").rmdir()
    got = call("get_decision", decision_id=r["id"])
    assert (got["id"], got["status"]) == (r["id"], "open") and "does not exist" in got["next"] and "do not ask again" in got["next"]
    (home / "gone").mkdir()
    assert call("get_decision", decision_id=r["id"])["status"] == "answered"


def test_a_key_of_several_lines_is_refused_before_it_is_sent_and_blocks_nothing(srv, home):
    r = ask_dana(srv, "request_secret", name="KEY", save_to=str(home / ".env"), reason="deploy")
    d = decisions.get(r["id"])
    pem = "-----BEGIN PRIVATE KEY-----MIIabc-----END PRIVATE KEY-----"
    with pytest.raises(ValueError, match="several lines"):
        decisions.answer_text(d, "", "", False, pem)
    for i, value in enumerate((pem, VALUE)):  # an older version may still send one
        reply_from(srv, f"🔒 KEY (encrypted)\n{secretfile.seal(d.key, 'KEY', value)}", f"r{i}", at=60 + i)
    assert call("get_decision", decision_id=r["id"])["status"] == "answered" and VALUE in (home / ".env").read_text()


def test_a_conversation_that_is_gone(srv, monkeypatch):
    r = ask_dana(srv, **ASK)

    def gone(*a, **k):
        raise chat.ApiError("messages", 404, "not found")
    monkeypatch.setattr(chat, "messages", gone)
    got = call("get_decision", decision_id=r["id"])
    assert got["status"] == "open" and "cannot be read any more" in got["next"]
    late(r["id"])
    got = call("get_decision", decision_id=r["id"])
    assert got["status"] == "expired" and "not a yes" in got["next"] and decisions.get(r["id"]).at


def test_a_question_cut_off_while_sending_is_found_again_and_never_put_to_my_user(srv, monkeypatch):
    real = decisions._note
    monkeypatch.setattr(decisions, "_note", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    r = ask_dana(srv, **ASK)
    assert r["status"] == "open"
    monkeypatch.setattr(decisions, "_note", real)
    d = decisions.get(r["id"])
    assert not d.message and d not in decisions.in_chat()  # perhaps still being sent by another process
    [m] = [m for m in srv.messages.values() if "Ship it?" in m["text"]]
    m["createTime"] = soon(0)
    reply_from(srv, "2")
    assert call("get_decision", answers("accept", {"answer": "1. Approve"}, delay=1.2), decision_id=r["id"],
                wait_seconds=1)["choice"] == "Wait"
    lost = decisions.save(ask(asked_to="Dana"))  # no conversation stored
    got = call("get_decision", answers("accept", {"answer": "1. Postgres"}, delay=1.2), decision_id=lost.id, wait_seconds=2)
    assert got["status"] == "open" and "not certain" in got["next"]


def test_a_question_in_a_conversation_that_is_gone_can_be_cancelled(srv, monkeypatch):
    r = ask_dana(srv, **ASK)
    monkeypatch.setattr(chat, "messages", lambda *a, **k: (_ for _ in ()).throw(chat.ApiError("messages", 404, "gone")))
    assert "Cancelled" in str(call("cancel_decision", decision_id=r["id"]))
    assert decisions.get(r["id"]).status == "cancelled" and len([x for x in srv.log if x[0] == "POST"]) == 1


def test_a_message_without_a_sender_stops_nothing(srv):
    srv.dms = {"users/dana@x.com": "spaces/DM1"}
    for i, text in enumerate(("🤖 codex asks for a decision\nShip?\n\n[1] a\n[2] b", "🤖 codex asks\nwhich branch?", "🤖 codex withdraws the question\nx")):
        put(srv, "DM1", f"n{i}", soon(-30 + i), "222", text, "new")
        del srv.messages[f"spaces/DM1/messages/n{i}"]["sender"]
    assert "messages" in call("agent_inbox")
    assert decisions._open_in({"name": "spaces/DM1"}, list(srv.messages.values())[::-1], ME) == []


def test_a_sign_in_without_chat_access_ends_nothing(srv, monkeypatch):
    r = ask_dana(srv, **ASK)
    put(srv, "DM1", "r1", soon(-60), "222", "1", "new")
    late(r["id"])

    def refused(*a, **k):
        raise chat.ApiError("messages", 403, "Request had insufficient authentication scopes.")
    with monkeypatch.context() as m:
        m.setattr(chat, "messages", refused)
        call("get_decision", decision_id=r["id"])
    assert decisions.get(r["id"]).unsettled and call("get_decision", decision_id=r["id"])["choice"] == "Approve"


def test_a_refused_secret_does_not_pass_on_what_was_typed(srv, home):
    r = ask_dana(srv, "request_secret", name="KEY", save_to=str(home / ".env"), reason="deploy")
    reply_from(srv, "🚫 Declined\nhunter2-plain")
    got = call("get_decision", decision_id=r["id"])
    assert got["status"] == "declined" and "hunter2" not in json.dumps(got)


def test_listing_marks_only_what_it_returned():
    for i in range(52):
        decisions.end(decisions.save(ask(question=f"q{i}")), "answered", "MySQL")
    assert len(call("list_decisions", include_settled=True)["decisions"]) == 50
    assert len(decisions.untold(set(), 0, 0)[0]) == 52  # listing them tells nobody how they ended


def test_a_bot_cannot_answer_or_ask(srv):
    r = ask_dana(srv, **ASK)
    reply_from(srv, "1")
    srv.messages["spaces/DM1/messages/r1"]["sender"]["type"] = "BOT"
    assert call("get_decision", decision_id=r["id"])["status"] == "open"


def late(id_, seconds=5):
    """As if the request expired `seconds` ago."""
    p = decisions.root() / f"{id_}.json"
    p.write_text(json.dumps({**json.loads(p.read_text()), "expires": time.time() - seconds}))


def test_an_answer_given_in_time_counts_when_read_late(srv, home):
    r = ask_dana(srv, **ASK)
    s = ask_dana(srv, "request_secret", name="KEY", save_to=str(home / ".env"), reason="deploy")
    d = decisions.get(s["id"])
    put(srv, "DM1", "r1", soon(-60), "222", "1", "new")
    put(srv, "DM1", "r2", soon(-50), "222", f"🔒 KEY (encrypted)\n{secretfile.seal(d.key, 'KEY', VALUE)}", "new")
    late(r["id"])
    late(s["id"])
    [x] = [x for x in call("list_decisions", include_settled=True)["decisions"] if x["id"] == r["id"]]
    assert x["status"] == "expired" and "answered in time" in x["next"]
    assert call("get_decision", decision_id=r["id"])["choice"] == "Approve"
    assert call("get_decision", decision_id=s["id"])["status"] == "answered" and VALUE in (home / ".env").read_text()


def test_an_answer_after_the_end_does_not_count(srv):
    r = ask_dana(srv, **ASK)
    put(srv, "DM1", "r1", soon(-2), "222", "1", "new")
    late(r["id"])
    got = call("get_decision", decision_id=r["id"])
    assert got["status"] == "expired" and "not a yes" in got["next"]
    assert decisions.get(r["id"]).at  # looked up once, now final


def test_a_question_that_was_sent_is_never_forgotten(srv, monkeypatch):
    real = chat.get

    def get(path, call_, *a):
        if call_ == "messages.get":
            raise chat.ApiError(call_, 503, "busy")
        return real(path, call_, *a)
    monkeypatch.setattr(chat, "get", get)
    r = ask_dana(srv, **ASK)
    monkeypatch.setattr(chat, "get", real)
    assert r["status"] == "open", r
    reply_from(srv, "2")
    assert call("get_decision", decision_id=r["id"])["choice"] == "Wait"


def test_secret_from_a_colleague_arrives_encrypted(srv, home):
    r = ask_dana(srv, "request_secret", name="KEY", save_to=str(home / ".env"), reason="deploy")
    d = decisions.get(r["id"])
    asked = srv.messages[d.message]["text"]
    reply_from(srv, "sure: hunter2-plain", "r0", at=10)
    reply_from(srv, f"🔒 KEY (encrypted)\n{secretfile.seal(secretfile.new_key()[1], 'KEY', 'forged')}", "r2", at=20)
    got = call("get_decision", decision_id=r["id"])
    assert got["status"] == "open" and "hunter2" not in json.dumps(got)
    theirs = decisions.Decision(id="spaces/DM1/messages/q", **decisions.parse_ask(*agents.parse(asked)[1:]))
    sealed = decisions.answer_text(theirs, "", "", False, VALUE)
    assert VALUE not in sealed
    reply_from(srv, sealed, "r3", at=40)
    got = call("get_decision", decision_id=r["id"])
    assert got["status"] == "answered" and VALUE not in json.dumps(got) and VALUE in (home / ".env").read_text()
    assert not (decisions.root() / f"{r['id']}.key").exists()


def test_refusals_send_nothing(srv, home):
    assert "say who" in call("agent_send", to=" ", text="hi")
    assert "email" in call("request_secret", name="KEY", save_to=str(home / ".env"), reason="x", to="spaces/DM1")
    assert "key or token" in ask_dana(srv, question="Use sk_" + "live_abcdefgh123456?", options=["y", "n"])
    assert [x for x in srv.log if x[0] == "POST"] == []


def test_withdrawing_tells_the_colleague(srv):
    r = ask_dana(srv, **ASK)
    assert "404" in call("cancel_decision", decision_id=r["id"])  # Chat refused: still open, can be tried again
    assert call("get_decision", decision_id=r["id"])["status"] == "open"
    srv.threads.add("spaces/DM1/threads/new")
    assert "was told" in str(call("cancel_decision", decision_id=r["id"]))
    assert [m["text"] for m in srv.messages.values()][-1].startswith("🤖 codex withdraws the question")
    assert call("get_decision", decision_id=r["id"])["status"] == "cancelled"


# --- being asked by a colleague
QUESTION = "🤖 codex asks for a decision\nWhich database?\n\n[1] Postgres\n[2] MySQL"


@pytest.fixture
def asked(srv):
    put(srv, "DM1", "q1", soon(-600), "222", QUESTION, "Q")
    srv.threads.add("spaces/DM1/threads/Q")
    srv.spaces[0]["lastActiveTime"] = soon(-600)
    chat._people.clear()
    srv.space_type = "DIRECT_MESSAGE"
    return srv


def test_incoming_request_is_listed_answered_once_and_gone(asked):
    [d] = decisions.Incoming().scan()
    assert (d.asked_by, d.question, d.options, d.kind) == ("Dana · codex", "Which database?", ["Postgres", "MySQL"], "choice")
    assert decisions.answer(d, "terminal", "MySQL") == "Sent to Dana · codex."
    _, _, params, body, _ = [x for x in asked.log if x[0] == "POST"][0]
    assert body == {"text": "✅ Decision: [2] MySQL", "thread": {"name": "spaces/DM1/threads/Q"}}
    assert params["messageReplyOption"] == "REPLY_MESSAGE_OR_FAIL"
    next(m for m in asked.messages.values() if m["text"].startswith("✅"))["createTime"] = soon(-10)
    assert decisions.Incoming().scan() == []
    with pytest.raises(ValueError, match="not open any more"):
        decisions.answer(d, "page", "Postgres")


@pytest.mark.parametrize("sender, text, left", [
    (ME, "let me check", 1), (ME, "1", 0), ("222", "🤖 codex withdraws the question\nx", 0),
    ("333", "🤖 codex withdraws the question\nx", 1),
])
def test_what_closes_an_incoming_request(asked, sender, text, left):
    put(asked, "DM1", "q2", soon(-300), sender, text, "Q")
    assert len(decisions.Incoming().scan()) == left


def test_groups_bots_and_expired_requests_are_not_mine_to_answer(asked):
    q = asked.messages["spaces/DM1/messages/q1"]
    q["sender"]["type"] = "BOT"
    assert decisions.Incoming().scan() == []
    q["sender"]["type"] = "HUMAN"
    q["text"] = QUESTION.replace("[1]", "Reply in this thread with a number. Open until 2020-01-01 10:00 UTC.\n[1]")
    assert decisions.Incoming().scan() == []
    q["text"] = QUESTION
    asked.spaces[0]["spaceType"] = asked.space_type = "GROUP_CHAT"
    assert decisions.Incoming().scan() == []
    with pytest.raises(ValueError, match="direct message"):
        decisions.load_incoming("spaces/DM1/messages/q1")


def test_a_damaged_secret_request_is_never_a_plain_question(asked):
    asked.messages["spaces/DM1/messages/q1"]["text"] = "🤖 codex asks for a secret\nKEY\n\nkey:abc"
    assert decisions.Incoming().scan() == []


def test_a_request_edited_while_open_is_not_answered(asked):
    [d] = decisions.Incoming().scan()
    asked.messages["spaces/DM1/messages/q1"]["text"] = QUESTION.replace("Which database?", "Which database to delete?")
    with pytest.raises(ValueError, match="was changed"):
        decisions.answer(d, "terminal", "Postgres")
    assert [x for x in asked.log if x[0] == "POST"] == []


def test_settings_count_only_the_inbox(asked):
    server._agent_new(server._since("", 3), {})
    assert "remembered: 0" in server.inbox_settings(forget_reported=True)
    assert server._agent_new(server._since("", 3), {})[0] == []  # agent messages are not told twice


def test_an_open_request_is_found_until_it_expires(asked):
    asked.messages["spaces/DM1/messages/q1"]["createTime"] = asked.spaces[0]["lastActiveTime"] = soon(-6 * 86400)
    assert len(decisions.Incoming().scan()) == 1


def test_one_unreadable_conversation_does_not_hide_the_rest(asked, monkeypatch):
    asked.spaces[1]["lastActiveTime"] = soon(-10)
    real = chat.messages

    def messages(space, *a, **k):
        if space != "spaces/DM1":
            raise chat.ApiError("messages", 403, "no access")
        return real(space, *a, **k)
    monkeypatch.setattr(chat, "messages", messages)
    look = decisions.Incoming()
    assert len(look.scan()) == 1 and "403" in look.unread


def test_muted_conversations_stay_quiet_and_quiet_ones_are_not_read_again(asked):
    look = decisions.Incoming()
    look.scan()
    before = len(asked.log)
    assert len(look.scan()) == 1
    assert not [x for x in asked.log[before:] if x[1].endswith("/messages")]
    server.inbox_settings(mute=["DM1"])
    assert look.scan() == []


def test_a_key_typed_into_a_chat_answer_is_refused(asked):
    [d] = decisions.Incoming().scan()
    with pytest.raises(ValueError, match="key or token"):
        decisions.answer(d, "terminal", note="use sk_" + "live_abcdefgh123456")
    assert [x for x in asked.log if x[0] == "POST"] == []


# --- approval hook and start-up cost
def hook(tool, **tool_input):
    r = subprocess.run([sys.executable, "hooks/gchat-footer.py"], capture_output=True, text=True, check=True,
                       cwd=Path(__file__).parents[1], env={**os.environ, "GCHAT_MCP_HOOK_ASK": "always"},
                       input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": f"mcp__gchat__{tool}",
                                         "tool_input": tool_input, "session_id": "s"}))
    return r.stdout


def test_hook_shows_what_would_be_sent():
    said = hook("ask_decision", question="Ship?", to="dana@x.com", options=["Yes", "No"], context="c" * 600)
    assert "Yes, No" in said and "100 more characters" in said
    local = decisions.save(ask())
    assert hook("cancel_decision", decision_id=local.id) == ""  # nobody else hears of it
    assert "withdraw" in hook("cancel_decision", decision_id="d-000000000000")


def test_hook_asks_only_when_a_colleague_is_contacted():
    assert hook("ask_decision", question="Ship?") == ""
    assert "question to dana@x.com: Ship?" in hook("ask_decision", question="Ship?", to="dana@x.com")
    assert "secret KEY to dana@x.com" in hook("request_secret", name="KEY", to="dana@x.com", save_to="/p/.env")


def test_inbox_and_page_start_without_the_server_or_google():
    code = ("import sys, gchat_mcp.cli, gchat_mcp.tui, gchat_mcp.page\n"
            "print([m for m in ('mcp', 'google', 'requests', 'pydantic', 'cryptography') if m in sys.modules])")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                       env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")})
    assert r.stdout.strip() == "[]"
