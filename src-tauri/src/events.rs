//! Single path for publishing app events.
//!
//! STT, LLM, RAG, and workspace code publish through [`EventEmit`] only.
//! Event names and payload shapes stay those the Tauri webview used to receive,
//! so the Sidecar can later push the same lines over TCP without another pass.

use serde::Serialize;
use serde_json::Value;

/// Publishes one named app event with a JSON payload.
pub trait EventEmit: Send + Sync {
    fn emit(&self, event: &str, payload: Value);
}

/// The Tauri app handle as an event bus (until the Sidecar TCP seam replaces it).
pub struct TauriEvents(pub tauri::AppHandle);

impl EventEmit for TauriEvents {
    fn emit(&self, event: &str, payload: Value) {
        let _ = self.0.emit(event, payload);
    }
}

/// No-op bus for tests and for sinks that do not care about UI events.
#[derive(Debug, Default, Clone, Copy)]
pub struct NullEvents;

impl EventEmit for NullEvents {
    fn emit(&self, _event: &str, _payload: Value) {}
}

/// Serializes `payload` and publishes it as `event`.
pub fn emit_payload<T: Serialize>(bus: &dyn EventEmit, event: &str, payload: T) {
    match serde_json::to_value(payload) {
        Ok(value) => bus.emit(event, value),
        Err(err) => log::warn!("event {event}: payload is not serializable: {err}"),
    }
}

/// Arc alias used when an owner must share the bus across threads.
pub type EventSink = std::sync::Arc<dyn EventEmit>;

impl EventEmit for tauri::AppHandle {
    fn emit(&self, event: &str, payload: Value) {
        let _ = tauri::Emitter::emit(self, event, payload);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::sync::Mutex;

    #[derive(Default)]
    struct Recording(Mutex<Vec<(String, Value)>>);

    impl EventEmit for Recording {
        fn emit(&self, event: &str, payload: Value) {
            self.0.lock().unwrap().push((event.to_string(), payload));
        }
    }

    #[test]
    fn emit_payload_keeps_event_name_and_json_shape() {
        let bus = Recording::default();
        #[derive(Serialize)]
        struct Sample {
            meeting_id: String,
            count: u32,
        }
        emit_payload(&bus, "sample_event", Sample { meeting_id: "m1".into(), count: 2 });
        let recorded = bus.0.lock().unwrap();
        assert_eq!(recorded.len(), 1);
        assert_eq!(recorded[0].0, "sample_event");
        assert_eq!(recorded[0].1, json!({ "meeting_id": "m1", "count": 2 }));
    }

    #[test]
    fn null_events_drop_payloads() {
        emit_payload(&NullEvents, "ignored", json!({ "a": 1 }));
    }
}
