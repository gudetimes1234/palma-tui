# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
source .venv/bin/activate        # uv-managed venv: coconut, textual, maturin

uv venv && uv pip install -r requirements.txt   # (re)create the environment — use uv, not pip
maturin develop --release        # build palmatui._engine + editable-install the package
cargo check                      # fast Rust type-check without building the wheel

coconut --target 3.11 python/palmatui/app.coco          # app.coco -> app.py
coconut --watch --target 3.11 python/palmatui/app.coco  # recompile on save
python -m palmatui               # run the TUI from the source tree

uv tool install . --force        # (re)install the `palmatui` command on PATH
```

`maturin develop` installs the package **editable**, pointing at `python/palmatui/`, so
`coconut --watch` plus `python -m palmatui` is the fast dev loop — no reinstall per edit.
Installing the standalone command is the only step that needs a rebuild.

There is no test suite yet. Verification is done headlessly with Textual's Pilot:

- **UI/layout:** drive `app.run_test(size=(130, 38))` with `pilot.press`/`pilot.pause`, then
  `app.save_screenshot("shot.svg")`. Convert SVG→PNG with headless chromium
  (`chromium --headless=new --screenshot=... file://...`). Do **not** use rsvg-convert (ignores SVG
  `textLength`, so text runs overlap) or cairosvg (no box-drawing glyph fallback). Substituting the
  SVG's `Fira Code` for an installed Nerd Font first avoids tofu.
- **Engine:** set `app.ClaudeEngine = None` before constructing `PalmaTUI` to force `MockEngine`
  (deterministic, no API spend); leave it to smoke-test a real turn end to end. Constructing
  `ClaudeEngine` without sending a prompt spawns the CLI and costs nothing — useful for checking
  spawn flags. `system/init` lands ~8s after spawn, so the status bar reads `starting` until then.
- **Installed build:** run the Pilot smoke test with
  `~/.local/share/uv/tools/palma-tui/bin/python` after `uv tool install .`. Importing
  `palmatui.app` from the source tree does *not* prove the wheel is complete.

## Architecture

Two layers over one FFI boundary:

**Package layout.** `python/palmatui/` is the Python package (maturin `python-source`); the Rust
extension is installed into it as the private `palmatui._engine` submodule, and
`palmatui.__main__:main` is the `palmatui` console entry point.

**Rust engine — `src/lib.rs`** (PyO3 class `ClaudeEngine`, module `palmatui._engine`)
- A dedicated OS thread owns a Tokio runtime and spawns one persistent subprocess:
  `claude -p --input-format stream-json --output-format stream-json --verbose
  --permission-mode bypassPermissions [--include-partial-messages] [--resume <id>] [--model <m>]`
- stdin writer task drains a tokio mpsc; stdout/stderr reader tasks push lines into a crossbeam
  channel. Python-facing API is entirely non-blocking (`try_recv`): `send`, `poll`,
  `drain(max_items=64)`, `is_alive`, `shutdown`.
- Engine lifecycle is surfaced as synthetic JSON frames (`engine_stderr`, `engine_exit`,
  `engine_error`, `engine_raw`) so the frontend routes them like any Claude payload.

**Coconut frontend — `app.coco`** (compiles to a Textual app)
- Layout: `WorkspaceTree` sidebar | transcript (`ChatView`) / `Input` prompt / `StatusBar`.
- Two timers: 30 Hz engine pump
  (`drain(96) |> map$(clean) |> filter$(bool) |> map$(route) |> consume`) and a 12 Hz cosmetic
  tick for spinners/elapsed time, so animation cost is independent of stream volume.
- Streaming: `route` matches top-level frames, `stream` matches `stream_event` deltas. Text deltas
  append into a buffer and mark the widget dirty; the pump repaints dirty widgets **once per
  frame** — never per token.
- A message painted from deltas is recorded in `_streamed`; when its complete `assistant` frame
  arrives it is used only to reconcile tool cards, never re-rendered.
- `MockEngine` (same duck type) engages when `palmatui._engine` is not importable, and emits real
  `stream_event` frames so the streaming path is exercised without an API call.

## Invariants and gotchas

- `python/palmatui/app.py` is generated from `app.coco` — never edit it directly (gitignored, as
  is `__coconut_cache__/`). Because maturin skips gitignored files, `pyproject.toml` names it
  explicitly under `[tool.maturin] include` — drop that and the wheel ships an engine with no
  frontend, and the installed command dies with `ModuleNotFoundError: palmatui.app`.
- Use **uv**, never pip, for the Python environment.
- pyo3 must stay ≥0.26 to build against modern CPython; the crate builds an `abi3-py310` wheel.
  `Python::allow_threads` is deprecated — use `py.detach`.
- Valid `--permission-mode` values: `default`, `acceptEdits`, `plan`, `bypassPermissions`.
  ("AlwaysAllow" does not exist.) `--verbose` is mandatory when combining `-p` with
  `--output-format stream-json`, and `--include-partial-messages` requires that output format.
- **Do not shadow Textual internals.** `_render` is Textual's hook that wraps a renderable into a
  `Visual`; defining your own breaks layout with `'Group' object has no attribute 'get_height'`.
  `name` is a `DOMNode` property with no setter (hence `ToolCard.tool_name`), and `tree` is an
  `App` property (hence `PalmaTUI.file_tree`). Check with
  `hasattr(App, "<attr>")` before adding an attribute.
- **Never `query_one` on a timer.** `App.query_one` searches the *active* screen, so any per-frame
  query raises `NoMatches` the moment the help modal is pushed — which killed the app on `f1`.
  Widget handles are bound once in `on_mount` (`self.status_bar`, `self.chat`, `self.prompt`,
  `self.file_tree`, `self.sidebar`) and reused; it is also a DOM walk saved 42×/second.
- Token accounting: a `result` frame's `input_tokens` excludes cache traffic; add
  `cache_read_input_tokens` and `cache_creation_input_tokens` or a resumed turn reports single
  digits. `total_cost_usd` is cumulative per session — assign it, don't accumulate.
- `?` cannot be the only help key: the prompt `Input` consumes printable characters, so `f1` is the
  binding that always works.
- `MockEngine` must mirror `ClaudeEngine`'s constructor and method signatures — update both when
  changing the Rust API.
