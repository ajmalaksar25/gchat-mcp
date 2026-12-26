"""`gchat-mcp serve`: the shared loopback server, run for real (uvicorn on a spare port, real MCP HTTP clients)
with Chat behind tests/transport.ChatServer. stdio behaviour is covered by every other test file."""
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager

import anyio
import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import ElicitResult, Implementation

from gchat_mcp import chat, decisions, files, follow, server, shared
from tests.modes import has_mode
from tests.test_triage import SINCE, dm, put, sampler, srv  # noqa: F401 (srv is a fixture)

TOKEN = "t" * 40


@pytest.fixture
def serve(srv, monkeypatch, tmp_path):
    """The real app on 127.0.0.1:<free port>, token TOKEN. Yields a function: serve(idle_minutes=60) -> port."""
    started = []

    def start(idle_minutes=60):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        app = shared.build_app(TOKEN, port, idle_minutes)
        u = uvicorn.Server(uvicorn.Config(app, host=shared.HOST, port=port, log_level="error"))
        t = threading.Thread(target=u.run, daemon=True)
        t.start()
        for _ in range(100):
            if u.started:
                break
            time.sleep(0.05)
        assert u.started
        started.append((u, t))
        return port

    monkeypatch.setattr(server, "SHARED", False)  # restored on teardown; build_app sets it
    monkeypatch.setattr(server.mcp, "_session_manager", None)  # one manager per app run: tests start several
    old = server.mcp.settings.model_copy()
    yield start
    for u, t in started:
        u.should_exit = True
        t.join(10)
    for k in ("transport_security", "session_idle_timeout", "max_sessions"):
        setattr(server.mcp.settings, k, getattr(old, k))


@asynccontextmanager
async def session(port, token=TOKEN, sampling=None, name="test", answer=None):
    async with streamablehttp_client(f"http://127.0.0.1:{port}/mcp", headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w, sampling_callback=sampling, elicitation_callback=answer,
                                 client_info=Implementation(name=name, version="1")) as c:
            await c.initialize()
            yield c


def text(res):
    assert not res.isError, res.content
    return res.content[0].text


# --- the token file
def test_the_first_start_makes_a_private_token_and_later_ones_keep_it(tmp_path, capsys):
    p = tmp_path / "new" / "tok"
    token = shared.read_token(p)
    assert len(token) >= shared.MIN_TOKEN and has_mode(p, 0o600)
    assert shared.read_token(p) == token
    assert token not in "".join(capsys.readouterr())


def test_a_token_file_must_be_private_long_and_readable(tmp_path):
    p = tmp_path / "tok"
    p.write_text(TOKEN)
    os.chmod(p, 0o644)
    if not files.WINDOWS:  # no such modes there
        with pytest.raises(SystemExit, match="chmod 600") as e:
            shared.read_token(p)
        assert TOKEN not in str(e.value)
    os.chmod(p, 0o600)
    assert shared.read_token(p) == TOKEN
    p.write_text("short\n")
    with pytest.raises(SystemExit, match="shorter than"):
        shared.read_token(p)
    p.write_text(TOKEN, encoding="utf-16")  # what `>` writes in Windows PowerShell
    with pytest.raises(SystemExit, match="Delete it"):
        shared.read_token(p)


# --- who may connect
def test_wrong_or_missing_token_and_bad_host_or_origin_are_refused(serve):
    port = serve()
    url = f"http://127.0.0.1:{port}/mcp"
    good = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}

    def post(**h):
        return httpx.post(url, json={}, headers={**good, **h}).status_code
    assert httpx.post(url, json={}).status_code == 401
    assert post(Authorization="Bearer nope") == 401
    assert post(Authorization=f"Basic {TOKEN}") == 401
    assert httpx.get(f"http://127.0.0.1:{port}/other").status_code == 401  # no unauthenticated path at all
    assert post(Host=f"evil.example:{port}") == 421  # DNS rebinding: a page on another name
    assert post(Origin="http://evil.example") == 403  # a browser page
    assert post(Origin="http://localhost:3000") == 403  # even a page on another local port
    assert post(Host=f"localhost:{port}") != 421  # the same machine by name is fine


