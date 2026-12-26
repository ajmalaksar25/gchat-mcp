"""What differs between macOS, Linux and Windows: locks, encodings, time zones, ports, real paths."""
import json
import os
import signal
import subprocess
import sys
import threading
import time
import zoneinfo
from datetime import datetime
from pathlib import Path

import anyio
import pytest

from gchat_mcp import auth, decisions, files, fmt, safefile, setup, state, watch
from tests.modes import has_mode

ROOT = Path(__file__).resolve().parents[1]
ENV = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
on_windows = pytest.mark.skipif(not files.WINDOWS, reason="Windows only")

WRITER = """
import sys
from datetime import datetime, timezone
from pathlib import Path
from gchat_mcp import state
for i in range(25):
    with state.FileStore(Path(sys.argv[1])).transact("u") as st:
        state.record(st, [f"{sys.argv[2]}-{i}"], datetime.now(timezone.utc))
"""


def test_processes_writing_one_store_lose_nothing(tmp_path):
    ps = [subprocess.Popen([sys.executable, "-c", WRITER, str(tmp_path), str(n)], env=ENV) for n in range(4)]
    f, reads = tmp_path / f"{state.user_key('u')}.json", 0
    while any(p.poll() is None for p in ps):  # someone looks at the file all the while
        if f.exists():
            json.loads(files.read_text(f))
            reads += 1
    assert [p.wait() for p in ps] == [0] * 4 and reads
    with state.FileStore(tmp_path).transact("u") as st:
        assert len(st["reported"]) == 100


def test_a_request_can_be_read_while_it_is_rewritten(tmp_path, monkeypatch):
    monkeypatch.setenv("GCHAT_MCP_DECISIONS_DIR", str(tmp_path))
    d, stop, errors = decisions.save(decisions.new("Ship?", ["Yes", "No"])), time.monotonic() + 1, []

    def look():
        try:
            while time.monotonic() < stop:
                assert decisions.get(d.id).question == "Ship?"
                decisions.untold(set(), 0)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=look) for _ in range(3)]
    [t.start() for t in ts]
    while time.monotonic() < stop:
        decisions.save(d)
        decisions.told(d)  # written once, through a second name for the same file
        files.unlink(tmp_path / f"{d.id}.told")
    [t.join() for t in ts]
    assert errors == []


def test_lock_modes(tmp_path):
    fds = [os.open(tmp_path / "l", os.O_RDWR | os.O_CREAT) for _ in range(3)]
    files.lock(fds[0], shared=True)
    files.lock(fds[1], shared=True, wait=False)
    with pytest.raises(BlockingIOError):
        files.lock(fds[2], wait=False)
    os.close(fds[0])
    os.close(fds[1])
    files.lock(fds[2], wait=False)
    assert (tmp_path / "l").read_bytes() == b""  # a locked file can still be read
    os.close(fds[2])


def test_time_zones_load_without_the_system_ones():
    zoneinfo.reset_tzpath(to=[])
    try:
        assert zoneinfo.ZoneInfo.no_cache("UTC") and zoneinfo.ZoneInfo.no_cache("Asia/Dubai")
    finally:
        zoneinfo.reset_tzpath()


@on_windows
def test_the_windows_zone_is_used(monkeypatch):
    import tzlocal
    monkeypatch.delenv("GCHAT_MCP_TZ")
    monkeypatch.delenv("TZ", raising=False)
    assert fmt.local_zone().key == tzlocal.get_localzone_name()

    def unknown():
        raise zoneinfo.ZoneInfoNotFoundError("Mars Standard Time")
    monkeypatch.setattr(tzlocal, "get_localzone_name", unknown)
    assert fmt.local_zone().key == "UTC"


def test_output_in_an_old_code_page_still_prints_anything():
    code = "import sys; sys.argv = ['x', 'page']\nfrom gchat_mcp import cli\ntry: cli.main()\nexcept SystemExit: print('🤖 質')"
    r = subprocess.run([sys.executable, "-c", code], env={**ENV, "PYTHONIOENCODING": "cp1252"}, capture_output=True)
    assert r.returncode == 0 and r.stdout.decode("utf-8").strip() == "🤖 質"


def test_the_hook_keeps_every_character(tmp_path):
    event = {"hook_event_name": "PreToolUse", "tool_name": "mcp__gchat__send_message", "session_id": "s",
             "permission_mode": "bypassPermissions", "tool_input": {"messageText": "héllo 🤖 質"}}
    r = subprocess.run([sys.executable, str(ROOT / "hooks" / "gchat-footer.py")], capture_output=True, check=True,
                       input=json.dumps(event, ensure_ascii=False).encode(),
                       env={**ENV, "PYTHONIOENCODING": "cp1252", "GCHAT_MCP_HOOK_FOOTER": "_x_", "XDG_CACHE_HOME": str(tmp_path)})
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["updatedInput"]["messageText"] == "héllo 🤖 質\n\n_x_" and out["permissionDecision"] == "ask"


