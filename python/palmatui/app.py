#!/usr/bin/env python3
"""PalmaTUI — a lazygit-flavoured terminal frontend for headless Claude Code.

Data loop (async, never blocks a UI frame):

    Rust engine thread            Textual asyncio loop (this file)
    ─────────────────            ─────────────────────────────────
    claude stdout ──► buffer ──► set_interval(1/30) tick
                                   └─ engine.drain(96)      (wait-free)
                                        clean(line)         (str -> dict|None)
                                        drop falsy          (drop garbage)
                                        route(payload)      (match -> widget)
                                   └─ flush dirty widgets   (one repaint / frame)

`drain` is backed by crossbeam's `try_recv`, so an idle tick costs ~nothing and
a burst is capped per frame. Streaming deltas are accumulated into buffers
during the tick and painted ONCE at the end of it — a 200-token/s stream still
costs 30 repaints/s, not 200. Input travels the other way: Input.Submitted ->
engine.send(prompt) -> Rust writer task -> child stdin, all non-blocking.
"""

import json
import time
from typing import Optional

from rich.console import Group
from rich.markdown import Markdown as RichMarkdown
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import DirectoryTree, Footer, Header, Input, Static

# The Rust engine is optional at import time: the TUI degrades to a scripted
# mock so the layout can be developed without a compiled extension present.
try:
    from ._engine import ClaudeEngine  # type: ignore[import-not-found]
except ImportError:
    try:
        # Running app.py directly (rather than `python -m palmatui`) means
        # there is no parent package, so the relative import cannot resolve.
        from palmatui._engine import ClaudeEngine  # type: ignore[import-not-found]
    except ImportError:
        ClaudeEngine = None


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

# Tool name -> (glyph, the argument key worth showing on the card).
TOOL_HINTS = {
    "Read": ("", "file_path"),
    "Edit": ("", "file_path"),
    "Write": ("", "file_path"),
    "Bash": ("", "command"),
    "Grep": ("", "pattern"),
    "Glob": ("", "pattern"),
    "WebFetch": ("", "url"),
    "WebSearch": ("", "query"),
    "Task": ("", "description"),
    "TodoWrite": ("", None),
}


# ──────────────────────────────────────────────────────────────────────────
# Pure pipeline stages (no widget access — trivially unit-testable)
# ──────────────────────────────────────────────────────────────────────────

def clean(raw: str) -> Optional[dict]:
    """One stream-json line -> validated payload dict, or None for noise."""
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def blocks_of(payload: dict) -> list:
    """Payload -> its message content blocks (always a list)."""
    content = payload.get("message", {}).get("content", [])
    return content if isinstance(content, list) else []


def text_of(payload: dict) -> str:
    """Assistant payload -> concatenated text blocks."""
    return "".join(
        block.get("text", "")
        for block in blocks_of(payload)
        if block.get("type") == "text"
    )


def tool_uses_of(payload: dict) -> list:
    """Assistant payload -> its tool_use blocks."""
    return [block for block in blocks_of(payload) if block.get("type") == "tool_use"]


def tool_results_of(payload: dict) -> list:
    """User payload -> its tool_result blocks (the other half of a tool call)."""
    return [block for block in blocks_of(payload) if block.get("type") == "tool_result"]


def summarize_input(name: str, tool_input: dict) -> str:
    """Tool name + input -> the one-line argument a human actually wants."""
    if not isinstance(tool_input, dict):
        return ""
    _, key = TOOL_HINTS.get(name, ("", None))
    value = tool_input.get(key) if key else None
    if value is None:
        # Fall back to the first short scalar argument, so unknown/MCP tools
        # still show something useful instead of a bare name.
        value = next(
            (v for v in tool_input.values() if isinstance(v, str) and v),
            "",
        )
    text = str(value).replace("\n", " ")
    return text if len(text) <= 68 else text[:67] + "…"


