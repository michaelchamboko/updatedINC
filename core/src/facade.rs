//! Facade: the narrow Sidecar IPC surface the PySide6 UI is written against.
//!
//! One JSON object per line over a byte stream (localhost TCP in T11). Requests
//! carry `id` and `verb`; responses echo `id`; events are typed push messages on
//! the same connection. See ADR 0001 and the rebuild spec.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::io::{BufRead, Read, Write};

/// Protocol revision this Sidecar speaks.
pub const PROTOCOL: u32 = 1;

/// Server name reported in the handshake.
pub const SERVER_NAME: &str = "nexq-core";

/// A line longer than this is refused (same cap as the MCP stdio servers).
const MAX_LINE_BYTES: usize = 4 * 1024 * 1024;

/// A client request: one JSON object per line.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Request {
    pub id: Value,
    pub verb: String,
    #[serde(default, skip_serializing_if = "Value::is_null")]
    pub params: Value,
}

/// Error body of a failed response.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ErrorBody {
    pub code: String,
    pub message: String,
}

/// Response to one request; echoes `id`. Exactly one of `result` / `error`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Response {
    pub id: Value,
    pub ok: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub result: Option<Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<ErrorBody>,
}

/// Typed push message on the same connection.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Event {
    pub event: String,
    pub payload: Value,
}

/// Handshake answer: both protocol versions and session identity.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HandshakeResult {
    pub session_id: String,
    pub protocol: u32,
    pub server: String,
    pub server_version: String,
    pub client: String,
    pub client_version: String,
}

/// One Facade connection's state (session identity after handshake).
#[derive(Debug, Clone)]
pub struct Facade {
    session_id: Option<String>,
    server_version: String,
}

impl Default for Facade {
    fn default() -> Self {
        Self::new()
    }
}

impl Facade {
    pub fn new() -> Self {
        Self {
            session_id: None,
            server_version: env!("CARGO_PKG_VERSION").to_string(),
        }
    }

    /// Session id after a successful handshake, if any.
    pub fn session_id(&self) -> Option<&str> {
        self.session_id.as_deref()
    }

    /// Answer one request line. Returns the response line (no trailing newline),
    /// or `None` for an empty line (skipped, no reply).
    pub fn handle_line(&mut self, line: &str) -> Option<String> {
        let text = line.trim();
        if text.is_empty() {
            return None;
        }
        let response = match serde_json::from_str::<Value>(text) {
            Ok(value) => self.dispatch(&value),
            Err(err) => error_response(
                Value::Null,
                "parse_error",
                &format!("not a JSON object: {err}"),
            ),
        };
        Some(serde_json::to_string(&response).unwrap_or_else(|_| {
            r#"{"id":null,"ok":false,"error":{"code":"internal","message":"response is not serializable"}}"#
                .into()
        }))
    }

    fn dispatch(&mut self, value: &Value) -> Response {
        let Some(object) = value.as_object() else {
            return error_response(Value::Null, "bad_request", "message must be a JSON object");
        };
        let id = object.get("id").cloned().unwrap_or(Value::Null);
        let verb = object.get("verb").and_then(Value::as_str).unwrap_or("");
        let params = object.get("params").cloned().unwrap_or(Value::Null);
        match verb {
            "handshake" => self.handshake(id, &params),
            "ping" => Response {
                id,
                ok: true,
                result: Some(json!({ "pong": true })),
                error: None,
            },
            "" => error_response(id, "bad_request", "missing verb"),
            other => error_response(id, "unknown_verb", &format!("unknown verb: {other}")),
        }
    }

    fn handshake(&mut self, id: Value, params: &Value) -> Response {
        let asked = params.get("protocol").and_then(Value::as_u64).map(|p| p as u32);
        if let Some(asked) = asked {
            if asked != PROTOCOL {
                return error_response(
                    id,
                    "protocol_mismatch",
                    &format!("client speaks protocol {asked}, server speaks {PROTOCOL}"),
                );
            }
        }
        let session_id = uuid::Uuid::new_v4().to_string();
        let result = HandshakeResult {
            session_id: session_id.clone(),
            protocol: PROTOCOL,
            server: SERVER_NAME.to_string(),
            server_version: self.server_version.clone(),
            client: params
                .get("client")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            client_version: params
                .get("client_version")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
        };
        self.session_id = Some(session_id);
        Response {
            id,
            ok: true,
            result: Some(serde_json::to_value(result).unwrap_or(Value::Null)),
            error: None,
        }
    }

    /// Read JSON lines from `input` until EOF, write one response line each.
    /// Empty lines are skipped. Used by the TCP server (T11) and tests.
    pub fn serve(&mut self, mut input: impl BufRead, mut output: impl Write) -> std::io::Result<()> {
        let mut buf: Vec<u8> = Vec::new();
        loop {
            buf.clear();
            let read = Read::take(&mut input, MAX_LINE_BYTES as u64 + 1).read_until(b'\n', &mut buf)?;
            if read == 0 {
                return Ok(());
            }
            let too_long = buf.len() > MAX_LINE_BYTES && !buf.ends_with(b"\n");
            if too_long {
                loop {
                    buf.clear();
                    let n = Read::take(&mut input, MAX_LINE_BYTES as u64).read_until(b'\n', &mut buf)?;
                    if n == 0 || buf.ends_with(b"\n") {
                        break;
                    }
                }
                let reply = error_response(
                    Value::Null,
                    "request_too_large",
                    &format!("request exceeds {MAX_LINE_BYTES} bytes"),
                );
                writeln!(output, "{}", serde_json::to_string(&reply)?)?;
                output.flush()?;
                continue;
            }
            let text = String::from_utf8_lossy(&buf);
            if let Some(line) = self.handle_line(&text) {
                writeln!(output, "{line}")?;
                output.flush()?;
            }
        }
    }
}

