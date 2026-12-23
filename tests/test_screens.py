"""The terminal inbox (as state, and once on a real pseudo-terminal) and the local page (over real HTTP)."""
import http.client
import os
import pty
import select
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest

from gchat_mcp import auth, decisions, tui
from gchat_mcp.page import Page

SRC = str(Path(__file__).parents[1] / "src")


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("GCHAT_MCP_DECISIONS_DIR", str(tmp_path / "decisions"))
    monkeypatch.setenv("GCHAT_MCP_PAGE", "off")
    return tmp_path


def add(question="Which database?", options=("Postgres", "MySQL"), age=0, **k):
    d = decisions.new(question, list(options), asked_by="codex", **k)
    d.created -= age
    return decisions.save(d)


def screen(inbox, w=80, h=24):
    lines = inbox.render(w, h)
    assert len(lines) <= h
    plain = [tui.KEY_RE.sub(lambda m: "" if m[0].startswith("\x1b") else m[0], x) for x in lines]
    assert all(tui.width(x) <= w for x in plain), plain
    return "\n".join(plain)


@pytest.fixture
def box():
    sent = []
    b = tui.Inbox(lambda d, **a: sent.append((d.id, a)))
    b.sent_calls = sent
    return b


def press(b, *keys):
    for k in keys:
        b.key(k)


# --- terminal
def test_list_open_pick_and_send(box):
    old, new = add(age=600), add("Ship it?", ("Yes", "No"))
    box.local = decisions.all_()
    s = screen(box)
    assert "Needs you (2)" in s and s.index("Ship it?") < s.index("Which database?") and "10m" in s
    press(box, "down", "enter", "2")
    assert "> 2  MySQL" in screen(box)
    press(box, "enter")
    assert box.sent_calls == [(old.id, {"choice": "MySQL"})]
    assert "Which database?" not in screen(box) and new.id == box.current().id


def test_new_request_does_not_move_the_selection(box):
    first = add(age=60)
    box.local = decisions.all_()
    press(box, "home")
    add("Newer?")
    box.local = decisions.all_()
    assert box.current().id == first.id


def test_write_decline_and_escape(box):
    d = add()
    box.local = decisions.all_()
    press(box, "d", *"no", "esc")
    assert box.sent_calls == [] and box.view == "detail"
    press(box, "r", "enter")  # nothing typed: stays
    assert box.typing == "answer"
    press(box, *"use q", "back", "x", "enter")
    assert box.sent_calls == [(d.id, {"note": "use x"})]


def test_failed_send_puts_it_back(box):
    d = add()
    box.local = decisions.all_()
    press(box, "enter", "enter")
    assert box.rows() == []
    box.sent(d, "HTTP 503", False)
    assert [x.id for x in box.rows()] == [d.id] and "HTTP 503" in screen(box)


def test_secret_is_masked(box, home):
    add("API_KEY", (), secret=True, save_to=str(home / ".env"))
    box.local = decisions.all_()
    press(box, "enter", "enter", *"hunter2")
    assert "hunter2" not in screen(box) and "•••••••" in screen(box)
    press(box, "enter")
    assert box.sent_calls[0][1] == {"secret": "hunter2"}


def test_settled_elsewhere_while_open(box):
    d = add()
    box.local = decisions.all_()
    press(box, "enter")
    decisions.answer(d, "page", "MySQL")
    box.local = decisions.all_()
    assert "settled somewhere else" in screen(box)
    press(box, "enter")
    assert box.view == "list" and box.sent_calls == []


@pytest.mark.parametrize("w, h", [(20, 6), (40, 10), (200, 60)])
def test_any_size_and_wide_text_fit(box, w, h):
    for i in range(30):
        add(f"質問 {i} " + "長い" * 30, context="word " * 400)
    box.local = decisions.all_()
    for keys in ((), ("end",), ("enter",), ("r", *"long " * 40), ("esc", "esc", "?"), ("x", "tab")):
        press(box, *keys)
        screen(box, w, h)


def test_token_path_matches_the_real_one():
    assert tui.TOKEN == auth.TOKEN


def test_keys_are_split_from_one_read():
    assert tui.keys_in("\x1b[Bj\r\x1b") == ["down", "j", "enter", "esc"]


