"""Entry point. The inbox and the page start without importing the MCP server, which takes most of a second."""
import sys


def main() -> None:
    for s in (sys.stdout, sys.stderr):  # Windows: piped output is not UTF-8 by itself, and an emoji would end the program
        if s and s.encoding.lower() != "utf-8":
            s.reconfigure(encoding="utf-8")
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "inbox":
        from . import tui
        sys.exit(tui.main())
    if command == "page":
        from . import page
        sys.exit(page.main(sys.argv[2:]))
    from . import server
    server.main()


if __name__ == "__main__":
    main()
