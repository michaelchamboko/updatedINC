pub mod gigaam;
pub mod deepgram;
pub mod deepgram_flux;
pub mod fbank;
pub mod lat_probe;
pub mod local_engines;
pub mod local_threads;
pub mod provider;
pub mod whisper_cpp;
pub mod windows_native;
pub mod word_diff;
// Sub-PRD 9: Additional providers
pub mod azure_mai_streaming;
pub mod azure_speech;
pub mod cartesia;
pub mod groq_whisper;
pub mod whisper_api;
// STT Engine Overhaul: New streaming providers
pub mod sherpa_sidecar;
pub mod sherpa_offline;
pub mod ort_streaming;
// Pause-based segment merging for all STT providers
pub mod segment_accumulator;
// Words of one Deepgram result cut into runs of one speaker
pub mod speaker_runs;
// Voice activity detection (Silero, adaptive energy fallback) for the local segmenters
pub mod vad;
#[cfg(test)]
mod eval_harness;

use provider::{STTProvider, STTProviderType, TranscriptResult};
use serde::{Deserialize, Serialize};
use crate::events::EventSink;
use tokio::sync::mpsc;

use crate::audio::{AudioChunk, AudioSource};
use crate::user_error::UserError;

/// The error a provider returned as a `UserError`: the one it boxed (a coded message of the
/// provider), else its text (a known sentence gets its code there, anything else stays raw English).
pub fn user_error_of(error: &(dyn std::error::Error + 'static)) -> UserError {
    match error.downcast_ref::<UserError>() {
        Some(coded) => coded.clone(),
        None => UserError::from(error.to_string()),
    }
}

/// Like `user_error_of`, but an error without a code of its own becomes `code` with its text as the `{{reason}}`.
pub fn user_error_or(error: &(dyn std::error::Error + 'static), code: &str) -> UserError {
    let found = user_error_of(error);
    if found.code.is_empty() {
        UserError::because(code, found.message)
    } else {
        found
    }
}

/// A `stt_connection_status` payload (what the status indicators and the start toast read): the
/// provider, the side, the status and the message with its code and values.
pub fn status_json(provider: &str, party: &str, status: &str, error: &UserError) -> serde_json::Value {
    let mut payload = serde_json::json!({
        "provider": provider,
        "party": party,
        "status": status,
        "message": error.message,
    });
    if !error.code.is_empty() {
        payload["code"] = serde_json::json!(error.code);
        if !error.params.is_empty() {
            payload["params"] = serde_json::Value::Object(error.params.clone());
        }
    }
    payload
}

/// Emit an STT debug event to the frontend and log it.
/// Use this for pipeline diagnostics that should appear in the DevLog panel.
pub fn emit_stt_debug(bus: &dyn crate::events::EventEmit, level: &str, source: &str, message: &str) {
    emit_stt_debug_ex(bus, level, source, message, None);
}

/// Emit an STT debug event with optional replace_key for update-in-place entries.
/// When `replace_key` is Some, the frontend will update the last entry with that key
/// instead of appending a new log line. Use this for periodic stats that would spam the log.
pub fn emit_stt_debug_ex(
    bus: &dyn crate::events::EventEmit,
    level: &str,
    source: &str,
    message: &str,
    replace_key: Option<&str>,
) {
    match level {
        "error" => log::error!("[{}] {}", source, message),
        "warn" => log::warn!("[{}] {}", source, message),
        _ => log::info!("[{}] {}", source, message),
    }
    let mut payload = serde_json::json!({
        "level": level,
        "source": source,
        "message": message,
        "timestamp_ms": std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(0),
    });
    if let Some(key) = replace_key {
        payload["replace_key"] = serde_json::json!(key);
    }
    crate::events::emit_payload(bus, "stt_debug", &payload);
}

/// IPC event payload for transcript updates (`transcript_update` / `transcript_final`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TranscriptEventPayload {
    pub segment: TranscriptSegmentPayload,
}

/// The `segment` of a transcript event. Core fields are the golden Facade shape
/// (contracts/fixtures/facade_event_transcript_*.json); optional extras only
/// travel when a provider reports them.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TranscriptSegmentPayload {
    pub id: String,
    pub text: String,
    pub speaker: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub speaker_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub speaker_tag: Option<String>,
    pub timestamp_ms: u64,
    pub is_final: bool,
    pub confidence: f32,
    /// The provider's turn signal ("eager_end", "resumed", "end"), if any.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub turn: Option<provider::TurnSignal>,
}

