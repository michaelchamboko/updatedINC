//! Single path for publishing app events.
//!
//! STT, LLM, RAG, and workspace code publish through [`EventEmit`] only.
//! Event names and payload shapes stay those the Tauri webview used to receive,
//! so the Sidecar can later push the same lines over TCP without another pass.

use serde::Serialize;
use serde_json::Value;

/// Event name: the people the speaker memory knows changed.
pub const PEOPLE_EVENT: &str = "people_changed";

/// Publishes one named app event with a JSON payload.
///
/// Dyn-safe: only [`EventEmit::emit_value`]. Serialize-and-publish lives on
/// [`Emit`] so `Arc<dyn EventEmit>` stays object-safe.
pub trait EventEmit: Send + Sync {
    fn emit_value(&self, event: &str, payload: Value);
}

/// `emit(event, serializable)` — the call shape Tauri's `Emitter` had.
pub trait Emit {
    fn emit<S: Serialize>(&self, event: &str, payload: S);
}

impl<T: EventEmit + ?Sized> Emit for T {
    fn emit<S: Serialize>(&self, event: &str, payload: S) {
        match serde_json::to_value(payload) {
            Ok(value) => self.emit_value(event, value),
            Err(err) => log::warn!("event {event}: payload is not serializable: {err}"),
        }
    }
}

/// The Tauri app handle as an event bus (until the Sidecar TCP seam replaces it).
#[cfg(feature = "gui")]
pub struct TauriEvents(pub tauri::AppHandle);

#[cfg(feature = "gui")]
impl EventEmit for TauriEvents {
    fn emit_value(&self, event: &str, payload: Value) {
        let _ = tauri::Emitter::emit(&self.0, event, payload);
    }
}

/// No-op bus for tests and for sinks that do not care about UI events.
#[derive(Debug, Default, Clone, Copy)]
pub struct NullEvents;

impl EventEmit for NullEvents {
    fn emit_value(&self, _event: &str, _payload: Value) {}
}

/// Serializes `payload` and publishes it as `event`.
pub fn emit_payload<T: Serialize>(bus: &dyn EventEmit, event: &str, payload: T) {
    bus.emit(event, payload);
}

/// Arc alias used when an owner must share the bus across threads.
pub type EventSink = std::sync::Arc<dyn EventEmit>;

impl<T: EventEmit + ?Sized> EventEmit for &T {
    fn emit_value(&self, event: &str, payload: Value) {
        (**self).emit_value(event, payload);
    }
}

impl EventEmit for EventSink {
    fn emit_value(&self, event: &str, payload: Value) {
        (**self).emit_value(event, payload);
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
        fn emit_value(&self, event: &str, payload: Value) {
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
