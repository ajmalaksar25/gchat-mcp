"""Check an installed gchat-mcp the way apps start it: `python tests/smoke.py [command]`. No sign-in needed.

Desktop apps, and those that run Claude Code or Codex for a person, start it with the system's PATH, no terminal and the
root folder as the current one. Outside pytest on purpose: the test environment holds development packages, which can
hide a missing dependency.
"""
import itertools
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

cmd = sys.argv[1:] or ["gchat-mcp"]
cmd[0] = shutil.which(cmd[0]) or cmd[0]  # apps are given the full path
for args in (["setup", "--help"], ["setup", "--guide"], ["setup", "--print-config"], ["watch", "--help"], ["serve", "--help"]):
    subprocess.run([*cmd, *args], check=True, stdout=subprocess.DEVNULL, timeout=60)

home = tempfile.mkdtemp()  # nobody's sign-in, settings or decisions
env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "APPDATA", "LOCALAPPDATA")}
env |= {"HOME": home, "USERPROFILE": home, "GCHAT_MCP_PAGE": "off", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
if os.name == "nt":
    env["PATH"] = rf"{env['SYSTEMROOT']}\System32;{env['SYSTEMROOT']}"
APP = {"env": env, "cwd": os.path.abspath(os.sep)}
CLIENTS, PROTOCOLS = ("claude-code", "codex-mcp-client", "claude-ai"), ("2025-11-25", "2025-06-18", "2024-11-05")


def hello(client: str, protocol: str, capabilities: dict) -> dict:
    return {"protocolVersion": protocol, "capabilities": capabilities, "clientInfo": {"name": client, "version": "1"}}


def check_tools(result: dict) -> int:
    tools = [t["name"] for t in result["tools"]]
    assert "send_message" in tools, tools
    return len(tools)


def stdio(client: str, protocol: str, prompts: bool) -> int:
    log = tempfile.TemporaryFile()
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, **APP)
    stop = threading.Timer(90, p.kill)
    stop.start()

    def send(**message) -> None:
        p.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        p.stdin.flush()

    def ask(id_: int, method: str, until: str = "", **params) -> dict:
        """The answer to a request, or the first `until` message the server sends meanwhile."""
        send(id=id_, method=method, params=params)
        for line in p.stdout:
            m = json.loads(line)  # anything but JSON-RPC on stdout fails here
            assert m["jsonrpc"] == "2.0", m
            if m.get("method") == until or m.get("id") == id_ and "method" not in m:
                return m.get("result", m)
        raise AssertionError("it ended")

    def call(id_: int, tool: str, until: str = "", **arguments) -> str:
        return json.dumps(ask(id_, "tools/call", until, name=tool, arguments=arguments))
    try:
        assert ask(1, "initialize", **hello(client, protocol, {"elicitation": {}} if prompts else {}))["protocolVersion"] == protocol
        send(method="notifications/initialized")
        count = check_tools(ask(2, "tools/list"))
        # nothing here may wait for a terminal
        assert "gchat-mcp login" in call(3, "find_conversations")
        assert "gchat-mcp inbox" in call(4, "request_secret", name="KEY", save_to=str(Path(home, ".env")), reason="smoke")
        if prompts:  # and leave while the question is on screen
            assert "Ship?" in call(5, "ask_decision", "elicitation/create", question="Ship?", options=["Yes", "No"])
        else:
            assert "No prompt, page or inbox" in call(5, "ask_decision", question="Ship?", options=["Yes", "No"])
        p.stdin.close()
        for line in p.stdout:
            json.loads(line)
        assert p.wait(30) == 0, f"exit code {p.returncode}"
        return count
    except Exception as e:
        p.kill()
        log.seek(0)
        raise AssertionError(f"{client} {protocol} prompts={prompts}: {e!r}\n{log.read().decode(errors='replace')[-2000:]}") from e
    finally:
        stop.cancel()


def http() -> int:
    """The same start-up over `gchat-mcp serve`."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p, session = subprocess.Popen([*cmd, "serve", "--port", str(port)], stdin=subprocess.DEVNULL, **APP), {}
    try:
        for _ in range(300):
            with socket.socket() as s:
                if p.poll() is None and s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        token = Path(home, ".config", "gchat-mcp", "shared-token").read_text()

        def post(**message) -> dict:
            r = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", json.dumps({"jsonrpc": "2.0", **message}).encode(), {
                "Authorization": f"Bearer {token}", "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream", **session})
            with urllib.request.urlopen(r, timeout=30) as got:
                if sid := got.headers.get("Mcp-Session-Id"):
                    session["Mcp-Session-Id"] = sid
                found = [json.loads(x[5:]) for x in got.read().decode().splitlines() if x.startswith("data: {")]
            return found[-1]["result"] if found else {}
        post(id=1, method="initialize", params=hello(CLIENTS[0], PROTOCOLS[0], {}))
        post(method="notifications/initialized")
        return check_tools(post(id=2, method="tools/list"))
    finally:
        p.terminate()
        p.wait(30)


with ThreadPoolExecutor(6) as six:  # six copies at once, as six open sessions
    counts = set(six.map(lambda how: stdio(*how), itertools.product(CLIENTS, PROTOCOLS, (True, False))))
counts.add(http())
assert len(counts) == 1, counts
shutil.rmtree(home, ignore_errors=True)
print(f"ok: {counts.pop()} tools in every app, over stdio and serve")