def test_on_a_real_terminal(home):
    d = add()
    pid, fd = pty.fork()
    if pid == 0:
        os.environ.update(PYTHONPATH=SRC, HOME=str(home), TERM="xterm")
        os.execv(sys.executable, [sys.executable, "-m", "gchat_mcp.cli", "inbox"])

    def until(text, seconds=20):
        got, stop = b"", time.monotonic() + seconds
        while text.encode() not in got:
            assert time.monotonic() < stop, got
            if select.select([fd], [], [], 0.2)[0]:
                got += os.read(fd, 65536)
        return got
    until("Which database?")
    assert decisions.inbox_is_open()
    os.write(fd, b"\r2\r")
    until("Answered: MySQL")
    assert decisions.get(d.id).via == "terminal"
    add("Another one?")  # appears by itself
    until("Another one?")
    os.write(fd, b"q")
    until("\x1b[?1049l")  # the normal screen is back
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
    assert not decisions.inbox_is_open()


# --- page
@pytest.fixture
def page():
    pages = []

    def start(d, thread=()):
        p = Page(d, list(thread))
        t = threading.Thread(target=p.wait, args=(20,))
        t.start()
        pages.append((p, t))
        return p, t
    yield start
    for p, t in pages:
        p.done = True
        t.join(5)
        assert not t.is_alive()


def http_(p, method="GET", path=None, host=None, origin=None, **form):
    c = http.client.HTTPConnection("127.0.0.1", p.server_address[1], timeout=5)
    c.request(method, path or p.path, urlencode(form) if form else None,
              {"Host": host or p.host, **({"Origin": origin} if origin else {})})
    r = c.getresponse()
    body = r.read().decode()
    c.close()
    return r, body


def test_page_shows_answers_once_and_stops(page):
    d = add(question="<b>Which?</b>", context="<script>x</script>", recommended="Postgres")
    p, t = page(d)
    r, body = http_(p)
    assert r.status == 200 and "<script>" not in body and "&lt;b&gt;Which?" in body and "Recommended" in body
    assert "default-src 'none'" in r.headers["Content-Security-Policy"] and r.headers["Cache-Control"] == "no-store"
    r, body = http_(p, "POST", do="answer")
    assert r.status == 400 and "Pick an option" in body
    r, body = http_(p, "POST", do="answer", choice="1", note="later")
    assert "Answered: MySQL" in body
    t.join(5)
    assert not t.is_alive()
    got = decisions.get(d.id)
    assert (got.choice, got.note, got.via) == ("MySQL", "later", "page")


def test_page_refuses_other_paths_hosts_and_sites(page):
    d = add()
    p, _ = page(d)
    for k in ({"path": "/"}, {"path": p.path + "x"}, {"host": "evil.example"}, {"origin": "https://evil.example"}):
        assert http_(p, **k)[0].status == 404
        assert http_(p, "POST", do="answer", choice="0", **k)[0].status == 404
    assert decisions.get(d.id).status == "open"


def test_page_closes_when_answered_elsewhere(page):
    d = add()
    _, t = page(d)
    decisions.answer(d, "terminal", "MySQL")
    t.join(5)
    assert not t.is_alive()


def test_page_command_prints_its_address_and_saves_a_secret(home):
    d = add("API_KEY", (), secret=True, save_to=str(home / ".env"))
    env = {**os.environ, "PYTHONPATH": SRC}
    proc = subprocess.Popen([sys.executable, "-m", "gchat_mcp.cli", "page", d.id], stdout=subprocess.PIPE, text=True, env=env)
    url = proc.stdout.readline().strip()
    host, path = url.removeprefix("http://").split("/", 1)
    again = subprocess.run([sys.executable, "-m", "gchat_mcp.cli", "page", d.id], capture_output=True, text=True, env=env)
    assert "already open" in again.stderr
    c = http.client.HTTPConnection(host, timeout=5)
    c.request("POST", "/" + path, urlencode({"do": "answer", "secret": "v-1"}))
    assert "Saved API_KEY" in c.getresponse().read().decode()
    assert proc.wait(10) == 0
    assert (home / ".env").read_text() == "API_KEY=v-1\n"
