//! Facade: the narrow Sidecar IPC surface the PySide6 UI is written against.
//!
//! One JSON object per line over a byte stream (localhost TCP in T11). Requests
//! carry `id` and `verb`; responses echo `id`; events are typed push messages on
//! the same connection. See ADR 0001 and the rebuild spec.

use crate::audio::capture_supervisor::{CaptureSide, CaptureState, CaptureStatus};
use crate::audio::per_app::ThemSourceStatus;
use crate::context::{ContextManager, NOTE_TYPE};
use crate::db::{DatabaseManager, meetings};
use crate::events::{Emit, EventEmit};
use crate::llm::{create_provider, LLMRouter, ProviderConfig};
use crate::live_runtime::cheapest::{cheapest, CheapestInput};
use crate::sources::config::PersonalSourcesConfig;
use crate::stt::provider::TranscriptResult;
use crate::stt::{emit_segment, TranscriptSegmentPayload};
use crate::state::{AnswerSession, AnswerSource, AnswerStatus, MeetingSession, MeetingStatus};
use crate::user_error::UserError;
use crate::workspace::{documents, purge, store};
use crate::workspace::library::{self, LibrarySnapshot};
use crate::workspace::sources_seed;
use crate::workspace::types::{CreateWorkspaceInput, DeleteMode, ItemKind, WorkspacePatch};
use crate::import::{decode, ImportParams, ProviderChoice};
use crate::jobs::{self, JobKind};
use crate::workspace_chat::hub::{ChatHub, Wake};
use crate::workspace_chat::ops;
use crate::workspace_chat::store as chat_store;
use crate::workspace_chat::runtime;
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::io::{BufRead, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::Path;
use std::sync::{Arc, Mutex, MutexGuard, RwLock};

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

/// Events queued during dispatch; flushed on the connection after the response.
#[derive(Debug, Default, Clone)]
pub struct PendingEvents(Arc<Mutex<Vec<Event>>>);

impl EventEmit for PendingEvents {
    fn emit_value(&self, event: &str, payload: Value) {
        self.0.lock().unwrap().push(Event { event: event.to_string(), payload });
    }
}

impl PendingEvents {
    /// Drain the queued events (in emission order).
    pub fn take(&self) -> Vec<Event> {
        std::mem::take(&mut *self.0.lock().unwrap())
    }
}

/// What one capture side did when the meeting started.
#[derive(Debug, Clone)]
pub struct SideOutcome {
    pub device: String,
    /// True when the side is capturing.
    pub ok: bool,
    /// Why it isn't, when `ok` is false.
    pub message: String,
}

impl SideOutcome {
    pub fn ready(device: &str) -> Self {
        Self { device: device.into(), ok: true, message: String::new() }
    }

    pub fn failed(device: &str, message: &str) -> Self {
        Self { device: device.into(), ok: false, message: message.into() }
    }
}

/// Speaker side of a transcript segment — the golden `speaker` values
/// (contracts/fixtures/facade_event_transcript_*.json). Shared by You (T18)
/// and Them (T19) at the [`Facade::push_segment`] seam.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SpeakerSide {
    You,
    Them,
}

impl SpeakerSide {
    /// The golden wire value.
    pub fn as_str(self) -> &'static str {
        match self {
            SpeakerSide::You => "You",
            SpeakerSide::Them => "Them",
        }
    }
}

/// Capture readiness across `start_meeting` / `stop_meeting`.
///
/// Emits `audio_capture_status` for each side at every transition and
/// `them_source_status` for Them-source mode and failures, through the
/// [`EventEmit`] bus — the same path the Tauri app used.
#[derive(Debug, Clone)]
pub struct CaptureMachine {
    you: CaptureState,
    them: CaptureState,
    you_device: String,
    them_device: String,
    them_source: Option<ThemSourceStatus>,
}

impl Default for CaptureMachine {
    fn default() -> Self {
        Self::new()
    }
}

impl CaptureMachine {
    pub fn new() -> Self {
        Self {
            you: CaptureState::Stopped,
            them: CaptureState::Stopped,
            you_device: String::new(),
            them_device: String::new(),
            them_source: None,
        }
    }

    /// The live capture state per side.
    pub fn state(&self) -> (CaptureState, CaptureState) {
        (self.you, self.them)
    }

    /// The latest Them-source status, if any.
    pub fn them_source_status(&self) -> Option<&ThemSourceStatus> {
        self.them_source.as_ref()
    }

    /// Report capture starting, then its outcome per side.
    pub fn start(&mut self, events: &dyn EventEmit, you: SideOutcome, them: SideOutcome) {
        self.emit(events, CaptureSide::You, CaptureState::Starting, &you.device, "");
        self.emit(events, CaptureSide::Them, CaptureState::Starting, &them.device, "");

        self.you_device = you.device;
        self.them_device = them.device;
        self.you = if you.ok { CaptureState::Ready } else { CaptureState::Failed };
        self.them = if them.ok { CaptureState::Ready } else { CaptureState::Failed };

        let you_msg = if you.ok { "" } else { you.message.as_str() };
        let them_msg = if them.ok { "" } else { them.message.as_str() };
        self.emit(events, CaptureSide::You, self.you, &self.you_device, you_msg);
        self.emit(events, CaptureSide::Them, self.them, &self.them_device, them_msg);
    }

    /// Report capture stopped.
    pub fn stop(&mut self, events: &dyn EventEmit) {
        self.you = CaptureState::Stopped;
        self.them = CaptureState::Stopped;
        self.emit(events, CaptureSide::You, CaptureState::Stopped, &self.you_device, "");
        self.emit(events, CaptureSide::Them, CaptureState::Stopped, &self.them_device, "");
    }

    /// Report a Them-source status change (mode, app state, or failure).
    pub fn report_them_source(&mut self, events: &dyn EventEmit, status: ThemSourceStatus) {
        self.them_source = Some(status.clone());
        events.emit("them_source_status", &status);
    }

    fn emit(&self, events: &dyn EventEmit, side: CaptureSide, state: CaptureState, device: &str, message: &str) {
        events.emit(
            "audio_capture_status",
            CaptureStatus {
                side,
                state,
                device: device.to_string(),
                message: message.to_string(),
                code: String::new(),
                params: serde_json::Map::new(),
            },
        );
    }
}

/// STT provider connection state at the Facade seam (the golden `state` values
/// of `stt_connection_status`). Live provider wiring lands in T23; until then
/// this is the CaptureMachine-style stand-in the status indicators read.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum SttState {
    Connecting,
    Connected,
    Disconnected,
    Error,
    Paused,
}

/// STT connection health per side.
///
/// Emits `stt_connection_status` at every transition through the
/// [`EventEmit`] bus, so a disconnect is an event — never a silent log.
/// Sides stay independent: one stream's failure never poisons the other.
#[derive(Debug, Clone)]
pub struct SttStatusMachine {
    you: SttState,
    them: SttState,
    you_provider: String,
    them_provider: String,
}

impl Default for SttStatusMachine {
    fn default() -> Self {
        Self::new()
    }
}

impl SttStatusMachine {
    pub fn new() -> Self {
        Self {
            you: SttState::Disconnected,
            them: SttState::Disconnected,
            you_provider: String::new(),
            them_provider: String::new(),
        }
    }

    /// The live connection state per side.
    pub fn state(&self) -> (SttState, SttState) {
        (self.you, self.them)
    }

    /// Report both sides connected at meeting start (provider names until T23
    /// are empty; live pipelines overwrite them as they come up).
    pub fn start(&mut self, events: &dyn EventEmit) {
        self.you = SttState::Connected;
        self.them = SttState::Connected;
        self.emit(events, CaptureSide::You, SttState::Connected, &self.you_provider, "");
        self.emit(events, CaptureSide::Them, SttState::Connected, &self.them_provider, "");
    }

    /// Report both sides disconnected at meeting stop.
    pub fn stop(&mut self, events: &dyn EventEmit) {
        self.you = SttState::Disconnected;
        self.them = SttState::Disconnected;
        self.emit(events, CaptureSide::You, SttState::Disconnected, &self.you_provider, "");
        self.emit(events, CaptureSide::Them, SttState::Disconnected, &self.them_provider, "");
    }

    /// Report one side's connection state (a disconnect, an error, a recovery).
    /// Failures must land here as events, not logs.
    pub fn report(
        &mut self,
        events: &dyn EventEmit,
        side: CaptureSide,
        state: SttState,
        provider: &str,
        message: &str,
    ) {
        match side {
            CaptureSide::You => {
                self.you = state;
                self.you_provider = provider.to_string();
            }
            CaptureSide::Them => {
                self.them = state;
                self.them_provider = provider.to_string();
            }
        }
        self.emit(events, side, state, provider, message);
    }

    fn emit(
        &self,
        events: &dyn EventEmit,
        side: CaptureSide,
        state: SttState,
        provider: &str,
        message: &str,
    ) {
        events.emit(
            "stt_connection_status",
            json!({
                "side": side,
                "provider": provider,
                "state": state,
                "message": message,
            }),
        );
    }
}

/// The request shape every answer provider receives. Built once in `ask` from
/// the validated params and passed unchanged to whichever provider the routing
/// point selects — the stub and a configured model see identical fields via the
/// same construction path (T23 AC 2).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AnswerRequest {
    pub question: String,
    pub meeting_id: Option<String>,
    pub workspace_id: Option<String>,
}

impl AnswerRequest {
    pub fn new(
        question: impl Into<String>,
        meeting_id: Option<String>,
        workspace_id: Option<String>,
    ) -> Self {
        Self {
            question: question.into(),
            meeting_id,
            workspace_id,
        }
    }
}

/// How an answer session gets its text: the provider routing point (T23).
/// `ask` builds one [`AnswerRequest`] and the selected provider answers it.
/// `Err` is a structured failure the stream turns into `answer_end.error`
/// — never a dropped request.
pub trait AnswerProvider: std::fmt::Debug + Send + Sync {
    fn answer(&self, request: &AnswerRequest) -> Result<String, String>;
}

/// Deterministic stub: answers without cloud credentials or network. Selected
/// by default when no provider is configured (T23 AC 1). Set `fail_with` to
/// exercise the provider-failure path in tests.
#[derive(Debug, Clone, Default)]
pub struct StubAnswerProvider {
    pub fail_with: Option<String>,
}

impl AnswerProvider for StubAnswerProvider {
    fn answer(&self, request: &AnswerRequest) -> Result<String, String> {
        if let Some(message) = &self.fail_with {
            return Err(message.clone());
        }
        Ok(format!("Stub answer: {}", request.question))
    }
}

/// The model call behind a configured provider: takes the [`AnswerRequest`],
/// returns the answer or a structured failure.
pub type AnswerModelCall = Box<dyn Fn(&AnswerRequest) -> Result<String, String> + Send + Sync>;

/// The configured-model path (T23 AC 2): routes an [`AnswerRequest`] to the
/// configured model's call. `respond` is that call — production wires the real
/// `crate::llm` provider bridge here; tests inject a fake so the request shape
/// can be proven identical to the stub's without credentials or network.
pub struct ConfiguredAnswerProvider {
    /// The configured model id (informational).
    pub model: String,
    /// The model call. Receives the exact [`AnswerRequest`] the stub would.
    pub respond: AnswerModelCall,
}

impl ConfiguredAnswerProvider {
    pub fn new(
        model: impl Into<String>,
        respond: impl Fn(&AnswerRequest) -> Result<String, String> + Send + Sync + 'static,
    ) -> Self {
        Self {
            model: model.into(),
            respond: Box::new(respond),
        }
    }
}

impl std::fmt::Debug for ConfiguredAnswerProvider {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ConfiguredAnswerProvider")
            .field("model", &self.model)
            .finish()
    }
}

impl AnswerProvider for ConfiguredAnswerProvider {
    fn answer(&self, request: &AnswerRequest) -> Result<String, String> {
        (self.respond)(request)
    }
}

/// The provider routing point (T23). No configured model →
/// [`StubAnswerProvider`] (tests answer with no network). A configured model →
/// its [`ConfiguredAnswerProvider`]. Both receive the same [`AnswerRequest`].
pub fn select_answer_provider(
    configured: Option<ConfiguredAnswerProvider>,
) -> Arc<dyn AnswerProvider> {
    match configured {
        Some(provider) => Arc::new(provider),
        None => Arc::new(StubAnswerProvider::default()),
    }
}

/// One Facade connection's state (session identity after handshake, Meeting session).
#[derive(Clone)]
pub struct Facade {
    session_id: Option<String>,
    server_version: String,
    /// The Meeting session record: active between `start_meeting` and `stop_meeting`.
    meeting: Option<MeetingSession>,
    /// Database the workspace verbs read and write. `None` until the Sidecar
    /// opened one (run_headless); without it workspace verbs report unavailable.
    db: Option<Arc<Mutex<DatabaseManager>>>,
    /// Saved sources (folders and servers) the library lists and the indexer uses.
    personal_sources: Option<Arc<RwLock<PersonalSourcesConfig>>>,
    /// The context library: loaded documents and notes.
    context: Option<Arc<Mutex<ContextManager>>>,
    /// The chat hub: index progress and wake-ups for index verbs.
    hub: Option<Arc<ChatHub>>,
    /// Whether a Meeting is active (decides `indexing` vs `paused`).
    meeting_active: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    /// Events queued during dispatch (flushed after the response line).
    events: PendingEvents,
    /// Capture readiness at the meeting seam.
    capture: CaptureMachine,
    /// STT connection health per side.
    stt: SttStatusMachine,
    /// Per-stream mute: a muted side stops emitting transcript segments.
    you_muted: bool,
    them_muted: bool,
    /// Counter for generated segment ids (`seg-1`, `seg-2`, ...).
    segment_counter: u64,
    /// Answer sessions created by `ask` (T22 streams from these).
    answers: Vec<AnswerSession>,
    /// Counter for generated answer ids (`ans-1`, `ans-2`, ...).
    answer_counter: u64,
    /// Provider seam: the selected [`AnswerProvider`] — stub by default, a
    /// configured model through the same request shape (T23 routing).
    answer_provider: Arc<dyn AnswerProvider>,
    /// The provider the user configured in settings (local or cloud). The
    /// config is validated on save, but the API key / auth value never
    /// reaches the log.
    provider_config: Option<ProviderConfig>,
    /// The active LLM router, used to resolve "Automatic" model selection.
    /// `None` when the Sidecar runs headless without an LLM router attached.
    llm: Option<Arc<Mutex<LLMRouter>>>,
    shutdown_requested: bool,
}