/// The event name one segment is published under.
pub fn segment_event_name(is_final: bool) -> &'static str {
    if is_final {
        "transcript_final"
    } else {
        "transcript_update"
    }
}

/// Publish one transcript segment — the one emission path for STT results and
/// the Facade meeting seam (T18 You, T19 Them).
pub fn emit_segment(bus: &dyn crate::events::EventEmit, segment: TranscriptSegmentPayload) {
    let event_name = segment_event_name(segment.is_final);
    crate::events::emit_payload(bus, event_name, &TranscriptEventPayload { segment });
}

/// Routes audio chunks to the active STT provider and emits IPC events.
///
/// The STTRouter manages:
/// - The active STT provider (Windows Native, Deepgram, Whisper API, Azure Speech, Groq Whisper, Cartesia)
/// - Dual audio streams (mic -> "User", system -> "Interviewer")
/// - IPC event emission for transcript_update (interim) and transcript_final
/// - Provider switching at runtime
pub struct STTRouter {
    /// The currently active STT provider
    active_provider: Option<Box<dyn STTProvider>>,
    /// The provider type currently active
    active_type: Option<STTProviderType>,
    /// Whether processing is currently active
    is_processing: bool,
    /// Channel sender for feeding audio to the processing loop
    audio_tx: Option<mpsc::Sender<AudioChunk>>,
    /// Language setting
    pub(crate) language: String,
    /// Deepgram API key (cached from credential store)
    pub(crate) deepgram_api_key: Option<String>,
    /// Deepgram feature/model configuration
    pub(crate) deepgram_config: deepgram::DeepgramConfig,
    /// OpenAI API key for Whisper API (cached from credential store)
    pub(crate) whisper_api_key: Option<String>,
    /// Optional API key for a custom Whisper endpoint (never the OpenAI key)
    pub(crate) whisper_api_custom_key: Option<String>,
    /// Optional custom OpenAI-compatible base URL for Whisper API (non-secret)
    pub(crate) whisper_api_base_url: Option<String>,
    /// Optional custom model name for Whisper API (non-secret)
    pub(crate) whisper_api_model: Option<String>,
    /// Azure Speech subscription key (cached from credential store)
    pub(crate) azure_speech_key: Option<String>,
    /// Azure Speech region (e.g., "eastus", "westeurope")
    pub(crate) azure_speech_region: Option<String>,
    /// Groq API key for Groq Whisper (cached from credential store)
    pub(crate) groq_whisper_api_key: Option<String>,
    /// Groq Whisper configuration (model, temperature, etc.)
    pub(crate) groq_config: groq_whisper::GroqConfig,
    /// Cartesia API key (cached from credential store)
    pub(crate) cartesia_api_key: Option<String>,
    /// Counter for generating unique segment IDs
    segment_counter: u64,
    /// Event bus for publishing STT events (Facade / Tauri).
    events: Option<crate::events::EventSink>,
}

impl Default for STTRouter {
    fn default() -> Self {
        Self::new()
    }
}