def test_the_hook_asks_when_an_app_runs_claude_code(tmp_path):
    """No shell PATH, no terminal, cwd /: `python3` is then the system's own, on macOS 3.9. A hook that fails does not ask."""
    python = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    bare = {k: v for k, v in os.environ.items() if k == "SYSTEMROOT"} | {
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "PATH": "/usr/bin:/bin"}

    def decision(event, **more):
        r = subprocess.run([python, str(ROOT / "hooks" / "gchat-footer.py")], capture_output=True, check=True, env=bare,
                           cwd=os.path.abspath(os.sep), input=json.dumps({
                               "hook_event_name": event, "tool_name": "mcp__gchat__send_message", "session_id": "s",
                               "permission_mode": "bypassPermissions", "tool_input": {"messageText": "x"}, **more}).encode())
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout else None
    assert decision("PreToolUse", tool_use_id="1") == "ask"
    assert decision("PostToolUse", tool_use_id="1") is None
    assert decision("PreToolUse", tool_use_id="2") == "allow"
    assert decision("PreToolUse", tool_use_id="3", tool_name="mcp__gchat__delete_message") == "ask"


def test_a_refreshed_sign_in_is_never_read_half_written(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "DIR", tmp_path)
    monkeypatch.setattr(auth, "TOKEN", tmp_path / "token.json")
    creds = auth.Credentials("t", refresh_token="r", client_id="c", client_secret="s", token_uri="https://t.example",
                             scopes=["s" * 100] * 2000, expiry=datetime(2100, 1, 1))
    auth._save(creds)
    done = threading.Event()

    def refresh():
        while not done.is_set():
            auth._save(creds)
    t = threading.Thread(target=refresh)
    t.start()
    try:
        assert all(auth.credentials().token == "t" for _ in range(200))
    finally:
        done.set()
        t.join()
    assert has_mode(auth.TOKEN, 0o600) and os.listdir(tmp_path) == ["token.json"]


def test_hooks_running_at_once_all_ask(tmp_path):
    event = {"hook_event_name": "PreToolUse", "session_id": "s", "permission_mode": "bypassPermissions", "tool_input": {}}
    env = {**ENV, "XDG_CACHE_HOME": str(tmp_path)}
    ps = [subprocess.Popen([sys.executable, str(ROOT / "hooks" / "gchat-footer.py")], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, env=env) for _ in range(8)]
    for i, p in enumerate(ps):
        p.stdin.write(json.dumps({**event, "tool_name": "mcp__gchat__react", "tool_use_id": str(i)}).encode())
        p.stdin.close()
    assert all(b'"ask"' in p.stdout.read() and p.wait() == 0 for p in ps)


@pytest.mark.parametrize("kind", ["installed", "web"])
def test_a_reserved_sign_in_port(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(auth, "CLIENT", tmp_path / "client_secret.json")
    auth.CLIENT.write_text(json.dumps({kind: {"client_id": "1.apps", "client_secret": "s", "auth_uri": "https://a.example",
                                              "token_uri": "https://t.example"}}))
    ports, saved = [], []

    def serve(self, port, **k):
        ports.append(port)
        if port:
            raise PermissionError(13, "An attempt was made to access a socket in a way forbidden by its access permissions")
        return "creds"
    monkeypatch.setattr(auth.InstalledAppFlow, "run_local_server", serve)
    monkeypatch.setattr(auth, "_save", saved.append)
    if kind == "web":
        with pytest.raises(SystemExit, match="Desktop app client"):
            auth.login()
        assert ports == [53682]
    else:
        auth.login()
        assert ports == [53682, 0] and saved == ["creds"]


def test_ctrl_c_ends_the_watcher_cleanly(monkeypatch):
    async def forever(*a, **k):
        threading.Timer(0.3, signal.raise_signal, [signal.SIGINT]).start()
        await anyio.sleep(20)
    monkeypatch.setattr(watch, "run", forever)
    start = time.monotonic()
    assert watch.main([]) == 0 and time.monotonic() - start < 10


def test_windows_commands_are_quoted_for_its_shells(monkeypatch):
    monkeypatch.setattr(files, "WINDOWS", True)
    text = setup.configs([r"C:\Users\Sam Lee\gchat-mcp.exe"], lambda c: None, ["claude-code"])
    assert r'claude mcp add -s user gchat -- "C:\Users\Sam Lee\gchat-mcp.exe"' in text
    assert setup.clean_path(r'"C:\a\ b\c.json"') == Path(r"C:\a\ b\c.json")


@on_windows
def test_what_may_not_be_uploaded_on_windows(tmp_path):
    def upload(path):
        f, real, _ = safefile.open_checked(str(path), 1 << 20, home=tmp_path)
        with f:
            return real, f.read()
    (tmp_path / "Report.txt").write_bytes(b"a\r\nb\x1ac")
    real, data = upload(str(tmp_path / "REPORT.TXT"))
    assert real.name == "Report.txt" and data == b"a\r\nb\x1ac"  # the true name, and every byte
    for name in ("AppData/Roaming/gcloud/x.db", "AppData/Local/Google/Chrome/x", ".SSH/config"):
        (tmp_path / name).parent.mkdir(parents=True)
        (tmp_path / name).write_text("x")
        with pytest.raises(ValueError, match="inside ~/"):
            upload(tmp_path / name)
    (tmp_path / "server.pem").write_text("x")
    for name in ("server.pem::$DATA", "Report.txt:hidden", "server.pem."):
        if name.endswith("hidden"):
            (tmp_path / name).write_text("x")
        with pytest.raises(ValueError, match="Refusing"):
            upload(f"{tmp_path}\\{name}")