impl std::fmt::Debug for Facade {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Facade")
            .field("session_id", &self.session_id)
            .field("server_version", &self.server_version)
            .field("meeting", &self.meeting)
            .field("db", &self.db.is_some())
            .field("events", &self.events)
            .field("capture", &self.capture)
            .field("stt", &self.stt)
            .field("you_muted", &self.you_muted)
            .field("them_muted", &self.them_muted)
            .field("segment_counter", &self.segment_counter)
            .field("answers", &self.answers)
            .field("answer_counter", &self.answer_counter)
            .field("answer_provider", &self.answer_provider)
            .field("provider_config", &self.provider_config.is_some())
            .field("shutdown_requested", &self.shutdown_requested)
            .finish()
    }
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
            meeting: None,
            db: None,
            personal_sources: None,
            context: None,
            hub: None,
            meeting_active: None,
            events: PendingEvents::default(),
            capture: CaptureMachine::new(),
            stt: SttStatusMachine::new(),
            you_muted: false,
            them_muted: false,
            segment_counter: 0,
            answers: Vec::new(),
            answer_counter: 0,
            answer_provider: select_answer_provider(None),
            provider_config: None,
            llm: None,
            shutdown_requested: false,
        }
    }

    /// Session id after a successful handshake, if any.
    pub fn session_id(&self) -> Option<&str> {
        self.session_id.as_deref()
    }

    pub fn shutdown_requested(&self) -> bool {
        self.shutdown_requested
    }

    /// Drain the events queued during the last dispatch.
    pub fn take_events(&self) -> Vec<Event> {
        self.events.take()
    }

    /// The capture readiness machine (test inspection).
    pub fn capture(&self) -> &CaptureMachine {
        &self.capture
    }

    /// The STT connection health machine (test inspection).
    pub fn stt(&self) -> &SttStatusMachine {
        &self.stt
    }

    /// Whether a side is muted (test inspection).
    pub fn is_muted(&self, speaker: SpeakerSide) -> bool {
        match speaker {
            SpeakerSide::You => self.you_muted,
            SpeakerSide::Them => self.them_muted,
        }
    }

    /// Report one side's STT connection state as a `stt_connection_status`
    /// event (live pipelines and tests use the same seam). Failures land here
    /// as events, never as silent logs.
    pub fn report_stt_status(
        &mut self,
        side: CaptureSide,
        state: SttState,
        provider: &str,
        message: &str,
    ) {
        self.stt.report(&self.events, side, state, provider, message);
    }

    /// The Meeting session record, if any (kept after stop for inspection).
    pub fn meeting(&self) -> Option<&MeetingSession> {
        self.meeting.as_ref()
    }

    /// Answer sessions created by `ask`, in creation order (T22 seam).
    pub fn answers(&self) -> &[AnswerSession] {
        &self.answers
    }

    /// Replace the answer provider (the explicit test seam). Tests inject a
    /// failing stub or a configured provider double here.
    pub fn set_answer_provider(&mut self, provider: impl AnswerProvider + 'static) {
        self.answer_provider = Arc::new(provider);
    }

    /// Every provider the Sidecar can answer with: local ones (ollama,
    /// lm_studio, the logged-in CLIs) and cloud ones (OpenAI, Anthropic,
    /// Groq, Gemini, OpenRouter, Custom). Cloud providers require an API key;
    /// local ones do not. The UI lists these so the user selects a provider
    /// per use.
    fn get_providers(&self, id: Value) -> Response {
        let providers = LLMRouter::get_all_providers()
            .into_iter()
            .map(|p| {
                json!({
                    "type": p.provider_type,
                    "name": p.name,
                    "requires_api_key": p.requires_api_key,
                    "is_local": p.is_local,
                })
            })
            .collect::<Vec<Value>>();
        Response {
            id,
            ok: true,
            result: Some(json!({ "providers": providers })),
            error: None,
        }
    }

    /// Store the provider configuration from settings. The config is
    /// validated by building a provider from it, but the raw config (API key,
    /// auth value) is never written to the log.
    fn set_provider(&mut self, id: Value, params: &Value) -> Response {
        let config: ProviderConfig = match serde_json::from_value(params.clone()) {
            Ok(config) => config,
            Err(err) => {
                return error_response(id, "bad_request", &format!("invalid provider config: {err}"))
            }
        };
        match create_provider(&config) {
            Ok(_) => {
                self.provider_config = Some(config);
                Response {
                    id,
                    ok: true,
                    result: Some(json!({})),
                    error: None,
                }
            }
            Err(err) => error_response(id, "providerSetupFailed", &err),
        }
    }

    /// Test a provider configuration and report explicit pass/fail feedback.
    /// A temporary provider is built from the config so the stored selection
    /// is never disturbed; the API key never reaches the log.
    fn test_connection(&self, id: Value, params: &Value) -> Response {
        let config: ProviderConfig = match serde_json::from_value(params.clone()) {
            Ok(config) => config,
            Err(err) => {
                return error_response(id, "bad_request", &format!("invalid provider config: {err}"))
            }
        };
        match create_provider(&config) {
            Ok(_provider) => Response {
                id,
                ok: true,
                result: Some(json!({ "ok": true, "message": "Connection test succeeded." })),
                error: None,
            },
            Err(err) => Response {
                id,
                ok: true,
                result: Some(json!({ "ok": false, "message": err })),
                error: None,
            },
        }
    }

    /// What "Automatic" means for a provider: the cheapest good-enough model
    /// (see `crate::live_runtime::cheapest`). When `provider` is omitted, the
    /// router's active provider is used. Falls back to the active model when
    /// the provider's model list is not yet known, and reports `null` when no
    /// usable automatic choice exists (e.g. a model-required provider with no
    /// model chosen yet).
    fn get_automatic_model(&self, id: Value, params: &Value) -> Response {
        let provider = params
            .get("provider")
            .and_then(Value::as_str)
            .map(str::to_string);
        let Some(router) = self.llm.as_ref().and_then(|r| r.lock().ok()) else {
            return Response { id, ok: true, result: None, error: None };
        };
        let active_provider = router.active_provider_type().map(|p| p.as_str().to_string());
        let provider = provider.or(active_provider).unwrap_or_default();
        let active_model = router.active_model().to_string();
        let choice = cheapest(&CheapestInput {
            provider: &provider,
            active_model: &active_model,
            available: &[],
            cli_fast: None,
            priced: &[],
        });
        let result = (!provider.is_empty() && choice.usable()).then(|| {
            json!({
                "provider": choice.provider,
                "model": choice.model,
                "effort": choice.effort,
                "label": choice.label,
            })
        });
        Response {
            id,
            ok: true,
            result,
            error: None,
        }
    }

    /// `start_import`: queue a recording to be imported as a past meeting. The
    /// meeting appears in the list once the job is done; a bad file or a wrong
    /// date is reported for that file right away.
    fn start_import(&mut self, id: Value, params: &Value) -> Response {
        let path = match params.get("path").and_then(Value::as_str).filter(|s| !s.is_empty()) {
            Some(p) => p.to_string(),
            None => return error_response(id, "bad_request", "missing path"),
        };
        match media_file(&path) {
            Ok(_) => {}
            Err(e) => return error_response(id, &e.code, &e.message),
        }
        let start = match params.get("start_time").and_then(Value::as_str) {
            Some(s) if !s.is_empty() => match DateTime::parse_from_rfc3339(s) {
                Ok(t) => t.with_timezone(&Utc).to_rfc3339(),
                Err(_) => return error_response(id, "import.badDate", "when it was recorded could not be read"),
            },
            Some(_) | None => return error_response(id, "bad_request", "missing start_time"),
        };
        let language = match params.get("language").and_then(Value::as_str) {
            Some(s) if !s.trim().is_empty() => s.trim().to_string(),
            _ => return error_response(id, "import.pickLanguage", "pick a language for the recording"),
        };
        let title = params
            .get("title")
            .and_then(Value::as_str)
            .map(|t| t.trim().to_string())
            .filter(|t| !t.is_empty());
        let workspace_id = params
            .get("workspace_id")
            .and_then(Value::as_str)
            .filter(|w| !w.is_empty())
            .map(str::to_string);
        let provider = match params.get("provider").and_then(Value::as_str) {
            Some(p) if !p.is_empty() => p.to_string(),
            Some(_) | None => return error_response(id, "bad_request", "missing provider"),
        };
        let model = params.get("model").and_then(Value::as_str).map(str::to_string);
        let import_params = ImportParams {
            source_path: path,
            title,
            start_time: start,
            duration_ms: None,
            workspace_id,
            language,
            provider: ProviderChoice { id: provider.clone(), model },
        };
        let value = match serde_json::to_value(&import_params) {
            Ok(v) => v,
            Err(e) => return error_response(id, "internal", &format!("import settings could not be read: {e}")),
        };
        let Some(runner) = jobs::runner::global() else {
            return error_response(id, "import.unavailable", "the import pipeline is not ready");
        };
        let job = match runner.engine().enqueue(JobKind::Import, Some(&provider), &value) {
            Ok(j) => j,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        runner.wake();
        Response {
            id,
            ok: true,
            result: Some(serde_json::to_value(runner.engine().view(&job)).expect("job view serialises")),
            error: None,
        }
    }

    /// `probe_media_file`: what the dialog shows about a file before it is added.
    fn probe_media_file(&mut self, id: Value, params: &Value) -> Response {
        let path = match params.get("path").and_then(Value::as_str) {
            Some(p) => p,
            None => return error_response(id, "bad_request", "missing path"),
        };
        let file = match media_file(path) {
            Ok(f) => f,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        match decode::probe(file).map_err(UserError::from) {
            Ok(info) => Response {
                id,
                ok: true,
                result: Some(serde_json::to_value(&info).expect("media info serialises")),
                error: None,
            },
            Err(e) => error_response(id, "import.cannotReadFile", &e.message),
        }
    }

    /// `export_meeting`: write the transcript and the notes of a meeting into
    /// the export folder the backend keeps, as `<safe title>.<extension>`.
    /// Only a meeting filed in `workspace_id` is exported, and an existing
    /// file is never overwritten (" (2)", " (3)"). Returns { path }.
    fn export_meeting(&mut self, id: Value, params: &Value) -> Response {
        let meeting_id = match params
            .get("meeting_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            Some(meeting_id) => meeting_id.to_string(),
            None => return error_response(id, "bad_request", "missing meeting_id"),
        };
        let workspace_id = match params
            .get("workspace_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            Some(workspace_id) => workspace_id.to_string(),
            None => return error_response(id, "bad_request", "missing workspace_id"),
        };
        let extension = match params.get("extension").and_then(Value::as_str) {
            Some(ext) if !ext.trim().is_empty() => ext.trim().to_lowercase(),
            _ => "md".to_string(),
        };
        let Some(db) = &self.db else {
            return error_response(id, "database.notReady", "the meetings file is not open");
        };
        let db = match db.lock() {
            Ok(db) => db,
            Err(_) => return error_response(id, "workspace.unavailable", "the meetings file is locked"),
        };
        let folder = match crate::export_file::load_folder(&crate::export_file::CredentialFolderStore) {
            Ok(folder) => folder,
            Err(e) => return error_response(id, "export.noFolder", &e),
        };
        let protected = crate::export_file::protected_folders(&[crate::app_paths::data_dir()]);
        match crate::export_meeting::export_meeting(
            db.connection(),
            &folder,
            &protected,
            &meeting_id,
            &workspace_id,
            &extension,
        ) {
            Ok(path) => Response {
                id,
                ok: true,
                result: Some(json!({ "path": path.to_string_lossy() })),
                error: None,
            },
            Err(e) => error_response(id, &e.code, &e.message),
        }
    }

    /// The database for workspace verbs; `unavailable` when the Sidecar did
    /// not open one. The guard is held for the whole call so a
    /// read-modify-write stays in one transaction.
    fn db_lock(&self) -> Result<MutexGuard<'_, DatabaseManager>, UserError> {
        let db = self.db.as_ref().ok_or_else(|| UserError::new("workspace.unavailable"))?;
        db.lock().map_err(|_| UserError::new("workspace.unavailable"))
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
            "shutdown" => {
                self.shutdown_requested = true;
                Response {
                    id,
                    ok: true,
                    result: Some(json!({ "stopping": true })),
                    error: None,
                }
            }
            "start_meeting" => self.start_meeting(id, &params),
            "stop_meeting" => self.stop_meeting(id, &params),
            "meeting_status" => self.meeting_status(id),
            "set_mute" => self.set_mute(id, &params),
            "ask" => self.ask(id, &params),
            "cancel_answer" => self.cancel_answer_verb(id, &params),
            "workspaces" => self.workspaces(id, &params),
            "create_workspace" => self.create_workspace(id, &params),
            "update_workspace" => self.update_workspace(id, &params),
            "archive_workspace" => self.archive_workspace(id, &params),
            "delete_workspace" => self.delete_workspace(id, &params),
            "list_library" => self.list_library(id, &params),
            "add_workspace_item" => self.add_workspace_item(id, &params),
            "remove_workspace_item" => self.remove_workspace_item(id, &params),
            "get_index_status" => self.get_index_status(id, &params),
            "rescan_workspace" => self.rescan_workspace(id, &params),
            "search" => self.search(id, &params),
            "add_workspace_text" => self.add_workspace_text(id, &params),
            "update_workspace_note" => self.update_workspace_note(id, &params),
            "get_workspace_note" => self.get_workspace_note(id, &params),
            "get_providers" => self.get_providers(id),
            "set_provider" => self.set_provider(id, &params),
            "test_connection" => self.test_connection(id, &params),
            "get_automatic_model" => self.get_automatic_model(id, &params),
            "start_import" => self.start_import(id, &params),
            "probe_media_file" => self.probe_media_file(id, &params),
            "export_meeting" => self.export_meeting(id, &params),
            "list_chats" => self.list_chats(id, &params),
            "list_meetings" => self.list_meetings(id, &params),
            "create_chat" => self.create_chat(id, &params),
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

    /// `start_meeting`: create a Meeting session record (id + workspace binding slot)
    /// and start capture. A second start while one is active fails with `meeting_already_active`.
    fn start_meeting(&mut self, id: Value, params: &Value) -> Response {
        if let Some(active) = self.meeting.as_ref().filter(|m| m.status == MeetingStatus::Active) {
            return error_response(
                id,
                "meeting_already_active",
                &format!("meeting {} is already active", active.id),
            );
        }
        let title = params
            .get("title")
            .and_then(Value::as_str)
            .map(str::to_string)
            .unwrap_or_else(|| {
                format!(
                    "Meeting {}",
                    chrono::Utc::now().format("%Y-%m-%d %H:%M")
                )
            });
        let workspace_id = params
            .get("workspace_id")
            .and_then(Value::as_str)
            .map(str::to_string);
        let meeting_id = uuid::Uuid::new_v4().to_string();
        let start_time = now_rfc3339();
        let session = MeetingSession::start(meeting_id.clone(), title.clone(), workspace_id.clone(), start_time.clone());
        self.meeting = Some(session);
        // Capture start seam: readiness for You (mic) and Them (system audio),
        // and the Them-source mode, as typed events.
        self.capture.start(
            &self.events,
            SideOutcome::ready("Default Microphone"),
            SideOutcome::ready("System Audio"),
        );
        self.capture
            .report_them_source(&self.events, ThemSourceStatus::all("all", None));
        // STT health at the meeting seam: both sides connected (T23 wires real providers).
        self.stt.start(&self.events);
        Response {
            id,
            ok: true,
            result: Some(json!({
                "meeting_id": meeting_id,
                "start_time": start_time,
                "title": title,
                "workspace_id": workspace_id,
            })),
            error: None,
        }
    }

    /// `stop_meeting`: stop capture and finalize the session record with an end time.
    fn stop_meeting(&mut self, id: Value, params: &Value) -> Response {
        let asked = params.get("meeting_id").and_then(Value::as_str);
        let Some(session) = self.meeting.as_mut() else {
            return error_response(id, "no_active_meeting", "no meeting is active");
        };
        if session.status != MeetingStatus::Active {
            return error_response(id, "no_active_meeting", "no meeting is active");
        }
        if let Some(asked) = asked {
            if asked != session.id {
                return error_response(
                    id,
                    "meeting_not_found",
                    &format!("meeting {asked} is not the active meeting"),
                );
            }
        }
        // Capture stop seam: readiness events show capture stopped.
        self.capture.stop(&self.events);
        // STT health: both sides disconnected for the session that just ended.
        self.stt.stop(&self.events);
        let meeting_id = session.id.clone();
        let end_time = now_rfc3339();
        session.finalize(end_time.clone());
        Response {
            id,
            ok: true,
            result: Some(json!({
                "meeting_id": meeting_id,
                "end_time": end_time,
            })),
            error: None,
        }
    }

    /// `meeting_status`: idle vs active, with the active meeting id when one is running.
    fn meeting_status(&self, id: Value) -> Response {
        match self.meeting.as_ref().filter(|m| m.status == MeetingStatus::Active) {
            Some(active) => Response {
                id,
                ok: true,
                result: Some(json!({
                    "meeting_id": active.id,
                    "state": "active",
                })),
                error: None,
            },
            None => Response {
                id,
                ok: true,
                result: Some(json!({
                    "meeting_id": Value::Null,
                    "state": "idle",
                })),
                error: None,
            },
        }
    }

    /// `workspaces`: list workspaces. The default list hides archived ones;
    /// `include_archived: true` brings them back (archive never loses data).
    fn workspaces(&mut self, id: Value, params: &Value) -> Response {
        let include_archived = params.get("include_archived").and_then(Value::as_bool).unwrap_or(false);
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let all = match store::list_summaries(conn) {
            Ok(all) => all,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let workspaces: Vec<_> = all
            .into_iter()
            .filter(|summary| include_archived || !summary.archived)
            .collect();
        Response {
            id,
            ok: true,
            result: Some(json!({ "workspaces": workspaces })),
            error: None,
        }
    }

    /// `create_workspace`: make a new workspace (never General unless asked).
    fn create_workspace(&mut self, id: Value, params: &Value) -> Response {
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let input: CreateWorkspaceInput = match serde_json::from_value(params.clone()) {
            Ok(input) => input,
            Err(e) => return error_response(id, "bad_request", &format!("invalid workspace: {e}")),
        };
        match store::create_workspace(conn, input) {
            Ok(ws) => Response {
                id,
                ok: true,
                result: Some(json!({ "workspace": ws })),
                error: None,
            },
            Err(e) => error_response(id, &e.code, &e.message),
        }
    }

    /// `list_chats`: the chat threads of one workspace, newest first.
    fn list_chats(&mut self, id: Value, params: &Value) -> Response {
        let asked = match params.get("workspace_id").and_then(Value::as_str) {
            Some(asked) if !asked.is_empty() => asked,
            _ => return error_response(id, "bad_request", "missing workspace id"),
        };
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let chats = match chat_store::list_chats(conn, asked) {
            Ok(chats) => chats,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        Response {
            id,
            ok: true,
            result: Some(json!({ "chats": chats })),
            error: None,
        }
    }

    /// `list_meetings`: the workspace's meetings, newest first. Optionally
    /// filtered by `workspace_id` and by start date (`after` / `before` as
    /// `YYYY-MM-DD`).
    fn list_meetings(&mut self, id: Value, params: &Value) -> Response {
        let workspace_id = params
            .get("workspace_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        let after = params.get("after").and_then(Value::as_str).map(str::to_string);
        let before = params.get("before").and_then(Value::as_str).map(str::to_string);
        let limit = params
            .get("limit")
            .and_then(Value::as_u64)
            .map(|n| n as u32)
            .unwrap_or(50);
        let offset = params
            .get("offset")
            .and_then(Value::as_u64)
            .map(|n| n as u32)
            .unwrap_or(0);
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let meetings = match meetings::list_meetings(
            conn,
            limit,
            offset,
            workspace_id.as_deref(),
            after.as_deref(),
            before.as_deref(),
        ) {
            Ok(meetings) => meetings,
            Err(e) => {
                let error = UserError::db_read(e);
                return error_response(id, &error.code, &error.message);
            }
        };
        Response {
            id,
            ok: true,
            result: Some(json!({ "meetings": meetings })),
            error: None,
        }
    }

    /// `create_chat`: start a chat thread in a workspace; returns the thread.
    fn create_chat(&mut self, id: Value, params: &Value) -> Response {
        let asked = match params.get("workspace_id").and_then(Value::as_str) {
            Some(asked) if !asked.is_empty() => asked,
            _ => return error_response(id, "bad_request", "missing workspace id"),
        };
        let provider = params
            .get("provider")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string());
        let model = params
            .get("model")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string());
        let effort = params
            .get("effort")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string());
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let chat = match chat_store::create_chat(
            conn,
            asked,
            provider.as_deref(),
            model.as_deref(),
            effort.as_deref(),
        ) {
            Ok(chat) => chat,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        Response {
            id,
            ok: true,
            result: Some(json!({ "chat": chat })),
            error: None,
        }
    }

    /// `update_workspace`: change the fields present in the patch (a name
    /// change is the rename). Absent fields stay as they are.
    fn update_workspace(&mut self, id: Value, params: &Value) -> Response {
        let asked = match params.get("id").and_then(Value::as_str) {
            Some(asked) if !asked.is_empty() => asked,
            _ => return error_response(id, "bad_request", "missing workspace id"),
        };
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let patch: WorkspacePatch = match serde_json::from_value(params.clone()) {
            Ok(patch) => patch,
            Err(e) => return error_response(id, "bad_request", &format!("invalid patch: {e}")),
        };
        match store::update_workspace(conn, asked, patch) {
            Ok(ws) => Response {
                id,
                ok: true,
                result: Some(json!({ "workspace": ws })),
                error: None,
            },
            Err(e) => error_response(id, &e.code, &e.message),
        }
    }

    /// `archive_workspace`: archive or restore a workspace. General and the
    /// default one stay unarchived.
    fn archive_workspace(&mut self, id: Value, params: &Value) -> Response {
        let asked = match params.get("id").and_then(Value::as_str) {
            Some(asked) if !asked.is_empty() => asked,
            _ => return error_response(id, "bad_request", "missing workspace id"),
        };
        let archived = match params.get("archived").and_then(Value::as_bool) {
            Some(archived) => archived,
            None => return error_response(id, "bad_request", "missing archived"),
        };
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        match store::archive_workspace(conn, asked, archived) {
            Ok(ws) => Response {
                id,
                ok: true,
                result: Some(json!({ "workspace": ws })),
                error: None,
            },
            Err(e) => error_response(id, &e.code, &e.message),
        }
    }

    /// `delete_workspace`: explicit delete. Refuses while a Meeting is active
    /// in the workspace, and never removes General or the default one.
    fn delete_workspace(&mut self, id: Value, params: &Value) -> Response {
        let asked = match params.get("id").and_then(Value::as_str) {
            Some(asked) if !asked.is_empty() => asked,
            _ => return error_response(id, "bad_request", "missing workspace id"),
        };
        // A meeting asked to start in this workspace is using its material:
        // deleting it now would take the meeting's home out from under it.
        if let Some(active) = self.meeting.as_ref().filter(|m| m.status == MeetingStatus::Active) {
            if active.workspace_id.as_deref() == Some(asked) {
                return error_response(
                    id,
                    "workspace.meetingRunning",
                    &format!("meeting {} is active in \"{}\"", active.id, asked),
                );
            }
        }
        let mode = match params.get("mode").and_then(Value::as_str) {
            Some("delete") => DeleteMode::Delete,
            _ => DeleteMode::Move,
        };
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        match store::delete_workspace(conn, asked, mode) {
            Ok(deleted) => {
                // The meetings' recordings and waveforms go with them, once the
                // commit is done and only inside NexQ's recordings folder.
                if let Some(dir) = purge::recordings_dir() {
                    purge::delete_files_inside(&dir, &deleted.files);
                }
                Response {
                    id,
                    ok: true,
                    result: Some(json!({ "deleted": deleted.meetings })),
                    error: None,
                }
            }
            Err(e) => error_response(id, &e.code, &e.message),
        }
    }

    /// `list_library`: the whole library (documents, folders, servers) with the
    /// workspaces that use each item.
    fn list_library(&mut self, _id: Value, _params: &Value) -> Response {
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(Value::Null, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let members = match store::memberships(conn) {
            Ok(m) => m,
            Err(e) => return error_response(Value::Null, &e.code, &e.message),
        };
        let sources = self
            .personal_sources
            .as_ref()
            .and_then(|s| s.read().ok())
            .map(|g| (*g).clone())
            .unwrap_or_default();
        let resources = self
            .context
            .as_ref()
            .and_then(|c| c.lock().ok())
            .map(|c| c.list_resources())
            .unwrap_or_default();
        let library = LibrarySnapshot::from_app(&resources, &sources);
        let items = library::library_items(&members, &library);
        Response {
            id: Value::Null,
            ok: true,
            result: Some(serde_json::to_value(&items).unwrap()),
            error: None,
        }
    }

    /// `add_workspace_item`: file a saved folder or server in a workspace
    /// (library root). The item must already be in the saved sources.
    fn add_workspace_item(&mut self, id: Value, params: &Value) -> Response {
        let workspace_id = match params.get("id").and_then(Value::as_str) {
            Some(ws) if !ws.is_empty() => ws.to_string(),
            _ => return error_response(id, "bad_request", "missing workspace id"),
        };
        let kind = match params
            .get("kind")
            .and_then(Value::as_str)
            .and_then(ItemKind::parse)
        {
            Some(k) => k,
            None => return error_response(id, "bad_request", "missing or unknown kind"),
        };
        let ref_id = match params.get("ref_id").and_then(Value::as_str) {
            Some(r) if !r.is_empty() => r.to_string(),
            _ => return error_response(id, "bad_request", "missing ref_id"),
        };
        let label = params.get("label").and_then(Value::as_str).map(str::to_string);
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let sources = self
            .personal_sources
            .as_ref()
            .and_then(|s| s.read().ok())
            .map(|g| (*g).clone())
            .unwrap_or_default();
        if !sources_seed::is_configured(&sources, kind, &ref_id) {
            return error_response(
                id,
                "workspace.itemNotInSources",
                "That folder or server is not in your saved sources.",
            );
        }
        if let Err(e) = store::add_item(conn, &workspace_id, kind, &ref_id, label.as_deref()) {
            return error_response(id, &e.code, &e.message);
        }
        // A folder linked to a workspace is indexed now.
        if kind == ItemKind::Folder {
            if let Some(hub) = self.hub.as_ref() {
                hub.wake(Wake::Folder(ref_id));
            }
        }
        Response { id, ok: true, result: Some(json!({})), error: None }
    }

    /// `remove_workspace_item`: unfile a library item from a workspace. A folder
    /// no longer linked anywhere loses its index at once.
    fn remove_workspace_item(&mut self, id: Value, params: &Value) -> Response {
        let workspace_id = match params.get("id").and_then(Value::as_str) {
            Some(ws) if !ws.is_empty() => ws.to_string(),
            _ => return error_response(id, "bad_request", "missing workspace id"),
        };
        let kind = match params
            .get("kind")
            .and_then(Value::as_str)
            .and_then(ItemKind::parse)
        {
            Some(k) => k,
            None => return error_response(id, "bad_request", "missing or unknown kind"),
        };
        let ref_id = match params.get("ref_id").and_then(Value::as_str) {
            Some(r) if !r.is_empty() => r.to_string(),
            _ => return error_response(id, "bad_request", "missing ref_id"),
        };
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        if let Err(e) = store::remove_item(conn, &workspace_id, kind, &ref_id) {
            return error_response(id, &e.code, &e.message);
        }
        if kind == ItemKind::Folder {
            let still: i64 = conn
                .query_row(
                    "SELECT COUNT(*) FROM workspace_items WHERE kind = 'folder' AND ref_id = ?1",
                    [&ref_id],
                    |r| r.get(0),
                )
                .unwrap_or(1);
            if let Some(hub) = self.hub.as_ref() {
                if still == 0 {
                    hub.wake(Wake::RemoveFolder(ref_id));
                } else {
                    hub.wake(Wake::Folder(ref_id));
                }
            }
        }
        Response { id, ok: true, result: Some(json!({})), error: None }
    }

    /// `get_index_status`: how the workspace's library index is doing, while it runs.
    fn get_index_status(&mut self, id: Value, params: &Value) -> Response {
        let workspace_id = match params.get("id").and_then(Value::as_str) {
            Some(ws) if !ws.is_empty() => ws.to_string(),
            _ => return error_response(id, "bad_request", "missing workspace id"),
        };
        let active = self.meeting_active.as_ref().map(|f| f()).unwrap_or(false);
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let hub = match self.hub.as_ref() {
            Some(h) => h,
            None => return error_response(id, "workspace.unavailable", "The indexer is not running."),
        };
        match ops::index_status(conn, hub, &workspace_id, active) {
            Ok(status) => Response {
                id,
                ok: true,
                result: Some(serde_json::to_value(&status).unwrap()),
                error: None,
            },
            Err(e) => error_response(id, &e.code, &e.message),
        }
    }

    /// `rescan_workspace`: scan this workspace's material again now.
    fn rescan_workspace(&mut self, id: Value, params: &Value) -> Response {
        let workspace_id = match params.get("id").and_then(Value::as_str) {
            Some(ws) if !ws.is_empty() => ws.to_string(),
            _ => return error_response(id, "bad_request", "missing workspace id"),
        };
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(id, &e.code, &e.message),
        };
        let conn = mgr.connection();
        if store::get_workspace(conn, &workspace_id).is_err() {
            return error_response(id, "workspace.gone", "This workspace no longer exists.");
        }
        if let Some(hub) = self.hub.as_ref() {
            hub.set_open_workspace(Some(workspace_id.clone()));
            hub.wake(Wake::Rescan);
        }
        Response { id, ok: true, result: Some(json!({})), error: None }
    }

    /// `search`: search one workspace's Library content (its meetings,
    /// documents, folders and talking points). CJK and plain English queries
    /// both work; results are scoped to the workspace and never leak across
    /// workspaces.
    fn search(&mut self, _id: Value, params: &Value) -> Response {
        let workspace_id = match params.get("id").and_then(Value::as_str) {
            Some(ws) if !ws.is_empty() => ws.to_string(),
            _ => return error_response(Value::Null, "bad_request", "missing workspace id"),
        };
        let query = match params.get("query").and_then(Value::as_str) {
            Some(q) => q.to_string(),
            _ => return error_response(Value::Null, "bad_request", "missing query"),
        };
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(Value::Null, &e.code, &e.message),
        };
        let conn = mgr.connection();
        match ops::search_workspace(conn, &workspace_id, &query, None, 50) {
            Ok(passages) => Response {
                id: Value::Null,
                ok: true,
                result: Some(serde_json::to_value(&passages).unwrap()),
                error: None,
            },
            Err(e) => error_response(Value::Null, &e.code, &e.message),
        }
    }

    /// `add_workspace_text`: save pasted text as a note (a snippet) of the
    /// library, filed in `id`; returns the note's id.
    fn add_workspace_text(&mut self, _id: Value, params: &Value) -> Response {
        let workspace_id = match params.get("id").and_then(Value::as_str) {
            Some(ws) if !ws.is_empty() => ws.to_string(),
            _ => return error_response(Value::Null, "bad_request", "missing workspace id"),
        };
        let title = match params.get("title").and_then(Value::as_str) {
            Some(t) if !t.is_empty() => t.to_string(),
            _ => return error_response(Value::Null, "bad_request", "missing title"),
        };
        let markdown = match params.get("markdown").and_then(Value::as_str) {
            Some(m) => m.to_string(),
            _ => return error_response(Value::Null, "bad_request", "missing markdown"),
        };
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(Value::Null, &e.code, &e.message),
        };
        let conn = mgr.connection();
        if store::get_workspace(conn, &workspace_id).is_err() {
            return error_response(Value::Null, "workspace.gone", "This workspace no longer exists.");
        }
        let resource = {
            let mut ctx = match self.context.as_ref().and_then(|c| c.lock().ok()) {
                Some(c) => c,
                None => {
                    return error_response(
                        Value::Null,
                        "workspace.unavailable",
                        "The context library is not open.",
                    )
                }
            };
            match ctx.add_note(&title, &markdown) {
                Ok(r) => r,
                Err(e) => return error_response(Value::Null, &e.code, &e.message),
            }
        };
        if let Err(e) = documents::add_document(conn, &resource, &markdown, Some(&workspace_id)) {
            // Don't leave a context note the database doesn't know.
            if let Some(ctx) = self.context.as_ref() {
                if let Ok(mut ctx) = ctx.lock() {
                    let _ = ctx.remove_file(&resource.id);
                }
            }
            return error_response(Value::Null, "library.noteSaveFailed", &e);
        }
        if let Some(hub) = self.hub.as_ref() {
            runtime::documents_changed(hub);
        }
        Response {
            id: Value::Null,
            ok: true,
            result: Some(json!({ "id": resource.id })),
            error: None,
        }
    }

    /// `update_workspace_note`: save an edited note (title and text). Every
    /// workspace that uses it sees the new text.
    fn update_workspace_note(&mut self, _id: Value, params: &Value) -> Response {
        let ref_id = match params.get("ref_id").and_then(Value::as_str) {
            Some(r) if !r.is_empty() => r.to_string(),
            _ => return error_response(Value::Null, "bad_request", "missing ref_id"),
        };
        let title = match params.get("title").and_then(Value::as_str) {
            Some(t) => t.to_string(),
            _ => return error_response(Value::Null, "bad_request", "missing title"),
        };
        let markdown = match params.get("markdown").and_then(Value::as_str) {
            Some(m) => m.to_string(),
            _ => return error_response(Value::Null, "bad_request", "missing markdown"),
        };
        if markdown.trim().is_empty() {
            return error_response(Value::Null, "library.noteNeedsText", "A note needs text.");
        }
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(Value::Null, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let before = {
            let mut ctx = match self.context.as_ref().and_then(|c| c.lock().ok()) {
                Some(c) => c,
                None => {
                    return error_response(
                        Value::Null,
                        "workspace.unavailable",
                        "The context library is not open.",
                    )
                }
            };
            match ctx.update_note(&ref_id, &title, &markdown) {
                Ok(r) => r,
                Err(e) => return error_response(Value::Null, &e.code, &e.message),
            }
        };
        if let Err(e) = documents::update_note(conn, &before, &markdown) {
            return error_response(Value::Null, "library.noteSaveFailed", &e);
        }
        if let Some(hub) = self.hub.as_ref() {
            runtime::documents_changed(hub);
        }
        Response { id: Value::Null, ok: true, result: Some(json!({})), error: None }
    }

    /// `get_workspace_note`: a note as the edit dialog shows it (title and
    /// text).
    fn get_workspace_note(&mut self, _id: Value, params: &Value) -> Response {
        let ref_id = match params.get("ref_id").and_then(Value::as_str) {
            Some(r) if !r.is_empty() => r.to_string(),
            _ => return error_response(Value::Null, "bad_request", "missing ref_id"),
        };
        let title = {
            let ctx = match self.context.as_ref().and_then(|c| c.lock().ok()) {
                Some(c) => c,
                None => {
                    return error_response(
                        Value::Null,
                        "workspace.unavailable",
                        "The context library is not open.",
                    )
                }
            };
            match ctx
                .list_resources()
                .into_iter()
                .find(|r| r.id == ref_id && r.file_type == NOTE_TYPE)
            {
                Some(r) => r.name,
                None => return error_response(Value::Null, "library.noteGone", "This note is gone."),
            }
        };
        let mgr = match self.db_lock() {
            Ok(mgr) => mgr,
            Err(e) => return error_response(Value::Null, &e.code, &e.message),
        };
        let conn = mgr.connection();
        let text = match documents::saved_text(conn, &ref_id) {
            Ok(saved) => saved.map(|t| t.text).unwrap_or_default(),
            Err(e) => return error_response(Value::Null, "library.noteReadFailed", &e),
        };
        Response {
            id: Value::Null,
            ok: true,
            result: Some(json!({ "title": title, "text": text })),
            error: None,
        }
    }

    /// `set_mute`: mute or unmute one stream (`side` is `you` or `them`).
    /// Mute is per-stream — the other side keeps emitting segments.
    /// Matches contracts/fixtures/facade_request_set_mute.json and
    /// facade_response_set_mute.json (`side` / `muted`).
    fn set_mute(&mut self, id: Value, params: &Value) -> Response {
        let Some(side) = params.get("side").and_then(Value::as_str) else {
            return error_response(id, "bad_request", "missing side");
        };
        let speaker = match side {
            "you" => SpeakerSide::You,
            "them" => SpeakerSide::Them,
            other => {
                return error_response(id, "invalid_side", &format!("unknown side: {other}"))
            }
        };
        let Some(muted) = params.get("muted").and_then(Value::as_bool) else {
            return error_response(id, "bad_request", "missing muted");
        };
        match speaker {
            SpeakerSide::You => self.you_muted = muted,
            SpeakerSide::Them => self.them_muted = muted,
        }
        Response {
            id,
            ok: true,
            result: Some(json!({
                "side": side,
                "muted": muted,
            })),
            error: None,
        }
    }

    /// `ask`: create an answer session for a question in meeting/workspace scope
    /// and fill it via the provider seam ([`AnswerProvider`], stub by default).
    /// Matches contracts/fixtures/facade_request_ask.json and
    /// facade_response_ask.json (`question` / `meeting_id` / `workspace_id` /
    /// `answer_id`). The provider runs here on one [`AnswerRequest`] (T23 AC 2);
    /// tokens + `answer_end` stream from [`Facade::stream_answer`]. A provider
    /// failure still returns `answer_id` — the error closes the stream as
    /// `answer_end.error` (T22 AC 2 / T23 AC 3).
    fn ask(&mut self, id: Value, params: &Value) -> Response {
        // Schema is the golden params object: question + meeting/workspace scope.
        const KNOWN: [&str; 3] = ["question", "meeting_id", "workspace_id"];
        if let Some(obj) = params.as_object() {
            for key in obj.keys() {
                if !KNOWN.contains(&key.as_str()) {
                    return error_response(id, "bad_request", &format!("unknown field: {key}"));
                }
            }
        }
        let question = params.get("question").and_then(Value::as_str).unwrap_or("");
        if question.trim().is_empty() {
            return error_response(id, "bad_request", "missing question");
        }
        let meeting_id = match params.get("meeting_id") {
            Some(Value::Null) | None => None,
            Some(v) => match v.as_str() {
                Some(s) if !s.is_empty() => Some(s.to_string()),
                _ => return error_response(id, "bad_request", "meeting_id must be a non-empty string"),
            },
        };
        let workspace_id = match params.get("workspace_id") {
            Some(Value::Null) | None => None,
            Some(v) => match v.as_str() {
                Some(s) if !s.is_empty() => Some(s.to_string()),
                _ => return error_response(id, "bad_request", "workspace_id must be a non-empty string"),
            },
        };
        if meeting_id.is_none() && workspace_id.is_none() {
            return error_response(id, "bad_request", "missing scope");
        }
        // Meeting scope requires an active meeting with that id.
        if let Some(asked) = meeting_id.as_deref() {
            let Some(session) = self.meeting.as_ref().filter(|m| m.status == MeetingStatus::Active) else {
                return error_response(id, "no_active_meeting", "no meeting is active");
            };
            if session.id != asked {
                return error_response(
                    id,
                    "meeting_not_found",
                    &format!("meeting {asked} is not the active meeting"),
                );
            }
        }
        self.answer_counter += 1;
        let answer_id = format!("ans-{}", self.answer_counter);
        // One request shape, built here and handed to the selected provider —
        // stub and configured see identical fields (T23 AC 2).
        let request = AnswerRequest::new(question, meeting_id.clone(), workspace_id.clone());
        let provider = Arc::clone(&self.answer_provider);
        match provider.answer(&request) {
            Ok(text) => {
                // Source references for the answer, scoped to the workspace.
                // Out-of-library questions yield none: answers never invent sources.
                let sources = self.answer_sources(workspace_id.as_deref(), question);
                self.answers.push(AnswerSession::streaming(
                    answer_id.clone(),
                    question.to_string(),
                    meeting_id,
                    workspace_id,
                    text,
                    sources,
                ));
            }
            Err(message) => {
                self.answers.push(AnswerSession::failed(
                    answer_id.clone(),
                    question.to_string(),
                    meeting_id,
                    workspace_id,
                    message,
                ));
            }
        }
        Response {
            id,
            ok: true,
            result: Some(json!({ "answer_id": answer_id })),
            error: None,
        }
    }

    /// Return the workspace's indexed passages that match `question`, as source
    /// references for this answer. Empty when there is no workspace, no database
    /// open, or no matching material — out-of-library questions never invent
    /// sources, and results never leave the workspace (`search_workspace` is
    /// workspace-scoped).
    fn answer_sources(&self, workspace_id: Option<&str>, question: &str) -> Vec<AnswerSource> {
        let Some(workspace_id) = workspace_id else {
            return Vec::new();
        };
        let Some(db) = &self.db else {
            return Vec::new();
        };
        let Ok(db) = db.lock() else {
            return Vec::new();
        };
        let Ok(passages) = ops::search_workspace(db.connection(), workspace_id, question, None, 5) else {
            return Vec::new();
        };
        passages
            .into_iter()
            .map(|p| AnswerSource {
                kind: p.kind,
                ref_id: p.ref_id,
                title: p.title,
                snippet: p.snippet,
            })
            .collect()
    }

    /// `cancel_answer`: stop an in-flight answer stream. After cancel no more
    /// `answer_token` events fire and the stream closes with
    /// `answer_end.cancelled = true`. Exactly one `answer_end` per session.
    fn cancel_answer_verb(&mut self, id: Value, params: &Value) -> Response {
        let Some(answer_id) = params.get("answer_id").and_then(Value::as_str).filter(|s| !s.is_empty()) else {
            return error_response(id, "bad_request", "missing answer_id");
        };
        if self.cancel_answer(answer_id) {
            Response {
                id,
                ok: true,
                result: Some(json!({ "answer_id": answer_id, "cancelled": true })),
                error: None,
            }
        } else {
            error_response(id, "answer_not_found", &format!("answer {answer_id} is not in flight"))
        }
    }

    /// Cancel an in-flight answer session. Emits `answer_end` with
    /// `cancelled: true` and stops further tokens. Returns false when the
    /// session is unknown or already ended.
    pub fn cancel_answer(&mut self, answer_id: &str) -> bool {
        let Some(session) = self.answers.iter_mut().find(|a| a.id == answer_id) else {
            return false;
        };
        if session.status != AnswerStatus::Streaming {
            return false;
        }
        session.status = AnswerStatus::Cancelled;
        let sources = session.sources.clone();
        emit_answer_end(&self.events, answer_id, true, None, None, &sources);
        true
    }

    /// Stream one answer session's text as `answer_token` chunks, then close
    /// with `answer_end` (full text, provider error, or already-cancelled).
    /// This is the T22 seam: T23 routes real providers through the same events.
    /// Returns false when the session is unknown or already ended.
    pub fn stream_answer(&mut self, answer_id: &str) -> bool {
        let Some(session) = self.answers.iter_mut().find(|a| a.id == answer_id) else {
            return false;
        };
        match session.status {
            AnswerStatus::Streaming => {
                let id = session.id.clone();
                let text = session.text.clone();
                let sources = session.sources.clone();
                session.status = AnswerStatus::Done;
                for token in chunk_answer_text(&text) {
                    emit_answer_token(&self.events, &id, &token);
                }
                emit_answer_end(&self.events, &id, false, Some(text.as_str()), None, &sources);
                true
            }
            AnswerStatus::Failed => {
                let id = session.id.clone();
                let error = session.error.clone().unwrap_or_default();
                let sources = session.sources.clone();
                session.status = AnswerStatus::Done;
                emit_answer_end(&self.events, &id, false, None, Some(error.as_str()), &sources);
                true
            }
            AnswerStatus::Done | AnswerStatus::Cancelled => false,
        }
    }

    /// One STT segment at the meeting seam: maps it to the golden `segment`
    /// shape and emits `transcript_update` (partial) or `transcript_final`
    /// through the event bus — the same emission path as the STT router.
    ///
    /// `speaker` is the golden side: [`SpeakerSide::You`] for mic speech,
    /// [`SpeakerSide::Them`] for system/call audio. The two streams are
    /// independent — one side's stall never blocks the other.
    /// Returns false (and emits nothing) when no meeting is active or the
    /// side is muted.
    ///
    /// Fixture path: tests push synthetic [`TranscriptResult`]s here — no live
    /// mic or system capture required. The live pipelines use the same seam.
    pub fn push_segment(&mut self, speaker: SpeakerSide, result: TranscriptResult) -> bool {
        if !self
            .meeting
            .as_ref()
            .is_some_and(|m| m.status == MeetingStatus::Active)
        {
            return false;
        }
        // Per-stream mute: a muted side stops emitting transcript segments.
        // The other side is untouched (dual-stream independence).
        if self.is_muted(speaker) {
            return false;
        }
        self.segment_counter += 1;
        let id = result
            .segment_id
            .clone()
            .unwrap_or_else(|| format!("seg-{}", self.segment_counter));
        // Map the STT result to the golden segment shape (six fields, speaker
        // side from the seam); STT-internal extras stay on the STT path.
        let segment = TranscriptSegmentPayload {
            id,
            text: result.text,
            speaker: speaker.as_str().to_string(),
            speaker_id: None,
            speaker_tag: None,
            timestamp_ms: result.timestamp_ms,
            is_final: result.is_final,
            confidence: result.confidence,
            turn: None,
        };
        emit_segment(&self.events, segment);
        true
    }

    /// Read JSON lines from `input` until EOF, write one response line each.
    /// Empty lines are skipped. Pure stream loop used by unit tests and as the
    /// non-TCP twin of [`FacadeConn::serve`]; production binds via [`FacadeTcp`].
    pub fn serve(
        &mut self,
        mut input: impl BufRead,
        mut output: impl Write,
    ) -> std::io::Result<()> {
        loop {
            if self.shutdown_requested()
                || !apply_outcome(self, read_line(&mut input)?, &mut output)?
            {
                return Ok(());
            }
        }
    }
}

/// RFC3339 timestamp with whole seconds and `+00:00` (matches the wire goldens).
fn now_rfc3339() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, false)
}

