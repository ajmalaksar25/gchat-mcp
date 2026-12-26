"""Check an installed gchat-mcp the way an MCP client starts it: `python tests/smoke.py [command]`. No sign-in needed.

Outside pytest on purpose: the test environment holds development packages, which can hide a missing dependency.
"""
import json
import subprocess
import sys

cmd = sys.argv[1:] or ["gchat-mcp"]
for args in (["setup", "--help"], ["setup", "--guide"], ["setup", "--print-config"], ["watch", "--help"]):
    subprocess.run([*cmd, *args], check=True, stdout=subprocess.DEVNULL, timeout=60)

p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)


def send(**message) -> None:
    p.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
    p.stdin.flush()


send(id=1, method="initialize", params={"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "smoke", "version": "1"}})
print(json.loads(p.stdout.readline())["result"]["serverInfo"])
send(method="notifications/initialized")
send(id=2, method="tools/list")
tools = [t["name"] for t in json.loads(p.stdout.readline())["result"]["tools"]]
p.stdin.close()
assert "send_message" in tools and p.wait(30) == 0, (tools, p.returncode)
print(f"ok: {len(tools)} tools")
