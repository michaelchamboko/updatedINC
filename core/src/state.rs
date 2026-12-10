use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize};
use std::sync::{Arc, Mutex};

use crate::audio::AudioCaptureManager;
use crate::context::ContextManager;
use crate::credentials::CredentialManager;
use crate::db::DatabaseManager;
use crate::intelligence::IntelligenceEngine;
use crate::llm::cli_agent::manager::{AgentSessionManager, NoopStatusSink};
use crate::llm::cli_agent::settings::CliSettings;
use crate::llm::cli_agent::spawner::CliSpawner;
use crate::llm::cli_agent::routing::{CachedFallback, HealthTracker, MeetingSessions};
use crate::llm::gemini_cache::ScopedCache;
use crate::llm::openrouter_models::OpenRouterModelCache;
use crate::llm::LLMRouter;
use crate::rag::RagManager;
use crate::sources::config::{McpServer, PersonalSourcesConfig};
use crate::translation::TranslationRouter;
use crate::translation::opus_mt_manager::OpusMtManager;
use crate::stt::groq_whisper::GroqConfig;
use crate::stt::local_engines::ModelManager;
use crate::stt::provider::DualPassConfig;
use crate::stt::STTRouter;
use std::sync::RwLock;

use serde::{Deserialize, Serialize};

/// The one `AppState` after startup, for code that has no Tauri handle.
static SHARED: std::sync::OnceLock<std::sync::Arc<AppState>> = std::sync::OnceLock::new();

/// Publishes the process-wide state once at startup (headless or Tauri setup).
pub fn install_shared(state: std::sync::Arc<AppState>) {
    let _ = SHARED.set(state);
}

/// The process-wide state, if startup installed it.
pub fn shared() -> Option<&'static AppState> {
    SHARED.get().map(|a| a.as_ref())
}

/// The process-wide state; panics if startup has not installed it yet.
pub fn shared_or_die() -> &'static AppState {
    shared().expect("AppState::install_shared at startup")
}

/// Recording info captured when stop_capture runs, consumed by end_meeting
/// to trigger the post-meeting processing pipeline.
pub struct PendingRecording {
    /// Path to the raw WAV file
    pub wav_path: PathBuf,
    /// Unix epoch milliseconds when recording started
    pub start_time_ms: u64,
}

/// Active scenario prompts pushed from the frontend when a meeting starts.
/// The intelligence pipeline reads these instead of hardcoded prompt_templates.
#[derive(Default)]
pub struct ActiveScenario {
    pub system_prompt: String,
    pub summary_prompt: String,
    pub question_detection_prompt: String,
    pub speaker_context: String,
}