/// A path the dialog or a drop gave, checked to be a media file that exists on a local drive.
fn media_file(path: &str) -> Result<&Path, UserError> {
    if !decode::is_media_path(path) {
        return Err(UserError::new("import.notMedia").with("formats", decode::SUPPORTED_FORMATS));
    }
    // The webview can hand over any string: no network shares and no device paths.
    if !is_local_drive_path(path) {
        return Err(UserError::new("import.notLocalDrive"));
    }
    let file = Path::new(path);
    if !file.is_file() {
        return Err(UserError::new("import.fileGone"));
    }
    Ok(file)
}

#[cfg(windows)]
fn is_local_drive_path(path: &str) -> bool {
    let p = Path::new(path);
    if !p.is_absolute() {
        return false;
    }
    let starts_with_slash_pair = {
        let mut c = path.chars();
        matches!((c.next(), c.next()), (Some('\\' | '/'), Some('\\' | '/')))
    };
    if starts_with_slash_pair {
        return false;
    }
    // After the slash-pair and device-path rejections above, a Prefix component
    // is an ordinary drive letter (`C:\...`), never a share or device path.
    matches!(p.components().next(), Some(std::path::Component::Prefix(_)))
}

#[cfg(not(windows))]
fn is_local_drive_path(path: &str) -> bool {
    Path::new(path).is_absolute()
}