impl STTRouter {
    pub fn new() -> Self {
        Self {
            active_provider: None,
            active_type: None,
            is_processing: false,
            audio_tx: None,
            language: "en-US".to_string(),
            deepgram_api_key: None,
            deepgram_config: deepgram::DeepgramConfig::default(),
            whisper_api_key: None,
            whisper_api_custom_key: None,
            whisper_api_base_url: None,
            whisper_api_model: None,
            azure_speech_key: None,
            azure_speech_region: None,
            groq_whisper_api_key: None,
            groq_config: groq_whisper::GroqConfig::default(),
            cartesia_api_key: None,
            segment_counter: 0,
            events: None,
        }
    }

    /// Set the event bus used to publish STT events.
    pub fn set_app_handle(&mut self, handle: EventSink) {
        self.events = Some(handle);
    }

    /// Set any event bus (tests, Facade).
    pub fn set_events(&mut self, bus: crate::events::EventSink) {
        self.events = Some(bus);
    }

    /// Set the active STT provider type.
    /// If currently processing, stops the current provider before switching.
    pub async fn set_provider(
        &mut self,
        provider_type: STTProviderType,
    ) -> Result<(), UserError> {
        // If same provider is already active, no-op
        if self.active_type.as_ref() == Some(&provider_type) {
            return Ok(());
        }

        // Stop current processing if active
        if self.is_processing {
            self.stop_processing().await?;
        }

        log::info!(
            "STTRouter: Switching provider to {}",
            provider_type.as_str()
        );

        // Create the new provider
        let provider: Box<dyn STTProvider> = match provider_type {
            STTProviderType::WebSpeech => {
                // WebSpeech is frontend-only — no Rust provider to instantiate.
                // Just record the type so the pipeline knows to skip Rust STT.
                self.active_provider = None;
                self.active_type = Some(provider_type);
                log::info!("STTRouter: WebSpeech selected (frontend-only, no Rust provider)");
                return Ok(());
            }
            STTProviderType::WhisperCpp => {
                // WhisperCpp is created per-party with a specific model path.
                // In the legacy single-provider path, just record the type.
                self.active_provider = None;
                self.active_type = Some(provider_type);
                log::info!("STTRouter: WhisperCpp selected (provider created per-party)");
                return Ok(());
            }
            STTProviderType::WindowsNative => {
                let mut p = windows_native::WindowsNativeSTT::new();
                p.set_language(&self.language);
                Box::new(p)
            }
            STTProviderType::Deepgram => {
                let mut p = deepgram::DeepgramSTT::new();
                if let Some(ref key) = self.deepgram_api_key {
                    p.set_api_key(key);
                }
                p.set_language(&self.language);
                p.set_config(self.deepgram_config.clone());
                Box::new(p)
            }
            STTProviderType::WhisperApi => {
                Box::new(self.build_whisper_api())
            }
            STTProviderType::AzureSpeech => {
                let mut p = azure_speech::AzureSpeechSTT::new();
                if let Some(ref key) = self.azure_speech_key {
                    p.set_subscription_key(key);
                }
                if let Some(ref region) = self.azure_speech_region {
                    p.set_region(region);
                }
                p.set_language(&self.language);
                Box::new(p)
            }
            STTProviderType::AzureMaiStreaming => {
                // MAI credentials are deliberately not cached in this legacy
                // router. Audio commands create the provider from the current
                // credential store for each party/session.
                self.active_provider = None;
                self.active_type = Some(provider_type);
                log::info!("STTRouter: Azure MAI Streaming selected (provider created per-party)");
                return Ok(());
            }
            STTProviderType::GroqWhisper => {
                let mut p = groq_whisper::GroqWhisperSTT::new();
                if let Some(ref key) = self.groq_whisper_api_key {
                    p.set_api_key(key);
                }
                p.set_config(self.groq_config.clone());
                p.set_language(&self.language); // must be after set_config — set_config overwrites language
                Box::new(p)
            }
            STTProviderType::Cartesia => {
                let mut p = cartesia::CartesiaSTT::new();
                if let Some(ref key) = self.cartesia_api_key {
                    p.set_api_key(key);
                }
                p.set_language(&self.language);
                Box::new(p)
            }
            STTProviderType::GigaAm | STTProviderType::SherpaOnnx | STTProviderType::OrtStreaming | STTProviderType::ParakeetTdt => {
                // These are created per-party in start_capture_per_party, not via STTRouter.
                self.active_provider = None;
                log::info!("STTRouter: {:?} selected (provider created per-party)", provider_type);
                self.active_type = Some(provider_type);
                return Ok(());
            }
        };

        self.active_provider = Some(provider);
        self.active_type = Some(provider_type);

        log::info!("STTRouter: Provider switched successfully");
        Ok(())
    }