/// Central application state managed by Tauri.
/// Each manager is wrapped in Option<Arc<Mutex<>>> so sub-PRDs can
/// initialize their own managers independently.
///
/// Audio uses Arc<Mutex<Option<...>>> so commands can always acquire the lock
/// and then check/initialize the manager within.
pub struct AppState {
    pub database: Option<Arc<Mutex<DatabaseManager>>>,
    /// Read-only connections for reads that must not wait for the shared one (the live path, the rail).
    pub readers: Option<Arc<crate::db::readers::ReaderPool>>,
    pub audio: Arc<Mutex<Option<AudioCaptureManager>>>,
    pub stt: Option<Arc<Mutex<STTRouter>>>,
    pub llm: Option<Arc<Mutex<LLMRouter>>>,
    pub intelligence: Option<Arc<Mutex<IntelligenceEngine>>>,
    pub context: Option<Arc<Mutex<ContextManager>>>,
    pub credentials: Option<Arc<Mutex<CredentialManager>>>,
    pub model_manager: Option<Arc<Mutex<ModelManager>>>,
    pub rag: Option<Arc<Mutex<RagManager>>>,
    pub translation: Option<Arc<Mutex<TranslationRouter>>>,
    pub opus_mt_manager: Option<Arc<Mutex<OpusMtManager>>>,
    pub whisper_config: Arc<RwLock<DualPassConfig>>,
    /// Shared Groq Whisper config — read by running providers on each API call,
    /// written by IPC commands. Allows live config updates mid-meeting.
    pub shared_groq_config: Arc<RwLock<GroqConfig>>,
    /// Universal pause threshold for transcript line-breaking (ms).
    /// Read lock-free by the system STT task; written by the settings IPC.
    pub pause_threshold_ms: Arc<AtomicU64>,
    /// Which Live Monitor run is current. Every start and every stop moves it on; a monitor thread
    /// keeps going only while it still holds the current number, so a stale thread or start can't
    /// bring a stopped monitor back.
    pub device_monitor_run: Arc<AtomicU64>,
    /// Per-party mute flags — when true, audio is NOT forwarded to the STT engine.
    /// Audio levels + recording continue unaffected.
    pub you_muted: Arc<AtomicBool>,
    pub them_muted: Arc<AtomicBool>,
    /// Remove the other side's voice that the mic picks up from the speakers
    /// (audio::echo_cancel). Read per chunk, so it applies mid-meeting.
    pub echo_cancellation: Arc<AtomicBool>,
    /// Which audio "Them" listens to: all system audio or one app (audio::per_app).
    pub them_source: Arc<Mutex<crate::audio::per_app::ThemSourceState>>,
    /// "Tell speakers apart on this PC" (off until the user turns it on).
    /// Read when capture starts: a meeting keeps the choice it began with.
    pub local_diarization: Arc<AtomicBool>,
    /// "Recognize people I've named" (speaker memory; off until the user turns it on).
    /// Read when a meeting starts (the worker collects voiceprints) and when it ends.
    pub speaker_memory: Arc<AtomicBool>,
    /// Counts the times people were forgotten ("Forget" one person, everyone, or turning the switch off). A speakers
    /// job notes it at its start and writes nothing at its end when it moved (it would bring back what was forgotten).
    pub speaker_forget_generation: Arc<AtomicU64>,
    /// The running meeting's speaker worker (with the meeting's id), until
    /// `end_meeting` takes it for the pass after the meeting. A hot-swap of
    /// the capture keeps it, so speaker numbers hold for the whole meeting.
    pub live_diarizer: Arc<Mutex<Option<crate::diarize::session::MeetingDiarizer>>>,
    /// The microphone's speaker worker of an online meeting (speaker memory on): it only collects voiceprints,
    /// to learn the user's own voice after the meeting.
    pub live_you_diarizer: Arc<Mutex<Option<crate::diarize::session::MeetingDiarizer>>>,
    /// Original default capture endpoint ID saved before IPolicyConfig override.
    /// Set when Web Speech / Windows Speech uses a non-default device; restored on stop.
    pub original_default_device: Arc<Mutex<Option<String>>>,
    /// Resolved Windows endpoint ID of the IPolicyConfig target device.
    /// Set alongside original_default_device; used by ensure_ipolicy_override
    /// to verify the OS default hasn't drifted.
    pub ipolicy_target_endpoint: Arc<Mutex<Option<String>>>,
    /// Active scenario prompts — pushed by the frontend at meeting start.
    /// Intelligence pipeline reads these for scenario-aware prompt assembly.
    pub active_scenario: Arc<RwLock<ActiveScenario>>,
    /// Recording info stored by stop_capture, consumed by end_meeting.
    /// This bridges the gap: frontend calls stopCapture() then endMeeting()
    /// in sequence; by the time end_meeting runs the recorder is stopped and
    /// the WAV path + start time are waiting here.
    pub pending_recording: Arc<Mutex<Option<PendingRecording>>>,
    /// The Auto-detect refusal each side (You, Them) is running under, if any:
    /// a side that couldn't detect the language started without speech-to-text.
    /// A swap that gets the same refusal again isn't news. Cleared when capture stops.
    pub auto_refusals: Mutex<[Option<String>; 2]>,
    /// Where a language change for one side reaches the running audio loop
    /// (audio::side_swap). Replaced at every capture start; None before the first.
    pub side_swap: Mutex<Option<crate::audio::side_swap::SideSwapSender>>,
    /// Completion signal for an active MAI capture's provider and transcript drain.
    /// Stop/restart waits for this before emitting stopped or persisting the recording.
    pub mai_capture_drain: tokio::sync::Mutex<Option<tokio::sync::oneshot::Receiver<()>>>,
    /// In-memory cache for OpenRouter model catalog (TTL: 4 hours).
    pub openrouter_cache: Arc<Mutex<Option<OpenRouterModelCache>>>,
    /// Active Gemini context cache for the current meeting session.
    /// Set when the user creates a cache; cleared on delete or meeting end.
    /// The cache and the scope fingerprint it was built from, in one value: a
    /// request uses it only when its scope has the same fingerprint, so a cache
    /// built from one workspace's documents never answers for another.
    pub gemini_cache: Arc<Mutex<Option<ScopedCache>>>,
    /// Event bus for code that has no handle (set once at startup).
    pub app_handle: std::sync::OnceLock<crate::events::EventSink>,
    /// Why the database did not open (None when it did). While it is set nothing
    /// is created, upgraded or written to the database.
    pub db_problem: Option<crate::db::health::DbProblem>,
    /// Settings files that could not be read at start (shown to the user once).
    pub store_findings: Mutex<Vec<crate::store_guard::StoreRecovery>>,
    /// Restarts caused by grants wait and coalesce (see `workspace::restart`).
    pub restarts: Arc<crate::workspace::restart::Restarts>,
    /// Meetings (or "default") the user was already told their workspace
    /// material could not be read for: told once per meeting.
    pub material_warned: Mutex<std::collections::HashSet<String>>,
    /// Downloaded update waiting to be installed (on Restart or on quit).
    /// Downloaded update waiting to be installed (old Tauri shell only).
    #[cfg(feature = "gui")]
    pub pending_update: Arc<Mutex<Option<crate::commands::updater_commands::PendingUpdate>>>,
    /// True while `download_update` is running; prevents parallel downloads.
    pub update_downloading: Arc<AtomicBool>,
    /// True between `start_meeting` and `end_meeting`. Updates never install
    /// on quit while a meeting is active.
    pub meeting_active: Arc<AtomicBool>,
    /// Frees models that stay loaded between meetings (OPUS-MT, job models) once idle.
    pub idle_unload: Arc<crate::idle_unload::IdleUnloadManager>,
    /// A local model speed check is running (one at a time).
    pub speed_check_running: Arc<AtomicBool>,
    /// Post-meeting recording pipelines still running (WAV → Opus + DB update).
    pub recording_jobs: Arc<AtomicUsize>,
    /// CLI agent sessions (live / past meeting / utility) of the active
    /// provider (Claude, Antigravity, Codex or OpenCode). `setup` replaces this with one
    /// that emits `agent_session_status` to the app.
    pub agent_sessions: Arc<AgentSessionManager>,
    /// Workspace chat: request guard, session fingerprints, search indexer.
    pub workspace_chat: Arc<crate::workspace_chat::ChatHub>,
    /// Per-CLI model settings and catalogs (one of each per CLI agent), read
    /// whenever a session is spawned, and which CLI is active.
    pub cli_settings: Arc<CliSettings>,
    /// Whether the active CLI agent can take requests (else they go to the fallback).
    pub claude_health: Arc<HealthTracker>,
    /// What each open meeting session was given, for restarts.
    pub meeting_sessions: Arc<MeetingSessions>,
    /// The running meeting (set by `start_meeting`, cleared by `end_meeting`).
    pub live_meeting: Arc<Mutex<Option<LiveMeeting>>>,
    /// The fallback provider client last built (reused while unchanged).
    pub claude_fallback: Arc<Mutex<Option<CachedFallback>>>,
    /// Notes folders and MCP servers the user set up (`set_personal_sources`).
    pub personal_sources: Arc<RwLock<PersonalSourcesConfig>>,
    /// Bumped when the saved secrets of an enabled MCP server change (they
    /// are not in `personal_sources`, so its fingerprint can't see them).
    pub sources_secrets_rev: Arc<AtomicU64>,
    /// Servers an import or the form returned that the webview has not saved
    /// yet (newest last, at most `PENDING_SERVERS_MAX`), with when each was
    /// handed over. A Check or an edit finds them here by id. Each reserves its
    /// key for `PENDING_KEY_HOLD` (so two servers added together get different
    /// keys); one the webview never saves stops reserving it then, so a
    /// discarded server doesn't push the real one to `name-2`.
    pub pending_servers: Arc<Mutex<Vec<(McpServer, std::time::Instant)>>>,
    /// The sources (and secrets revision) the with-sources sessions were last
    /// started or restarted for.
    pub sources_applied: Arc<Mutex<(PersonalSourcesConfig, u64)>>,
    /// A with-sources session that just failed to start: answers skip it for
    /// a while instead of waiting on it again.
    pub sources_cooldown: Arc<crate::llm::cli_agent::routing::SourcesCooldown>,
    /// The one service chat, notes, brief, recap and memory calls go through
    /// (set in `setup`, once the session manager exists).
    pub ai_runs: Option<Arc<crate::ai_runs::AiRuns>>,
}