/// Emit one `answer_token` event (golden facade_event_answer_token.json).
fn emit_answer_token(bus: &dyn EventEmit, answer_id: &str, token: &str) {
    bus.emit_value(
        "answer_token",
        json!({ "answer_id": answer_id, "token": token }),
    );
}

/// Emit one `answer_end` event (golden facade_event_answer_end.json /
/// facade_event_answer_end_error.json). Exactly one per answer session.
fn emit_answer_end(
    bus: &dyn EventEmit,
    answer_id: &str,
    cancelled: bool,
    text: Option<&str>,
    error: Option<&str>,
    sources: &[AnswerSource],
) {
    let error_body = error.map(|message| json!({ "code": "provider_failed", "message": message }));
    bus.emit_value(
        "answer_end",
        json!({
            "answer_id": answer_id,
            "cancelled": cancelled,
            "error": error_body,
            "text": text,
            "sources": sources,
        }),
    );
}

/// Split answer text into word-sized token chunks (T22 streams these).
/// Two-word chunks match the golden "The budget"-style token shape.
fn chunk_answer_text(text: &str) -> Vec<String> {
    let words: Vec<&str> = text.split(' ').collect();
    let mut chunks = Vec::new();
    let mut i = 0;
    while i < words.len() {
        let end = (i + 2).min(words.len());
        let chunk = words[i..end].join(" ");
        if !chunk.is_empty() {
            chunks.push(chunk);
        }
        i = end;
    }
    chunks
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
            }
            for event in facade.take_events() {
                let line = serde_json::to_string(&event)?;
                writeln!(output, "{line}")?;
            }
            output.flush()?;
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
    /// Database the served Facades read and write for workspace verbs.
    db: Option<Arc<Mutex<DatabaseManager>>>,
    /// Saved sources (folders and servers) the library lists and the indexer uses.
    personal_sources: Option<Arc<RwLock<PersonalSourcesConfig>>>,
    /// The context library: loaded documents and notes.
    context: Option<Arc<Mutex<ContextManager>>>,
    /// The chat hub: index progress and wake-ups for index verbs.
    hub: Option<Arc<ChatHub>>,
    /// Whether a Meeting is active (decides `indexing` vs `paused`).
    meeting_active: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
    /// The active LLM router, used to resolve "Automatic" model selection.
    llm: Option<Arc<Mutex<LLMRouter>>>,
}

impl FacadeTcp {
    /// Bind `127.0.0.1` with an ephemeral port (never a public interface).
    pub fn bind_localhost() -> std::io::Result<Self> {
        let listener = TcpListener::bind(("127.0.0.1", 0))?;
        Ok(Self {
            listener,
            db: None,
            personal_sources: None,
            context: None,
            hub: None,
            meeting_active: None,
            llm: None,
        })
    }

    /// Set the database served to workspace verbs (production calls this before
    /// `run`; tests leave it `None`).
    pub fn with_db(&mut self, db: Option<Arc<Mutex<DatabaseManager>>>) {
        self.db = db;
    }

    /// Set the saved sources served to library verbs.
    pub fn with_personal_sources(&mut self, sources: Option<Arc<RwLock<PersonalSourcesConfig>>>) {
        self.personal_sources = sources;
    }

    /// Set the context library served to library verbs.
    pub fn with_context(&mut self, context: Option<Arc<Mutex<ContextManager>>>) {
        self.context = context;
    }

    /// Set the chat hub served to index verbs.
    pub fn with_hub(&mut self, hub: Option<Arc<ChatHub>>) {
        self.hub = hub;
    }

    /// Set the meeting-active predicate served to index status.
    pub fn with_meeting_active(&mut self, f: Option<Arc<dyn Fn() -> bool + Send + Sync>>) {
        self.meeting_active = f;
    }

    /// Set the LLM router served to `get_automatic_model`.
    pub fn with_llm(&mut self, llm: Option<Arc<Mutex<LLMRouter>>>) {
        self.llm = llm;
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
        FacadeConn::new(
            stream,
            self.db.clone(),
            self.personal_sources.clone(),
            self.context.clone(),
            self.hub.clone(),
            self.meeting_active.clone(),
            self.llm.clone(),
        )
    }