    /// Start processing audio chunks through the active STT provider.
    /// After calling this, use `feed_audio()` to send audio chunks to the provider.
    pub async fn start_processing(&mut self) -> Result<(), UserError> {
        if self.is_processing {
            return Err(UserError::internal("STT processing already active"));
        }

        let provider = self
            .active_provider
            .as_mut()
            .ok_or_else(|| UserError::new("stt.notReady"))?;

        // Create the result channel (provider -> router)
        let (result_tx, mut result_rx) = mpsc::channel::<TranscriptResult>(256);

        // Start the provider's recognition stream
        provider
            .start_stream(result_tx)
            .await
            .map_err(|e| user_error_or(e.as_ref(), "stt.startFailed"))?;

        // Spawn the result processing task that emits IPC events
        // TranscriptResults from the provider are forwarded as Tauri events
        let events = self.events.clone();
        let segment_counter_start = self.segment_counter;
        tokio::spawn(async move {
            let mut counter = segment_counter_start;

            while let Some(result) = result_rx.recv().await {
                counter += 1;

                let raw_speaker = result
                    .speaker
                    .clone()
                    .unwrap_or_else(|| "Unknown".to_string());

                // The speaker is the party label; a diarized line also carries
                // its tag ("S1") and the in-person speaker id ("speaker_0").
                let speaker_id = result
                    .speaker_tag
                    .as_deref()
                    .and_then(provider::diarized_speaker_id);

                let segment = TranscriptSegmentPayload {
                    id: format!("seg_{}", counter),
                    text: result.text.clone(),
                    speaker: raw_speaker,
                    speaker_id,
                    speaker_tag: result.speaker_tag.clone(),
                    timestamp_ms: result.timestamp_ms,
                    is_final: result.is_final,
                    confidence: result.confidence,
                    turn: result.turn,
                };

                if let Some(bus) = events.as_deref() {
                    emit_segment(bus, segment);
                }
            }

            log::info!("STTRouter: Result processing task exiting");
        });

        self.is_processing = true;
        log::info!("STTRouter: Processing started — use feed_audio() to send chunks");

        Ok(())
    }

    /// Stop processing and clean up.
    pub async fn stop_processing(&mut self) -> Result<(), UserError> {
        if !self.is_processing {
            return Ok(());
        }

        log::info!("STTRouter: Stopping processing");

        // Drop the audio sender to signal tasks to stop
        self.audio_tx = None;

        // Stop the provider's stream
        if let Some(ref mut provider) = self.active_provider {
            provider
                .stop_stream()
                .await
                .map_err(|e| UserError::internal(format!("Failed to stop STT stream: {}", e)))?;
        }

        self.is_processing = false;
        log::info!("STTRouter: Processing stopped");
        Ok(())
    }

    /// Feed an audio chunk directly to the active provider.
    /// This is used when the processing loop is managed externally.
    pub async fn feed_audio(&mut self, chunk: AudioChunk) -> Result<(), UserError> {
        if let Some(ref mut provider) = self.active_provider {
            provider
                .feed_audio(chunk)
                .await
                .map_err(|e| UserError::internal(format!("Failed to feed audio: {}", e)))
        } else {
            Err(UserError::new("stt.notReady"))
        }
    }

    /// Set the recognition language.
    pub fn set_language(&mut self, language: &str) {
        self.language = language.to_string();
        if let Some(ref mut provider) = self.active_provider {
            provider.set_language(language);
        }
    }