def fmt_tokens(n: int) -> str:
    """1234 -> '1.2k'. Keeps the status bar narrow at any context size."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


# ──────────────────────────────────────────────────────────────────────────
# Widgets
# ──────────────────────────────────────────────────────────────────────────

class ChatMessage(Static):
    """One conversational turn. Cheap plain-text while streaming, Markdown
    once the message is complete — pretty output without paying Markdown
    re-parse cost on every delta."""

    def __init__(self, role: str, body: str = ""):
        super().__init__(classes=f"msg {role}")
        self.role = role
        self._buf = body
        self._done = False

    def append(self, chunk: str) -> None:
        self._buf += chunk

    def flush(self) -> None:
        """Repaint from the buffer. Called at most once per frame."""
        self.update(self.build())

    def finalize(self) -> None:
        self._done = True
        self.flush()

    def build(self):
        # NB: do not name this `_render` — that is Textual's own hook for
        # wrapping a renderable into a Visual, and shadowing it breaks layout.
        label = Text(
            {"user": "you", "assistant": "claude", "thinking": "thinking"}.get(self.role, self.role),
            style={"user": "bold #7ee787", "assistant": "bold #79c0ff",
                   "thinking": "italic #8b949e"}.get(self.role, "bold"),
        )
        if self.role == "thinking":
            return Group(label, Text(self._buf, style="italic #8b949e"))
        # Markdown only once the turn is finished; deltas render as plain text
        # so a fast stream never re-parses a half-written code fence.
        body = RichMarkdown(self._buf) if self._done and self._buf else Text(self._buf)
        return Group(label, body)


class ToolCard(Static):
    """A single tool invocation: spinner while running, ✓/✗ when settled."""

    def __init__(self, tool_use_id: str, name: str, summary: str = ""):
        super().__init__(classes="tool running")
        self.tool_use_id = tool_use_id
        self.tool_name = name  # `name` itself is taken by Textual's DOMNode
        self.summary = summary
        self.state = "running"
        self.started = time.monotonic()
        self.elapsed = 0.0

    def settle(self, ok: bool) -> None:
        self.state = "ok" if ok else "error"
        self.elapsed = time.monotonic() - self.started
        self.set_class(False, "running")
        self.set_class(not ok, "failed")
        self.flush()

    def flush(self, frame: int = 0) -> None:
        if self.state == "running":
            mark, style = SPINNER[frame % len(SPINNER)], "#d29922"
            tail = f"  {time.monotonic() - self.started:.1f}s"
        elif self.state == "ok":
            mark, style, tail = "✓", "#3fb950", f"  {self.elapsed:.1f}s"
        else:
            mark, style, tail = "✗", "#f85149", f"  {self.elapsed:.1f}s"
        line = Text.assemble(
            (f"{mark} ", style),
            (self.tool_name, "bold #c9d1d9"),
            ("  " + self.summary, "#8b949e"),
            (tail, "dim"),
        )
        self.update(line)


class StatusBar(Static):
    """Bottom strip: engine state, model, session, token/cost tally."""

    def __init__(self):
        super().__init__(id="status-bar")
        self.state = "starting"
        self.model = ""
        self.session = ""
        self.tokens_in = 0     # cumulative, settled turns
        self.tokens_out = 0
        self.live_out = 0      # current turn, from message_delta usage
        self.cost = 0.0
        self.turn_started: Optional[float] = None

    def flush(self, frame: int = 0) -> None:
        if self.state == "busy":
            head = Text(f"{SPINNER[frame % len(SPINNER)]} working", style="#d29922")
        elif self.state == "ready":
            head = Text("● ready", style="#3fb950")
        elif self.state == "dead":
            head = Text("● engine down — ctrl+r to restart", style="#f85149")
        else:
            head = Text("○ starting", style="#8b949e")

        parts = [head]
        if self.turn_started is not None:
            parts.append(Text(f"{time.monotonic() - self.turn_started:.1f}s", style="#d29922"))
        if self.model:
            parts.append(Text(self.model, style="#79c0ff"))
        if self.session:
            parts.append(Text(f"session {self.session[:8]}", style="#8b949e"))
        out = self.tokens_out + self.live_out
        if self.tokens_in or out:
            parts.append(Text(f"↑{fmt_tokens(self.tokens_in)} ↓{fmt_tokens(out)}",
                              style="#8b949e"))
        if self.cost:
            parts.append(Text(f"${self.cost:.4f}", style="#8b949e"))

        line = Text(" · ", style="dim").join(parts)
        self.update(line)


class ChatView(VerticalScroll):
    """The transcript pane. Vim-ish scrolling when focused, like lazygit's
    panels — the mouse stays optional."""

    BINDINGS = [
        Binding("j,down", "scroll_down", "Down", show=False),
        Binding("k,up", "scroll_up", "Up", show=False),
        Binding("ctrl+d", "page_down", "Half page down", show=False),
        Binding("ctrl+u", "page_up", "Half page up", show=False),
        Binding("g", "scroll_home", "Top", show=False),
        Binding("G", "scroll_end", "Bottom", show=False),
    ]

    def at_bottom(self) -> bool:
        """Within a few rows of the end — the 'stick to newest' heuristic."""
        return self.max_scroll_y - self.scroll_offset.y <= 3


class WorkspaceTree(DirectoryTree):
    """DirectoryTree minus the noise: build output, caches and VCS internals
    never earn a row in a workspace pane."""

    IGNORED = {
        ".git", ".venv", "venv", "node_modules", "target", "dist", "build",
        "__pycache__", "__coconut_cache__", ".mypy_cache", ".pytest_cache",
        ".ruff_cache", ".idea", ".vscode", ".DS_Store",
    }

    def filter_paths(self, paths):
        return [p for p in paths if p.name not in self.IGNORED and not p.name.endswith(".pyc")]


class HelpScreen(ModalScreen):
    """`?` overlay. Every binding in one glance, dismissed by any of ?/esc/q."""

    BINDINGS = [
        Binding("f1,question_mark,escape,q", "dismiss", "Close"),
    ]

    KEYS = [
        ("f1 / ?", "this help"),
        ("enter", "send the prompt"),
        ("tab / shift+tab", "cycle panels"),
        ("ctrl+t", "focus file tree"),
        ("ctrl+p", "focus prompt"),
        ("j / k", "scroll transcript"),
        ("ctrl+d / ctrl+u", "half page scroll"),
        ("g / G", "jump to top / bottom"),
        ("enter (tree)", "insert @path into prompt"),
        ("ctrl+b", "toggle sidebar"),
        ("ctrl+l", "clear transcript"),
        ("ctrl+r", "restart engine (resumes session)"),
        ("escape", "back to the prompt"),
        ("ctrl+q", "quit"),
    ]

    def compose(self) -> ComposeResult:
        rows = [
            Text.assemble((f"{key:<18}", "bold #79c0ff"), (desc, "#c9d1d9"))
            for key, desc in self.KEYS
        ]
        body = Group(Text("keys", style="bold #c9d1d9"), Text(""), *rows)
        yield Static(body, id="help-box")


# ──────────────────────────────────────────────────────────────────────────
# Mock engine — same duck type as the Rust ClaudeEngine, used when the
# compiled extension is absent so the layout stays runnable standalone.
# It emits real stream_event frames, so the streaming path is exercised too.
# ──────────────────────────────────────────────────────────────────────────

class MockEngine:
    def __init__(self, session_id=None, initial_prompt=None, permission_mode=None,
                 model=None, cwd=None, partial_messages=True):
        self._queue: list[str] = [
            json.dumps({"type": "system", "subtype": "init",
                        "session_id": "mock-session-0001", "model": "mock-engine"}),
        ]
        self._alive = True
        self.script(
            "Mock engine online — the Rust extension is not built. "
            "Run `maturin develop --release` for a live session.",
            tool=("Read", "src/lib.rs"),
        )

    def script(self, reply: str, tool=None) -> None:
        """Queue one scripted assistant turn as genuine stream-json frames."""
        mid = f"msg_{len(self._queue)}"
        push = self._queue.append
        push(json.dumps({"type": "stream_event", "event": {
            "type": "message_start", "message": {"id": mid, "role": "assistant"}}}))
        if tool is not None:
            name, arg = tool
            push(json.dumps({"type": "stream_event", "event": {
                "type": "content_block_start", "index": 0,
                "content_block": {"type": "tool_use", "id": f"{mid}_tool",
                                  "name": name, "input": {"file_path": arg}}}}))
            push(json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"{mid}_tool",
                 "content": "ok"}]}}))
        for word in reply.split(" "):
            push(json.dumps({"type": "stream_event", "event": {
                "type": "content_block_delta", "index": 1,
                "delta": {"type": "text_delta", "text": word + " "}}}))
        push(json.dumps({"type": "stream_event", "event": {"type": "message_stop"}}))
        push(json.dumps({"type": "result", "subtype": "success", "total_cost_usd": 0.0021,
                         "duration_ms": 640,
                         "usage": {"input_tokens": 1180, "output_tokens": 96}}))

    def send(self, prompt: str) -> None:
        self.script(f"(mock echo) {prompt}")

    def drain(self, max_items: int = 64) -> list[str]:
        # A few frames per tick imitates a real stream's cadence.
        out, self._queue = self._queue[:3], self._queue[3:]
        return out

    def is_alive(self) -> bool:
        return self._alive

    def shutdown(self) -> None:
        self._alive = False


def make_engine(session_id: Optional[str] = None):
    """Prefer the Rust engine; fall back to the mock transparently."""
    factory = ClaudeEngine if ClaudeEngine is not None else MockEngine
    return factory(session_id=session_id, partial_messages=True)


# ──────────────────────────────────────────────────────────────────────────
# The Textual application
# ──────────────────────────────────────────────────────────────────────────

class PalmaTUI(App):
    """Multi-panel layout: workspace sidebar | transcript / prompt / status."""

    TITLE = "PalmaTUI"
    SUB_TITLE = "headless claude · rust engine · textual frontend"

    CSS = """
    Screen { background: #0d1117; }

    #workspace {
        width: 34;
        min-width: 22;
        background: #010409;
        border: round #30363d;
        border-title-color: #8b949e;
        border-title-style: bold;
    }
    #workspace:focus-within { border: round #58a6ff; border-title-color: #58a6ff; }
    #file-tree { background: #010409; padding: 0 1; }

    #main { border: round #30363d; border-title-color: #8b949e; border-title-style: bold; }
    #main:focus-within { border: round #58a6ff; border-title-color: #58a6ff; }

    #chat { background: #0d1117; padding: 0 1; scrollbar-size-vertical: 1; }
    .msg { padding: 0 0 1 0; }
    .tool { padding: 0 0 0 1; color: #8b949e; }

    #prompt {
        border: round #30363d;
        background: #010409;
        padding: 0 1;
    }
    #prompt:focus { border: round #d29922; }

    #status-bar { height: 1; background: #010409; color: #8b949e; padding: 0 1; }

    HelpScreen { align: center middle; background: #0d1117 70%; }
    #help-box {
        width: 56;
        padding: 1 2;
        background: #161b22;
        border: round #58a6ff;
    }
    """

    BINDINGS = [
        # F1 always works; `?` is the muscle-memory key everywhere except the
        # prompt, where a literal '?' has to reach the Input.
        Binding("f1", "help", "Help"),
        Binding("question_mark", "help", "Help", show=False),
        Binding("ctrl+q", "quit", "Quit"),
        Binding("ctrl+b", "toggle_sidebar", "Sidebar"),
        Binding("ctrl+l", "clear_chat", "Clear"),
        Binding("ctrl+r", "restart_engine", "Restart"),
        Binding("ctrl+t", "focus_tree", "Tree", show=False),
        Binding("ctrl+p", "focus_prompt", "Prompt", show=False),
        Binding("escape", "focus_prompt", "Prompt", show=False),
    ]

    def __init__(self, session_id: Optional[str] = None):
        super().__init__()
        self.engine = make_engine(session_id)
        # Widget handles, bound once in on_mount. Never re-query per frame:
        # App.query_one searches the *active* screen, so a query would raise
        # NoMatches the moment a modal (the help overlay) is on top — and it
        # costs a DOM walk 42 times a second for no reason.
        self.status_bar: Optional[StatusBar] = None
        self.chat: Optional[ChatView] = None
        self.prompt: Optional[Input] = None
        self.file_tree: Optional[WorkspaceTree] = None
        self.sidebar = None  # NB: `tree` is an App property — hence file_tree
        # Streaming state machine.
        self._msg: Optional[ChatMessage] = None      # message being streamed
        self._thinking: Optional[ChatMessage] = None
        self._tools: dict[str, ToolCard] = {}
        self._streamed: set[str] = set()             # ids already painted live
        self._dirty: set = set()                     # widgets to repaint this frame
        self._frame = 0

    # ── Layout ────────────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal():
            with Vertical(id="workspace"):
                yield WorkspaceTree(".", id="file-tree")
            with Vertical(id="main"):
                yield ChatView(id="chat")
                yield Input(placeholder="Message claude…   (F1 for keys)", id="prompt")
                yield StatusBar()
        yield Footer()

    def on_mount(self) -> None:
        self.status_bar = self.query_one(StatusBar)
        self.chat = self.query_one("#chat", ChatView)
        self.prompt = self.query_one("#prompt", Input)
        self.file_tree = self.query_one("#file-tree", WorkspaceTree)
        self.sidebar = self.query_one("#workspace")
        self.sidebar.border_title = "workspace"
        self.query_one("#main").border_title = "conversation"
        # 30 Hz engine pump; 12 Hz cosmetic tick for spinners and timers, so
        # animation cost is independent of stream volume.
        self.set_interval(1 / 30, self.pump)
        self.set_interval(1 / 12, self.tick)
        self.prompt.focus()

    # ── Async data loop ───────────────────────────────────────────────────

    def pump(self) -> None:
        """One frame's worth of engine output through the pure pipeline."""
        for line in self.engine.drain(96):
            payload = clean(line)
            if payload:
                self.route(payload)
        # Coalesced repaint: every widget touched this frame is painted once.
        for widget in self._dirty:
            widget.flush()
        self._dirty.clear()

    def tick(self) -> None:
        """Cosmetic frame: spinners, elapsed timers, engine liveness."""
        self._frame += 1
        status = self.status_bar
        for card in self._tools.values():
            if card.state == "running":
                card.flush(self._frame)
        if status.state in ("busy", "starting") and not self.engine.is_alive():
            status.state = "dead"
            status.turn_started = None
        status.flush(self._frame)

    # ── Message routing: payload status keys -> layout widgets ────────────

    def route(self, payload: dict) -> None:
        status = self.status_bar

        match payload:
            case {"type": "system", "subtype": "init"}:
                status.session = payload.get("session_id", "")
                status.model = payload.get("model", "")
                status.state = "ready"

            case {"type": "stream_event", "event": event}:
                self.stream(event)

            case {"type": "assistant", "message": {"id": mid}} if mid in self._streamed:
                # Already painted delta-by-delta; only reconcile tool blocks,
                # whose complete input arrives with the final message.
                self.sync_tools(payload)

            case {"type": "assistant"}:
                # Non-streaming path (partial messages off, or a replayed turn).
                if text := text_of(payload):
                    self.add(ChatMessage("assistant", text)).finalize()
                self.sync_tools(payload)

            case {"type": "user"}:
                for block in tool_results_of(payload):
                    if card := self._tools.get(block.get("tool_use_id", "")):
                        card.settle(not block.get("is_error", False))

            case {"type": "result"}:
                # Cache reads/writes dominate a real session's input side —
                # counting only `input_tokens` under-reports by orders of
                # magnitude (a resumed turn reports single digits).
                usage = payload.get("usage", {})
                status.tokens_in += (usage.get("input_tokens", 0)
                                     + usage.get("cache_read_input_tokens", 0)
                                     + usage.get("cache_creation_input_tokens", 0))
                status.tokens_out += usage.get("output_tokens", 0)
                status.live_out = 0
                # total_cost_usd is already cumulative for the session.
                status.cost = payload.get("total_cost_usd", status.cost)
                status.state = "ready"
                status.turn_started = None
                self.finish_message()

            case {"type": "engine_stderr", "text": text}:
                self.add(ChatMessage("thinking", f"engine: {text}")).finalize()

            case {"type": "engine_exit", "text": code}:
                status.state = "dead"
                status.turn_started = None
                self.add(ChatMessage("thinking",
                                     f"engine exited (code {code}) — ctrl+r to restart")).finalize()

            case {"type": "engine_error", "text": text}:
                status.state = "dead"
                self.add(ChatMessage("thinking", f"engine error: {text}")).finalize()

            case _:
                pass  # unknown frame types are not worth a line of transcript

    def stream(self, event: dict) -> None:
        """Token-level frames from --include-partial-messages."""
        status = self.status_bar

        match event:
            case {"type": "message_start", "message": {"id": mid}}:
                self._streamed.add(mid)
                self._msg = None
                self._thinking = None
                status.state = "busy"
                status.turn_started = time.monotonic()

            case {"type": "content_block_start", "content_block": {"type": "tool_use"} as block}:
                name = block.get("name", "tool")
                card = ToolCard(block.get("id", ""), name,
                                summarize_input(name, block.get("input", {})))
                self._tools[card.tool_use_id] = card
                self.add(card)
                self._msg = None  # text after a tool call starts a new bubble

            case {"type": "content_block_delta", "delta": {"type": "text_delta", "text": chunk}}:
                if self._msg is None:
                    self._msg = self.add(ChatMessage("assistant"))
                self._msg.append(chunk)
                self._dirty.add(self._msg)

            case {"type": "content_block_delta", "delta": {"type": "thinking_delta",
                                                           "thinking": chunk}}:
                if self._thinking is None:
                    self._thinking = self.add(ChatMessage("thinking"))
                self._thinking.append(chunk)
                self._dirty.add(self._thinking)

            case {"type": "message_delta", "usage": {"output_tokens": out}}:
                # Live counter for the turn in flight; the authoritative
                # tally is folded in when the `result` frame lands.
                status.live_out = out

            case {"type": "message_stop"}:
                self.finish_message()

            case _:
                pass

    def sync_tools(self, payload: dict) -> None:
        """Fill in cards for tool_use blocks whose input only lands complete."""
        for block in tool_uses_of(payload):
            tool_id = block.get("id", "")
            name = block.get("name", "tool")
            summary = summarize_input(name, block.get("input", {}))
            if card := self._tools.get(tool_id):
                if summary:
                    card.summary = summary
                    card.flush(self._frame)
            else:
                card = ToolCard(tool_id, name, summary)
                self._tools[tool_id] = card
                self.add(card)

    def finish_message(self) -> None:
        for widget in (self._msg, self._thinking):
            if widget is not None:
                widget.finalize()
        self._msg = None
        self._thinking = None

    # ── Transcript helpers ────────────────────────────────────────────────

    def add(self, widget):
        """Mount into the transcript, keeping the view pinned to the newest
        content only when the reader is already at the bottom."""
        chat = self.chat
        stick = chat.at_bottom()
        chat.mount(widget)
        widget.flush()
        if stick:
            chat.scroll_end(animate=False)
        return widget

    # ── Upstream: prompt input -> engine stdin ────────────────────────────

    def on_input_submitted(self, event: Input.Submitted) -> None:
        prompt = event.value.strip()
        if not prompt:
            return
        self.add(ChatMessage("user", prompt)).finalize()
        event.input.clear()
        status = self.status_bar
        status.state = "busy"
        status.turn_started = time.monotonic()
        # Non-blocking: enqueues onto the Rust writer task and returns.
        self.engine.send(prompt)

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        """Tree selection composes a prompt instead of opening a viewer — the
        file tree is a reference-picker for the conversation."""
        prompt = self.prompt
        prefix = "" if not prompt.value or prompt.value.endswith(" ") else " "
        prompt.value = f"{prompt.value}{prefix}@{event.path} "
        prompt.action_end()
        prompt.focus()

    # ── Actions ───────────────────────────────────────────────────────────

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_toggle_sidebar(self) -> None:
        self.sidebar.display = not self.sidebar.display

    def action_clear_chat(self) -> None:
        self.chat.remove_children()
        self._tools.clear()
        self._msg = None
        self._thinking = None

    def action_restart_engine(self) -> None:
        """Respawn the subprocess, resuming the session it was serving."""
        status = self.status_bar
        session = status.session or None
        self.engine.shutdown()
        self.engine = make_engine(session)
        self._streamed.clear()
        status.state = "starting"
        self.add(ChatMessage("thinking", f"engine restarted (resuming {session or 'new session'})"
                             )).finalize()

    def action_focus_tree(self) -> None:
        self.file_tree.focus()

    def action_focus_prompt(self) -> None:
        self.prompt.focus()

    def on_unmount(self) -> None:
        self.engine.shutdown()


if __name__ == "__main__":
    PalmaTUI().run()