    /// Serve connections until shutdown. One client at a time.
    /// Transient accept errors are logged and retried so the listener stays up.
    pub fn run(&self) -> bool {
        loop {
            match self.accept() {
                Ok(mut conn) => match conn.serve() {
                    Ok(true) => return true,
                    Ok(false) => {}
                    Err(err) => log::warn!("Facade connection ended: {err}"),
                },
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
    fn new(
        stream: TcpStream,
        db: Option<Arc<Mutex<DatabaseManager>>>,
        personal_sources: Option<Arc<RwLock<PersonalSourcesConfig>>>,
        context: Option<Arc<Mutex<ContextManager>>>,
        hub: Option<Arc<ChatHub>>,
        meeting_active: Option<Arc<dyn Fn() -> bool + Send + Sync>>,
        llm: Option<Arc<Mutex<LLMRouter>>>,
    ) -> std::io::Result<Self> {
        let _ = stream.set_nodelay(true);
        let reader = std::io::BufReader::new(stream.try_clone()?);
        Ok(Self {
            reader,
            writer: stream,
            facade: Facade {
                db,
                personal_sources,
                context,
                hub,
                meeting_active,
                llm,
                ..Facade::new()
            },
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

    /// Serve until disconnect or shutdown. The return value reports shutdown.
    /// Detects hang-ups, logs them, returns `Ok` — no panic.
    pub fn serve(&mut self) -> std::io::Result<bool> {
        loop {
            if self.facade.shutdown_requested() {
                return Ok(true);
            }
            match self.serve_step() {
                Ok(true) => {}
                Ok(false) => {
                    log::info!("Facade client disconnected");
                    return Ok(false);
                }
                Err(err) => {
                    if is_disconnect(&err) {
                        log::info!("Facade client disconnected: {err}");
                        return Ok(false);
                    }
                    log::warn!("Facade connection error: {err}");
                    return Ok(false);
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
    use crate::sources::config::NotesFolder;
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
        let out = facade.handle_line(r#"{"id":"u1","verb":"not_a_verb"}"#).unwrap();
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
                "{{\"id\":1,\"verb\":\"handshake\",\"params\":{{\"protocol\":1,\"client\":\"nexq-ui\",\"client_version\":\"0.1.0\"}}}}"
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

            writeln!(writer, "{{\"id\":2,\"verb\":\"ping\"}}").unwrap();
            let pong = read_json_line(&mut reader);
            assert_eq!(pong["id"], 2);
            assert_eq!(pong["ok"], true);
            assert_eq!(pong["result"]["pong"], true);

            writeln!(writer, "{{\"id\":3,\"verb\":\"ping\"}}").unwrap();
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
            writeln!(writer, "{{\"id\":1,\"verb\":\"ping\"}}").unwrap();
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

    // --- T32: shutdown verb (the smoke pack's clean exit) ---

    #[test]
    fn shutdown_verb_answers_ok_and_flags_the_facade() {
        let mut facade = Facade::new();
        assert!(!facade.shutdown_requested(), "no shutdown before the verb");

        let out = facade
            .handle_line(r#"{"id":"q1","verb":"shutdown"}"#)
            .expect("shutdown answers");
        let value = parse(&out);
        assert_eq!(value["id"], "q1");
        assert_eq!(value["ok"], true);
        assert_eq!(value["result"]["stopping"], true);
        assert!(facade.shutdown_requested(), "flag set after the verb");
    }

    #[test]
    fn serve_returns_after_a_shutdown_request() {
        let mut facade = Facade::new();
        let input = std::io::Cursor::new(
            "{\"id\":\"1\",\"verb\":\"ping\"}\n{\"id\":\"2\",\"verb\":\"shutdown\"}\n{\"id\":\"3\",\"verb\":\"ping\"}\n",
        );
        let mut output = Vec::new();
        facade.serve(input, &mut output).unwrap();
        let text = String::from_utf8(output).unwrap();
        let lines: Vec<&str> = text.lines().collect();
        assert_eq!(
            lines.len(),
            2,
            "ping and shutdown answered, the line after shutdown never read: {text}"
        );
        assert_eq!(parse(lines[0])["id"], "1");
        assert_eq!(parse(lines[1])["id"], "2");
        assert!(facade.shutdown_requested());
    }

    #[test]
    fn tcp_serve_reports_shutdown_after_flushing_the_response() {
        let server = FacadeTcp::bind_localhost().unwrap();
        let port = server.port();

        let client = std::thread::spawn(move || {
            let (mut writer, mut reader) = test_client(port);
            writeln!(writer, r#"{{"id":1,"verb":"shutdown"}}"#).unwrap();
            let reply = read_json_line(&mut reader);
            assert_eq!(reply["id"], 1);
            assert_eq!(reply["ok"], true);
            assert_eq!(reply["result"]["stopping"], true);
        });

        let mut conn = server.accept().expect("accept");
        assert!(conn.serve_step().expect("answered shutdown"));
        assert!(
            conn.serve().expect("serve does not error"),
            "serve reports the shutdown"
        );
        client.join().expect("client thread");
    }

    #[test]
    fn tcp_run_stops_after_a_shutdown_request() {
        let server = FacadeTcp::bind_localhost().unwrap();
        let port = server.port();
        let run = std::thread::spawn(move || server.run());

        let (mut writer, mut reader) = test_client(port);
        writeln!(writer, r#"{{"id":1,"verb":"shutdown"}}"#).unwrap();
        let reply = read_json_line(&mut reader);
        assert_eq!(reply["ok"], true);

        assert!(
            run.join().expect("run thread"),
            "run stops the accept loop on shutdown"
        );
    }

    // --- T13: golden Facade contracts (contracts/fixtures/facade_*.json) ---

    const REQUEST_GOLDENS: &[&str] = &[
        "facade_request_handshake",
        "facade_request_ping",
        "smoke_shutdown_request",
        "facade_request_start_meeting",
        "facade_request_stop_meeting",
        "facade_request_meeting_status",
        "facade_request_ask",
        "facade_request_set_mute",
        "facade_request_cancel_answer",
    ];

    const RESPONSE_GOLDENS: &[&str] = &[
        "facade_response_handshake",
        "facade_response_ping",
        "smoke_shutdown_response",
        "facade_response_start_meeting",
        "facade_response_stop_meeting",
        "facade_response_meeting_status_idle",
        "facade_response_meeting_status_active",
        "facade_response_ask",
        "facade_response_set_mute",
        "facade_response_error_unknown_verb",
        "facade_response_error_protocol_mismatch",
        "facade_response_cancel_answer",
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
    fn golden_shutdown_response_matches_handle_line() {
        let golden = crate::contract::read("smoke_shutdown_response");
        let mut facade = Facade::new();
        let req = crate::contract::read("smoke_shutdown_request");
        let out = facade
            .handle_line(&serde_json::to_string(&req).unwrap())
            .expect("shutdown answers");
        assert_eq!(
            parse(&out), golden,
            "shutdown response drifted from smoke_shutdown_response.json"
        );
    }

    #[test]
    fn golden_unknown_verb_error_matches_handle_line() {
        let golden = crate::contract::read("facade_response_error_unknown_verb");
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"u1","verb":"not_a_verb"}"#)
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

    // --- T16: Meeting start/stop/status verbs ---

    /// Pin the wire shape of a start_meeting response (timestamps and ids are live values).
    fn assert_start_shape(value: &Value, golden: &Value) {
        let mut got = value.clone();
        got["result"]["meeting_id"] = golden["result"]["meeting_id"].clone();
        got["result"]["start_time"] = golden["result"]["start_time"].clone();
        assert_eq!(got, *golden, "start_meeting response drifted from facade_response_start_meeting.json");
    }

    #[test]
    fn golden_start_meeting_response_matches_handle_line() {
        let golden = crate::contract::read("facade_response_start_meeting");
        let mut facade = Facade::new();
        let req = crate::contract::read("facade_request_start_meeting");
        let out = facade
            .handle_line(serde_json::to_string(&req).unwrap().as_str())
            .expect("start_meeting answers");
        assert_start_shape(&parse(&out), &golden);
    }

    #[test]
    fn golden_stop_meeting_response_matches_handle_line() {
        let stop_golden = crate::contract::read("facade_response_stop_meeting");
        let mut facade = Facade::new();
        let start_req = crate::contract::read("facade_request_start_meeting");
        let out = facade
            .handle_line(serde_json::to_string(&start_req).unwrap().as_str())
            .expect("start_meeting answers");
        let started = parse(&out);
        let meeting_id = started["result"]["meeting_id"].as_str().expect("meeting_id").to_string();
        let mut stop_req = crate::contract::read("facade_request_stop_meeting");
        // The golden stop request names meeting m1; retarget it at the live id.
        stop_req["params"]["meeting_id"] = json!(meeting_id);
        let out = facade
            .handle_line(serde_json::to_string(&stop_req).unwrap().as_str())
            .expect("stop_meeting answers");
        let mut got = parse(&out);
        got["result"]["meeting_id"] = stop_golden["result"]["meeting_id"].clone();
        got["result"]["end_time"] = stop_golden["result"]["end_time"].clone();
        assert_eq!(got, stop_golden, "stop_meeting response drifted from facade_response_stop_meeting.json");
    }

    #[test]
    fn golden_meeting_status_idle_matches_handle_line() {
        let golden = crate::contract::read("facade_response_meeting_status_idle");
        let mut facade = Facade::new();
        let req = crate::contract::read("facade_request_meeting_status");
        let out = facade
            .handle_line(serde_json::to_string(&req).unwrap().as_str())
            .expect("meeting_status answers");
        assert_eq!(parse(&out), golden, "idle status drifted from facade_response_meeting_status_idle.json");
    }

    #[test]
    fn golden_meeting_status_active_matches_handle_line() {
        let golden = crate::contract::read("facade_response_meeting_status_active");
        let mut facade = Facade::new();
        let start_req = crate::contract::read("facade_request_start_meeting");
        let out = facade
            .handle_line(serde_json::to_string(&start_req).unwrap().as_str())
            .expect("start_meeting answers");
        assert!(parse(&out)["ok"].as_bool().unwrap_or(false), "start_meeting succeeded");
        let req = crate::contract::read("facade_request_meeting_status");
        let out = facade
            .handle_line(serde_json::to_string(&req).unwrap().as_str())
            .expect("meeting_status answers");
        let mut got = parse(&out);
        // meeting_id is a live UUID: pin the shape against the golden value.
        assert!(got["result"]["meeting_id"].is_string());
        got["result"]["meeting_id"] = golden["result"]["meeting_id"].clone();
        assert_eq!(got, golden, "active status drifted from facade_response_meeting_status_active.json");
    }

    #[test]
    fn start_meeting_creates_a_session_record_with_workspace_slot() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting","params":{"title":"Weekly sync","workspace_id":"w1"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], true);
        let session = facade.meeting().expect("session record exists");
        assert_eq!(session.id, value["result"]["meeting_id"].as_str().unwrap());
        assert_eq!(session.title, "Weekly sync");
        assert_eq!(session.workspace_id.as_deref(), Some("w1"));
        assert_eq!(session.status, MeetingStatus::Active);
        assert!(session.end_time.is_none());
        assert!(!session.start_time.is_empty());
    }

    #[test]
    fn stop_meeting_finalizes_the_session_record() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting","params":{"title":"T","workspace_id":"w1"}}"#)
            .unwrap();
        let meeting_id = parse(&out)["result"]["meeting_id"].as_str().unwrap().to_string();
        let out = facade
            .handle_line(&format!(r#"{{"id":"m2","verb":"stop_meeting","params":{{"meeting_id":"{meeting_id}"}}}}"#))
            .unwrap();
        assert_eq!(parse(&out)["ok"], true);
        let session = facade.meeting().expect("session kept after stop");
        assert_eq!(session.status, MeetingStatus::Ended);
        assert!(session.end_time.is_some(), "finalized with end_time");
        assert_eq!(session.workspace_id.as_deref(), Some("w1"));
    }

    #[test]
    fn start_meeting_while_active_is_an_error() {
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        let out = facade
            .handle_line(r#"{"id":"m2","verb":"start_meeting"}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "meeting_already_active");
    }

    #[test]
    fn stop_meeting_without_an_active_meeting_is_an_error() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"m2","verb":"stop_meeting","params":{"meeting_id":"m1"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "no_active_meeting");
    }

    #[test]
    fn stop_meeting_with_a_mismatched_id_is_an_error() {
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        let out = facade
            .handle_line(r#"{"id":"m2","verb":"stop_meeting","params":{"meeting_id":"other"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "meeting_not_found");
    }

    #[test]
    fn meeting_status_moves_idle_to_active_and_back() {
        let mut facade = Facade::new();
        let out = facade.handle_line(r#"{"id":"s1","verb":"meeting_status"}"#).unwrap();
        assert_eq!(parse(&out)["result"]["state"], "idle");
        let out = facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        let meeting_id = parse(&out)["result"]["meeting_id"].clone();
        let out = facade.handle_line(r#"{"id":"s2","verb":"meeting_status"}"#).unwrap();
        let active = parse(&out);
        assert_eq!(active["result"]["state"], "active");
        assert_eq!(active["result"]["meeting_id"], meeting_id);
        facade
            .handle_line(&format!(
                r#"{{"id":"m2","verb":"stop_meeting","params":{{"meeting_id":"{mid}"}}}}"#,
                mid = meeting_id.as_str().unwrap()
            ))
            .unwrap();
        let out = facade.handle_line(r#"{"id":"s3","verb":"meeting_status"}"#).unwrap();
        assert_eq!(parse(&out)["result"]["state"], "idle");
        assert!(parse(&out)["result"]["meeting_id"].is_null());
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

    // --- T17: capture and Them-source status events ---

    /// Collect the events `handle_line` queued, keyed by event name.
    fn take_named(facade: &Facade) -> std::collections::HashMap<String, Vec<Value>> {
        let mut map: std::collections::HashMap<String, Vec<Value>> = std::collections::HashMap::new();
        for event in facade.take_events() {
            map.entry(event.event).or_default().push(event.payload);
        }
        map
    }

    #[test]
    fn start_meeting_reports_you_and_them_readiness() {
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        let events = take_named(&facade);

        let statuses = events.get("audio_capture_status").expect("audio_capture_status events");
        // Two events per side: "starting" then "ready".
        let you: Vec<&Value> = statuses.iter().filter(|p| p["side"] == "you").collect();
        let them: Vec<&Value> = statuses.iter().filter(|p| p["side"] == "them").collect();
        assert_eq!(you.len(), 2, "You: starting + ready");
        assert_eq!(them.len(), 2, "Them: starting + ready");

        assert_eq!(you[0]["state"], "starting");
        assert_eq!(you[1]["state"], "ready");
        assert_eq!(you[1]["device"], "Default Microphone");

        assert_eq!(them[0]["state"], "starting");
        assert_eq!(them[1]["state"], "ready");
        assert_eq!(them[1]["device"], "System Audio");
    }

    #[test]
    fn start_meeting_reports_them_source_mode() {
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        let events = take_named(&facade);

        let them_source = events
            .get("them_source_status")
            .expect("them_source_status event");
        assert_eq!(them_source.len(), 1);
        assert_eq!(them_source[0]["mode"], "all");
        assert_eq!(them_source[0]["state"], "all");
        assert!(them_source[0]["note"].is_null());
    }

    #[test]
    fn stop_meeting_reports_capture_stopped() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        let meeting_id = parse(&out)["result"]["meeting_id"].as_str().unwrap().to_string();
        facade.take_events(); // discard start events

        facade
            .handle_line(&format!(
                r#"{{"id":"m2","verb":"stop_meeting","params":{{"meeting_id":"{meeting_id}"}}}}"#
            ))
            .unwrap();
        let events = take_named(&facade);

        let statuses = events.get("audio_capture_status").expect("audio_capture_status events");
        assert_eq!(statuses.len(), 2, "one stopped event per side");
        for payload in statuses {
            assert_eq!(payload["state"], "stopped");
        }
        let you = statuses.iter().find(|p| p["side"] == "you").unwrap();
        assert_eq!(you["device"], "Default Microphone");
        let them = statuses.iter().find(|p| p["side"] == "them").unwrap();
        assert_eq!(them["device"], "System Audio");
    }

    #[test]
    fn capture_state_matches_live_start_and_stop() {
        let mut facade = Facade::new();
        assert_eq!(
            facade.capture().state(),
            (CaptureState::Stopped, CaptureState::Stopped),
            "idle before start"
        );
        let out = facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        let mid = parse(&out)["result"]["meeting_id"].as_str().unwrap().to_string();
        assert_eq!(
            facade.capture().state(),
            (CaptureState::Ready, CaptureState::Ready),
            "both sides ready after start"
        );
        facade.take_events();
        facade
            .handle_line(&format!(
                r#"{{"id":"m2","verb":"stop_meeting","params":{{"meeting_id":"{mid}"}}}}"#
            ))
            .unwrap();
        assert_eq!(
            facade.capture().state(),
            (CaptureState::Stopped, CaptureState::Stopped),
            "both sides stopped after stop"
        );
    }

    #[test]
    fn capture_failure_reports_failed_state_and_message() {
        let mut facade = Facade::new();
        let events = facade.events.clone();
        // Simulate a mic failure at the seam (e.g. no input device).
        facade.capture.start(
            &events,
            SideOutcome::failed("Default Microphone", "no input device"),
            SideOutcome::ready("System Audio"),
        );
        let recorded = take_named(&facade);
        let statuses = recorded.get("audio_capture_status").unwrap();
        let you_failed = statuses
            .iter()
            .find(|p| p["side"] == "you" && p["state"] == "failed")
            .expect("failed You event");
        assert_eq!(you_failed["message"], "no input device");
        // Them still reports ready — one side failing doesn't silence the other.
        let them_ready = statuses
            .iter()
            .find(|p| p["side"] == "them" && p["state"] == "ready")
            .expect("ready Them event");
        assert_eq!(them_ready["device"], "System Audio");
    }

    #[test]
    fn them_source_failure_surfaces_as_an_event() {
        let mut facade = Facade::new();
        let events = facade.events.clone();
        let error = crate::user_error::UserError::because("audio.perAppUnavailable", "needs Windows 11");
        facade
            .capture
            .report_them_source(&events, ThemSourceStatus::all("app", Some(error)));
        let recorded = take_named(&facade);
        let them_source = recorded
            .get("them_source_status")
            .expect("them_source_status event, not a silent log");
        assert_eq!(them_source.len(), 1);
        assert_eq!(them_source[0]["mode"], "app");
        assert_eq!(them_source[0]["state"], "all");
        assert!(them_source[0]["note"].as_str().is_some_and(|n| !n.is_empty()));
    }

    #[test]
    fn audio_capture_status_payload_matches_golden_shape() {
        let golden = crate::contract::read("facade_event_audio_capture_status");
        let payload = &golden["payload"];
        // The golden shape: device, message, side, state (code/params absent when empty).
        assert_eq!(payload.as_object().unwrap().len(), 4, "golden payload keys");
        assert!(payload.get("device").is_some());
        assert!(payload.get("message").is_some());
        assert!(payload.get("side").is_some());
        assert!(payload.get("state").is_some());

        // The machine's emission must fit the same shape.
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        for event in facade.take_events() {
            if event.event == "audio_capture_status" {
                let obj = event.payload.as_object().unwrap();
                assert!(obj.contains_key("device"));
                assert!(obj.contains_key("message"));
                assert!(obj.contains_key("side"));
                assert!(obj.contains_key("state"));
                assert!(obj.get("code").is_none(), "code absent when empty");
                assert!(obj.get("params").is_none(), "params absent when empty");
            }
        }
    }

    #[test]
    fn them_source_status_payload_matches_golden_shape() {
        let golden = crate::contract::read("facade_event_them_source_status");
        let payload = &golden["payload"];
        let golden_keys: std::collections::HashSet<&str> =
            payload.as_object().unwrap().keys().map(|k| k.as_str()).collect();
        assert!(golden_keys.contains("mode"));
        assert!(golden_keys.contains("state"));
        assert!(golden_keys.contains("app_name"));
        assert!(golden_keys.contains("exe"));
        assert!(golden_keys.contains("note"));
        assert!(golden_keys.contains("meeting_only"));

        // The machine's emission must include the same keys (note_code/note_params only when set).
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        for event in facade.take_events() {
            if event.event == "them_source_status" {
                let obj = event.payload.as_object().unwrap();
                for key in &["mode", "state", "app_name", "exe", "note", "meeting_only"] {
                    assert!(obj.contains_key(*key), "them_source_status payload missing {key}");
                }
            }
        }
    }
    // --- T18: You (mic) STT segment events ---

    /// A synthetic STT segment (the fixture path: no live mic).
    fn stt_speech(text: &str, is_final: bool, timestamp_ms: u64, confidence: f32) -> TranscriptResult {
        TranscriptResult {
            text: text.into(),
            is_final,
            confidence,
            timestamp_ms,
            speaker: Some("User".into()),
            language: None,
            segment_id: None,
            duration_ms: None,
            speaker_tag: None,
            turn: None,
        }
    }

    /// A synthetic Them (system/call audio) segment.
    fn them_speech(text: &str, is_final: bool, timestamp_ms: u64, confidence: f32) -> TranscriptResult {
        let mut result = stt_speech(text, is_final, timestamp_ms, confidence);
        result.speaker = Some("Them".into());
        result
    }

    /// A Facade with an active meeting and its capture events discarded.
    fn facade_with_meeting() -> Facade {
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        facade.take_events(); // discard capture status events
        facade
    }

    #[test]
    fn you_fixture_segments_produce_visible_segment_events() {
        let mut facade = facade_with_meeting();
        assert!(facade.push_segment(SpeakerSide::You, stt_speech("Hello", false, 1200, 0.92)));
        assert!(facade.push_segment(SpeakerSide::You, stt_speech("Hello there", true, 2400, 0.88)));

        let events = facade.take_events();
        assert_eq!(events.len(), 2, "one event per segment");

        let partial = &events[0];
        assert_eq!(partial.event, "transcript_update");
        let seg = &partial.payload["segment"];
        assert_eq!(seg["speaker"], "You");
        assert_eq!(seg["text"], "Hello");
        assert_eq!(seg["timestamp_ms"], 1200);
        assert_eq!(seg["is_final"], false);

        let final_ = &events[1];
        assert_eq!(final_.event, "transcript_final");
        let seg = &final_.payload["segment"];
        assert_eq!(seg["speaker"], "You");
        assert_eq!(seg["text"], "Hello there");
        assert_eq!(seg["timestamp_ms"], 2400);
        assert_eq!(seg["is_final"], true);
    }

    #[test]
    fn partial_and_final_segments_are_distinguishable() {
        let mut facade = facade_with_meeting();
        facade.push_segment(SpeakerSide::You, stt_speech("half a li", false, 100, 0.5));
        facade.push_segment(SpeakerSide::You, stt_speech("half a line", true, 200, 0.9));

        let events = facade.take_events();
        assert_eq!(events[0].event, "transcript_update", "partial -> transcript_update");
        assert_eq!(events[0].payload["segment"]["is_final"], false);
        assert_eq!(events[1].event, "transcript_final", "final -> transcript_final");
        assert_eq!(events[1].payload["segment"]["is_final"], true);
    }

    #[test]
    fn segments_without_an_active_meeting_are_dropped() {
        let mut facade = Facade::new();
        assert!(!facade.push_segment(SpeakerSide::You, stt_speech("Hello", false, 1200, 0.9)));
        assert!(facade.take_events().is_empty(), "no meeting, no segment events");

        // Also after the meeting stopped.
        let mut facade = facade_with_meeting();
        let out = facade.handle_line(r#"{"id":"m2","verb":"stop_meeting"}"#).unwrap();
        assert_eq!(parse(&out)["ok"], true);
        facade.take_events();
        assert!(!facade.push_segment(SpeakerSide::You, stt_speech("Hello", true, 1200, 0.9)));
        assert!(facade.take_events().is_empty(), "stopped meeting, no segment events");
    }

    #[test]
    fn generated_segment_ids_count_up() {
        let mut facade = facade_with_meeting();
        facade.push_segment(SpeakerSide::You, stt_speech("one", false, 0, 0.5));
        facade.push_segment(SpeakerSide::You, stt_speech("two", true, 1, 0.5));
        let events = facade.take_events();
        assert_eq!(events[0].payload["segment"]["id"], "seg-1");
        assert_eq!(events[1].payload["segment"]["id"], "seg-2");
    }

    #[test]
    fn a_supplied_segment_id_is_kept() {
        let mut facade = facade_with_meeting();
        let mut result = stt_speech("Hello", false, 1200, 0.92);
        result.segment_id = Some("seg-1".into());
        facade.push_segment(SpeakerSide::You, result);
        assert_eq!(facade.take_events()[0].payload["segment"]["id"], "seg-1");
    }

    #[test]
    fn you_partial_segment_matches_the_transcript_update_golden() {
        let golden = crate::contract::read("facade_event_transcript_update");
        let mut facade = facade_with_meeting();
        let mut result = stt_speech("Hello", false, 1200, 0.92);
        result.segment_id = Some("seg-1".into());
        assert!(facade.push_segment(SpeakerSide::You, result));

        let events = facade.take_events();
        assert_eq!(events.len(), 1);
        let emitted = serde_json::to_value(&events[0]).unwrap();
        // Confidence travels as f32 on the STT path: compare at that precision.
        let mut expected = golden.clone();
        expected["payload"]["segment"]["confidence"] =
            json!(golden["payload"]["segment"]["confidence"].as_f64().unwrap() as f32);
        assert_eq!(
            emitted, expected,
            "emit-exact against facade_event_transcript_update.json"
        );
    }

    #[test]
    fn you_segment_payload_carries_exactly_the_golden_keys() {
        let golden = crate::contract::read("facade_event_transcript_update");
        let golden_keys: std::collections::HashSet<&str> = golden["payload"]["segment"]
            .as_object()
            .unwrap()
            .keys()
            .map(|k| k.as_str())
            .collect();
        assert_eq!(
            golden_keys,
            ["confidence", "id", "is_final", "speaker", "text", "timestamp_ms"]
                .into_iter()
                .collect::<std::collections::HashSet<_>>(),
            "golden shape is the six segment fields"
        );

        let mut facade = facade_with_meeting();
        facade.push_segment(SpeakerSide::You, stt_speech("Hello", false, 1200, 0.92));
        let events = facade.take_events();
        let keys: std::collections::HashSet<&str> = events[0].payload["segment"]
            .as_object()
            .unwrap()
            .keys()
            .map(|k| k.as_str())
            .collect();
        assert_eq!(keys, golden_keys, "emission matches the golden keys exactly");
    }

    // --- T19: Them (system) STT segment events ---

    #[test]
    fn them_fixture_segments_produce_visible_segment_events() {
        let mut facade = facade_with_meeting();
        assert!(facade.push_segment(SpeakerSide::Them, them_speech("We ship", false, 300, 0.7)));
        assert!(facade.push_segment(SpeakerSide::Them, them_speech("We ship on Friday", true, 900, 0.8)));

        let events = facade.take_events();
        assert_eq!(events.len(), 2, "one event per segment");

        let partial = &events[0];
        assert_eq!(partial.event, "transcript_update");
        let seg = &partial.payload["segment"];
        assert_eq!(seg["speaker"], "Them");
        assert_eq!(seg["text"], "We ship");
        assert_eq!(seg["timestamp_ms"], 300);
        assert_eq!(seg["is_final"], false);

        let final_ = &events[1];
        assert_eq!(final_.event, "transcript_final");
        let seg = &final_.payload["segment"];
        assert_eq!(seg["speaker"], "Them");
        assert_eq!(seg["text"], "We ship on Friday");
        assert_eq!(seg["timestamp_ms"], 900);
        assert_eq!(seg["is_final"], true);
    }

    #[test]
    fn them_segments_are_dropped_without_an_active_meeting() {
        let mut facade = Facade::new();
        assert!(!facade.push_segment(SpeakerSide::Them, them_speech("Hi", true, 0, 0.5)));
        assert!(facade.take_events().is_empty(), "no meeting, no Them segment events");
    }

    #[test]
    fn you_and_them_streams_stay_independent_when_interleaved() {
        let mut facade = facade_with_meeting();
        assert!(facade.push_segment(SpeakerSide::You, stt_speech("Hello", false, 100, 0.9)));
        assert!(facade.push_segment(SpeakerSide::Them, them_speech("We ship", false, 200, 0.8)));
        assert!(facade.push_segment(SpeakerSide::You, stt_speech("Hello there", true, 300, 0.9)));
        assert!(facade.push_segment(SpeakerSide::Them, them_speech("We ship on Friday", true, 400, 0.8)));

        let events = facade.take_events();
        assert_eq!(events.len(), 4, "no segment dropped across the two streams");
        let got: Vec<(&str, &str, u64)> = events
            .iter()
            .map(|e| {
                (
                    e.payload["segment"]["speaker"].as_str().unwrap(),
                    e.payload["segment"]["text"].as_str().unwrap(),
                    e.payload["segment"]["timestamp_ms"].as_u64().unwrap(),
                )
            })
            .collect();
        assert_eq!(
            got,
            [
                ("You", "Hello", 100),
                ("Them", "We ship", 200),
                ("You", "Hello there", 300),
                ("Them", "We ship on Friday", 400),
            ],
            "each segment keeps its own side, text, and timing (no cross-attribution)"
        );
    }

    #[test]
    fn one_sides_stall_does_not_block_the_other() {
        let mut facade = facade_with_meeting();
        // You stalls after one partial; Them keeps streaming.
        assert!(facade.push_segment(SpeakerSide::You, stt_speech("half a", false, 100, 0.5)));
        assert!(facade.push_segment(SpeakerSide::Them, them_speech("We ship", false, 200, 0.8)));
        assert!(facade.push_segment(SpeakerSide::Them, them_speech("We ship on Friday", true, 300, 0.8)));
        // You resumes; Them has ended.
        assert!(facade.push_segment(SpeakerSide::You, stt_speech("half a line", true, 400, 0.9)));

        let events = facade.take_events();
        let got: Vec<(&str, &str)> = events
            .iter()
            .map(|e| {
                (
                    e.payload["segment"]["speaker"].as_str().unwrap(),
                    e.payload["segment"]["text"].as_str().unwrap(),
                )
            })
            .collect();
        assert_eq!(
            got,
            [
                ("You", "half a"),
                ("Them", "We ship"),
                ("Them", "We ship on Friday"),
                ("You", "half a line"),
            ],
            "a stalled side neither blocks nor absorbs the other stream"
        );
    }

    #[test]
    fn them_final_segment_matches_the_transcript_final_golden() {
        let golden = crate::contract::read("facade_event_transcript_final");
        let mut facade = facade_with_meeting();
        let mut result = them_speech("Hello there", true, 2400, 0.88);
        result.segment_id = Some("seg-2".into());
        assert!(facade.push_segment(SpeakerSide::Them, result));

        let events = facade.take_events();
        assert_eq!(events.len(), 1);
        let emitted = serde_json::to_value(&events[0]).unwrap();
        // Confidence travels as f32 on the STT path: compare at that precision.
        let mut expected = golden.clone();
        expected["payload"]["segment"]["confidence"] =
            json!(golden["payload"]["segment"]["confidence"].as_f64().unwrap() as f32);
        assert_eq!(
            emitted, expected,
            "emit-exact against facade_event_transcript_final.json"
        );
    }

    // --- T20: Per-stream mute and STT connection status ---

    #[test]
    fn set_mute_mutes_you_and_returns_the_golden_shape() {
        let mut facade = Facade::new();
        let golden_req = crate::contract::read("facade_request_set_mute");
        let out = facade
            .handle_line(&serde_json::to_string(&golden_req).unwrap())
            .expect("set_mute answers");
        let golden = crate::contract::read("facade_response_set_mute");
        assert_eq!(parse(&out), golden, "set_mute response drifted from its golden");
        assert!(facade.is_muted(SpeakerSide::You));
        assert!(!facade.is_muted(SpeakerSide::Them), "mute is per side");
    }

    #[test]
    fn set_mute_applies_per_side() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"u1","verb":"set_mute","params":{"side":"them","muted":true}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], true);
        assert_eq!(value["result"]["side"], "them");
        assert_eq!(value["result"]["muted"], true);
        assert!(facade.is_muted(SpeakerSide::Them));
        assert!(!facade.is_muted(SpeakerSide::You), "muting Them leaves You alone");

        let out = facade
            .handle_line(r#"{"id":"u2","verb":"set_mute","params":{"side":"them","muted":false}}"#)
            .unwrap();
        assert_eq!(parse(&out)["result"]["muted"], false);
        assert!(!facade.is_muted(SpeakerSide::Them));
    }

    #[test]
    fn set_mute_rejects_a_missing_or_unknown_side() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"u1","verb":"set_mute","params":{"muted":true}}"#)
            .unwrap();
        assert_eq!(parse(&out)["error"]["code"], "bad_request");

        let out = facade
            .handle_line(r#"{"id":"u2","verb":"set_mute","params":{"side":"room","muted":true}}"#)
            .unwrap();
        assert_eq!(parse(&out)["error"]["code"], "invalid_side");
    }

    #[test]
    fn a_muted_side_stops_emitting_transcript_segments() {
        let mut facade = facade_with_meeting();
        assert!(facade.push_segment(SpeakerSide::You, stt_speech("Hello", false, 100, 0.9)));
        facade.take_events();

        facade
            .handle_line(r#"{"id":"u1","verb":"set_mute","params":{"side":"you","muted":true}}"#)
            .unwrap();
        facade.take_events();

        assert!(!facade.push_segment(SpeakerSide::You, stt_speech("Hello there", true, 200, 0.9)));
        assert!(facade.take_events().is_empty(), "muted You emits nothing");
    }

    #[test]
    fn unmute_resumes_transcript_segments() {
        let mut facade = facade_with_meeting();
        facade
            .handle_line(r#"{"id":"u1","verb":"set_mute","params":{"side":"you","muted":true}}"#)
            .unwrap();
        facade.take_events();
        assert!(!facade.push_segment(SpeakerSide::You, stt_speech("skipped", true, 100, 0.5)));

        facade
            .handle_line(r#"{"id":"u2","verb":"set_mute","params":{"side":"you","muted":false}}"#)
            .unwrap();
        facade.take_events();
        assert!(facade.push_segment(SpeakerSide::You, stt_speech("back", true, 200, 0.9)));
        let events = facade.take_events();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].payload["segment"]["text"], "back");
    }

    #[test]
    fn muting_one_side_leaves_the_other_streaming() {
        let mut facade = facade_with_meeting();
        facade
            .handle_line(r#"{"id":"u1","verb":"set_mute","params":{"side":"you","muted":true}}"#)
            .unwrap();
        facade.take_events();

        assert!(!facade.push_segment(SpeakerSide::You, stt_speech("skipped", true, 100, 0.5)));
        assert!(facade.push_segment(SpeakerSide::Them, them_speech("We ship", false, 200, 0.8)));
        assert!(facade.push_segment(SpeakerSide::Them, them_speech("We ship on Friday", true, 300, 0.8)));

        let events = facade.take_events();
        let got: Vec<&str> = events
            .iter()
            .map(|e| e.payload["segment"]["text"].as_str().unwrap())
            .collect();
        assert_eq!(got, ["We ship", "We ship on Friday"], "Them keeps working while You is muted");
    }

    #[test]
    fn stt_connection_status_events_include_the_side_and_state() {
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"m1","verb":"start_meeting"}"#)
            .unwrap();
        let events = facade.take_events();
        let status: Vec<_> = events
            .iter()
            .filter(|e| e.event == "stt_connection_status")
            .collect();
        assert_eq!(status.len(), 2, "one event per side at start");
        for e in &status {
            let obj = e.payload.as_object().unwrap();
            assert!(obj.contains_key("side"), "payload carries side");
            assert!(obj.contains_key("state"), "payload carries state");
            assert!(obj.contains_key("provider"), "payload carries provider");
            assert!(obj.contains_key("message"), "payload carries message");
            assert_eq!(obj["state"], "connected");
        }
        let sides: std::collections::HashSet<&str> = status
            .iter()
            .map(|e| e.payload["side"].as_str().unwrap())
            .collect();
        assert_eq!(sides, ["you", "them"].into_iter().collect());
    }

    #[test]
    fn stt_disconnect_is_an_event_not_a_silent_log() {
        let mut facade = facade_with_meeting();
        facade.take_events();
        facade.report_stt_status(
            CaptureSide::You,
            SttState::Error,
            "deepgram",
            "socket closed",
        );
        let events = facade.take_events();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].event, "stt_connection_status");
        assert_eq!(events[0].payload["side"], "you");
        assert_eq!(events[0].payload["state"], "error");
        assert_eq!(events[0].payload["message"], "socket closed");
        // Them is untouched.
        assert_eq!(facade.stt().state(), (SttState::Error, SttState::Connected));
    }

    #[test]
    fn stt_connection_status_matches_the_golden() {
        let golden = crate::contract::read("facade_event_stt_connection_status");
        let mut facade = Facade::new();
        facade.report_stt_status(CaptureSide::You, SttState::Connected, "deepgram", "");
        let events = facade.take_events();
        assert_eq!(events.len(), 1);
        let emitted = serde_json::to_value(&events[0]).unwrap();
        assert_eq!(
            emitted, golden,
            "emit-exact against facade_event_stt_connection_status.json"
        );
    }

    // --- T21: Ask verb and answer session ---

    #[test]
    fn golden_ask_response_matches_handle_line() {
        let golden = crate::contract::read("facade_response_ask");
        let mut facade = facade_with_meeting();
        let mut req = crate::contract::read("facade_request_ask");
        // The golden request names meeting m1; retarget it at the live id.
        let meeting_id = facade.meeting().unwrap().id.clone();
        req["params"]["meeting_id"] = json!(meeting_id);
        let out = facade
            .handle_line(&serde_json::to_string(&req).unwrap())
            .expect("ask answers");
        // First ask is ans-1: emit-exact against the golden answer_id.
        assert_eq!(parse(&out), golden, "ask response drifted from facade_response_ask.json");
    }

    #[test]
    fn ask_creates_an_answer_session_record() {
        let mut facade = facade_with_meeting();
        let meeting_id = facade.meeting().unwrap().id.clone();
        let req = json!({
            "id": "a1",
            "verb": "ask",
            "params": {
                "question": "What was agreed?",
                "meeting_id": meeting_id,
                "workspace_id": "w1",
            },
        });
        let out = facade.handle_line(&req.to_string()).unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], true);
        assert_eq!(value["result"]["answer_id"], "ans-1");
        let session = facade.answers().last().expect("answer session exists");
        assert_eq!(session.id, "ans-1");
        assert_eq!(session.question, "What was agreed?");
        assert_eq!(session.meeting_id.as_deref(), Some(meeting_id.as_str()));
        assert_eq!(session.workspace_id.as_deref(), Some("w1"));
        assert_eq!(session.status, crate::state::AnswerStatus::Streaming);
    }

    #[test]
    fn stub_answers_without_cloud_credentials() {
        let mut facade = facade_with_meeting();
        let meeting_id = facade.meeting().unwrap().id.clone();
        let req = json!({
            "id": "a1",
            "verb": "ask",
            "params": { "question": "What was agreed?", "meeting_id": meeting_id },
        });
        facade.handle_line(&req.to_string()).unwrap();
        let session = facade.answers().last().unwrap();
        assert!(
            session.text.contains("What was agreed?"),
            "stub is deterministic from the question, got {:?}",
            session.text
        );
        assert!(session.text.starts_with("Stub answer:"), "got {:?}", session.text);
    }

    #[test]
    fn ask_ids_count_up() {
        let mut facade = facade_with_meeting();
        let meeting_id = facade.meeting().unwrap().id.clone();
        for (n, q) in [(1u64, "One?"), (2, "Two?")] {
            let req = json!({
                "id": format!("a{n}"),
                "verb": "ask",
                "params": { "question": q, "meeting_id": meeting_id },
            });
            let out = facade.handle_line(&req.to_string()).unwrap();
            assert_eq!(parse(&out)["result"]["answer_id"], format!("ans-{n}"));
        }
        assert_eq!(facade.answers().len(), 2);
    }

    #[test]
    fn ask_accepts_workspace_scope_without_a_meeting() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"Hello?","workspace_id":"w1"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], true);
        assert_eq!(value["result"]["answer_id"], "ans-1");
        let session = facade.answers().last().unwrap();
        assert!(session.meeting_id.is_none());
        assert_eq!(session.workspace_id.as_deref(), Some("w1"));
    }

    #[test]
    fn ask_rejects_an_empty_question() {
        let mut facade = facade_with_meeting();
        let out = facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"","workspace_id":"w1"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "bad_request");
        assert_eq!(value["error"]["message"], "missing question");
        assert!(facade.answers().is_empty(), "no session for a failed ask");

        let out = facade
            .handle_line(r#"{"id":"a2","verb":"ask","params":{"workspace_id":"w1"}}"#)
            .unwrap();
        assert_eq!(parse(&out)["error"]["message"], "missing question");
    }

    #[test]
    fn ask_rejects_missing_scope() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"Hello?"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "bad_request");
        assert_eq!(value["error"]["message"], "missing scope");
    }

    #[test]
    fn ask_with_meeting_scope_requires_an_active_meeting() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"Hello?","meeting_id":"m1"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "no_active_meeting");
    }

    #[test]
    fn ask_with_a_different_meeting_id_fails() {
        let mut facade = facade_with_meeting();
        let out = facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"Hello?","meeting_id":"other"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "meeting_not_found");
    }

    #[test]
    fn ask_rejects_unknown_fields() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"Hello?","workspace_id":"w1","extra":1}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "bad_request");
        assert_eq!(value["error"]["message"], "unknown field: extra");
    }

    #[test]
    fn meeting_stop_reports_both_stt_sides_disconnected() {
        let mut facade = facade_with_meeting();
        facade
            .handle_line(r#"{"id":"m2","verb":"stop_meeting"}"#)
            .unwrap();
        let events = facade.take_events();
        let status: Vec<_> = events
            .iter()
            .filter(|e| e.event == "stt_connection_status")
            .collect();
        assert_eq!(status.len(), 2);
        for e in status {
            assert_eq!(e.payload["state"], "disconnected");
        }
        assert_eq!(
            facade.stt().state(),
            (SttState::Disconnected, SttState::Disconnected)
        );
    }

    // --- T22: Streamed answer token events ---

    #[test]
    fn stream_answer_emits_tokens_with_id_and_delta() {
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"What was agreed?","workspace_id":"w1"}}"#)
            .unwrap();
        facade.take_events(); // discard ask-side events if any
        assert!(facade.stream_answer("ans-1"), "stream_answer finds the session");
        let events = facade.take_events();
        let tokens: Vec<_> = events.iter().filter(|e| e.event == "answer_token").collect();
        assert!(!tokens.is_empty(), "at least one token");
        for token in &tokens {
            assert_eq!(token.payload["answer_id"], "ans-1", "token carries the answer session id");
            assert!(!token.payload["token"].as_str().unwrap().is_empty(), "token has a text delta");
        }
        // Tokens concatenate to the full text (with spaces between chunks).
        let full: String = tokens
            .iter()
            .map(|e| e.payload["token"].as_str().unwrap())
            .collect::<Vec<_>>()
            .join(" ");
        let session = facade.answers().last().unwrap();
        assert_eq!(full, session.text, "tokens concatenate to the full answer text");
    }

    #[test]
    fn stream_answer_closes_with_full_text() {
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"What was agreed?","workspace_id":"w1"}}"#)
            .unwrap();
        facade.take_events();
        facade.stream_answer("ans-1");
        let events = facade.take_events();
        let ends: Vec<_> = events.iter().filter(|e| e.event == "answer_end").collect();
        assert_eq!(ends.len(), 1, "exactly one end event");
        let end = ends[0];
        assert_eq!(end.payload["answer_id"], "ans-1");
        assert_eq!(end.payload["cancelled"], false);
        assert!(end.payload["error"].is_null(), "no error on success");
        let session = facade.answers().last().unwrap();
        assert_eq!(end.payload["text"], session.text.as_str(), "end carries the full text");
    }