    /// Set the Deepgram API key.
    pub fn set_deepgram_api_key(&mut self, key: &str) {
        self.deepgram_api_key = Some(key.to_string());

        // If Deepgram is the active provider, recreate with new key + current config
        if self.active_type == Some(STTProviderType::Deepgram) {
            let mut p = deepgram::DeepgramSTT::with_api_key(key);
            p.set_language(&self.language);
            p.set_config(self.deepgram_config.clone());
            self.active_provider = Some(Box::new(p));
        }
    }

    /// Update the Deepgram feature/model config.
    /// If Deepgram is the active provider, recreates it so the next connection uses the new config.
    pub fn set_deepgram_config(&mut self, config: deepgram::DeepgramConfig) {
        self.deepgram_config = config.clone();

        if self.active_type == Some(STTProviderType::Deepgram) {
            let mut p = deepgram::DeepgramSTT::new();
            if let Some(ref key) = self.deepgram_api_key {
                p.set_api_key(key);
            }
            p.set_language(&self.language);
            p.set_config(config);
            self.active_provider = Some(Box::new(p));
            log::info!("STTRouter: Deepgram provider recreated with new config");
        }
    }

    /// Update the Groq Whisper configuration.
    /// If Groq is the active provider, recreates it so the next connection uses the new config.
    pub fn set_groq_config(&mut self, config: groq_whisper::GroqConfig) {
        self.groq_config = config.clone();

        if self.active_type == Some(STTProviderType::GroqWhisper) {
            let mut p = groq_whisper::GroqWhisperSTT::new();
            if let Some(ref key) = self.groq_whisper_api_key {
                p.set_api_key(key);
            }
            p.set_config(config);
            p.set_language(&self.language); // must be after set_config — set_config overwrites language
            self.active_provider = Some(Box::new(p));
            log::info!("STTRouter: Groq provider recreated with new config");
        }
    }

    /// Build a Whisper API provider from the cached key, endpoint and model.
    fn build_whisper_api(&self) -> whisper_api::WhisperApiSTT {
        whisper_api::WhisperApiSTT::from_settings(
            self.whisper_api_key.as_deref(),
            self.whisper_api_custom_key.as_deref(),
            self.whisper_api_base_url.as_deref(),
            self.whisper_api_model.as_deref(),
            &self.language,
        )
    }

    /// Cache the Whisper API settings (`None` clears a slot): the OpenAI key,
    /// the optional key for a custom endpoint, the custom base URL and model.
    pub fn set_whisper_api_config(
        &mut self,
        openai_key: Option<&str>,
        custom_key: Option<&str>,
        base_url: Option<&str>,
        model: Option<&str>,
    ) {
        self.whisper_api_key = openai_key.map(str::to_string);
        self.whisper_api_custom_key = custom_key.map(str::to_string);
        self.whisper_api_base_url = base_url.map(str::to_string);
        self.whisper_api_model = model.map(str::to_string);

        if self.active_type == Some(STTProviderType::WhisperApi) {
            self.active_provider = Some(Box::new(self.build_whisper_api()));
        }
    }

    /// Set the Azure Speech subscription key.
    pub fn set_azure_speech_key(&mut self, key: &str) {
        self.azure_speech_key = Some(key.to_string());

        if self.active_type == Some(STTProviderType::AzureSpeech) {
            let mut p = azure_speech::AzureSpeechSTT::new();
            p.set_subscription_key(key);
            if let Some(ref region) = self.azure_speech_region {
                p.set_region(region);
            }
            p.set_language(&self.language);
            self.active_provider = Some(Box::new(p));
        }
    }