fn error_response(id: Value, code: &str, message: &str) -> Response {
    Response {
        id,
        ok: false,
        result: None,
        error: Some(ErrorBody {
            code: code.into(),
            message: message.into(),
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn parse(line: &str) -> Value {
        serde_json::from_str(line).unwrap_or_else(|e| panic!("not JSON: {line:?} ({e})"))
    }

    #[test]
    fn request_line_is_one_json_object_with_stable_keys() {
        let req = Request {
            id: json!("r1"),
            verb: "ping".into(),
            params: Value::Null,
        };
        let line = serde_json::to_string(&req).unwrap();
        assert!(!line.contains('\n'));
        assert_eq!(line, r#"{"id":"r1","verb":"ping"}"#);
        let back: Request = serde_json::from_str(&line).unwrap();
        assert_eq!(back, req);
    }

    #[test]
    fn response_echoes_id_and_marks_success() {
        let resp = Response {
            id: json!("r1"),
            ok: true,
            result: Some(json!({ "pong": true })),
            error: None,
        };
        let line = serde_json::to_string(&resp).unwrap();
        let value = parse(&line);
        assert_eq!(value["id"], "r1");
        assert_eq!(value["ok"], true);
        assert_eq!(value["result"]["pong"], true);
        assert!(value.get("error").is_none() || value["error"].is_null());
    }

    #[test]
    fn handshake_exchanges_versions_and_session_identity() {
        let mut facade = Facade::new();
        let line = r#"{"id":"h1","verb":"handshake","params":{"client":"nexq-ui","client_version":"0.1.0","protocol":1}}"#;
        let out = facade.handle_line(line).expect("handshake answers");
        let value = parse(&out);
        assert_eq!(value["id"], "h1");
        assert_eq!(value["ok"], true);
        assert_eq!(value["result"]["protocol"], PROTOCOL);
        assert_eq!(value["result"]["server"], SERVER_NAME);
        assert_eq!(value["result"]["server_version"], env!("CARGO_PKG_VERSION"));
        assert_eq!(value["result"]["client"], "nexq-ui");
        assert_eq!(value["result"]["client_version"], "0.1.0");
        let session_id = value["result"]["session_id"].as_str().expect("session_id is a string");
        assert!(!session_id.is_empty());
        assert_eq!(facade.session_id(), Some(session_id));
    }

    #[test]
    fn handshake_rejects_an_unsupported_protocol() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"h2","verb":"handshake","params":{"protocol":99}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["id"], "h2");
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "protocol_mismatch");
        assert!(facade.session_id().is_none());
    }

    #[test]
    fn ping_returns_a_successful_response() {
        let mut facade = Facade::new();
        let out = facade.handle_line(r#"{"id":"p1","verb":"ping"}"#).expect("ping answers");
        let value = parse(&out);
        assert_eq!(value["id"], "p1");
        assert_eq!(value["ok"], true);
        assert_eq!(value["result"]["pong"], true);
        assert!(value.get("error").is_none() || value["error"].is_null());
    }

    #[test]
    fn numeric_ids_are_echoed() {
        let mut facade = Facade::new();
        let out = facade.handle_line(r#"{"id":42,"verb":"ping"}"#).unwrap();
        let value = parse(&out);
        assert_eq!(value["id"], 42);
        assert_eq!(value["ok"], true);
    }

    #[test]
    fn unknown_verb_is_a_failed_response_that_echoes_id() {
        let mut facade = Facade::new();
        let out = facade.handle_line(r#"{"id":"u1","verb":"start_meeting"}"#).unwrap();
        let value = parse(&out);
        assert_eq!(value["id"], "u1");
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "unknown_verb");
    }

    #[test]
    fn malformed_line_is_a_failed_response() {
        let mut facade = Facade::new();
        let out = facade.handle_line("not-json").unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "parse_error");
    }

    #[test]
    fn empty_lines_are_skipped_without_a_reply() {
        let mut facade = Facade::new();
        assert!(facade.handle_line("").is_none());
        assert!(facade.handle_line("   \n").is_none());
    }

    #[test]
    fn serve_answers_sequential_requests_until_eof() {
        let mut facade = Facade::new();
        let input = std::io::Cursor::new(
            "{\"id\":\"1\",\"verb\":\"ping\"}\n{\"id\":\"2\",\"verb\":\"handshake\",\"params\":{\"protocol\":1}}\n",
        );
        let mut output = Vec::new();
        facade.serve(input, &mut output).unwrap();
        let text = String::from_utf8(output).unwrap();
        let lines: Vec<&str> = text.lines().collect();
        assert_eq!(lines.len(), 2, "two request lines, two response lines: {text}");
        let first = parse(lines[0]);
        let second = parse(lines[1]);
        assert_eq!(first["id"], "1");
        assert_eq!(first["ok"], true);
        assert_eq!(first["result"]["pong"], true);
        assert_eq!(second["id"], "2");
        assert_eq!(second["ok"], true);
        assert_eq!(second["result"]["protocol"], PROTOCOL);
        assert!(facade.session_id().is_some());
    }
}