    #[test]
    fn stream_answer_emits_error_end_on_provider_failure() {
        let mut facade = Facade::new();
        facade.set_answer_provider(StubAnswerProvider {
            fail_with: Some("stub provider is not configured".into()),
        });
        facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"What was agreed?","workspace_id":"w1"}}"#)
            .unwrap();
        facade.take_events();
        assert!(facade.stream_answer("ans-1"), "failed session still streams an end");
        let events = facade.take_events();
        let ends: Vec<_> = events.iter().filter(|e| e.event == "answer_end").collect();
        assert_eq!(ends.len(), 1, "exactly one end event");
        let end = ends[0];
        assert_eq!(end.payload["answer_id"], "ans-1");
        assert_eq!(end.payload["cancelled"], false);
        assert!(end.payload["text"].is_null(), "no text on error");
        assert_eq!(end.payload["error"]["code"], "provider_failed");
        assert_eq!(end.payload["error"]["message"], "stub provider is not configured");
    }

    #[test]
    fn cancel_answer_stops_the_stream() {
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"What was agreed?","workspace_id":"w1"}}"#)
            .unwrap();
        facade.take_events();
        let out = facade
            .handle_line(r#"{"id":"c1","verb":"cancel_answer","params":{"answer_id":"ans-1"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], true);
        assert_eq!(value["result"]["cancelled"], true);
        let events = facade.take_events();
        let tokens: Vec<_> = events.iter().filter(|e| e.event == "answer_token").collect();
        assert!(tokens.is_empty(), "no tokens after cancel");
        let ends: Vec<_> = events.iter().filter(|e| e.event == "answer_end").collect();
        assert_eq!(ends.len(), 1, "exactly one end event");
        assert_eq!(ends[0].payload["cancelled"], true);
        assert!(ends[0].payload["text"].is_null());
        assert!(ends[0].payload["error"].is_null());
        // stream_answer after cancel emits nothing more.
        assert!(!facade.stream_answer("ans-1"), "stream_answer refuses a cancelled session");
        assert!(facade.take_events().is_empty(), "no events after a cancelled stream");
    }

    #[test]
    fn exactly_one_end_event_per_session() {
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"Q?","workspace_id":"w1"}}"#)
            .unwrap();
        facade.take_events();
        assert!(facade.stream_answer("ans-1"));
        assert!(!facade.stream_answer("ans-1"), "second stream_answer is a no-op");
        assert!(!facade.cancel_answer("ans-1"), "cancel after end is a no-op");
        let events = facade.take_events();
        let ends: Vec<_> = events.iter().filter(|e| e.event == "answer_end").collect();
        assert_eq!(ends.len(), 1, "exactly one end event despite repeat calls");
    }

    #[test]
    fn cancel_answer_unknown_id_is_an_error() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"c1","verb":"cancel_answer","params":{"answer_id":"ans-99"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "answer_not_found");
    }

    #[test]
    fn answer_token_matches_the_golden() {
        let golden = crate::contract::read("facade_event_answer_token");
        let facade = Facade::new();
        let events = facade.events.clone();
        emit_answer_token(&events, "ans-1", "The budget");
        let events = facade.take_events();
        assert_eq!(events.len(), 1);
        let emitted = serde_json::to_value(&events[0]).unwrap();
        assert_eq!(
            emitted, golden,
            "emit-exact against facade_event_answer_token.json"
        );
    }

    #[test]
    fn answer_end_matches_the_golden() {
        let golden = crate::contract::read("facade_event_answer_end");
        let facade = Facade::new();
        let events = facade.events.clone();
        emit_answer_end(&events, "ans-1", false, Some("It was agreed to cap the budget."), None, &[]);
        let events = facade.take_events();
        assert_eq!(events.len(), 1);
        let emitted = serde_json::to_value(&events[0]).unwrap();
        assert_eq!(
            emitted, golden,
            "emit-exact against facade_event_answer_end.json"
        );
    }

    #[test]
    fn answer_end_error_matches_the_golden() {
        let golden = crate::contract::read("facade_event_answer_end_error");
        let facade = Facade::new();
        let events = facade.events.clone();
        emit_answer_end(&events, "ans-1", false, None, Some("stub provider is not configured"), &[]);
        let events = facade.take_events();
        assert_eq!(events.len(), 1);
        let emitted = serde_json::to_value(&events[0]).unwrap();
        assert_eq!(
            emitted, golden,
            "emit-exact against facade_event_answer_end_error.json"
        );
    }

    #[test]
    fn cancel_answer_response_matches_the_golden() {
        let golden = crate::contract::read("facade_response_cancel_answer");
        let mut facade = Facade::new();
        facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"Q?","workspace_id":"w1"}}"#)
            .unwrap();
        facade.take_events();
        let req = crate::contract::read("facade_request_cancel_answer");
        let out = facade
            .handle_line(&serde_json::to_string(&req).unwrap())
            .expect("cancel_answer answers");
        assert_eq!(parse(&out), golden, "cancel_answer response drifted from golden");
    }

    // --- T23: Provider routing and stub provider ---

    #[test]
    fn stub_provider_is_selected_by_default_without_network() {
        // No provider configured → the routing point selects the stub. Answers
        // work with no credentials and no network (the stub is deterministic).
        let routed = select_answer_provider(None);
        let req = AnswerRequest::new("Hi?", None, Some("w1".into()));
        assert_eq!(routed.answer(&req).unwrap(), "Stub answer: Hi?");

        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"What was agreed?","workspace_id":"w1"}}"#)
            .unwrap();
        assert_eq!(parse(&out)["ok"], true);
        let session = facade.answers().last().unwrap();
        assert_eq!(session.text, "Stub answer: What was agreed?");
    }

    #[test]
    fn select_answer_provider_routes_to_the_configured_model() {
        let provider = select_answer_provider(Some(ConfiguredAnswerProvider::new(
            "model-x",
            |req| Ok(format!("model:{}", req.question)),
        )));
        let req = AnswerRequest::new("What was agreed?", None, Some("w1".into()));
        assert_eq!(provider.answer(&req).unwrap(), "model:What was agreed?");
    }

    #[test]
    fn configured_provider_receives_the_same_request_shape_as_the_stub() {
        // The configured path (a fake-injected stand-in for the real model call
        // — no credentials/network) captures the exact AnswerRequest it gets.
        let seen: Arc<Mutex<Option<AnswerRequest>>> = Arc::new(Mutex::new(None));
        let slot = Arc::clone(&seen);
        let mut via_configured = Facade::new();
        via_configured.set_answer_provider(ConfiguredAnswerProvider::new("model-x", move |req| {
            *slot.lock().unwrap() = Some(req.clone());
            Ok(format!("model:{}", req.question))
        }));
        via_configured
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"What was agreed?","workspace_id":"w1"}}"#)
            .unwrap();
        let got = seen
            .lock()
            .unwrap()
            .clone()
            .expect("configured provider received a request");

        // The stub path (default) records the same fields through the same
        // construction in `ask`.
        let mut via_stub = Facade::new();
        via_stub
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"What was agreed?","workspace_id":"w1"}}"#)
            .unwrap();
        let session = via_stub.answers().last().unwrap();

        assert_eq!(got.question, session.question, "same question");
        assert_eq!(got.meeting_id, session.meeting_id, "same meeting scope");
        assert_eq!(got.workspace_id, session.workspace_id, "same workspace scope");
        // The shape is the golden ask params: question + scope.
        assert_eq!(got, AnswerRequest::new("What was agreed?", None, Some("w1".into())));
    }

    #[test]
    fn configured_request_carries_the_full_scope_shape() {
        let seen: Arc<Mutex<Option<AnswerRequest>>> = Arc::new(Mutex::new(None));
        let slot = Arc::clone(&seen);
        let mut facade = facade_with_meeting();
        let meeting_id = facade.meeting().unwrap().id.clone();
        facade.set_answer_provider(ConfiguredAnswerProvider::new("model-x", move |req| {
            *slot.lock().unwrap() = Some(req.clone());
            Ok("ok".into())
        }));
        let req = json!({
            "id": "a1",
            "verb": "ask",
            "params": {
                "question": "What was agreed?",
                "meeting_id": meeting_id,
                "workspace_id": "w1",
            },
        });
        facade.handle_line(&req.to_string()).unwrap();
        let got = seen
            .lock()
            .unwrap()
            .clone()
            .expect("configured provider received a request");
        // Matches the golden facade_request_ask params shape: question + both scopes.
        assert_eq!(
            got,
            AnswerRequest::new("What was agreed?", Some(meeting_id), Some("w1".into()))
        );
    }

    #[test]
    fn configured_provider_failure_maps_to_an_error_end_event() {
        let mut facade = Facade::new();
        facade.set_answer_provider(ConfiguredAnswerProvider::new("model-x", |req| {
            Err(format!("model unavailable for {}", req.question))
        }));
        facade
            .handle_line(r#"{"id":"a1","verb":"ask","params":{"question":"What was agreed?","workspace_id":"w1"}}"#)
            .unwrap();
        facade.take_events();
        assert!(facade.stream_answer("ans-1"), "failed session still streams an end");
        let events = facade.take_events();
        let ends: Vec<_> = events.iter().filter(|e| e.event == "answer_end").collect();
        assert_eq!(ends.len(), 1, "exactly one end event");
        let end = ends[0];
        assert_eq!(end.payload["answer_id"], "ans-1");
        assert!(end.payload["text"].is_null(), "no text on error");
        assert_eq!(end.payload["error"]["code"], "provider_failed");
        assert_eq!(
            end.payload["error"]["message"],
            "model unavailable for What was agreed?"
        );
    }

    // --- T45: local and cloud provider settings ---

    #[test]
    fn get_providers_lists_local_and_cloud_providers() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"p1","verb":"get_providers"}"#)
            .expect("get_providers answers");
        let value = parse(&out);
        assert_eq!(value["ok"], true);
        let providers = value["result"]["providers"].as_array().expect("providers is a list");
        assert!(!providers.is_empty(), "at least one provider is listed");
        let by_type = |providers: &[Value], ty: &str| -> Option<Value> {
            providers.iter().find(|p| p["type"].as_str() == Some(ty)).cloned()
        };
        let ollama = by_type(providers, "ollama").expect("ollama is listed");
        assert_eq!(ollama["is_local"].as_bool(), Some(true));
        assert_eq!(ollama["requires_api_key"].as_bool(), Some(false));
        let openai = by_type(providers, "openai").expect("openai is listed");
        assert_eq!(openai["is_local"].as_bool(), Some(false));
        assert_eq!(openai["requires_api_key"].as_bool(), Some(true));
        assert_eq!(openai["name"].as_str(), Some("OpenAI"));
    }

    #[test]
    fn set_provider_stores_a_valid_config_without_leaking_the_key() {
        let mut facade = Facade::new();
        // A local provider needs no key.
        let ok = facade
            .handle_line(r#"{"id":"s1","verb":"set_provider","params":{"provider_type":"ollama"}}"#)
            .unwrap();
        assert_eq!(parse(&ok)["ok"], true);
        // A cloud provider without its key is refused, and the error never
        // echoes an API key.
        let no_key = facade
            .handle_line(r#"{"id":"s2","verb":"set_provider","params":{"provider_type":"openai"}}"#)
            .unwrap();
        assert_eq!(parse(&no_key)["ok"], false);
        let no_key_value = parse(&no_key);
        let message = no_key_value["error"]["message"].as_str().unwrap();
        assert!(!message.contains("sk-"), "error must not echo an API key: {message}");
        // A cloud provider with a key is accepted.
        let with_key = facade
            .handle_line(
                r#"{"id":"s3","verb":"set_provider","params":{"provider_type":"openai","api_key":"sk-test-secret-123"}}"#,
            )
            .unwrap();
        assert_eq!(parse(&with_key)["ok"], true);
        // An unknown provider type is refused.
        let unknown = facade
            .handle_line(r#"{"id":"s4","verb":"set_provider","params":{"provider_type":"nope"}}"#)
            .unwrap();
        assert_eq!(parse(&unknown)["ok"], false);
    }

    #[test]
    fn test_connection_reports_explicit_pass_and_fail() {
        let mut facade = Facade::new();
        // A local provider with no key builds fine: explicit success feedback.
        let ok = facade
            .handle_line(
                r#"{"id":"t1","verb":"test_connection","params":{"provider_type":"ollama"}}"#,
            )
            .unwrap();
        let ok_value = parse(&ok);
        assert_eq!(ok_value["ok"], true);
        assert_eq!(ok_value["result"]["ok"], true);
        assert!(
            ok_value["result"]["message"].as_str().unwrap().contains("succeeded"),
            "success message must be explicit"
        );
        // A cloud provider without a key: explicit failure feedback, no key leaked.
        let fail = facade
            .handle_line(
                r#"{"id":"t2","verb":"test_connection","params":{"provider_type":"openai"}}"#,
            )
            .unwrap();
        let fail_value = parse(&fail);
        assert_eq!(fail_value["ok"], true);
        assert_eq!(fail_value["result"]["ok"], false);
        let message = fail_value["result"]["message"].as_str().unwrap();
        assert!(!message.is_empty(), "failure message must be explicit");
        assert!(!message.contains("sk-"), "failure message must not leak a key: {message}");
    }
    // --- T36: workspace CRUD over the Facade ---

    fn db_facade() -> Facade {
        let dir = std::env::temp_dir().join(format!("nexq-facade-test-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let mgr = DatabaseManager::new(dir).unwrap();
        Facade { db: Some(Arc::new(Mutex::new(mgr))), ..Facade::new() }
    }

    fn parse_workspace(value: &Value) -> Value {
        value.get("result").and_then(|r| r.get("workspace")).expect("workspace key").clone()
    }

    #[test]
    fn workspaces_lists_every_created_workspace_and_hides_archived_by_default() {
        let mut facade = db_facade();
        let a = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let b = parse_workspace(&parse(&facade.handle_line(r#"{"id":"2","verb":"create_workspace","params":{"name":"B"}}"#).unwrap()));
        let c = parse_workspace(&parse(&facade.handle_line(r#"{"id":"3","verb":"create_workspace","params":{"name":"C","include_general":true}}"#).unwrap()));
        let c_id = c["id"].as_str().unwrap().to_string();
        facade.handle_line(&format!(r#"{{"id":"4","verb":"archive_workspace","params":{{"id":"{}","archived":true}}}}"#, c_id)).unwrap();
        let listed_false = parse(&facade.handle_line(r#"{"id":"5","verb":"workspaces","params":{"include_archived":false}}"#).unwrap());
        let listed_true = parse(&facade.handle_line(r#"{"id":"6","verb":"workspaces","params":{"include_archived":true}}"#).unwrap());
        let ids = |v: &Value| v.get("result").and_then(|r| r.get("workspaces")).unwrap().as_array().unwrap().iter().map(|w| w["id"].as_str().unwrap().to_string()).collect::<Vec<_>>();
        assert_eq!(ids(&listed_false), vec!["general".to_string(), a["id"].as_str().unwrap().to_string(), b["id"].as_str().unwrap().to_string()]);
        assert_eq!(ids(&listed_true), vec!["general".to_string(), a["id"].as_str().unwrap().to_string(), b["id"].as_str().unwrap().to_string(), c["id"].as_str().unwrap().to_string()]);
    }

    #[test]
    fn create_workspace_refuses_bad_names_and_reuses_nothing() {
        let mut facade = db_facade();
        let none = facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"  "}}"#).unwrap();
        assert_eq!(parse(&none)["ok"], false);
        assert_eq!(parse(&none)["error"]["code"], "workspace.nameRequired");
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"2","verb":"create_workspace","params":{"name":"First"}}"#).unwrap()));
        let again = parse_workspace(&parse(&facade.handle_line(r#"{"id":"3","verb":"create_workspace","params":{"name":"First"}}"#).unwrap()));
        assert_ne!(made["id"], again["id"]);
        let too_long: String = "X".repeat(81);
        let refused = facade.handle_line(&format!(r#"{{"id":"4","verb":"create_workspace","params":{{"name":"{}"}}}}"#, too_long)).unwrap();
        assert_eq!(parse(&refused)["ok"], false);
        assert_eq!(parse(&refused)["error"]["code"], "workspace.nameTooLong");
    }

    #[test]
    fn update_workspace_renames_and_changes_only_present_fields() {
        let mut facade = db_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"First","color":"red"}}"#).unwrap()));
        let id = made["id"].as_str().unwrap();
        let renamed = parse_workspace(&parse(&facade.handle_line(&format!(r#"{{"id":"2","verb":"update_workspace","params":{{"id":"{}","name":"Renamed"}}}}"#, id)).unwrap()));
        assert_eq!(renamed["name"], "Renamed");
        assert_eq!(renamed["color"], "red");
        let gone = facade.handle_line(r#"{"id":"3","verb":"update_workspace","params":{"id":"nope","name":"X"}}"#).unwrap();
        assert_eq!(parse(&gone)["ok"], false);
        assert_eq!(parse(&gone)["error"]["code"], "workspace.gone");
    }

    #[test]
    fn archive_workspace_hides_it_and_refuses_general_and_default() {
        let mut facade = db_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let id = made["id"].as_str().unwrap();
        let archived = parse_workspace(&parse(&facade.handle_line(&format!(r#"{{"id":"2","verb":"archive_workspace","params":{{"id":"{}","archived":true}}}}"#, id)).unwrap()));
        assert_eq!(archived["archived"], true);
        let restored = parse_workspace(&parse(&facade.handle_line(&format!(r#"{{"id":"3","verb":"archive_workspace","params":{{"id":"{}","archived":false}}}}"#, id)).unwrap()));
        assert_eq!(restored["archived"], false);
        let general = facade.handle_line(r#"{"id":"4","verb":"archive_workspace","params":{"id":"general","archived":true}}"#).unwrap();
        assert_eq!(parse(&general)["ok"], false);
    }

    #[test]
    fn delete_workspace_moves_meetings_to_general_and_records_deletions() {
        let mut facade = db_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let id = made["id"].as_str().unwrap();
        let result = parse(&facade.handle_line(&format!(r#"{{"id":"2","verb":"delete_workspace","params":{{"id":"{}"}}}}"#, id)).unwrap());
        assert_eq!(result["ok"], true);
        assert_eq!(result["result"]["deleted"], 0);
        let gone = facade.handle_line(r#"{"id":"3","verb":"workspaces","params":{"include_archived":true}}"#).unwrap();
        let ids: Vec<String> = parse(&gone)["result"]["workspaces"].as_array().unwrap().iter().map(|w| w["id"].as_str().unwrap().to_string()).collect();
        assert!(!ids.contains(&id.to_string()));
    }

    #[test]
    fn delete_workspace_refuses_while_a_meeting_is_active_in_it() {
        let mut facade = db_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let id = made["id"].as_str().unwrap();
        facade.handle_line(&format!(r#"{{"id":"m1","verb":"start_meeting","params":{{"title":"Sync","workspace_id":"{}"}}}}"#, id)).unwrap();
        let made2 = parse_workspace(&parse(&facade.handle_line(r#"{"id":"2","verb":"create_workspace","params":{"name":"B"}}"#).unwrap()));
        let id2 = made2["id"].as_str().unwrap();
        let ok = facade.handle_line(&format!(r#"{{"id":"3","verb":"delete_workspace","params":{{"id":"{}"}}}}"#, id2)).unwrap();
        assert_eq!(parse(&ok)["ok"], true);
        let blocked = facade.handle_line(&format!(r#"{{"id":"4","verb":"delete_workspace","params":{{"id":"{}"}}}}"#, id)).unwrap();
        assert_eq!(parse(&blocked)["ok"], false);
        assert_eq!(parse(&blocked)["error"]["code"], "workspace.meetingRunning");
    }

    #[test]
    fn delete_workspace_refuses_general_and_the_default() {
        let mut facade = db_facade();
        let general = facade.handle_line(r#"{"id":"1","verb":"delete_workspace","params":{"id":"general","mode":"delete"}}"#).unwrap();
        assert_eq!(parse(&general)["ok"], false);
        assert_eq!(parse(&general)["error"]["code"], "workspace.generalCantDelete");
    }

    #[test]
    fn list_chats_lists_the_workspace_threads_scoped_by_workspace() {
        let mut facade = db_facade();
        let a = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let b = parse_workspace(&parse(&facade.handle_line(r#"{"id":"2","verb":"create_workspace","params":{"name":"B"}}"#).unwrap()));
        let c = parse_workspace(&parse(&facade.handle_line(r#"{"id":"3","verb":"create_workspace","params":{"name":"C"}}"#).unwrap()));
        let aid = a["id"].as_str().unwrap();
        let bid = b["id"].as_str().unwrap();
        let cid = c["id"].as_str().unwrap();
        let c1 = parse(&facade.handle_line(&format!(r#"{{"id":"4","verb":"create_chat","params":{{"workspace_id":"{}"}}}}"#, aid)).unwrap());
        let c2 = parse(&facade.handle_line(&format!(r#"{{"id":"5","verb":"create_chat","params":{{"workspace_id":"{}"}}}}"#, aid)).unwrap());
        let c3 = parse(&facade.handle_line(&format!(r#"{{"id":"6","verb":"create_chat","params":{{"workspace_id":"{}"}}}}"#, bid)).unwrap());
        let ids = |v: &Value| {
            v.get("result")
                .and_then(|r| r.get("chats"))
                .unwrap()
                .as_array()
                .unwrap()
                .iter()
                .map(|c| c["id"].as_str().unwrap().to_string())
                .collect::<Vec<_>>()
        };
        let listed_a = ids(&parse(&facade.handle_line(&format!(r#"{{"id":"7","verb":"list_chats","params":{{"workspace_id":"{}"}}}}"#, aid)).unwrap()));
        assert_eq!(listed_a.len(), 2);
        assert!(listed_a.contains(&c1["result"]["chat"]["id"].as_str().unwrap().to_string()));
        assert!(listed_a.contains(&c2["result"]["chat"]["id"].as_str().unwrap().to_string()));
        let listed_b = ids(&parse(&facade.handle_line(&format!(r#"{{"id":"8","verb":"list_chats","params":{{"workspace_id":"{}"}}}}"#, bid)).unwrap()));
        assert_eq!(listed_b, vec![c3["result"]["chat"]["id"].as_str().unwrap().to_string()]);
        let listed_c = ids(&parse(&facade.handle_line(&format!(r#"{{"id":"9","verb":"list_chats","params":{{"workspace_id":"{}"}}}}"#, cid)).unwrap()));
        assert!(listed_c.is_empty());
    }

    #[test]
    fn create_chat_creates_a_thread_in_the_workspace() {
        let mut facade = db_facade();
        let ws = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let id = ws["id"].as_str().unwrap();
        let made = parse(&facade.handle_line(&serde_json::to_string(&json!({
            "id": "2",
            "verb": "create_chat",
            "params": {
                "workspace_id": id,
                "provider": "claude",
                "model": "opus",
                "effort": "deep",
            }
        })).unwrap()).unwrap());
        let chat = made["result"]["chat"].clone();
        assert_eq!(chat["workspace_id"], id);
        assert_eq!(chat["provider"], "claude");
        assert_eq!(chat["model"], "opus");
        assert_eq!(chat["effort"], "deep");
        assert_eq!(chat["depth"], "balanced");
        assert_eq!(chat["title"], "");
        assert_eq!(chat["message_count"], 0);
        let listed = parse(&facade.handle_line(&serde_json::to_string(&json!({
            "id": "3",
            "verb": "list_chats",
            "params": {"workspace_id": id},
        })).unwrap()).unwrap());
        assert_eq!(listed["result"]["chats"].as_array().unwrap().len(), 1);
    }

    #[test]
    fn create_chat_refuses_a_missing_or_blank_workspace() {
        let mut facade = db_facade();
        let none = facade.handle_line(r#"{"id":"1","verb":"create_chat","params":{}}"#).unwrap();
        assert_eq!(parse(&none)["ok"], false);
        assert_eq!(parse(&none)["error"]["code"], "bad_request");
        let blank = facade.handle_line(r#"{"id":"2","verb":"create_chat","params":{"workspace_id":"  "}}"#).unwrap();
        assert_eq!(parse(&blank)["ok"], false);
        let unknown = facade.handle_line(r#"{"id":"3","verb":"create_chat","params":{"workspace_id":"nope"}}"#).unwrap();
        assert_eq!(parse(&unknown)["ok"], false);
    }

    #[test]
    fn list_chats_refuses_a_missing_or_blank_workspace() {
        let mut facade = db_facade();
        let none = facade.handle_line(r#"{"id":"1","verb":"list_chats","params":{}}"#).unwrap();
        assert_eq!(parse(&none)["ok"], false);
        assert_eq!(parse(&none)["error"]["code"], "bad_request");
        let blank = facade.handle_line(r#"{"id":"2","verb":"list_chats","params":{"workspace_id":""}}"#).unwrap();
        assert_eq!(parse(&blank)["ok"], false);
        assert_eq!(parse(&blank)["error"]["code"], "bad_request");
    }

    #[test]
    fn workspaces_unavailable_when_no_database_is_open() {
        let mut facade = Facade::new();
        let listed = facade.handle_line(r#"{"id":"1","verb":"workspaces"}"#).unwrap();
        assert_eq!(parse(&listed)["ok"], false);
        assert_eq!(parse(&listed)["error"]["code"], "workspace.unavailable");
    }

    // --- T38: library roots and index status over the Facade ---

    fn lib_facade() -> Facade {
        let mut facade = db_facade();
        let temp = std::env::temp_dir().join(format!("nexq-lib-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&temp).unwrap();
        let sources = Arc::new(RwLock::new(PersonalSourcesConfig {
            notes_folders: vec![NotesFolder {
                id: "f1".into(),
                label: "Notes".into(),
                path: temp.to_string_lossy().into_owned(),
                enabled: true,
            }],
            ..Default::default()
        }));
        facade.personal_sources = Some(sources);
        facade.context = Some(Arc::new(Mutex::new(ContextManager::new())));
        facade.hub = Some(ChatHub::new());
        facade
    }

    #[test]
    fn list_library_shows_items_and_the_workspaces_using_them() {
        let mut facade = lib_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let ws = made["id"].as_str().unwrap().to_string();
        let added = parse(&facade.handle_line(&format!(
            r#"{{"id":"2","verb":"add_workspace_item","params":{{"id":"{}","kind":"folder","ref_id":"f1","label":"My Notes"}}}}"#,
            ws
        )).unwrap());
        assert_eq!(added["ok"], true);
        let listed = parse(&facade.handle_line(r#"{"id":"3","verb":"list_library"}"#).unwrap());
        assert_eq!(listed["ok"], true);
        let items = listed["result"].as_array().expect("library is a list");
        let f1 = items.iter().find(|i| i["ref_id"] == "f1").expect("f1 is in the library");
        assert_eq!(f1["kind"], "folder");
        assert_eq!(f1["workspace_ids"], json!([ws]));
        assert_eq!(f1["name"], "Notes");
    }

    #[test]
    fn add_workspace_item_refuses_an_item_not_in_sources() {
        let mut facade = lib_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let ws = made["id"].as_str().unwrap().to_string();
        let refused = parse(&facade.handle_line(&format!(
            r#"{{"id":"2","verb":"add_workspace_item","params":{{"id":"{}","kind":"folder","ref_id":"ghost"}}}}"#,
            ws
        )).unwrap());
        assert_eq!(refused["ok"], false);
        assert_eq!(refused["error"]["code"], "workspace.itemNotInSources");
    }

    #[test]
    fn add_workspace_item_refuses_bad_fields() {
        let mut facade = lib_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let ws = made["id"].as_str().unwrap().to_string();
        let none = parse(&facade.handle_line(r#"{"id":"2","verb":"add_workspace_item","params":{"kind":"folder"}}"#).unwrap());
        assert_eq!(none["ok"], false);
        assert_eq!(none["error"]["code"], "bad_request");
        let unknown_kind = parse(&facade.handle_line(&format!(
            r#"{{"id":"3","verb":"add_workspace_item","params":{{"id":"{}","kind":"blob","ref_id":"f1"}}}}"#,
            ws
        )).unwrap());
        assert_eq!(unknown_kind["ok"], false);
        assert_eq!(unknown_kind["error"]["code"], "bad_request");
    }

    #[test]
    fn remove_workspace_item_removes_the_membership() {
        let mut facade = lib_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let ws = made["id"].as_str().unwrap().to_string();
        facade.handle_line(&format!(
            r#"{{"id":"2","verb":"add_workspace_item","params":{{"id":"{}","kind":"folder","ref_id":"f1"}}}}"#,
            ws
        )).unwrap();
        let removed = parse(&facade.handle_line(&format!(
            r#"{{"id":"3","verb":"remove_workspace_item","params":{{"id":"{}","kind":"folder","ref_id":"f1"}}}}"#,
            ws
        )).unwrap());
        assert_eq!(removed["ok"], true);
        let listed = parse(&facade.handle_line(r#"{"id":"4","verb":"list_library"}"#).unwrap());
        let items = listed["result"].as_array().expect("library is a list");
        let f1 = items.iter().find(|i| i["ref_id"] == "f1").expect("f1 stays in the library, unfiled");
        assert_eq!(f1["workspace_ids"], json!([]), "the membership is gone so f1 is unfiled");
    }

    #[test]
    fn get_index_status_reports_the_workspace_index() {
        let mut facade = lib_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let ws = made["id"].as_str().unwrap().to_string();
        let status = parse(&facade.handle_line(&format!(
            r#"{{"id":"2","verb":"get_index_status","params":{{"id":"{}"}}}}"#,
            ws
        )).unwrap());
        assert_eq!(status["ok"], true);
        assert_eq!(status["result"]["workspace_id"], ws);
        assert_eq!(status["result"]["state"], "idle");
        assert_eq!(status["result"]["done"], 0);
        assert_eq!(status["result"]["total"], 0);
        assert_eq!(status["result"]["passages"], 0);
        assert!(status["result"]["folders"].as_array().unwrap().is_empty());
    }

    #[test]
    fn rescan_workspace_queues_a_rescan() {
        let mut facade = lib_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let ws = made["id"].as_str().unwrap().to_string();
        let res = parse(&facade.handle_line(&format!(
            r#"{{"id":"2","verb":"rescan_workspace","params":{{"id":"{}"}}}}"#,
            ws
        )).unwrap());
        assert_eq!(res["ok"], true);
    }

    #[test]
    fn rescan_workspace_refuses_an_unknown_workspace() {
        let mut facade = lib_facade();
        let res = parse(&facade.handle_line(r#"{"id":"1","verb":"rescan_workspace","params":{"id":"nope"}}"#).unwrap());
        assert_eq!(res["ok"], false);
        assert_eq!(res["error"]["code"], "workspace.gone");
    }

    // --- T39: library snippets and search over the Facade ---

    #[test]
    fn add_workspace_text_creates_a_note_that_can_be_read_and_edited() {
        let mut facade = lib_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let ws = made["id"].as_str().unwrap().to_string();
        let created = parse(&facade.handle_line(&format!(
            r##"{{"id":"2","verb":"add_workspace_text","params":{{"id":"{}","title":"Notes","markdown":"# Acme\nThe pricing is settled."}}}}"##,
            ws
        )).unwrap());
        assert_eq!(created["ok"], true);
        let note_id = created["result"]["id"].as_str().expect("note id").to_string();

        let got = parse(&facade.handle_line(&format!(
            r#"{{"id":"3","verb":"get_workspace_note","params":{{"ref_id":"{}"}}}}"#,
            note_id
        )).unwrap());
        assert_eq!(got["ok"], true);
        assert_eq!(got["result"]["title"], "Notes");
        assert!(got["result"]["text"].as_str().unwrap().contains("pricing is settled"));

        let edited = parse(&facade.handle_line(&format!(
            r##"{{"id":"4","verb":"update_workspace_note","params":{{"ref_id":"{}","title":"Notes","markdown":"# Acme\nThe budget is settled."}}}}"##,
            note_id
        )).unwrap());
        assert_eq!(edited["ok"], true);
        let got = parse(&facade.handle_line(&format!(
            r#"{{"id":"5","verb":"get_workspace_note","params":{{"ref_id":"{}"}}}}"#,
            note_id
        )).unwrap());
        assert_eq!(got["result"]["text"], "# Acme\nThe budget is settled.");
    }

    #[test]
    fn update_workspace_note_refuses_empty_text_and_an_unknown_note() {
        let mut facade = lib_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let ws = made["id"].as_str().unwrap().to_string();
        let created = parse(&facade.handle_line(&format!(
            r#"{{"id":"2","verb":"add_workspace_text","params":{{"id":"{}","title":"Notes","markdown":"before"}}}}"#,
            ws
        )).unwrap());
        assert_eq!(created["ok"], true);
        let note_id = created["result"]["id"].as_str().unwrap();
        let refused = parse(&facade.handle_line(&format!(
            r#"{{"id":"3","verb":"update_workspace_note","params":{{"ref_id":"{}","title":"Notes","markdown":"   "}}}}"#,
            note_id
        )).unwrap());
        assert_eq!(refused["ok"], false);
        assert_eq!(refused["error"]["code"], "library.noteNeedsText");
        let unknown = parse(&facade.handle_line(r#"{"id":"4","verb":"update_workspace_note","params":{"ref_id":"ghost","title":"x","markdown":"y"}}"#).unwrap());
        assert_eq!(unknown["ok"], false);
        assert_eq!(unknown["error"]["code"], "library.noteGone");
    }

    #[test]
    fn get_workspace_note_refuses_an_unknown_note() {
        let mut facade = lib_facade();
        let got = parse(&facade.handle_line(r#"{"id":"1","verb":"get_workspace_note","params":{"ref_id":"ghost"}}"#).unwrap());
        assert_eq!(got["ok"], false);
        assert_eq!(got["error"]["code"], "library.noteGone");
    }

    #[test]
    fn search_finds_passages_in_its_own_workspace_and_not_another() {
        let mut facade = lib_facade();
        let w1 = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"One"}}"#).unwrap()))["id"].as_str().unwrap().to_string();
        let w2 = parse_workspace(&parse(&facade.handle_line(r#"{"id":"2","verb":"create_workspace","params":{"name":"Two"}}"#).unwrap()))["id"].as_str().unwrap().to_string();
        // two snippets (notes/documents) created and filed in w1
        let d1 = parse(&facade.handle_line(&format!(
            r#"{{"id":"3","verb":"add_workspace_text","params":{{"id":"{}","title":"Pricing","markdown":"zebracanary pricing plan"}}}}"#,
            w1
        )).unwrap())["result"]["id"].as_str().unwrap().to_string();
        let d2 = parse(&facade.handle_line(&format!(
            r#"{{"id":"4","verb":"add_workspace_text","params":{{"id":"{}","title":"Contract","markdown":"契約更新について"}}}}"#,
            w1
        )).unwrap())["result"]["id"].as_str().unwrap().to_string();
        // simulate the indexer having recorded both snippets
        {
            let db = facade.db.as_ref().unwrap().lock().unwrap();
            let conn = db.connection();
            conn.execute(
                "INSERT INTO search_passages(kind, ref_id, title, text, cjk) VALUES ('document',?1,'Pricing','zebracanary pricing plan',0)",
                rusqlite::params![&d1],
            ).unwrap();
            conn.execute(
                "INSERT INTO search_passages(kind, ref_id, title, text, cjk) VALUES ('document',?1,'Contract','契約更新について',1)",
                rusqlite::params![&d2],
            ).unwrap();
        }

        let hits = |facade: &mut Facade, ws: &str, q: &str| -> Value {
            parse(&facade.handle_line(&format!(
                r#"{{"id":1,"verb":"search","params":{{"id":"{}","query":"{}"}}}}"#,
                ws, q
            )).unwrap())
        };
        let r1 = hits(&mut facade, &w1, "pricing");
        assert_eq!(r1["ok"], true);
        let ids: Vec<String> = r1["result"].as_array().unwrap().iter().map(|p| p["ref_id"].as_str().unwrap().to_string()).collect();
        assert_eq!(ids, vec![d1.clone()]);
        let r2 = hits(&mut facade, &w1, "契約更");
        assert_eq!(r2["ok"], true);
        let ids: Vec<String> = r2["result"].as_array().unwrap().iter().map(|p| p["ref_id"].as_str().unwrap().to_string()).collect();
        assert_eq!(ids, vec![d2.clone()]);
        // scoped to the workspace: w2 holds no snippets
        let r3 = hits(&mut facade, &w2, "pricing");
        assert_eq!(r3["ok"], true);
        assert!(r3["result"].as_array().unwrap().is_empty());
    }

    #[test]
    fn search_refuses_missing_fields() {
        let mut facade = lib_facade();
        let made = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"A"}}"#).unwrap()));
        let ws = made["id"].as_str().unwrap().to_string();
        let no_query = parse(&facade.handle_line(&format!(r#"{{"id":"2","verb":"search","params":{{"id":"{}"}}}}"#, ws)).unwrap());
        assert_eq!(no_query["ok"], false);
        assert_eq!(no_query["error"]["code"], "bad_request");
        let no_id = parse(&facade.handle_line(r#"{"id":"3","verb":"search","params":{"query":"x"}}"#).unwrap());
        assert_eq!(no_id["ok"], false);
        assert_eq!(no_id["error"]["code"], "bad_request");
    }

    // --- T40: answers cite their sources ---

    /// File a note in `workspace_id` and record a matching search passage;
    /// returns the document's id (the passage ref_id).
    fn insert_passage(facade: &mut Facade, workspace_id: &str, title: &str, text: &str) -> String {
        let doc_id = parse(&facade.handle_line(&format!(
            r#"{{"id":"1","verb":"add_workspace_text","params":{{"id":"{}","title":"{}","markdown":"{}"}}}}"#,
            workspace_id, title, text
        )).unwrap())["result"]["id"].as_str().unwrap().to_string();
        let db = facade.db.as_ref().unwrap().lock().unwrap();
        let conn = db.connection();
        conn.execute(
            "INSERT INTO search_passages(kind, ref_id, title, text, cjk) VALUES ('document',?1,?2,?3,0)",
            rusqlite::params![&doc_id, title, text],
        ).unwrap();
        doc_id
    }

    fn ask_end_sources(facade: &mut Facade, workspace_id: &str, question: &str) -> Value {
        let out = parse(&facade.handle_line(&format!(
            r#"{{"id":"2","verb":"ask","params":{{"question":"{}","workspace_id":"{}"}}}}"#,
            question, workspace_id
        )).unwrap());
        assert_eq!(out["ok"], true);
        let answer_id = out["result"]["answer_id"].as_str().unwrap().to_string();
        assert!(facade.stream_answer(&answer_id), "failed session still streams an end");
        let events = facade.take_events();
        let ends: Vec<_> = events.iter().filter(|e| e.event == "answer_end").collect();
        assert_eq!(ends.len(), 1, "exactly one end event");
        ends[0].payload.clone()
    }

    #[test]
    fn ask_end_includes_sources_when_the_workspace_has_matching_passages() {
        let mut facade = lib_facade();
        let w1 = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"One"}}"#).unwrap()))["id"].as_str().unwrap().to_string();
        let d1 = insert_passage(&mut facade, &w1, "Pricing", "zebracanary pricing plan");

        let end = ask_end_sources(&mut facade, &w1, "pricing");
        let sources = end.get("sources").and_then(Value::as_array).expect("sources is an array");
        assert!(!sources.is_empty(), "the answer cites the matching library passage");
        let cited = sources.iter().find(|s| s.get("ref_id").and_then(Value::as_str) == Some(&d1)).expect("the passage is cited");
        assert_eq!(cited.get("title").and_then(Value::as_str), Some("Pricing"));
        assert!(cited.get("snippet").and_then(Value::as_str).unwrap().contains("pricing"));
    }

    #[test]
    fn ask_end_has_empty_sources_for_an_out_of_library_question() {
        let mut facade = lib_facade();
        let w1 = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"One"}}"#).unwrap()))["id"].as_str().unwrap().to_string();

        let end = ask_end_sources(&mut facade, &w1, "pricing");
        let sources = end.get("sources").and_then(Value::as_array).expect("sources is an array");
        assert!(sources.is_empty(), "out-of-library questions do not invent sources");
    }

    #[test]
    fn ask_sources_do_not_leak_into_another_workspace() {
        let mut facade = lib_facade();
        let w1 = parse_workspace(&parse(&facade.handle_line(r#"{"id":"1","verb":"create_workspace","params":{"name":"One"}}"#).unwrap()))["id"].as_str().unwrap().to_string();
        let w2 = parse_workspace(&parse(&facade.handle_line(r#"{"id":"2","verb":"create_workspace","params":{"name":"Two"}}"#).unwrap()))["id"].as_str().unwrap().to_string();
        insert_passage(&mut facade, &w1, "Pricing", "zebracanary pricing plan");

        let end = ask_end_sources(&mut facade, &w2, "pricing");
        let sources = end.get("sources").and_then(Value::as_array).expect("sources is an array");
        assert!(sources.is_empty(), "workspace isolation still holds under retrieval");
    }

    // --- T47: automatic model selection ---

    /// A router auto-detected to a provider with a model chosen.
    fn router_with(provider_type: &str, model: &str) -> LLMRouter {
        let mut router = LLMRouter::new();
        let config = ProviderConfig {
            provider_type: provider_type.to_string(),
            api_key: if provider_type == "openai" {
                Some("sk-test".to_string())
            } else {
                None
            },
            base_url: None,
            auth_type: None,
            auth_value: None,
            auth_header: None,
            thinking: Default::default(),
            extra_request_json: None,
        };
        router.set_provider(config).expect("provider builds");
        router.set_active_model(model.to_string());
        router
    }

    #[test]
    fn get_automatic_model_uses_the_active_provider_when_none_is_named() {
        let mut facade = Facade::new();
        facade.llm = Some(Arc::new(Mutex::new(router_with("ollama", "llama3.2"))));
        let out = facade
            .handle_line(r#"{"id":"a1","verb":"get_automatic_model","params":{"provider":null}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], true);
        let result = value["result"].as_object().expect("result is an object");
        assert_eq!(result.get("provider").and_then(Value::as_str), Some("ollama"));
        assert_eq!(result.get("model").and_then(Value::as_str), Some("llama3.2"));
    }

    #[test]
    fn get_automatic_model_reports_the_named_provider() {
        let mut facade = Facade::new();
        facade.llm = Some(Arc::new(Mutex::new(router_with("openai", "gpt-5"))));
        let out = facade
            .handle_line(r#"{"id":"a2","verb":"get_automatic_model","params":{"provider":"openai"}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], true);
        assert_eq!(value["result"]["provider"], "openai");
        assert_eq!(value["result"]["model"], "gpt-5");
    }

    #[test]
    fn get_automatic_model_is_null_without_a_router() {
        let mut facade = Facade::new();
        let out = facade.handle_line(r#"{"id":"a3","verb":"get_automatic_model"}"#).unwrap();
        assert_eq!(parse(&out)["result"], Value::Null);
    }

    #[test]
    fn get_automatic_model_is_null_when_the_automatic_pick_is_not_usable() {
        // Ollama requires a model id but none is chosen: automatic fails, no fallback.
        let mut facade = Facade::new();
        let mut router = LLMRouter::new();
        router
            .set_provider(ProviderConfig {
                provider_type: "ollama".to_string(),
                api_key: None,
                base_url: None,
                auth_type: None,
                auth_value: None,
                auth_header: None,
                thinking: Default::default(),
                extra_request_json: None,
            })
            .expect("ollama builds");
        // active_model stays empty
        facade.llm = Some(Arc::new(Mutex::new(router)));
        let out = facade
            .handle_line(r#"{"id":"a4","verb":"get_automatic_model","params":{"provider":"ollama"}}"#)
            .unwrap();
        assert_eq!(parse(&out)["result"], Value::Null);
    }

    // --- T48: import recordings over the Facade ---

    #[test]
    fn start_import_rejects_a_file_that_is_not_audio_or_video() {
        let mut facade = Facade::new();
        let dir = std::env::temp_dir().join(format!("nexq-facade-import-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let doc = dir.join("notes.pdf");
        std::fs::write(&doc, b"not audio").unwrap();
        let req = serde_json::json!({
            "id": "i1",
            "verb": "start_import",
            "params": {
                "path": doc,
                "start_time": "2026-03-14T15:00:00+00:00",
                "language": "en-US",
                "provider": "deepgram",
            },
        });
        let out = facade.handle_line(&serde_json::to_string(&req).unwrap()).unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "import.notMedia");
    }

    #[test]
    fn start_import_rejects_a_missing_file() {
        let mut facade = Facade::new();
        let req = serde_json::json!({
            "id": "i2",
            "verb": "start_import",
            "params": {
                "path": "C:\\no\\such\\file.wav",
                "start_time": "2026-03-14T15:00:00+00:00",
                "language": "en-US",
                "provider": "deepgram",
            },
        });
        let out = facade.handle_line(&serde_json::to_string(&req).unwrap()).unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert!(
            value["error"]["code"] == "import.notMedia" || value["error"]["code"] == "import.fileGone",
            "{value}"
        );
    }

    #[test]
    fn start_import_rejects_a_bad_date_and_an_empty_language() {
        let dir = std::env::temp_dir().join(format!("nexq-facade-date-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let audio = dir.join("a.wav");
        std::fs::write(&audio, b"placeholder").unwrap();
        let mut facade = Facade::new();
        let req = serde_json::json!({
            "id": "i3",
            "verb": "start_import",
            "params": {
                "path": audio,
                "start_time": "not-a-date",
                "language": "en-US",
                "provider": "deepgram",
            },
        });
        let out = facade.handle_line(&serde_json::to_string(&req).unwrap()).unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "import.badDate");

        let req = serde_json::json!({
            "id": "i4",
            "verb": "start_import",
            "params": {
                "path": audio,
                "start_time": "2026-03-14T15:00:00+00:00",
                "language": "",
                "provider": "deepgram",
            },
        });
        let out = facade.handle_line(&serde_json::to_string(&req).unwrap()).unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "import.pickLanguage");
    }

    #[test]
    fn start_import_queues_an_import_job_and_reports_it() {
        use crate::jobs::store;
        let conn = std::sync::Mutex::new(rusqlite::Connection::open_in_memory().unwrap());
        {
            let c = conn.lock().unwrap();
            c.execute_batch("CREATE TABLE IF NOT EXISTS meetings (id TEXT PRIMARY KEY)").unwrap();
            store::migrate(&c).unwrap();
        }
        let db: Arc<dyn crate::jobs::engine::JobDb> = Arc::new(conn);
        let engine = Arc::new(crate::jobs::engine::Engine::new(
            db,
            Arc::new(|| false),
            Arc::new(|_| {}),
            Arc::new(|_| Err(crate::jobs::engine::JobError::Cancelled)),
        ));
        let runner = Arc::new(crate::jobs::runner::JobRunner::new(engine));
        crate::jobs::runner::install_for_test(runner);

        let dir = std::env::temp_dir().join(format!("nexq-facade-import-ok-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let audio = dir.join("planning.wav");
        std::fs::write(&audio, b"placeholder").unwrap();

        let mut facade = Facade::new();
        let req = serde_json::json!({
            "id": "i7",
            "verb": "start_import",
            "params": {
                "path": audio,
                "title": "Planning call",
                "start_time": "2026-03-14T15:00:00+00:00",
                "language": "en-US",
                "provider": "deepgram",
            },
        });
        let out = facade.handle_line(&serde_json::to_string(&req).unwrap()).unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], true, "{value}");
        let job_id = value["result"]["id"].as_str().expect("job id").to_string();
        assert!(!job_id.is_empty());
        assert_eq!(value["result"]["kind"], "import");

        let runner = crate::jobs::runner::global().expect("runner installed");
        let jobs = runner.engine().open_jobs();
        assert_eq!(jobs.len(), 1);
        assert_eq!(jobs[0].id, job_id);
        assert_eq!(jobs[0].kind, crate::jobs::JobKind::Import);
    }

    #[test]
    fn probe_media_file_reports_a_common_audio_file() {
        let dir = std::env::temp_dir().join(format!("nexq-facade-probe-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let wav = dir.join("song.wav");
        let spec = hound::WavSpec {
            channels: 1,
            sample_rate: 16_000,
            bits_per_sample: 16,
            sample_format: hound::SampleFormat::Int,
        };
        let mut writer = hound::WavWriter::create(&wav, spec).unwrap();
        for _ in 0..16_000 {
            writer.write_sample(0).unwrap();
        }
        writer.finalize().unwrap();

        let mut facade = Facade::new();
        let req = serde_json::json!({
            "id": "p1",
            "verb": "probe_media_file",
            "params": { "path": wav },
        });
        let out = facade.handle_line(&serde_json::to_string(&req).unwrap()).unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], true, "{value}");
        assert_eq!(value["result"]["format"], "WAV");
        assert!(value["result"]["file_name"].as_str().unwrap().ends_with(".wav"));
        assert!(value["result"]["size_bytes"].as_u64().unwrap() > 0);
    }

    #[test]
    fn probe_media_file_rejects_a_file_that_is_not_audio() {
        let mut facade = Facade::new();
        let dir = std::env::temp_dir().join(format!("nexq-facade-probe-bad-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let doc = dir.join("notes.pdf");
        std::fs::write(&doc, b"not audio").unwrap();
        let req = serde_json::json!({
            "id": "p2",
            "verb": "probe_media_file",
            "params": { "path": doc },
        });
        let out = facade.handle_line(&serde_json::to_string(&req).unwrap()).unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "import.notMedia");
    }

    // --- T49: export transcripts and notes over the Facade ---

    #[test]
    fn export_meeting_without_the_database_reports_not_ready() {
        let mut facade = Facade::new();
        let req = serde_json::json!({
            "id": "e1",
            "verb": "export_meeting",
            "params": {
                "meeting_id": "m1",
                "workspace_id": "w1",
                "extension": "md",
            },
        });
        let out = facade.handle_line(&serde_json::to_string(&req).unwrap()).unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "database.notReady");
    }

    #[test]
    fn export_meeting_needs_a_chosen_export_folder() {
        let mut facade = db_facade();
        // Nothing is chosen in the credential store yet.
        let req = serde_json::json!({
            "id": "e2",
            "verb": "export_meeting",
            "params": {
                "meeting_id": "m1",
                "workspace_id": "w1",
                "extension": "md",
            },
        });
        let out = facade.handle_line(&serde_json::to_string(&req).unwrap()).unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "export.noFolder");
    }

    // --- T51: list meetings over the Facade ---

    fn meeting_ids(value: &Value) -> Vec<String> {
        value
            .get("result")
            .and_then(|r| r.get("meetings"))
            .unwrap()
            .as_array()
            .unwrap()
            .iter()
            .map(|m| m["id"].as_str().unwrap().to_string())
            .collect()
    }

    fn seed_meeting(conn: &rusqlite::Connection, id: &str, title: &str, start_time: &str, workspace_id: &str) {
        conn.execute(
            "INSERT INTO meetings (id, title, start_time, workspace_id) VALUES (?1, ?2, ?3, ?4)",
            rusqlite::params![id, title, start_time, workspace_id],
        )
        .unwrap();
    }

    #[test]
    fn list_meetings_lists_meetings_newest_first() {
        let dir = std::env::temp_dir().join(format!("nexq-facade-test-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let mgr = DatabaseManager::new(dir).unwrap();
        let conn = mgr.connection();
        seed_meeting(conn, "m1", "First", "2026-03-01T09:00:00+00:00", "ws-a");
        seed_meeting(conn, "m2", "Second", "2026-03-02T10:00:00+00:00", "ws-b");
        let mut facade = Facade {
            db: Some(Arc::new(Mutex::new(mgr))),
            ..Facade::new()
        };
        let listed = parse(
            &facade
                .handle_line(r#"{"id":"1","verb":"list_meetings","params":{}}"#)
                .unwrap(),
        );
        assert_eq!(meeting_ids(&listed), vec!["m2", "m1"]);
        assert_eq!(
            listed["result"]["meetings"][0]["workspace_id"],
            "ws-b",
            "the row keeps its real workspace"
        );
    }

    #[test]
    fn list_meetings_filters_by_workspace_and_date() {
        let dir = std::env::temp_dir().join(format!("nexq-facade-test-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let mgr = DatabaseManager::new(dir).unwrap();
        let conn = mgr.connection();
        seed_meeting(conn, "m1", "First", "2026-03-01T09:00:00+00:00", "ws-a");
        seed_meeting(conn, "m2", "Second", "2026-03-05T10:00:00+00:00", "ws-a");
        seed_meeting(conn, "m3", "Third", "2026-03-03T11:00:00+00:00", "ws-b");
        let mut facade = Facade {
            db: Some(Arc::new(Mutex::new(mgr))),
            ..Facade::new()
        };
        let by_workspace = parse(
            &facade
                .handle_line(
                    r#"{"id":"1","verb":"list_meetings","params":{"workspace_id":"ws-a"}}"#,
                )
                .unwrap(),
        );
        assert_eq!(meeting_ids(&by_workspace), vec!["m2", "m1"]);
        let by_date = parse(
            &facade
                .handle_line(
                    r#"{"id":"2","verb":"list_meetings","params":{"after":"2026-03-02","before":"2026-03-04"}}"#,
                )
                .unwrap(),
        );
        assert_eq!(meeting_ids(&by_date), vec!["m3"]);
        let none = parse(
            &facade
                .handle_line(
                    r#"{"id":"3","verb":"list_meetings","params":{"workspace_id":"ws-b","after":"2026-03-04"}}"#,
                )
                .unwrap(),
        );
        assert_eq!(meeting_ids(&none), Vec::<String>::new());
    }

    #[test]
    fn list_meetings_without_the_database_reports_not_ready() {
        let mut facade = Facade::new();
        let out = facade
            .handle_line(r#"{"id":"1","verb":"list_meetings","params":{}}"#)
            .unwrap();
        let value = parse(&out);
        assert_eq!(value["ok"], false);
        assert_eq!(value["error"]["code"], "workspace.unavailable");
    }

}