/// The meeting between `start_meeting` and `end_meeting`.
#[derive(Debug, Clone, PartialEq)]
pub struct LiveMeeting {
    pub id: String,
    /// Start time, Unix epoch milliseconds (transcript times are relative to it).
    pub start_ms: i64,
}

/// Lifecycle of a Facade Meeting session record.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MeetingStatus {
    Active,
    Ended,
}

/// A Meeting session record: one capture session from `start_meeting` to
/// `stop_meeting`. A real record (not just a bool): id, timestamps, workspace
/// binding slot, and status.
#[derive(Debug, Clone, PartialEq)]
pub struct MeetingSession {
    pub id: String,
    pub title: String,
    /// Workspace binding slot; `None` when the meeting is not bound to a Workspace.
    pub workspace_id: Option<String>,
    /// RFC3339 start time (the Facade wire shape uses this).
    pub start_time: String,
    /// RFC3339 end time once the session is finalized.
    pub end_time: Option<String>,
    pub status: MeetingStatus,
}

impl MeetingSession {
    /// A new active session with the given id and RFC3339 start time.
    pub fn start(
        id: impl Into<String>,
        title: impl Into<String>,
        workspace_id: Option<String>,
        start_time: impl Into<String>,
    ) -> Self {
        Self {
            id: id.into(),
            title: title.into(),
            workspace_id,
            start_time: start_time.into(),
            end_time: None,
            status: MeetingStatus::Active,
        }
    }

