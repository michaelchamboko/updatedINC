//! Transcript helpers the job runner uses outside Tauri IPC.

use crate::state::AppState;
use crate::user_error::UserError;

fn with_connection<T>(state: &AppState, f: impl FnOnce(&rusqlite::Connection) -> Result<T, UserError>) -> Result<T, UserError> {
    let db = state.database.as_ref().ok_or_else(UserError::db_not_ready)?;
    let guard = db.lock().map_err(|_| UserError::busy())?;
    f(guard.connection())
}

/// The provider a retranscribe job is queued under. The queue holds one, and it decides whether
/// the job waits for a live meeting: if either side runs on this PC, the job does.
pub fn queue_provider<'a>(you: &'a str, them: &'a str) -> &'a str {
    if crate::jobs::store::is_local_provider(Some(you)) && !crate::jobs::store::is_local_provider(Some(them)) {
        you
    } else {
        them
    }
}

/// What read the old transcript is told to read again: the live search chunks of the
/// meeting go (they hold the old text), and the search index looks at the meeting.
pub fn reindex(state: &AppState, meeting_id: &str) {
    if let Err(e) = with_connection(state, |conn| crate::workspace::purge::purge_transcript_chunks(conn, meeting_id).map_err(UserError::from)) {
        log::warn!("transcript: the live search chunks of {meeting_id} were not cleared: {e}");
    }
    crate::workspace_chat::runtime::meeting_ended(&state.workspace_chat, meeting_id);
}