    /// Set the Azure Speech region.
    pub fn set_azure_speech_region(&mut self, region: &str) {
        self.azure_speech_region = Some(region.to_string());

        if self.active_type == Some(STTProviderType::AzureSpeech) {
            let mut p = azure_speech::AzureSpeechSTT::new();
            if let Some(ref key) = self.azure_speech_key {
                p.set_subscription_key(key);
            }
            p.set_region(region);
            p.set_language(&self.language);
            self.active_provider = Some(Box::new(p));
        }
    }

    /// Set the Groq Whisper API key.
    pub fn set_groq_whisper_api_key(&mut self, key: &str) {
        self.groq_whisper_api_key = Some(key.to_string());

        if self.active_type == Some(STTProviderType::GroqWhisper) {
            let mut p = groq_whisper::GroqWhisperSTT::with_api_key(key);
            p.set_language(&self.language);
            self.active_provider = Some(Box::new(p));
        }
    }

    /// Set the Cartesia API key.
    pub fn set_cartesia_api_key(&mut self, key: &str) {
        self.cartesia_api_key = Some(key.to_string());

        if self.active_type == Some(STTProviderType::Cartesia) {
            let mut p = cartesia::CartesiaSTT::with_api_key(key);
            p.set_language(&self.language);
            self.active_provider = Some(Box::new(p));
        }
    }

    /// Test the connection for a given provider type.
    pub async fn test_provider_connection(
        &self,
        provider_type: &STTProviderType,
    ) -> Result<bool, UserError> {
        // A provider's own coded message (key refused, rate limited) shows as it is; any other failure
        // is "The connection test failed: <reason>".
        let failed = |e: Box<dyn std::error::Error + Send + Sync>| user_error_or(e.as_ref(), "stt.connectionTestFailed");
        let key_missing = |provider: &str| UserError::new("stt.keyMissing").with("provider", provider);
        match provider_type {
            STTProviderType::WebSpeech => {
                // WebSpeech is always available in Chromium-based WebView
                Ok(true)
            }
            STTProviderType::WhisperCpp => {
                // WhisperCpp engine is always available; model availability
                // is checked at capture time.
                Ok(true)
            }
            STTProviderType::WindowsNative => {
                let provider = windows_native::WindowsNativeSTT::new();
                provider
                    .test_connection()
                    .await
                    .map_err(failed)
            }
            STTProviderType::Deepgram => {
                let key = self
                    .deepgram_api_key
                    .as_deref()
                    .ok_or_else(|| key_missing("Deepgram"))?;
                let provider = deepgram::DeepgramSTT::with_api_key(key);
                provider
                    .test_connection()
                    .await
                    .map_err(failed)
            }
            STTProviderType::WhisperApi => {
                // The provider requires a key unless a custom endpoint is set, and
                // its messages are already user-readable (server down, key refused).
                let provider = self.build_whisper_api();
                provider
                    .test_connection()
                    .await
                    .map_err(|e| user_error_of(e.as_ref()))
            }
            STTProviderType::AzureSpeech => {
                let key = self
                    .azure_speech_key
                    .as_deref()
                    .ok_or_else(|| key_missing("Azure Speech"))?;
                let region = self
                    .azure_speech_region
                    .as_deref()
                    .ok_or_else(|| UserError::new("stt.regionMissing").with("provider", "Azure Speech"))?;
                let provider = azure_speech::AzureSpeechSTT::with_config(key, region);
                provider
                    .test_connection()
                    .await
                    .map_err(failed)
            }
            STTProviderType::AzureMaiStreaming => Err(UserError::internal(
                "Azure MAI Streaming connection tests require app-scoped credentials",
            )),
            STTProviderType::GroqWhisper => {
                let key = self
                    .groq_whisper_api_key
                    .as_deref()
                    .ok_or_else(|| key_missing("Groq"))?;
                let provider = groq_whisper::GroqWhisperSTT::with_api_key(key);
                provider
                    .test_connection()
                    .await
                    .map_err(failed)
            }
            STTProviderType::Cartesia => {
                let key = self
                    .cartesia_api_key
                    .as_deref()
                    .ok_or_else(|| key_missing("Cartesia"))?;
                let provider = cartesia::CartesiaSTT::with_api_key(key);
                provider
                    .test_connection()
                    .await
                    .map_err(failed)
            }
            STTProviderType::GigaAm => gigaam::GigaAmSTT::new().test_connection().await.map_err(|e| user_error_of(e.as_ref())),
            STTProviderType::SherpaOnnx | STTProviderType::OrtStreaming | STTProviderType::ParakeetTdt => {
                // Local engines — always "available" if a model is downloaded.
                // Model availability is checked at capture time in create_stt_provider_for_party.
                Ok(true)
            }
        }
    }

