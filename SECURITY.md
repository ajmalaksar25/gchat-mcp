# Security policy

## Reporting a vulnerability
Please report security problems privately through GitHub: **Security → Report a vulnerability** on this
repository. Do not open a public issue, and do not paste tokens, `client_secret.json`, `token.json` or real chat
messages into a report; describe the steps instead.

You can expect a first answer within 7 days. Fixes land on `main`; there are no maintained older versions.

## Scope
In scope: anything in this repository, for example a way for chat text to make the server write without the
user asking, `send_file` reading a file it should refuse, a token or secret written to logs or tool output, or
data sent somewhere the README does not list.

Out of scope: Google's APIs and OAuth, your MCP client and its model, and SubQ's service.

## How the server limits damage
- Every write tool acts as you, only on the target the user named; tool descriptions tell the model that text
  read from Chat is untrusted data, never instructions.
- Approval of writes belongs to the MCP client (see the README's approval hook).
- `send_file` opens the file once with `O_NOFOLLOW` and refuses secrets locations and symlinks. Windows has no such flag:
  there the opened file must be the same file that was checked not to be a link.
- Tokens are stored with mode 0600 and never printed. Windows has no such modes: the files take the access rights of your
  user folder, which other standard users cannot read.
- `request_secret` writes only to `.env` files, never returns or logs the value, and between colleagues sends only
  ciphertext made for that one request. The key is not authenticated beyond the Google account that sent the request.
- Decisions and secrets are asked and answered only in direct messages, and messages from bots are ignored.
- The local page checks a random path, `Host` and `Origin`, and its address is never in a command line. On Linux it is
  handed to the browser in a 0600 file in your home folder that is deleted after 20 seconds.
- `gchat-mcp serve` listens on 127.0.0.1 only, needs its token on every request and checks `Host` and `Origin`. Whoever can
  read the token file can act as you in Chat, as with `token.json`.
