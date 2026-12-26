"""What clients are told about each tool."""
import anyio

from gchat_mcp import server


def test_every_tool_has_a_title_and_all_four_hints():
    for t in anyio.run(server.mcp.list_tools):
        a = t.annotations
        assert a and a.title, t.name
        assert None not in (a.readOnlyHint, a.destructiveHint, a.idempotentHint, a.openWorldHint), t.name
