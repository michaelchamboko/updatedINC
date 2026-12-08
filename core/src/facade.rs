//! Facade: the narrow Sidecar IPC surface the PySide6 UI is written against.
//!
//! One JSON object per line over a byte stream (localhost TCP in T11). Requests
//! carry `id` and `verb`; responses echo `id`; events are typed push messages on
//! the same connection. See ADR 0001 and the rebuild spec.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::io::{BufRead, Read, Write};
use std::net::{TcpListener, TcpStream};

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
    /// Empty lines are skipped. Pure stream loop used by unit tests and as the
    /// non-TCP twin of [`FacadeConn::serve`]; production binds via [`FacadeTcp`].
    pub fn serve(&mut self, mut input: impl BufRead, mut output: impl Write) -> std::io::Result<()> {
        loop {
            if !apply_outcome(self, read_line(&mut input)?, &mut output)? {
                return Ok(());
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

/// Apply one read outcome: write the reply (if any). `false` means peer EOF.
fn apply_outcome(
    facade: &mut Facade,
    outcome: LineOutcome,
    output: &mut impl Write,
) -> std::io::Result<bool> {
    match outcome {
        LineOutcome::Eof => Ok(false),
        LineOutcome::Empty => Ok(true),
        LineOutcome::TooLong => {
            let reply = error_response(
                Value::Null,
                "request_too_large",
                &format!("request exceeds {MAX_LINE_BYTES} bytes"),
            );
            writeln!(output, "{}", serde_json::to_string(&reply)?)?;
            output.flush()?;
            Ok(true)
        }
        LineOutcome::Line(text) => {
            if let Some(line) = facade.handle_line(&text) {
                writeln!(output, "{line}")?;
                output.flush()?;
            }
            Ok(true)
        }
    }
}

/// Outcome of reading one Facade line from a stream.
enum LineOutcome {
    /// Peer closed the connection.
    Eof,
    /// Line exceeded [`MAX_LINE_BYTES`]; rest of the line was skipped.
    TooLong,
    /// One non-empty request line (may still fail JSON parse downstream).
    Line(String),
    /// Blank line: skip, no reply.
    Empty,
}

/// Read one JSON-lines request. Mirrors the MCP stdio loop (line cap, skip rest).
fn read_line(input: &mut impl BufRead) -> std::io::Result<LineOutcome> {
    let mut buf: Vec<u8> = Vec::new();
    let read = Read::take(&mut *input, MAX_LINE_BYTES as u64 + 1).read_until(b'\n', &mut buf)?;
    if read == 0 {
        return Ok(LineOutcome::Eof);
    }
    if buf.len() > MAX_LINE_BYTES && !buf.ends_with(b"\n") {
        loop {
            buf.clear();
            let n = Read::take(&mut *input, MAX_LINE_BYTES as u64).read_until(b'\n', &mut buf)?;
            if n == 0 || buf.ends_with(b"\n") {
                break;
            }
        }
        return Ok(LineOutcome::TooLong);
    }
    let text = String::from_utf8_lossy(&buf);
    if text.trim().is_empty() {
        Ok(LineOutcome::Empty)
    } else {
        Ok(LineOutcome::Line(text.into_owned()))
    }
}

/// True when the error means the peer hung up (not a local bug).
fn is_disconnect(err: &std::io::Error) -> bool {
    matches!(
        err.kind(),
        std::io::ErrorKind::ConnectionReset
            | std::io::ErrorKind::ConnectionAborted
            | std::io::ErrorKind::BrokenPipe
            | std::io::ErrorKind::UnexpectedEof
    )
}

/// Localhost-only TCP listener for the Facade (T11).
pub struct FacadeTcp {
    listener: TcpListener,
}

impl FacadeTcp {
    /// Bind `127.0.0.1` with an ephemeral port (never a public interface).
    pub fn bind_localhost() -> std::io::Result<Self> {
        let listener = TcpListener::bind(("127.0.0.1", 0))?;
        Ok(Self { listener })
    }

    /// Port the parent process should connect to.
    pub fn port(&self) -> u16 {
        self.listener
            .local_addr()
            .map(|addr| addr.port())
            .unwrap_or(0)
    }

    /// Bound address (always `127.0.0.1:<port>`).
    pub fn local_addr(&self) -> std::io::Result<std::net::SocketAddr> {
        self.listener.local_addr()
    }

    /// One stdout line the parent reads after spawn: `{"event":"listening",...}`.
    pub fn listening_line(&self) -> String {
        json!({
            "event": "listening",
            "host": "127.0.0.1",
            "port": self.port(),
        })
        .to_string()
    }

    /// Print [`Self::listening_line`] on stdout (the parent's port handshake).
    pub fn report_port(&self) {
        println!("{}", self.listening_line());
        let _ = std::io::stdout().flush();
    }

    /// Accept one UI connection.
    pub fn accept(&self) -> std::io::Result<FacadeConn> {
        let (stream, peer) = self.listener.accept()?;
        log::info!("Facade connection from {peer}");
        FacadeConn::new(stream)
    }

    /// Serve connections until the process stops. One client at a time.
    /// Transient accept errors are logged and retried so the listener stays up.
    pub fn run(&self) {
        loop {
            match self.accept() {
                Ok(mut conn) => {
                    if let Err(err) = conn.serve() {
                        log::warn!("Facade connection ended: {err}");
                    }
                }
                Err(err) => {
                    log::warn!("Facade accept failed (retrying): {err}");
                    std::thread::sleep(std::time::Duration::from_millis(100));
                }
            }
        }
    }
}

/// One accepted Facade connection: requests in, responses and events out.
pub struct FacadeConn {
    reader: std::io::BufReader<TcpStream>,
    writer: TcpStream,
    facade: Facade,
}

impl FacadeConn {
    fn new(stream: TcpStream) -> std::io::Result<Self> {
        let _ = stream.set_nodelay(true);
        let reader = std::io::BufReader::new(stream.try_clone()?);
        Ok(Self {
            reader,
            writer: stream,
            facade: Facade::new(),
        })
    }

    /// Session id after handshake on this connection, if any.
    pub fn session_id(&self) -> Option<&str> {
        self.facade.session_id()
    }

    /// Answer one request line. `false` when the peer disconnected (EOF).
    /// Never panics; I/O errors are returned to the caller for logging.
    pub fn serve_step(&mut self) -> std::io::Result<bool> {
        let outcome = read_line(&mut self.reader)?;
        apply_outcome(&mut self.facade, outcome, &mut self.writer)
    }

    /// Serve until disconnect. Detects hang-ups, logs them, returns `Ok` — no panic.
    pub fn serve(&mut self) -> std::io::Result<()> {
        loop {
            match self.serve_step() {
                Ok(true) => {}
                Ok(false) => {
                    log::info!("Facade client disconnected");
                    return Ok(());
                }
                Err(err) => {
                    if is_disconnect(&err) {
                        log::info!("Facade client disconnected: {err}");
                        return Ok(());
                    }
                    log::warn!("Facade connection error: {err}");
                    return Ok(());
                }
            }
        }
    }

    /// Push one typed event line on this connection (same JSON-lines channel).
    pub fn push_event(&mut self, event: &Event) -> std::io::Result<()> {
        let line = serde_json::to_string(event)?;
        writeln!(self.writer, "{line}")?;
        self.writer.flush()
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

    // --- T11: localhost TCP server ---

    /// Connect a client to `port` with short read timeouts for tests.
    fn test_client(port: u16) -> (TcpStream, std::io::BufReader<TcpStream>) {
        let stream = TcpStream::connect(("127.0.0.1", port)).expect("connect to FacadeTcp");
        stream
            .set_read_timeout(Some(std::time::Duration::from_secs(2)))
            .unwrap();
        let reader = std::io::BufReader::new(stream.try_clone().unwrap());
        (stream, reader)
    }

    fn read_json_line(reader: &mut std::io::BufReader<TcpStream>) -> Value {
        let mut line = String::new();
        reader.read_line(&mut line).expect("read a line");
        parse(&line)
    }

    #[test]
    fn tcp_server_binds_localhost_only_and_reports_port() {
        let server = FacadeTcp::bind_localhost().expect("bind 127.0.0.1");
        let addr = server.local_addr().expect("local_addr");
        assert!(addr.ip().is_loopback(), "must not bind a public interface: {addr}");
        assert_eq!(addr.ip().to_string(), "127.0.0.1");
        assert_ne!(server.port(), 0, "ephemeral port assigned");

        let reported: Value = parse(&server.listening_line());
        assert_eq!(reported["event"], "listening");
        assert_eq!(reported["host"], "127.0.0.1");
        assert_eq!(reported["port"], server.port());

        // The reported port is the one the parent connects to.
        let (client, reader) = test_client(server.port());
        let conn = server.accept().expect("accept");
        drop(conn);
        drop(client);
        drop(reader);
    }

    #[test]
    fn tcp_connection_serves_sequential_requests_and_pushed_events() {
        let server = FacadeTcp::bind_localhost().unwrap();
        let port = server.port();

        let client = std::thread::spawn(move || {
            let (mut writer, mut reader) = test_client(port);
            writeln!(
                writer,
                "{}",
                r#"{"id":1,"verb":"handshake","params":{"protocol":1,"client":"nexq-ui","client_version":"0.1.0"}}"#
            )
            .unwrap();
            let hs = read_json_line(&mut reader);
            assert_eq!(hs["id"], 1);
            assert_eq!(hs["ok"], true);
            assert!(!hs["result"]["session_id"].as_str().unwrap().is_empty());

            // Server pushes an event on the same connection between requests.
            let evt = read_json_line(&mut reader);
            assert_eq!(evt["event"], "probe");
            assert_eq!(evt["payload"]["n"], 7);

            writeln!(writer, "{}", r#"{"id":2,"verb":"ping"}"#).unwrap();
            let pong = read_json_line(&mut reader);
            assert_eq!(pong["id"], 2);
            assert_eq!(pong["ok"], true);
            assert_eq!(pong["result"]["pong"], true);

            writeln!(writer, "{}", r#"{"id":3,"verb":"ping"}"#).unwrap();
            let again = read_json_line(&mut reader);
            assert_eq!(again["id"], 3);
            assert_eq!(again["ok"], true);
        });

        let mut conn = server.accept().expect("accept");
        assert!(conn.serve_step().expect("handshake step"), "answered handshake");
        assert!(conn.session_id().is_some(), "session id after handshake");
        conn.push_event(&Event {
            event: "probe".into(),
            payload: json!({ "n": 7 }),
        })
        .expect("push event");
        assert!(conn.serve_step().expect("ping 1"), "answered ping 1");
        assert!(conn.serve_step().expect("ping 2"), "answered ping 2");
        // Client drops; next read is EOF.
        assert!(!conn.serve_step().expect("eof is not an error"), "disconnect is EOF");
        // serve() must log and return Ok, not panic.
        conn.serve().expect("serve after disconnect does not panic");

        client.join().expect("client thread");
    }

    #[test]
    fn tcp_disconnect_is_detected_without_panicking() {
        let server = FacadeTcp::bind_localhost().unwrap();
        let port = server.port();

        let client = std::thread::spawn(move || {
            let (mut writer, mut reader) = test_client(port);
            writeln!(writer, "{}", r#"{"id":1,"verb":"ping"}"#).unwrap();
            let pong = read_json_line(&mut reader);
            assert_eq!(pong["ok"], true);
            // Hang up mid-conversation.
            drop(writer);
            drop(reader);
        });

        let mut conn = server.accept().expect("accept");
        assert!(conn.serve_step().expect("first request"));
        // Peer is gone: serve_step reports EOF, serve logs and returns Ok.
        assert!(!conn.serve_step().expect("eof"));
        conn.serve().expect("no panic on disconnect");
        client.join().expect("client thread");
    }

    #[test]
    fn tcp_write_after_client_drop_does_not_panic() {
        let server = FacadeTcp::bind_localhost().unwrap();
        let port = server.port();

        let client = std::thread::spawn(move || {
            let (writer, reader) = test_client(port);
            drop(writer);
            drop(reader);
        });

        let mut conn = server.accept().expect("accept");
        // Client already gone: push may fail, must not panic.
        let _ = conn.push_event(&Event {
            event: "late".into(),
            payload: Value::Null,
        });
        conn.serve().expect("serve returns after failed push");
        client.join().expect("client thread");
    }

    // --- T13: golden Facade contracts (contracts/fixtures/facade_*.json) ---

    const REQUEST_GOLDENS: &[&str] = &[
        "facade_request_handshake",
        "facade_request_ping",
        "facade_request_start_meeting",
        "facade_request_stop_meeting",
        "facade_request_meeting_status",
        "facade_request_ask",
        "facade_request_set_mute",
    ];

    const RESPONSE_GOLDENS: &[&str] = &[
        "facade_response_handshake",
        "facade_response_ping",
        "facade_response_start_meeting",
        "facade_response_stop_meeting",
        "facade_response_meeting_status_idle",
        "facade_response_meeting_status_active",
        "facade_response_ask",
        "facade_response_set_mute",
        "facade_response_error_unknown_verb",
        "facade_response_error_protocol_mismatch",
    ];

    const EVENT_GOLDENS: &[&str] = &[
        "facade_event_listening",
        "facade_event_audio_capture_status",
        "facade_event_them_source_status",
        "facade_event_transcript_update",
        "facade_event_transcript_final",
        "facade_event_stt_connection_status",
        "facade_event_answer_token",
        "facade_event_answer_end",
        "facade_event_answer_end_error",
    ];

    #[test]
    fn golden_request_envelope_round_trips() {
        for name in REQUEST_GOLDENS {
            let golden = crate::contract::read(name);
            let req: Request = serde_json::from_value(golden.clone())
                .unwrap_or_else(|e| panic!("{name}: does not fit Request: {e}"));
            let back = serde_json::to_value(&req).unwrap();
            assert_eq!(back, golden, "contract `{name}`: Request re-serialisation drifted");
        }
    }

    #[test]
    fn golden_response_envelope_round_trips() {
        for name in RESPONSE_GOLDENS {
            let golden = crate::contract::read(name);
            let resp: Response = serde_json::from_value(golden.clone())
                .unwrap_or_else(|e| panic!("{name}: does not fit Response: {e}"));
            let back = serde_json::to_value(&resp).unwrap();
            assert_eq!(back, golden, "contract `{name}`: Response re-serialisation drifted");
        }
    }

    #[test]
    fn golden_event_envelope_round_trips() {
        for name in EVENT_GOLDENS {
            let golden = crate::contract::read(name);
            let event: Event = serde_json::from_value(golden.clone())
                .unwrap_or_else(|e| panic!("{name}: does not fit Event: {e}"));
            let back = serde_json::to_value(&event).unwrap();
            assert_eq!(back, golden, "contract `{name}`: Event re-serialisation drifted");
        }
    }

    #[test]
    fn golden_handshake_response_matches_handle_line() {
        let golden = crate::contract::read("facade_response_handshake");
        let mut facade = Facade::new();
        let req = crate::contract::read("facade_request_handshake");
        let out = facade
            .handle_line(&serde_json::to_string(&req).unwrap())
            .expect("handshake answers");
        let mut value = parse(&out);
        // session_id is a fresh UUID and server_version tracks the crate: pin the shape, not the values.
        value["result"]["session_id"] = golden["result"]["session_id"].clone();
        value["result"]["server_version"] = golden["result"]["server_version"].clone();
        assert_eq!(value, golden, "handshake response drifted from facade_response_handshake.json");
    }

    #[test]
    fn golden_ping_response_matches_handle_line() {
        let golden = crate::contract::read("facade_response_ping");
        let mut facade = Facade::new();
        let req = crate::contract::read("facade_request_ping");
        let out = facade
            .handle_line(&serde_json::to_string(&req).unwrap())
            .expect("ping answers");
        assert_eq!(parse(&out), golden, "ping response drifted from facade_response_ping.json");
    }

    #[test]
    fn golden_unknown_verb_error_matches_handle_line() {
        let golden = crate::contract::read("facade_response_error_unknown_verb");
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"u1","verb":"start_meeting"}"#)
            .unwrap();
        assert_eq!(parse(&out), golden, "unknown_verb drifted from its golden");
    }

    #[test]
    fn golden_protocol_mismatch_matches_handle_line() {
        let golden = crate::contract::read("facade_response_error_protocol_mismatch");
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"h2","verb":"handshake","params":{"protocol":99}}"#)
            .unwrap();
        assert_eq!(parse(&out), golden, "protocol_mismatch drifted from its golden");
    }

    #[test]
    fn every_alpha1_golden_exists() {
        for name in REQUEST_GOLDENS.iter().chain(RESPONSE_GOLDENS).chain(EVENT_GOLDENS) {
            let path = crate::contract::fixtures_dir().join(format!("{name}.json"));
            assert!(path.exists(), "missing golden {}", path.display());
        }
    }

    #[test]
    fn every_facade_golden_is_listed() {
        let listed: std::collections::HashSet<&str> = REQUEST_GOLDENS
            .iter()
            .chain(RESPONSE_GOLDENS)
            .chain(EVENT_GOLDENS)
            .copied()
            .collect();
        for entry in std::fs::read_dir(crate::contract::fixtures_dir()).unwrap().flatten() {
            let path = entry.path();
            let Some(stem) = path.file_stem().and_then(|s| s.to_str()) else {
                continue;
            };
            if stem.starts_with("facade_") {
                assert!(
                    listed.contains(stem),
                    "golden {stem}.json is not in REQUEST/RESPONSE/EVENT_GOLDENS"
                );
            }
        }
    }
}
