//! palmatui_engine — async Rust driver for the headless `claude` binary.
//!
//! Architecture (how the data loop hooks together without blocking the UI):
//!
//! ```text
//!   Python/Coconut (Textual frame loop, 30 FPS)
//!     │  engine.send(prompt)      -- non-blocking: pushes onto tokio mpsc
//!     │  engine.drain(max)        -- non-blocking: crossbeam try_recv loop
//!     ▼
//!   ClaudeEngine (pyclass, thread-safe handle)
//!     │
//!     ├── in_tx  ─────────────► [stdin writer task]  ──► child stdin
//!     └── out_rx ◄───────────── [stdout reader task] ◄── child stdout
//!                    ▲────────── [stderr reader task] ◄── child stderr
//!     (all tasks live on a dedicated std::thread that owns a Tokio runtime;
//!      the Python GIL is never held while any I/O is in flight)
//! ```
//!
//! The child is spawned once and kept alive for the whole session:
//!
//!   claude -p --resume <session_id> \
//!     --input-format stream-json --output-format stream-json \
//!     --verbose --permission-mode bypassPermissions
//!
//! With `--input-format stream-json` every user turn is one JSON line on
//! stdin, so a single persistent process serves the entire conversation.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread::JoinHandle;

use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use serde_json::json;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::Command;
use tokio::sync::mpsc as tokio_mpsc;

/// Synthetic event injected into the output stream so the frontend can pattern
/// match engine lifecycle the same way it matches Claude payloads.
fn engine_event(kind: &str, detail: &str) -> String {
    json!({ "type": kind, "text": detail }).to_string()
}

/// Wrap a raw prompt into the stream-json "user message" envelope the CLI
/// expects on stdin.
fn user_message(prompt: &str) -> String {
    json!({
        "type": "user",
        "message": {
            "role": "user",
            "content": [{ "type": "text", "text": prompt }]
        }
    })
    .to_string()
}

/// Thread-safe handle to a persistent headless `claude` subprocess.
///
/// Every method is non-blocking and GIL-friendly:
/// * `send`  — enqueue a prompt (returns immediately; a writer task flushes it)
/// * `poll`  — pop at most one stdout line, `None` if the buffer is empty
/// * `drain` — pop up to `max` buffered lines in one call (frame-loop friendly)
#[pyclass]
pub struct ClaudeEngine {
    /// Prompts flow Python -> writer task through this unbounded channel.
    /// `None` after `shutdown()` — dropping it closes the child's stdin (EOF).
    in_tx: Option<tokio_mpsc::UnboundedSender<String>>,
    /// stdout/stderr lines flow reader tasks -> Python through this sync
    /// channel; `try_recv` gives us wait-free polling from the UI thread.
    out_rx: crossbeam_channel::Receiver<String>,
    alive: Arc<AtomicBool>,
    runtime_thread: Option<JoinHandle<()>>,
}

