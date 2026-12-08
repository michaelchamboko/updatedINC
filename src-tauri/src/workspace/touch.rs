//! What a workspace/meeting change touches, and the background-run cancel rule.
//! Lives outside Tauri IPC so jobs and tests can use it headless.

use rusqlite::Connection;

use super::store;

/// What a change touches: workspaces (every meeting and chat that uses their
/// material), workspaces whose chats only are affected, and single meetings.
#[derive(Debug, Default, Clone, PartialEq)]
pub struct Touch {
    workspaces: Vec<String>,
    chats_of: Vec<String>,
    meetings: Vec<String>,
    /// Workspaces whose consent switches (memory suggestions, archived) may have
    /// changed although no session restarts: background runs are checked against them.
    consent: Vec<String>,
    /// The change takes access away whatever the views say (an opt-out): every
    /// dependent restarts at once.
    revoke: bool,
}

impl Touch {
    pub fn none() -> Self {
        Self::default()
    }

    pub fn ws(id: &str) -> Self {
        Self { workspaces: vec![id.to_string()], consent: vec![id.to_string()], ..Self::default() }
    }

    pub fn chats(id: &str) -> Self {
        Self { chats_of: vec![id.to_string()], ..Self::default() }
    }

    pub fn meeting(id: &str) -> Self {
        Self { meetings: vec![id.to_string()], ..Self::default() }
    }

    /// `Touch::ws(id)` when `yes`, nothing otherwise.
    pub fn ws_if(yes: bool, id: &str) -> Self {
        if yes { Self::ws(id) } else { Self { consent: vec![id.to_string()], ..Self::default() } }
    }

    pub fn also(mut self, other: Touch) -> Self {
        self.workspaces.extend(other.workspaces);
        self.chats_of.extend(other.chats_of);
        self.meetings.extend(other.meetings);
        self.consent.extend(other.consent);
        self.revoke |= other.revoke;
        self
    }

    /// Marks the change as taking access away, as a backstop over the views.
    #[allow(dead_code)] // a change that is a revocation whatever the views say (kept for the next one)
    pub fn revoking(mut self) -> Self {
        self.revoke = true;
        self
    }
}

/// The one rule for background runs tied to consent (memory suggestions), applied
/// to every committed change from what it touched, never from what a command says:
/// - a touched meeting that is gone, or whose home is no longer the workspace a run of it
///   was started for, loses its memory runs;
/// - a touched workspace that is now archived or gone stops its automatic memory runs;
///   one with "suggest memory" off stops its automatic memory runs.
///
/// A run queued between a command's first cancel and the commit started with the old
/// consent, so this runs again after the commit. The runs' own checks also hold.
pub fn cancel_after_commit(conn: &Connection, _hub: &crate::workspace_chat::ChatHub, touch: &Touch, meetings: &[String]) {
    for ws in touch.workspaces.iter().chain(touch.consent.iter()) {
        match store::get_workspace(conn, ws) {
            Ok(w) if !w.archived => {
                if !w.suggest_memory {
                    crate::live_runtime::memory::cancel_automatic_runs_of(ws);
                }
            }
            // archived, deleted or unreadable
            _ => crate::live_runtime::memory::cancel_automatic_runs_of(ws),
        }
    }
    for m in meetings.iter().chain(touch.meetings.iter()) {
        let home: Option<String> = conn.query_row("SELECT workspace_id FROM meetings WHERE id = ?1", [m], |r| r.get(0)).ok();
        crate::live_runtime::memory::cancel_runs_where(|meeting, workspace, _| meeting == m.as_str() && home.as_deref() != Some(workspace));
    }
}

pub fn move_touch(conn: &Connection, meeting_id: &str, destination: &str) -> Touch {
    let touch = Touch::meeting(meeting_id).also(Touch::chats(destination));
    match store::home_of(conn, meeting_id) {
        Ok(Some(home)) => touch.also(Touch::chats(&home)),
        _ => touch,
    }
}

pub fn delete_touch(conn: &Connection, meeting_id: &str) -> Touch {
    let touch = Touch::meeting(meeting_id);
    match store::home_of(conn, meeting_id) {
        Ok(Some(home)) => touch.also(Touch::chats(&home)),
        _ => touch,
    }
}
