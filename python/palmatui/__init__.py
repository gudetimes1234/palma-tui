"""PalmaTUI — a terminal UI for headless Claude Code."""

__all__ = ["__version__"]

try:  # populated from the installed distribution metadata
    from importlib.metadata import version

    __version__ = version("palma-tui")
except Exception:  # running from a source tree without an install
    __version__ = "0.0.0+dev"