#[pymethods]
impl ClaudeEngine {
    /// Spawn the persistent subprocess and its I/O tasks.
    ///
    /// * `session_id`      — resumes an existing conversation when given.
    /// * `initial_prompt`  — first user turn, delivered via stdin stream-json.
    /// * `permission_mode` — one of default|acceptEdits|plan|bypassPermissions.
    /// * `model`           — optional model override passed to `--model`.
    /// * `cwd`             — working directory for the child process.
    /// * `partial_messages` — stream token-level deltas (`stream_event` frames)
    ///   so the UI can paint text as it is generated instead of per message.
    #[new]
    #[pyo3(signature = (
        session_id=None,
        initial_prompt=None,
        permission_mode=None,
        model=None,
        cwd=None,
        partial_messages=true,
    ))]
    fn new(
        session_id: Option<String>,
        initial_prompt: Option<String>,
        permission_mode: Option<String>,
        model: Option<String>,
        cwd: Option<String>,
        partial_messages: bool,
    ) -> PyResult<Self> {
        let (in_tx, mut in_rx) = tokio_mpsc::unbounded_channel::<String>();
        let (out_tx, out_rx) = crossbeam_channel::unbounded::<String>();
        let alive = Arc::new(AtomicBool::new(true));
        let alive_bg = Arc::clone(&alive);

        // Seed the input queue before the child even exists — the writer task
        // drains it as soon as stdin is available, so startup never races.
        if let Some(prompt) = initial_prompt {
            let _ = in_tx.send(user_message(&prompt));
        }

        // Dedicated OS thread owns the Tokio runtime. Keeping the runtime off
        // the Python thread means dropping the GIL is never required for I/O
        // progress, and Textual's asyncio loop stays untouched.
        let runtime_thread = std::thread::Builder::new()
            .name("palmatui-engine".into())
            .spawn(move || {
                let rt = match tokio::runtime::Builder::new_multi_thread()
                    .worker_threads(2)
                    .enable_all()
                    .build()
                {
                    Ok(rt) => rt,
                    Err(e) => {
                        let _ = out_tx.send(engine_event("engine_error", &e.to_string()));
                        alive_bg.store(false, Ordering::SeqCst);
                        return;
                    }
                };

                rt.block_on(async move {
                    let mut cmd = Command::new("claude");
                    cmd.arg("-p")
                        .arg("--input-format")
                        .arg("stream-json")
                        .arg("--output-format")
                        .arg("stream-json")
                        // --verbose is required by the CLI when combining
                        // print mode with stream-json output.
                        .arg("--verbose")
                        .arg("--permission-mode")
                        .arg(permission_mode.as_deref().unwrap_or("bypassPermissions"));
                    if let Some(sid) = &session_id {
                        cmd.arg("--resume").arg(sid);
                    }
                    if let Some(model) = &model {
                        cmd.arg("--model").arg(model);
                    }
                    if partial_messages {
                        // Token-level deltas; only valid alongside
                        // --output-format stream-json, which we always set.
                        cmd.arg("--include-partial-messages");
                    }
                    if let Some(dir) = &cwd {
                        cmd.current_dir(dir);
                    }
                    cmd.stdin(std::process::Stdio::piped())
                        .stdout(std::process::Stdio::piped())
                        .stderr(std::process::Stdio::piped())
                        .kill_on_drop(true);

                    let mut child = match cmd.spawn() {
                        Ok(c) => c,
                        Err(e) => {
                            let _ = out_tx.send(engine_event(
                                "engine_error",
                                &format!("failed to spawn claude: {e}"),
                            ));
                            alive_bg.store(false, Ordering::SeqCst);
                            return;
                        }
                    };

                    let mut stdin = child.stdin.take().expect("stdin piped");
                    let stdout = child.stdout.take().expect("stdout piped");
                    let stderr = child.stderr.take().expect("stderr piped");

                    // ── stdin writer: Python's `send` lands here ──────────
                    let writer = tokio::spawn(async move {
                        while let Some(line) = in_rx.recv().await {
                            if stdin.write_all(line.as_bytes()).await.is_err() {
                                break;
                            }
                            if stdin.write_all(b"\n").await.is_err() {
                                break;
                            }
                            let _ = stdin.flush().await;
                        }
                        // Channel closed (shutdown): drop stdin -> EOF -> the
                        // CLI finishes its turn and exits cleanly.
                    });

                    // ── stdout reader: one stream-json payload per line ───
                    let out_tx_stdout = out_tx.clone();
                    let reader = tokio::spawn(async move {
                        let mut lines = BufReader::new(stdout).lines();
                        while let Ok(Some(line)) = lines.next_line().await {
                            if line.trim().is_empty() {
                                continue;
                            }
                            // Forward only well-formed JSON; anything else is
                            // surfaced as a tagged engine event so the
                            // frontend's `match` can route it to a log pane.
                            if serde_json::from_str::<serde_json::Value>(&line).is_ok() {
                                if out_tx_stdout.send(line).is_err() {
                                    break; // Python side dropped the engine
                                }
                            } else {
                                let _ = out_tx_stdout.send(engine_event("engine_raw", &line));
                            }
                        }
                    });

                    // ── stderr reader: diagnostics, never silently lost ───
                    let out_tx_stderr = out_tx.clone();
                    let err_reader = tokio::spawn(async move {
                        let mut lines = BufReader::new(stderr).lines();
                        while let Ok(Some(line)) = lines.next_line().await {
                            let _ = out_tx_stderr.send(engine_event("engine_stderr", &line));
                        }
                    });

                    let status = child.wait().await;
                    let _ = tokio::join!(writer, reader, err_reader);
                    let code = status
                        .ok()
                        .and_then(|s| s.code())
                        .map_or("unknown".to_string(), |c| c.to_string());
                    let _ = out_tx.send(engine_event("engine_exit", &code));
                    alive_bg.store(false, Ordering::SeqCst);
                });
            })
            .map_err(|e| PyRuntimeError::new_err(format!("engine thread spawn failed: {e}")))?;

        Ok(Self {
            in_tx: Some(in_tx),
            out_rx,
            alive,
            runtime_thread: Some(runtime_thread),
        })
    }

    /// Queue a user prompt. Returns immediately; the writer task delivers it.
    fn send(&self, prompt: &str) -> PyResult<()> {
        match &self.in_tx {
            Some(tx) => tx
                .send(user_message(prompt))
                .map_err(|_| PyRuntimeError::new_err("engine stdin closed (process exited?)")),
            None => Err(PyRuntimeError::new_err("engine already shut down")),
        }
    }

    /// Pop one buffered output line, or `None` if nothing is pending.
    /// Wait-free: safe to call from the middle of a Textual render tick.
    fn poll(&self) -> Option<String> {
        self.out_rx.try_recv().ok()
    }

    /// Pop up to `max_items` buffered lines in one call — the frame-loop
    /// workhorse.
    #[pyo3(signature = (max_items=64))]
    fn drain(&self, max_items: usize) -> Vec<String> {
        self.out_rx.try_iter().take(max_items).collect()
    }

    /// True while the subprocess (and its supervisor) are running.
    fn is_alive(&self) -> bool {
        self.alive.load(Ordering::SeqCst)
    }

    /// Close stdin (EOF) so the CLI exits after its current turn, then detach.
    /// Buffered output stays drainable so the UI can flush the tail.
    fn shutdown(&mut self, py: Python<'_>) {
        self.in_tx.take(); // dropping the sender closes the writer -> stdin EOF
        if let Some(handle) = self.runtime_thread.take() {
            // Detach from the interpreter while waiting: reader tasks may
            // still need to hand lines to a consumer; holding the GIL here
            // could deadlock them.
            py.detach(move || {
                let _ = handle.join();
            });
        }
    }
}

impl Drop for ClaudeEngine {
    fn drop(&mut self) {
        self.in_tx.take();
        // kill_on_drop on the Command guarantees the child dies with us even
        // if `shutdown` was never called explicitly.
    }
}

/// Python module entry point: `from palmatui_engine import ClaudeEngine`.
#[pymodule]
fn palmatui_engine(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ClaudeEngine>()?;
    Ok(())
}