    /// Finalize the session with an RFC3339 end time.
    pub fn finalize(&mut self, end_time: impl Into<String>) {
        self.end_time = Some(end_time.into());
        self.status = MeetingStatus::Ended;
    }
}

/// Lifecycle of a Facade answer session.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AnswerStatus {
    /// Created and the provider has filled `text`. T22 streams tokens + end from here.
    Streaming,
    /// Streamed to completion: `answer_end` carried the full text.
    Done,
    /// Cancelled before the stream finished: `answer_end` had `cancelled: true`.
    Cancelled,
    /// Provider failure: `answer_end` carried `error`.
    Failed,
}

/// One source an answer drew on: a library document, a transcript segment,
/// or another workspace-scoped passage. Empty when the answer used nothing
/// from the library — answers never invent sources.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AnswerSource {
    pub kind: String,
    pub ref_id: String,
    pub title: String,
    pub snippet: String,
}

/// An answer session record: one `ask` → one session. The id is what
/// `answer_token` / `answer_end` events will carry (T22 streams from this).
#[derive(Debug, Clone, PartialEq)]
pub struct AnswerSession {
    pub id: String,
    pub question: String,
    /// Meeting scope, when the ask named one.
    pub meeting_id: Option<String>,
    /// Workspace scope, when the ask named one.
    pub workspace_id: Option<String>,
    pub status: AnswerStatus,
    /// Answer text from the provider seam (stub in T21/T22).
    pub text: String,
    /// Source references the answer drew on, scoped to the workspace.
    /// Empty for out-of-library questions.
    pub sources: Vec<AnswerSource>,
    /// Provider failure message when [`AnswerStatus::Failed`].
    pub error: Option<String>,
}

impl AnswerSession {
    /// A streaming session with its id, question, scope, answer text, and the
    /// source references it drew on (empty when none are available).
    pub fn streaming(
        id: impl Into<String>,
        question: impl Into<String>,
        meeting_id: Option<String>,
        workspace_id: Option<String>,
        text: impl Into<String>,
        sources: Vec<AnswerSource>,
    ) -> Self {
        Self {
            id: id.into(),
            question: question.into(),
            meeting_id,
            workspace_id,
            status: AnswerStatus::Streaming,
            text: text.into(),
            sources,
            error: None,
        }
    }

    /// A session whose provider failed before any text was produced.
    pub fn failed(
        id: impl Into<String>,
        question: impl Into<String>,
        meeting_id: Option<String>,
        workspace_id: Option<String>,
        error: impl Into<String>,
    ) -> Self {
        Self {
            id: id.into(),
            question: question.into(),
            meeting_id,
            workspace_id,
            status: AnswerStatus::Failed,
            text: String::new(),
            sources: Vec::new(),
            error: Some(error.into()),
        }
    }
}

