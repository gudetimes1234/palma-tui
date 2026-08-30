# palma-tui

A fast, lazygit-flavoured terminal UI for [Claude Code](https://claude.com/claude-code),
driving a headless `claude` session over stream-json.

![PalmaTUI](palmatui.png)

- **Engine (Rust / PyO3):** `src/lib.rs` builds as the `palmatui._engine` extension. It spawns a
  persistent `claude` subprocess on a dedicated Tokio runtime and exposes a non-blocking
  `ClaudeEngine` to Python. Token-level deltas (`--include-partial-messages`) mean text paints as
  it is generated.
- **Frontend (Coconut / Textual):** `python/palmatui/app.coco` renders the panels and pumps engine output
  through a functional pipeline at 30 Hz. Deltas are coalesced into one repaint per frame, so a
  fast stream costs 30 repaints/second rather than one per token. `python/palmatui/app.py` is
  generated — edit `app.coco` only.

## Install on CachyOS (or any Arch-based distro)

```bash
# 1. Toolchain (CachyOS tracks Arch; uv manages the Python side)
sudo pacman -S --needed rust uv nodejs npm

# 2. Claude Code CLI (the engine spawns the `claude` binary)
npm install -g @anthropic-ai/claude-code
claude   # run once to log in

# 3. Build the frontend, then install the whole thing as a command
cd palma-tui
uv venv && uv pip install -r requirements.txt
source .venv/bin/activate
coconut --target 3.11 python/palmatui/app.coco   # app.coco -> app.py
uv tool install .                                # installs the `palmatui` command
```

Then run it from anywhere:

```bash
palmatui                       # new session
palmatui --session <id>        # resume an existing Claude Code session
palmatui --version
```

`uv tool install` puts `palmatui` on your PATH (`~/.local/bin`). Re-run
`coconut ... && uv tool install . --force` after changing `app.coco`.

### Running from the source tree

```bash
source .venv/bin/activate
maturin develop --release                        # engine into the venv
coconut --watch --target 3.11 python/palmatui/app.coco
python -m palmatui
```

Without the compiled engine the app falls back to a scripted mock stream, so the layout still
runs and still exercises the streaming code path.

## Keys

| Key | Action |
| --- | --- |
| `enter` | send the prompt |
| `f1` / `?` | help overlay |
| `tab` / `shift+tab` | cycle panels |
| `ctrl+t` / `ctrl+p` | focus tree / prompt |
| `j` `k`, `ctrl+d` `ctrl+u`, `g` `G` | scroll the transcript |
| `enter` (in tree) | insert `@path` into the prompt |
| `ctrl+b` | toggle sidebar |
| `ctrl+l` | clear transcript |
| `ctrl+r` | restart the engine, resuming the session |
| `ctrl+q` | quit |

## Notes

- `uv venv` picks the newest interpreter it finds; the engine builds an `abi3-py310` wheel, so one
  build works across CPython ≥ 3.10 regardless of which one it picked.
- The engine defaults to `--permission-mode bypassPermissions` — the headless session auto-approves
  tool use. Change it in `src/lib.rs` (valid modes: `default`, `acceptEdits`, `plan`,
  `bypassPermissions`).
- `coconut --watch --target 3.11 python/palmatui/app.coco` recompiles on save during development.
