//! Local task inbox for the realtime-voice sidecar (and other local tools).
//!
//! Loopback only (`127.0.0.1:18765`), token required: the token is generated
//! on first start and stored in `<config_dir>/inbox-token.txt`; local tools
//! read that file and send it as `X-Freefall-Token`. Nothing here is exposed
//! to the LAN or the internet.
//!
//! - `GET  /health`        -> `{"ok":true,"busy":bool}`
//! - `POST /task`          -> `{"text":"...","mode":"drive"?}` => `{"id":N}`
//! - `GET  /status?id=N`   -> `{"id":N,"busy":bool,"events":[...]}` (UiEvents)
//! - `POST /stop`          -> stop the running task

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::Path;
use std::sync::atomic::Ordering;
use std::time::Duration;

use tauri::{AppHandle, Manager};

use crate::agent::Request;
use crate::{task_options, AppState};

pub const INBOX_PORT: u16 = 18765;

fn load_or_create_token(config_dir: &Path) -> Option<String> {
    let path = config_dir.join("inbox-token.txt");
    if let Ok(t) = std::fs::read_to_string(&path) {
        let t = t.trim().to_string();
        if t.len() >= 16 {
            return Some(t);
        }
    }
    let token = crate::owner::new_token();
    std::fs::create_dir_all(config_dir).ok()?;
    std::fs::write(&path, &token).ok()?;
    Some(token)
}

/// Start the inbox thread. Failure only disables the inbox, never the app.
pub fn start(app: AppHandle, config_dir: &Path) {
    let Some(token) = load_or_create_token(config_dir) else {
        eprintln!("inbox: cannot create token file, inbox disabled");
        return;
    };
    let listener = match TcpListener::bind(("127.0.0.1", INBOX_PORT)) {
        Ok(l) => l,
        Err(e) => {
            eprintln!("inbox: cannot bind 127.0.0.1:{INBOX_PORT}: {e}");
            return;
        }
    };
    std::thread::Builder::new()
        .name("freefall-inbox".into())
        .spawn(move || {
            for stream in listener.incoming() {
                match stream {
                    Ok(s) => {
                        let app = app.clone();
                        let token = token.clone();
                        std::thread::spawn(move || handle(&app, &token, s));
                    }
                    Err(_) => std::thread::sleep(Duration::from_millis(200)),
                }
            }
        })
        .ok();
}

fn reply(stream: &mut TcpStream, code: u16, body: &str) {
    let status = match code {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        404 => "Not Found",
        409 => "Conflict",
        _ => "Error",
    };
    let _ = write!(
        stream,
        "HTTP/1.1 {code} {status}\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = stream.flush();
}

fn json_err(msg: &str) -> String {
    serde_json::json!({ "ok": false, "error": msg }).to_string()
}

fn handle(app: &AppHandle, token: &str, mut stream: TcpStream) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
    let mut buf = Vec::new();
    let mut chunk = [0u8; 4096];
    // Read headers, then the body per Content-Length (small JSON only).
    let header_end = loop {
        match stream.read(&mut chunk) {
            Ok(0) => return,
            Ok(n) => {
                buf.extend_from_slice(&chunk[..n]);
                if buf.len() > 64 * 1024 {
                    reply(&mut stream, 400, &json_err("too large"));
                    return;
                }
                if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                    break pos + 4;
                }
            }
            Err(_) => return,
        }
    };
    let headers = String::from_utf8_lossy(&buf[..header_end]).to_string();
    let mut lines = headers.lines();
    let request_line = lines.next().unwrap_or("");
    let mut parts = request_line.split_whitespace();
    let method = parts.next().unwrap_or("");
    let path = parts.next().unwrap_or("");
    let mut content_length = 0usize;
    let mut given_token = String::new();
    for line in lines {
        if let Some((k, v)) = line.split_once(':') {
            match k.trim().to_ascii_lowercase().as_str() {
                "content-length" => content_length = v.trim().parse().unwrap_or(0),
                "x-freefall-token" => given_token = v.trim().to_string(),
                _ => {}
            }
        }
    }
    if given_token != token {
        reply(&mut stream, 401, &json_err("bad token"));
        return;
    }
    let mut body = buf[header_end..].to_vec();
    while body.len() < content_length.min(64 * 1024) {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => body.extend_from_slice(&chunk[..n]),
            Err(_) => break,
        }
    }
    body.truncate(content_length);

    let st = app.state::<AppState>();
    let (route, query) = path.split_once('?').unwrap_or((path, ""));
    match (method, route) {
        ("GET", "/health") => {
            reply(&mut stream, 200, &serde_json::json!({ "ok": true, "busy": st.agent.busy() }).to_string());
        }
        ("POST", "/task") => {
            let Ok(v) = serde_json::from_slice::<serde_json::Value>(&body) else {
                reply(&mut stream, 400, &json_err("bad json"));
                return;
            };
            let text = v.get("text").and_then(|t| t.as_str()).unwrap_or("").trim().to_string();
            if text.is_empty() {
                reply(&mut stream, 400, &json_err("empty text"));
                return;
            }
            let mode = v.get("mode").and_then(|m| m.as_str()).map(|s| s.to_string());
            let private = v.get("private").and_then(|m| m.as_str()).map(|s| s.to_string());
            match task_options(&st, mode, private).and_then(|opts| st.agent.submit(Request::Text(text), opts)) {
                Ok(id) => {
                    st.current_task.store(id, Ordering::SeqCst);
                    reply(&mut stream, 200, &serde_json::json!({ "ok": true, "id": id }).to_string());
                }
                Err(e) => reply(&mut stream, 409, &json_err(&e)),
            }
        }
        ("GET", "/status") => {
            let id: u64 = query
                .split('&')
                .find_map(|kv| kv.strip_prefix("id="))
                .and_then(|s| s.parse().ok())
                .unwrap_or(0);
            let events: Vec<serde_json::Value> = st
                .recent_events
                .lock()
                .map(|evs| {
                    evs.iter()
                        .filter(|e| event_id(e) == id)
                        .filter_map(|e| serde_json::to_value(e).ok())
                        .collect()
                })
                .unwrap_or_default();
            reply(
                &mut stream,
                200,
                &serde_json::json!({ "ok": true, "id": id, "busy": st.agent.busy(), "events": events }).to_string(),
            );
        }
        ("POST", "/stop") => {
            st.agent.stop();
            reply(&mut stream, 200, &serde_json::json!({ "ok": true }).to_string());
        }
        _ => reply(&mut stream, 404, &json_err("not found")),
    }
}

fn event_id(ev: &crate::agent::UiEvent) -> u64 {
    use crate::agent::UiEvent::*;
    match ev {
        Started { id, .. }
        | VoiceEnded { id, .. }
        | Label { id, .. }
        | Task { id, .. }
        | Say { id, .. }
        | Command { id, .. }
        | Confirm { id, .. }
        | ConfirmClosed { id, .. }
        | Note { id, .. }
        | Finished { id, .. } => *id,
        Overlay { id, .. } => *id,
    }
}