    /// Check if currently processing.
    pub fn is_processing(&self) -> bool {
        self.is_processing
    }

    /// Get the active provider type.
    pub fn active_provider_type(&self) -> Option<&STTProviderType> {
        self.active_type.as_ref()
    }

    /// Determine the speaker label based on the audio source.
    pub fn speaker_for_source(source: &AudioSource) -> &'static str {
        match source {
            AudioSource::Mic => "User",
            AudioSource::System | AudioSource::SystemReference => "Interviewer",
            AudioSource::Room => "Room",
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn payload(turn: Option<provider::TurnSignal>) -> serde_json::Value {
        serde_json::to_value(TranscriptSegmentPayload {
            id: "seg_1".into(),
            text: "Any questions?".into(),
            speaker: "Them".into(),
            speaker_id: None,
            speaker_tag: None,
            timestamp_ms: 1,
            is_final: true,
            confidence: 1.0,
            turn,
        })
        .unwrap()
    }

    #[test]
    fn router_lines_carry_the_turn_signal_only_when_there_is_one() {
        assert_eq!(payload(Some(provider::TurnSignal::End))["turn"], "end");
        assert!(payload(None).get("turn").is_none());
    }

    #[test]
    fn emit_segment_picks_the_event_name_from_is_final() {
        let bus = crate::events::NullEvents;
        assert_eq!(segment_event_name(false), "transcript_update");
        assert_eq!(segment_event_name(true), "transcript_final");
        // Smoke: the shared path takes either kind of segment.
        emit_segment(&bus, TranscriptSegmentPayload {
            id: "seg_1".into(),
            text: "hi".into(),
            speaker: "You".into(),
            speaker_id: None,
            speaker_tag: None,
            timestamp_ms: 0,
            is_final: false,
            confidence: 1.0,
            turn: None,
        });
    }

    #[test]
    fn transcript_payloads_serialise_exactly_as_the_transcript_goldens() {
        // The shared shape (T18 You / T19 Them): both goldens fit one payload
        // type and serialise back byte-for-byte in shape and value.
        for name in ["facade_event_transcript_update", "facade_event_transcript_final"] {
            let golden = crate::contract::read(name);
            let segment: TranscriptSegmentPayload =
                serde_json::from_value(golden["payload"]["segment"].clone())
                    .unwrap_or_else(|e| panic!("{name}: segment does not fit TranscriptSegmentPayload: {e}"));
            // to_string uses f32-aware float formatting (confidence is f32),
            // matching the golden text exactly.
            let wire = serde_json::to_string(&TranscriptEventPayload { segment }).unwrap();
            let back: serde_json::Value = serde_json::from_str(&wire).unwrap();
            assert_eq!(back, golden["payload"], "{name}: payload drifted from its golden");
        }
    }

    #[tokio::test]
    async fn mai_is_selected_without_caching_its_credentials_in_the_legacy_router() {
        let mut router = STTRouter::new();
        router.set_provider(STTProviderType::AzureMaiStreaming).await.unwrap();

        assert_eq!(
            router.active_provider_type(),
            Some(&STTProviderType::AzureMaiStreaming)
        );
        assert!(router.active_provider.is_none());
        assert!(router
            .test_provider_connection(&STTProviderType::AzureMaiStreaming)
            .await
            .is_err());
    }
}