def test_a_session_with_the_token_lists_every_tool_by_its_stdio_name(serve):
    names = []

    async def go():
        async with session(serve()) as c:
            names.extend(t.name for t in (await c.list_tools()).tools)
    anyio.run(go)
    assert names == [t.name for t in anyio.run(server.mcp.list_tools)]
    assert {"send_message", "inbox_triage", "messages_wait"} <= set(names)


# --- sessions do not mix
def test_two_sessions_at_once_keep_their_own_sampling_and_results(serve):
    def only(tag):  # each session's client model answers with its own marker
        return sampler({"spaces/DM1/messages/a2": ("reply_needed", f"why {tag}", f"draft {tag}")})
    got = {}

    async def one(tag, port):
        async with session(port, sampling=only(tag)) as c:
            for _ in range(3):
                got[tag] = (await c.call_tool("inbox_triage", {"since": SINCE})).structuredContent["items"][0]["draft_reply"]

    async def go():
        port = serve()
        async with anyio.create_task_group() as tg:
            tg.start_soon(one, "A", port)
            tg.start_soon(one, "B", port)
    anyio.run(go)
    assert got == {"A": "draft A", "B": "draft B"}


@pytest.fixture
def pages(monkeypatch, tmp_path):
    """Decisions in a temporary folder; the pages that would have opened."""
    monkeypatch.setenv("GCHAT_MCP_DECISIONS_DIR", str(tmp_path / "decisions"))
    opened = []
    monkeypatch.setattr(decisions, "open_page", lambda d: opened.append(d.question))  # None: there is no browser
    return opened


def test_sessions_keep_their_own_name_and_prompt(serve, pages):
    async def yes(ctx, params):
        await anyio.sleep(server.REFLEX + 0.2)  # a person reads first
        return ElicitResult(action="accept", content={"answer": params.requestedSchema["properties"]["answer"]["enum"][0]})
    got = {}

    async def one(port, name, answer):
        async with session(port, name=name, answer=answer) as c:
            r = await c.call_tool("ask_decision", {"question": f"{name}?", "options": ["Yes", "No"], "wait_seconds": 5})
            got[name] = r.structuredContent

    async def go():
        port = serve()
        async with anyio.create_task_group() as tg:
            tg.start_soon(one, port, "claude-code", yes)
            tg.start_soon(one, port, "claude-ai", None)
    anyio.run(go)
    assert (got["claude-code"]["choice"], got["claude-code"]["via"]) == ("Yes", "prompt")
    assert got["claude-ai"]["status"] == "open" and pages == ["claude-ai?"]
    assert {decisions.get(d["id"]).asked_by for d in got.values()} == set(got)


def test_no_page_opens_for_a_session_that_ended_while_its_prompt_was_shown(serve, pages):
    shown = threading.Event()

    async def never(ctx, params):
        shown.set()
        await anyio.sleep_forever()

    async def go():
        port = serve(idle_minutes=0.02)  # 1.2 s

        async def one():
            async with session(port, answer=never) as c:
                await c.call_tool("ask_decision", {"question": "Ship?", "options": ["Yes", "No"], "wait_seconds": 60})
        async with anyio.create_task_group() as tg:
            tg.start_soon(one)
            with anyio.fail_after(10):
                while not shown.is_set():
                    await anyio.sleep(0.05)
            await anyio.sleep(server.REFLEX)
            tg.cancel_scope.cancel()
        with anyio.fail_after(10):
            while server.mcp.session_manager._server_instances:
                await anyio.sleep(0.05)
        await anyio.sleep(0.5)
    anyio.run(go)
    assert pages == []


def test_the_question_to_the_clients_model_comes_on_the_calls_own_stream(serve):
    """A client need not open the separate GET stream; a question sent there would wait for its timeout."""
    url = f"http://127.0.0.1:{serve()}/mcp"
    head = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"}

    def body(id_, method, **params):
        return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params}
    with httpx.Client(headers=head, timeout=10) as c:
        r = c.post(url, json=body(1, "initialize", protocolVersion="2025-06-18", capabilities={"sampling": {}},
                                  clientInfo={"name": "x", "version": "1"}))
        c.headers["Mcp-Session-Id"] = r.headers["mcp-session-id"]
        c.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        with c.stream("POST", url, json=body(2, "tools/call", name="inbox_triage", arguments={"since": SINCE})) as r:
            first = next(json.loads(x[5:]) for x in r.iter_lines() if x.startswith("data: {"))
    assert first["method"] == "sampling/createMessage"


