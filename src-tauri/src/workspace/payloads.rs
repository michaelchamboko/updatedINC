//! Event payloads the UI and contract fixtures share (no Tauri types).

use serde::Serialize;

#[derive(Serialize, Clone)]
pub struct WorkspacesChanged {
    pub(crate) workspace_id: Option<String>,
}

#[derive(Serialize, Clone)]
pub struct MemoryChanged {
    pub(crate) workspace_id: String,
}

/// The title and text of a note.
#[derive(Debug, Clone, Serialize)]
pub struct NoteText {
    pub title: String,
    pub text: String,
}
