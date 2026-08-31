# palma-tui

A fast, lazygit-flavoured terminal UI for [Claude Code](https://claude.com/claude-code),
driving a headless `claude` session over stream-json.

![PalmaTUI](palmatui.png)

- **Engine (Rust / PyO3):** `src/lib.rs` builds as the `palmatui._engine` extension. It spawns a
  persistent `claude` subprocess on a dedicated Tokio runtime and exposes a non-blocking
  `ClaudeEngine` to Python. Token-level deltas (`--include-partial-messages`) mean text paints as
  it is generated.
- **Frontend (Python / Textual):** `python/palmatui/app.py` renders the panels and pumps engine
  output through a pure pipeline at 30 Hz. Deltas are coalesced into one repaint per frame, so a
  fast stream costs 30 repaints/second rather than one per token.

## Install on CachyOS (or any Arch-based distro)

```bash
# 1. Toolchain (CachyOS tracks Arch; uv manages the Python side)
sudo pacman -S --needed rust uv nodejs npm

# 2. Claude Code CLI (the engine spawns the `claude` binary)
npm install -g @anthropic-ai/claude-code
claude   # run once to log in

# 3. Build and install
cd palma-tui
uv tool install .
```

That one command compiles the Rust engine, builds the wheel and puts `palmatui` on your PATH
(`~/.local/bin`). Add `--force` to reinstall over an existing copy.

Then run it from anywhere:

```bash
palmatui                       # new session
palmatui --session <id>        # resume an existing Claude Code session
palmatui --version
```

### Running from the source tree

```bash
uv sync                        # venv + textual + dev tools
source .venv/bin/activate
maturin develop --release      # engine into the venv, package installed editable
python -m palmatui
```

`maturin develop` installs the package editable against `python/palmatui/`, so edits to `app.py`
take effect on the next run with no rebuild. Only the Rust side needs `maturin develop` again.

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

- `uv` picks the newest interpreter it finds; the engine builds an `abi3-py310` wheel, so one
  build works across CPython ≥ 3.10 regardless of which one it picked.
- The engine defaults to `--permission-mode bypassPermissions` — the headless session auto-approves
  tool use. Change it in `src/lib.rs` (valid modes: `default`, `acceptEdits`, `plan`,
  `bypassPermissions`).
- Toolchains are pinned: `rust-toolchain.toml` (Rust), `uv.lock` (Python), `Cargo.lock` (crates).
