"""What clients are told about each tool."""
import anyio
from mcp.shared.memory import create_connected_server_and_client_session

from gchat_mcp import server


def test_every_tool_has_a_title_and_all_four_hints():
    for t in anyio.run(server.mcp.list_tools):
        a = t.annotations
        assert a and a.title, t.name
        assert None not in (a.readOnlyHint, a.destructiveHint, a.idempotentHint, a.openWorldHint), t.name


def test_tools_that_return_text_publish_no_output_schema_and_return_the_same_text():
    server.tool(server.hints("Echo", read=True))(_echo)
    try:
        async def go():
            async with create_connected_server_and_client_session(server.mcp) as c:
                listed = {t.name: t for t in (await c.list_tools()).tools}
                return listed, await c.call_tool("_echo", {"text": "a\n\nb"})
        listed, result = anyio.run(go)
    finally:
        server.mcp.remove_tool("_echo")
    assert listed["send_message"].outputSchema is None and listed["_echo"].outputSchema is None
    assert listed["inbox_triage"].outputSchema  # structured results keep theirs
    assert [c.text for c in result.content] == ["a\n\nb"] and result.structuredContent is None


def _echo(text: str) -> str:
    return text
