"""Console entry point: the `palmatui` command."""

from __future__ import annotations

import argparse

from . import __version__


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="palmatui",
        description="A fast terminal UI for headless Claude Code.",
    )
    parser.add_argument(
        "--session",
        metavar="ID",
        default=None,
        help="resume an existing Claude Code session by id",
    )
    parser.add_argument("--version", action="version", version=f"palmatui {__version__}")
    args = parser.parse_args()

    # Imported late so `--help`/`--version` stay instant and do not pay for
    # Textual + the engine extension.
    from .app import PalmaTUI

    PalmaTUI(session_id=args.session).run()


if __name__ == "__main__":
    main()
