"""The terminal inbox (as state, and once on a real pseudo-terminal) and the local page (over real HTTP)."""
import http.client
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest

from gchat_mcp import auth, decisions, tui
from gchat_mcp import page as page_
from gchat_mcp.page import Page
from tests.modes import has_mode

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


PEM = "-----BEGIN PRIVATE KEY-----\rMIIrdq1\rrsecretpart2\r-----END PRIVATE KEY-----\r"


@pytest.mark.parametrize("raw", [f"\x1b[200~{PEM}\x1b[201~", PEM])
def test_a_pasted_key_is_only_ever_text(box, home, raw):
    add(age=60)
    add("API_KEY", (), secret=True, save_to=str(home / ".env"))
    box.local, read = decisions.all_(), tui.Reader()
    box.feed(read(raw))  # on the list: no key of it does anything
    assert (box.view, box.typing, box.sent_calls) == ("list", "", [])
    box.deaf = 0
    press(box, "enter", "enter")
    for i in range(0, len(raw), 40) if raw[0] == "\x1b" else (0,):  # over several reads
        box.feed(read(raw[i:i + 40]))
    assert box.sent_calls == [] and box.typing == "secret" and box.text == "" and "more than one line" in screen(box)
    box.feed(["r"] * (raw is PEM))  # the rest of the same paste is dropped too
    box.deaf = 0
    box.feed(read("\x1b[200~one-line\n\x1b[201~"))
    press(box, "enter")
    assert [a for _, a in box.sent_calls] == [{"secret": "one-line"}]


def test_a_short_unmarked_paste_is_text_too(box, home):
    add("API_KEY", (), secret=True, save_to=str(home / ".env"))
    box.local = decisions.all_()
    press(box, "enter", "enter")
    box.feed(tui.keys_in("ab\rcd"))
    assert box.sent_calls == [] and box.text == ""


def test_a_paste_cut_anywhere_is_still_a_paste():
    raw = "j\x1b[200~rdq\x1b[201~k"
    for i in range(1, len(raw)):
        read = tui.Reader()
        got = [k for k in read(raw[:i]) + read(raw[i:]) if k != "esc"]  # a lone Esc cannot wait to see what follows
        assert got == ["j", "rdq", "k"] and isinstance(got[1], tui.Paste), i
    read = tui.Reader()
    assert read("\x1b[A\x1b") == ["up", "esc"] and read("[200~never ends") == [] and read("\x03") == ["quit"]


def test_a_key_right_after_enter_never_joins_a_secret(box, home):
    add("API_KEY", (), secret=True, save_to=str(home / ".env"))
    box.local = decisions.all_()
    press(box, "enter", "enter", *"s3cret")
    box.feed(["enter", "j"])
    assert box.text == "" and "more than one line" in box.status and box.sent_calls == []


def test_ctrl_c_always_ends_the_inbox(box):
    box.feed([tui.Paste("quit")])
    assert box.running
    box.feed(["enter", "quit"])
    assert not box.running
    box.running, box.deaf = True, time.monotonic() + 5
    box.feed(["quit"])
    assert not box.running


def test_two_enters_answer_nothing(box):
    add()
    box.local = decisions.all_()
    press(box, "enter", "enter", "enter")
    assert box.sent_calls == [] and "Choose one first" in screen(box)


def test_long_options_are_shown_whole(box):
    add(options=("Keep it", "Delete " + "very " * 20 + "for good"))
    box.local = decisions.all_()
    press(box, "enter")
    assert "for good" in screen(box)


def test_very_long_words_draw_fast():
    start = time.monotonic()
    assert "".join(tui.wrap("x" * 8000, 78)) == "x" * 8000 and tui.fit("質" * 8000, 20).endswith("… ")
    assert time.monotonic() - start < 0.5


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


@pytest.mark.parametrize("keys", ["2", "ruse q"])
def test_a_question_changed_on_screen_starts_over(box, keys):
    def asks(*options):
        return decisions.Decision(id="spaces/D/messages/q", kind="choice", question="Ship?", options=list(options),
                                  asked_by="Dana · codex", created=time.time(), expires=time.time() + 600)
    box.show_chat([asks("Yes", "No")], "")
    press(box, "enter", *keys)
    box.show_chat([], "could not be read")
    box.show_chat([asks("No", "Yes")], "")
    assert "just changed" in screen(box) and (box.option, box.typing, box.text) == (-1, "", "")
    until = box.deaf
    box.feed(["1", "enter"])  # typed before they could see it
    assert box.deaf >= until
    box.deaf = 0
    box.feed(["enter"])
    assert box.sent_calls == []
    box.feed(["1"])
    box.feed(["enter"])
    assert box.sent_calls == [("spaces/D/messages/q", {"choice": "No"})]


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
    press(box, "enter", "1", "enter")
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


