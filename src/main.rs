use std::{
    collections::VecDeque,
    process::Stdio,
    sync::{Arc, Mutex},
};

use anyhow::{Context, Result};
use serde_json::{json, Value};
use tokio::{
    io::{self, AsyncBufReadExt, AsyncWriteExt, BufReader},
    process::Command,
    sync::mpsc,
    time::{sleep, Duration},
};

#[derive(Clone, Default)]
struct SharedStreamBuffer {
    inner: Arc<Mutex<VecDeque<Value>>>,
}

impl SharedStreamBuffer {
    fn push(&self, event: Value) {
        if let Ok(mut queue) = self.inner.lock() {
            queue.push_back(event);
        }
    }

    fn drain(&self) -> Vec<Value> {
        if let Ok(mut queue) = self.inner.lock() {
            return queue.drain(..).collect();
        }
        Vec::new()
    }
}

struct ClaudeBridge {
    stream_buffer: SharedStreamBuffer,
    command_tx: mpsc::Sender<String>,
}

impl ClaudeBridge {
    async fn spawn(session_id: String, initial_prompt: String) -> Result<Self> {
        let mut child = Command::new("claude")
            .arg("-p")
            .arg(initial_prompt)
            .arg("--resume")
            .arg(session_id)
            .arg("--output-format")
            .arg("stream-json")
            .arg("--permission-mode")
            .arg("AlwaysAllow")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .context("failed to spawn claude process")?;

        let child_stdout = child.stdout.take().context("missing child stdout")?;
        let child_stderr = child.stderr.take().context("missing child stderr")?;
        let mut child_stdin = child.stdin.take().context("missing child stdin")?;

        let stream_buffer = SharedStreamBuffer::default();
        let stdout_buffer = stream_buffer.clone();
        tokio::spawn(async move {
            let mut lines = BufReader::new(child_stdout).lines();
            while let Ok(Some(line)) = lines.next_line().await {
                let event = match serde_json::from_str::<Value>(&line) {
                    Ok(value) => value,
                    Err(_) => json!({ "status": "raw", "text": line }),
                };
                stdout_buffer.push(event);
            }
        });

        let stderr_buffer = stream_buffer.clone();
        tokio::spawn(async move {
            let mut lines = BufReader::new(child_stderr).lines();
            while let Ok(Some(line)) = lines.next_line().await {
                stderr_buffer.push(json!({ "status": "stderr", "text": line }));
            }
        });

        let (command_tx, mut command_rx) = mpsc::channel::<String>(256);
        tokio::spawn(async move {
            while let Some(prompt) = command_rx.recv().await {
                if child_stdin.write_all(prompt.as_bytes()).await.is_err() {
                    break;
                }
                if child_stdin.write_all(b"\n").await.is_err() {
                    break;
                }
                let _ = child_stdin.flush().await;
            }
        });

        tokio::spawn(async move {
            let _ = child.wait().await;
        });

        Ok(Self {
            stream_buffer,
            command_tx,
        })
    }

    async fn send_prompt(&self, prompt: String) -> Result<()> {
        self.command_tx
            .send(prompt)
            .await
            .context("failed to enqueue prompt")
    }

    fn drain_events(&self) -> Vec<Value> {
        self.stream_buffer.drain()
    }
}

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter("warn")
        .without_time()
        .init();

    let session_id = std::env::var("PALMA_SESSION_ID").unwrap_or_else(|_| "palma-default".to_string());
    let initial_prompt = std::env::var("PALMA_INITIAL_PROMPT").unwrap_or_else(|_| "initial".to_string());

    let bridge = ClaudeBridge::spawn(session_id, initial_prompt).await?;

    let stdin_bridge = ClaudeBridge {
        stream_buffer: bridge.stream_buffer.clone(),
        command_tx: bridge.command_tx.clone(),
    };

    tokio::spawn(async move {
        let mut lines = BufReader::new(io::stdin()).lines();
        while let Ok(Some(line)) = lines.next_line().await {
            if stdin_bridge.send_prompt(line).await.is_err() {
                break;
            }
        }
    });

    loop {
        for event in bridge.drain_events() {
            println!("{}", serde_json::to_string(&event)?);
        }
        sleep(Duration::from_millis(100)).await;
    }
}
