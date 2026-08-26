# palma-tui

OpenCode-inspired developer terminal UI driving a headless [Claude Code](https://claude.com/claude-code) session.

- **Engine (Rust / PyO3):** `src/lib.rs` spawns a persistent `claude` subprocess (`--input-format stream-json --output-format stream-json`) on a dedicated Tokio runtime and exposes a non-blocking `ClaudeEngine` class to Python.
- **Frontend (Coconut / Textual):** `app.coco` renders a multi-panel TUI (file tree sidebar, chat stream, prompt input) and pumps engine output through a functional pipeline at 30 Hz. `app.py` is generated — edit `app.coco` only.

## Setup on CachyOS (or any Arch-based distro)

```bash
# 1. Toolchain (CachyOS repos track Arch; python is 3.14+)
sudo pacman -S --needed rust python nodejs npm

# 2. Claude Code CLI (the engine spawns the `claude` binary)
npm install -g @anthropic-ai/claude-code
claude   # run once to log in

# 3. Python environment
cd palma-tui
python -m venv .venv
source .venv/bin/activate        # fish: source .venv/bin/activate.fish
pip install -r requirements.txt

# 4. Build the Rust engine into the venv
maturin develop --release

# 5. Compile the Coconut frontend and run
coconut --target 3.11 app.coco
python app.py
```

Without the compiled engine, the app falls back to a built-in mock stream so the layout still runs.

## Notes

- Python 3.14 requires `pyo3 >= 0.26`; the crate builds an `abi3-py310` wheel, so one build works across CPython ≥ 3.10.
- The engine defaults to `--permission-mode bypassPermissions` — the headless session auto-approves tool use. Change it in `src/lib.rs` (valid modes: `default`, `acceptEdits`, `plan`, `bypassPermissions`).
- `coconut --watch app.coco` recompiles on save during development.