class Console:
    """The inbox in a real terminal: a pseudo-terminal, or a pseudo-console on Windows."""

    def __init__(self, env):
        argv, self.got = [sys.executable, "-m", "gchat_mcp.cli", "inbox"], ""
        if os.name == "nt":
            from winpty import PtyProcess
            self.p = PtyProcess.spawn(argv, env={**os.environ, **env}, dimensions=(24, 80))
            self.write, more, self.wait = self.p.write, lambda: self.p.read(65536), self.p.wait
        else:
            import pty
            pid, fd = pty.fork()
            if pid == 0:
                os.environ.update(env)
                os.execv(sys.executable, argv)
            self.write, more = lambda s: os.write(fd, s.encode()), lambda: os.read(fd, 65536).decode(errors="ignore")
            self.wait = lambda: os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        self.more = more
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            while True:
                self.got += self.more()
        except (EOFError, OSError):  # it ended
            pass

    def until(self, text, seconds=20):
        stop = time.monotonic() + seconds
        while text not in self.got:
            assert time.monotonic() < stop, self.got
            time.sleep(0.05)
        self.got = self.got.partition(text)[2]


def test_on_a_real_terminal(home):
    d = add()
    tty = Console({"PYTHONPATH": SRC, "HOME": str(home), "USERPROFILE": str(home), "TERM": "xterm"})
    until = tty.until
    until("Which database?")
    assert decisions.inbox_is_open()
    for k in ("\x1b[B", "\r", "2", "\r"):  # a person: one key at a time
        tty.write(k)
        time.sleep(0.15)
    until("Answered: MySQL")
    assert decisions.get(d.id).via == "terminal"
    add("Another one?")  # appears by itself
    until("Another one?")
    tty.write("\x1b[200~q\rq\x1b[201~")  # a paste is not a key press
    until("Nothing was pasted")
    tty.write("q")
    until("\x1b[?1049l")  # the normal screen is back
    assert tty.wait() == 0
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
        p.done, p.forms = True, 0
        t.join(5)
        assert not t.is_alive()


def http_(p, method="GET", path=None, host=None, origin=None, **form):
    c = http.client.HTTPConnection("127.0.0.1", p.server_address[1], timeout=5)
    origin = origin or (f"http://{p.host}" if method == "POST" else "")  # as browsers do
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
    assert http_(p, "POST", origin="null", do="answer", choice="0")[0].status == 404
    assert decisions.get(d.id).status == "open"


def test_page_closes_when_answered_elsewhere(page):
    d = add()
    _, t = page(d)
    decisions.answer(d, "terminal", "MySQL")
    t.join(5)
    assert not t.is_alive()


def test_a_closing_page_shows_no_new_form(page):
    p, _ = page(add())
    http_(p)
    p.closing = True
    for got in (http_(p), http_(p, "POST", do="answer")):  # the second: nothing chosen
        assert "This page has closed" in got[1] and "<form" not in got[1]
    p.forms = 0
    p.stop = 0


def test_an_open_form_leaves_before_the_port_is_free(page):
    d = add()
    p, t = page(d)
    _, body = http_(p)
    assert 'http-equiv="refresh"' in body and "about:blank" in body and "closes by itself" in body
    p.stop = time.monotonic() + 3  # near its end
    http_(p)
    assert p.stop > time.monotonic() + 15  # opened again: the full time
    p.forms = 1
    decisions.answer(d, "terminal", "MySQL")
    time.sleep(1.5)
    assert t.is_alive()  # the tab may still send, so nobody else may get this port
    assert "Already answered" in http_(p, "POST", do="answer", choice="0")[1]
    t.join(5)
    assert not t.is_alive() and decisions.get(d.id).choice == "MySQL"


@pytest.mark.parametrize("command", [["osascript", "-"], ["powershell.exe", "-Command", "x"], ["xdg-open"]])
def test_the_address_is_in_no_command_line(monkeypatch, home, command):
    ran = []

    class Popen:
        def __init__(self, cmd, **k):
            ran.append(cmd)
            self.stdin = open(home / "stdin", "w")
    monkeypatch.setattr(decisions, "browser_command", lambda: command)
    monkeypatch.setattr(page_.subprocess, "Popen", Popen)
    monkeypatch.setattr(page_.Path, "home", lambda: home)
    monkeypatch.setattr(page_.threading, "Timer", lambda *a, **k: threading.Thread())
    page_.show("http://127.0.0.1:1/secret")
    assert "secret" not in " ".join(ran[0])
    if command == ["xdg-open"]:
        f = Path(ran[0][1])
        assert "http://127.0.0.1:1/secret" in f.read_text() and has_mode(f, 0o600)
    else:
        assert "http://127.0.0.1:1/secret" in (home / "stdin").read_text()


def test_page_command_prints_its_address_and_saves_a_secret(home):
    d = add("API_KEY", (), secret=True, save_to=str(home / ".env"))
    env = {**os.environ, "PYTHONPATH": SRC}
    proc = subprocess.Popen([sys.executable, "-m", "gchat_mcp.cli", "page", d.id], stdout=subprocess.PIPE, text=True, env=env)
    url = proc.stdout.readline().strip()
    host, path = url.removeprefix("http://").split("/", 1)
    again = subprocess.run([sys.executable, "-m", "gchat_mcp.cli", "page", d.id], capture_output=True, text=True, env=env)
    assert "already open" in again.stderr
    c = http.client.HTTPConnection(host, timeout=5)
    c.request("POST", "/" + path, urlencode({"do": "answer", "secret": "v-1"}), {"Origin": f"http://{host}"})
    assert "Saved API_KEY" in c.getresponse().read().decode()
    assert proc.wait(10) == 0
    assert (home / ".env").read_text() == "API_KEY=v-1\n"
