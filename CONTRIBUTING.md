# Contributing

Thanks for helping. Small, focused pull requests are easiest to review.

## Develop
```sh
uv sync
uv run ruff check .
uv run python -m pytest -q -n auto
```
CI runs the same commands on Ubuntu and Windows for every pull request, and installs the package the way users do
(`tests/smoke.py`). Every Monday it does both again, on macOS too, with the newest versions of all dependencies.

Code that differs per system goes in `files.py` (locks, replace, reads) or `windows.py`; the rest calls those.

## Claude Desktop bundle
`manifest.json` describes the [MCPB](https://github.com/modelcontextprotocol/mcpb) bundle and `.mcpbignore` what
stays out of it. Check and build it with the official tool:
```sh
npx -y @anthropic-ai/mcpb@2.1.2 validate manifest.json
npx -y @anthropic-ai/mcpb@2.1.2 pack . dist/google-chat-mcp.mcpb
```
A release changes `version` in `manifest.json` together with `pyproject.toml` (a test checks it).

## Rules for changes
- **One concern per pull request**, with tests for the behaviour it changes, including the failure path.
- **Tests never call Google or SubQ.** Use the in-memory Chat server in `tests/transport.py`; a recorded vendor
  response goes in `tests/fixtures/` with made-up names and text.
- **No real data**: no real names, emails, space ids, message text or tokens in code, tests, fixtures, issues or
  pull requests.
- **Writes stay safe**: a new write tool acts only on an explicit target, checks what it can before the API call,
  reads back the result, and never returns a success message for a failed or unverified write.
- **Check the current docs** of the Google API you call and link them in the pull request.
- Update `README.md` (tools, configuration, data that leaves the machine) and `CHANGELOG.md` in the same change.

## Reporting bugs
Open an issue with the template. For security problems, follow `SECURITY.md` instead.