impl Default for AppState {
    fn default() -> Self {
        Self::new()
    }
}

impl AppState {
    pub fn new() -> Self {
        let cli_settings = Arc::new(CliSettings::new());
        let meeting_active = Arc::new(AtomicBool::new(false));
        Self {
            database: None,
            readers: None,
            audio: Arc::new(Mutex::new(Some(AudioCaptureManager::new()))),
            stt: None,
            llm: None,
            intelligence: None,
            context: None,
            credentials: None,
            model_manager: None,
            rag: None,
            translation: None,
            opus_mt_manager: None,
            whisper_config: Arc::new(RwLock::new(DualPassConfig::default())),
            shared_groq_config: Arc::new(RwLock::new(GroqConfig::default())),
            pause_threshold_ms: Arc::new(AtomicU64::new(3000)),
            device_monitor_run: Arc::new(AtomicU64::new(0)),
            you_muted: Arc::new(AtomicBool::new(false)),
            them_muted: Arc::new(AtomicBool::new(false)),
            echo_cancellation: Arc::new(AtomicBool::new(true)),
            them_source: Arc::new(Mutex::new(Default::default())),
            local_diarization: Arc::new(AtomicBool::new(false)),
            speaker_memory: Arc::new(AtomicBool::new(false)),
            speaker_forget_generation: Arc::new(AtomicU64::new(0)),
            live_diarizer: Arc::new(Mutex::new(None)),
            live_you_diarizer: Arc::new(Mutex::new(None)),
            original_default_device: Arc::new(Mutex::new(None)),
            ipolicy_target_endpoint: Arc::new(Mutex::new(None)),
            active_scenario: Arc::new(RwLock::new(ActiveScenario::default())),
            pending_recording: Arc::new(Mutex::new(None)),
            auto_refusals: Mutex::new([None, None]),
            side_swap: Mutex::new(None),
            mai_capture_drain: tokio::sync::Mutex::new(None),
            openrouter_cache: Arc::new(Mutex::new(None)),
            gemini_cache: Arc::new(Mutex::new(None)),
            db_problem: None,
            store_findings: Mutex::new(Vec::new()),
            restarts: Arc::new(Default::default()),
            app_handle: std::sync::OnceLock::new(),
            material_warned: Mutex::new(std::collections::HashSet::new()),
            #[cfg(feature = "gui")]
            pending_update: Arc::new(Mutex::new(None)),
            update_downloading: Arc::new(AtomicBool::new(false)),
            idle_unload: Arc::new(crate::idle_unload::IdleUnloadManager::new(
                Arc::new(crate::idle_unload::SystemClock::new()),
                meeting_active.clone(),
            )),
            speed_check_running: Arc::new(AtomicBool::new(false)),
            meeting_active,
            recording_jobs: Arc::new(AtomicUsize::new(0)),
            workspace_chat: crate::workspace_chat::ChatHub::new(),
            agent_sessions: Arc::new(AgentSessionManager::new(
                Arc::new(CliSpawner),
                Arc::new(NoopStatusSink),
                cli_settings.clone(),
            )),
            cli_settings,
            claude_health: Arc::new(HealthTracker::default()),
            meeting_sessions: Arc::new(MeetingSessions::default()),
            live_meeting: Arc::new(Mutex::new(None)),
            claude_fallback: Arc::new(Mutex::new(None)),
            personal_sources: Arc::new(RwLock::new(PersonalSourcesConfig::default())),
            sources_secrets_rev: Arc::new(AtomicU64::new(0)),
            sources_applied: Arc::new(Mutex::new((PersonalSourcesConfig::default(), 0))),
            sources_cooldown: Arc::new(Default::default()),
            pending_servers: Arc::new(Mutex::new(Vec::new())),
            ai_runs: None,
        }
    }
}

// Safety: AppState is only accessed through Tauri's managed state with proper synchronization
unsafe impl Send for AppState {}
unsafe impl Sync for AppState {}

#[cfg(test)]
mod diarization_state_tests {
    use super::*;

    #[test]
    fn local_speaker_detection_starts_off_with_no_worker() {
        let state = AppState::new();
        assert!(!state.local_diarization.load(std::sync::atomic::Ordering::Relaxed));
        assert!(!state.speaker_memory.load(std::sync::atomic::Ordering::Relaxed), "speaker memory starts off");
        assert!(state.live_diarizer.lock().unwrap().is_none());
    }
}
