# palma-tui

A fast, lazygit-flavoured terminal UI for [Claude Code](https://claude.com/claude-code),
driving a headless `claude` session over stream-json.

![PalmaTUI](palmatui.png)

- **Engine (Rust / PyO3):** `src/lib.rs` spawns a persistent `claude` subprocess on a dedicated
  Tokio runtime and exposes a non-blocking `ClaudeEngine` to Python. Token-level deltas
  (`--include-partial-messages`) mean text paints as it is generated.
- **Frontend (Coconut / Textual):** `app.coco` renders the panels and pumps engine output
  through a functional pipeline at 30 Hz. Deltas are coalesced into one repaint per frame, so a
  fast stream costs 30 repaints/second rather than one per token. `app.py` is generated —
  edit `app.coco` only.

## Setup on CachyOS (or any Arch-based distro)

```bash
# 1. Toolchain (CachyOS tracks Arch; uv manages the Python side)
sudo pacman -S --needed rust uv nodejs npm

# 2. Claude Code CLI (the engine spawns the `claude` binary)
npm install -g @anthropic-ai/claude-code
claude   # run once to log in

# 3. Python environment
cd palma-tui
uv venv                                  # creates .venv
source .venv/bin/activate                # fish: source .venv/bin/activate.fish
uv pip install -r requirements.txt

# 4. Build the Rust engine into the venv
maturin develop --release

# 5. Compile the Coconut frontend and run
coconut --target 3.11 app.coco
python app.py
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
- `coconut --watch --target 3.11 app.coco` recompiles on save during development.
