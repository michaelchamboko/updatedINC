//! Meeting create/response helpers used by import and the job pipeline.

use crate::db::meetings;
use crate::user_error::UserError;

/// Creates the meeting in the workspace asked for. With no workspace asked for it goes to the
/// default one (General when that fails too, and with no home at all as the last resort). A
/// workspace that was asked for and cannot be used never turns into another one: the meeting
/// starts filed nowhere, and the sentence says so.
pub fn create_meeting_filed(
    conn: &rusqlite::Connection,
    title: &str,
    requested: Option<&str>,
    workspaces: bool,
) -> Result<(meetings::Meeting, Option<UserError>), UserError> {
    use crate::workspace::meetings as ws_meetings;
    use crate::workspace::store::StartHome;
    if !workspaces {
        return ws_meetings::create_meeting_in(conn, title, None).map(|m| (m, None));
    }
    let asked = requested.filter(|id| !id.is_empty()).is_some();
    let (home, notice) = crate::workspace::store::home_for_start(conn, requested);
    let home = match home {
        StartHome::Unfiled => return ws_meetings::create_meeting_unfiled(conn, title).map(|m| (m, notice)),
        StartHome::Home(h) => h,
    };
    match ws_meetings::create_meeting_in(conn, title, Some(&home)) {
        Ok(m) => Ok((m, notice)),
        Err(first) => {
            log::warn!("The meeting could not be filed in {home}: {first}");
            if asked {
                let note = UserError::new("workspace.startUnusable").place("No workspace", "workspace:chip.noWorkspace");
                return ws_meetings::create_meeting_unfiled(conn, title).map(|m| (m, Some(note))).map_err(|_| first);
            }
            let general = crate::workspace::types::GENERAL_ID;
            let last_resorts: &[Option<&str>] = if home == general { &[None] } else { &[Some(general), None] };
            for next in last_resorts {
                if let Ok(m) = ws_meetings::create_meeting_in(conn, title, *next) {
                    return Ok((m, None));
                }
            }
            Err(first)
        }
    }
}

/// The JSON `start_meeting` answers with: the meeting, plus `workspace_notice` only when it
/// was filed somewhere other than asked.
pub fn meeting_response(meeting: &meetings::Meeting, notice: Option<UserError>) -> Result<String, UserError> {
    let mut value = serde_json::to_value(meeting).map_err(UserError::internal)?;
    if let (Some(text), Some(obj)) = (notice, value.as_object_mut()) {
        // The English sentence stays as `workspace_notice`; the code and values let the window say it in its own language.
        obj.insert("workspace_notice".to_string(), serde_json::Value::String(text.message.clone()));
        if !text.code.is_empty() {
            obj.insert("workspace_notice_code".to_string(), serde_json::Value::String(text.code.clone()));
            obj.insert("workspace_notice_params".to_string(), serde_json::Value::Object(text.params.clone()));
        }
    }
    serde_json::to_string(&value).map_err(UserError::internal)
}
