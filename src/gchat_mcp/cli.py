"""Entry point. The inbox and the page start without importing the MCP server, which takes most of a second."""
import sys


def main() -> None:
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