def test_a_long_poll_sends_progress_to_its_own_session(serve):
    seen = []

    async def progress(done, total, message):
        seen.append(message)

    async def go():
        async with session(serve()) as c:
            await c.call_tool("inbox_wait", {"timeout_seconds": 1, "poll_seconds": 20, "since": "2030-01-01T00:00:00Z"}, progress_callback=progress)
    anyio.run(go)
    assert seen and all(m.startswith("watching Google Chat") for m in seen)


def test_tool_runs_in_a_worker_thread_only_in_the_shared_server(srv, serve, monkeypatch):
    seen = []
    real = chat.spaces
    monkeypatch.setattr(chat, "spaces", lambda: (seen.append(threading.current_thread().name), real())[1])

    async def stdio_like():  # SHARED is False: inline on the event loop, as before
        await server.mcp.call_tool("find_conversations", {})
    anyio.run(stdio_like)
    assert seen == [threading.main_thread().name]

    async def shared_one():
        async with session(serve()) as c:
            await c.call_tool("find_conversations", {})
    anyio.run(shared_one)
    assert seen[1] == "AnyIO worker thread"


def test_a_slow_call_in_one_session_does_not_hold_up_another(srv, serve):
    entered, release = threading.Event(), threading.Event()
    real = srv.request

    def slow(method, url, **kw):
        if url.endswith("/v1/spaces") and method == "GET":
            entered.set()
            assert release.wait(20)
        return real(method, url, **kw)
    srv.request = slow
    out = {}

    async def go():
        port = serve()
        async with session(port) as a, session(port) as b:
            async def slow_call():
                out["a"] = text(await a.call_tool("find_conversations", {}))
            async with anyio.create_task_group() as tg:
                tg.start_soon(slow_call)
                with anyio.fail_after(10):
                    while not entered.is_set():
                        await anyio.sleep(0.02)
                with anyio.fail_after(5):  # B is served while A's Chat call is still blocked
                    out["b"] = text(await b.call_tool("inbox_settings", {}))
                assert "a" not in out
                release.set()
    anyio.run(go)
    assert "Quiet hours" in out["b"] and "spaces/DM1" in out["a"]


# --- long polls and dead clients
def test_a_vanished_client_frees_its_session_and_stops_its_long_poll(srv, serve, monkeypatch):
    monkeypatch.setattr(server, "POLL_MIN", 0.05)
    polls = []
    real = follow.Follow.fetch
    monkeypatch.setattr(follow.Follow, "fetch", lambda self: (polls.append(time.monotonic()), real(self))[1])

    async def go():
        port = serve(idle_minutes=0.05)  # 3 s
        async with anyio.create_task_group() as tg:
            async def watch():  # cancelled mid-call: no DELETE is sent, the connection just drops
                async with session(port) as c:
                    await c.call_tool("messages_wait", {"conversations": ["spaces/DM1"], "timeout_seconds": 600,
                                                        "poll_seconds": 0})
            tg.start_soon(watch)
            with anyio.fail_after(10):
                while len(polls) < 3:
                    await anyio.sleep(0.05)
            gone = time.monotonic()
            tg.cancel_scope.cancel()
        await anyio.sleep(6)  # idle timeout (3 s) plus margin
        n = len(polls)
        await anyio.sleep(1)
        return gone, n, len(polls)
    gone, n, later = anyio.run(go)
    assert later == n, "the server kept polling Chat for a client that was gone"
    assert polls[-1] - gone < 5
    assert not server.mcp.session_manager._server_instances


def test_a_live_idle_session_is_kept_and_a_closed_one_is_forgotten(serve):
    async def go():
        port = serve(idle_minutes=0.03)  # 1.8 s
        async with streamablehttp_client(f"http://127.0.0.1:{port}/mcp",
                                         headers={"Authorization": f"Bearer {TOKEN}"}) as (r, w, get_id):
            async with ClientSession(r, w) as c:
                await c.initialize()
                sid = get_id()
                await anyio.sleep(4)  # longer than the idle timeout: the open stream keeps the session
                assert "Quiet hours" in text(await c.call_tool("inbox_settings", {}))
        await anyio.sleep(0.5)
        return port, sid
    port, sid = anyio.run(go)
    assert not server.mcp.session_manager._server_instances
    r = httpx.post(f"http://127.0.0.1:{port}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                   headers={"Authorization": f"Bearer {TOKEN}", "Mcp-Session-Id": sid,
                            "Accept": "application/json, text/event-stream", "Content-Type": "application/json"})
    assert r.status_code == 404  # a client starts a new session on 404 (MCP spec)


# --- the command itself, as its own process
@pytest.fixture
def command(tmp_path):
    """(port, start): start() runs `gchat-mcp serve` there; with wait, once it listens."""
    env = {**os.environ, "PYTHONPATH": str(shared.Path(server.__file__).parents[1]), "GCHAT_MCP_STATE": "memory"}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token, started = tmp_path / "tok", []
    token.write_text(TOKEN)
    os.chmod(token, 0o600)

    def start(wait=True):
        p = subprocess.Popen([sys.executable, "-m", "gchat_mcp.cli", "serve", "--port", str(port), "--token-file", str(token)],
                             env=env, stderr=subprocess.DEVNULL)
        started.append(p)
        for _ in range(300 if wait else 0):
            if listens(port):
                break
            time.sleep(0.1)
        return p
    yield port, start
    for p in started:
        p.kill()
        p.wait(10)


def listens(port):
    with socket.socket() as s:
        s.settimeout(3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def test_a_second_copy_ends_and_a_restart_with_a_client_connected_is_quick(command):
    port, start = command
    url = f"http://127.0.0.1:{port}/mcp"
    p = start()

    def ping(c):
        return c.post(url, json={"jsonrpc": "2.0", "id": 2, "method": "ping"}).status_code
    with httpx.Client(headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"}, timeout=10) as c:
        r = c.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}}})
        c.headers["Mcp-Session-Id"] = r.headers["mcp-session-id"]
        assert start(wait=False).wait(30) != 0  # the port is taken
        assert ping(c) == 200  # and the first copy did not notice
        with c.stream("GET", url):  # the stream clients keep open
            p.terminate()
            p.wait(10)
        start()
        assert ping(c) == 404  # which tells the client to start a new session


def test_it_keeps_listening_when_clients_reset_their_connections(command):
    port, start = command
    start()
    stop = time.monotonic() + 5

    def reset():
        while time.monotonic() < stop:
            with socket.socket() as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if files.WINDOWS else "ii", 1, 0))
                s.settimeout(2)
                s.connect_ex(("127.0.0.1", port))
    ts = [threading.Thread(target=reset) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert listens(port)


# --- shared files, and stdio as before
def test_two_sessions_fetching_one_attachment_never_leave_a_torn_file(tmp_path, monkeypatch):
    big = b"x" * (6 << 20)
    monkeypatch.setattr(server, "ATTACH_DIR", tmp_path)
    monkeypatch.setattr(chat, "get", lambda *a, **k: {"attachment": [{"contentName": "a.bin", "attachmentDataRef": {"resourceName": "r"}}]})
    monkeypatch.setattr(chat, "download", lambda *a: big)
    done = threading.Event()
    sizes = set()

    def writer():
        for _ in range(15):
            server.get_attachment("spaces/A/messages/m1")

    def reader():
        while not done.is_set():
            for f in tmp_path.glob("m1_*"):
                try:
                    sizes.add(f.stat().st_size)
                except FileNotFoundError:
                    pass
    ws = [threading.Thread(target=writer) for _ in range(2)]
    rd = threading.Thread(target=reader)
    rd.start()
    [w.start() for w in ws]
    [w.join() for w in ws]
    done.set()
    rd.join()
    assert sizes <= {len(big)}, f"a reader saw a partly written file: {sorted(sizes)}"
    assert [f.name for f in tmp_path.iterdir()] == ["m1_0_0_a.bin"]


def test_stdio_is_still_the_default_with_the_same_tools(tmp_path):
    names = []

    async def go():
        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client
        env = {**os.environ, "PYTHONPATH": str(shared.Path(server.__file__).parents[1]), "GCHAT_MCP_STATE": "memory"}
        async with stdio_client(StdioServerParameters(command=sys.executable, args=["-m", "gchat_mcp.server"], env=env)) as (r, w):
            async with ClientSession(r, w) as c:
                await c.initialize()
                names.extend(t.name for t in (await c.list_tools()).tools)
    anyio.run(go)
    assert names == [t.name for t in anyio.run(server.mcp.list_tools)]
    assert server.SHARED is False
