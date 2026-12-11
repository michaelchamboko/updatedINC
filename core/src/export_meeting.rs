//! Writing a meeting's transcript and notes to a file outside the product.
//! The caller names the meeting and the workspace it is filed in: the export
//! only happens when the meeting really is in that workspace.

use std::path::{Path, PathBuf};

use rusqlite::Connection;
use serde::Serialize;

use crate::db::{meetings, transcript};
use crate::db::DatabaseError;
use crate::export_file;
use crate::live_common::fmt_clock;
use crate::live_notes::db as notes_db;
use crate::user_error::UserError;

/// Write the transcript and the notes of `meeting_id` into `folder`, as
/// `<safe title>.<extension>`. Nothing is written unless the meeting is filed
/// in `workspace_id`. Returns the path the file was written to.
pub fn export_meeting(
    conn: &Connection,
    folder: &Path,
    protected: &[PathBuf],
    meeting_id: &str,
    workspace_id: &str,
    extension: &str,
) -> Result<PathBuf, UserError> {
    let meeting = match meetings::get_meeting(conn, meeting_id) {
        Ok(meeting) => meeting,
        Err(DatabaseError::NotFound(_)) => return Err(UserError::new("export.meetingGone")),
        Err(e) => return Err(UserError::new("database.readFailed").with("reason", e.to_string())),
    };
    if meeting.workspace_id != workspace_id {
        return Err(UserError::new("export.notInWorkspace"));
    }
    let names = transcript::speaker_names(conn, meeting_id);
    let lines = transcript::final_lines(conn, meeting_id)
        .map_err(|e| UserError::new("database.readFailed").with("reason", e.to_string()))?;
    let notes = notes_db::load_notes(conn, meeting_id).ok().flatten().map(|stored| stored.doc);
    let content = match extension {
        "md" => markdown(&meeting, &lines, &names, notes.as_ref()),
        "srt" => captions(&lines, &names, CaptionFormat::Srt),
        "vtt" => captions(&lines, &names, CaptionFormat::Vtt),
        "json" => {
            let export = JsonExport {
                meeting: &meeting,
                transcript: lines.iter().map(|line| JsonLine {
                    id: line.id.clone(),
                    speaker: transcript::line_speaker(line, &names),
                    text: line.text.clone(),
                    timestamp_ms: line.timestamp_ms,
                }).collect(),
                notes: notes.as_ref(),
            };
            serde_json::to_string_pretty(&export)
                .map_err(|e| UserError::new("app.internal").with("reason", e.to_string()))?
        }
        ext => return Err(UserError::new("export.badExtension").with("extension", ext)),
    };
    export_file::write_export(folder, protected, &meeting.title, extension, &content)
}

#[derive(Clone, Copy)]
enum CaptionFormat {
    Srt,
    Vtt,
}

/// Markdown: title, when it started, the transcript with speakers and times,
/// then the notes (entity tags stripped).
fn markdown(
    meeting: &meetings::Meeting,
    lines: &[transcript::EffectiveLine],
    names: &transcript::SpeakerNames,
    notes: Option<&crate::live_notes::doc::NoteDoc>,
) -> String {
    let mut out = String::new();
    out.push_str(&format!("# {}\n\n", meeting.title));
    out.push_str(&format!("Started {} · Workspace {}\n\n", meeting.start_time, meeting.workspace_id));
    out.push_str("## Transcript\n\n");
    for line in lines {
        out.push_str(&format!(
            "[{}] {}: {}\n",
            fmt_clock(line.timestamp_ms as u64),
            transcript::line_speaker(line, names),
            line.text,
        ));
    }
    out.push('\n');
    if let Some(notes) = notes {
        let notes_md = notes.to_markdown(true);
        if !notes_md.trim().is_empty() {
            out.push_str("## Notes\n\n");
            out.push_str(&notes_md);
            out.push('\n');
        }
    }
    out
}

/// Subtitle captions (SRT or WebVTT): the transcript only, readable by any
/// player. Each line gets five seconds on screen.
fn captions(lines: &[transcript::EffectiveLine], names: &transcript::SpeakerNames, format: CaptionFormat) -> String {
    let mut out = String::new();
    if matches!(format, CaptionFormat::Vtt) {
        out.push_str("WEBVTT\n\n");
    }
    for (index, line) in lines.iter().enumerate() {
        let start = line.timestamp_ms;
        let end = start + 5_000;
        let speaker = transcript::line_speaker(line, names);
        match format {
            CaptionFormat::Srt => {
                out.push_str(&format!(
                    "{}\n{} --> {}\n{}: {}\n\n",
                    index + 1,
                    caption_time_srt(start),
                    caption_time_srt(end),
                    speaker,
                    line.text,
                ));
            }
            CaptionFormat::Vtt => {
                out.push_str(&format!(
                    "{} --> {}\n{}: {}\n\n",
                    caption_time_vtt(start),
                    caption_time_vtt(end),
                    speaker,
                    line.text,
                ));
            }
        }
    }
    out
}

fn caption_time_srt(ms: i64) -> String {
    let ms = ms.max(0);
    let (h, m, s, mm) = (ms / 3_600_000, ms / 60_000 % 60, ms / 1000 % 60, ms % 1000);
    format!("{h:02}:{m:02}:{s:02},{mm:03}")
}

fn caption_time_vtt(ms: i64) -> String {
    let ms = ms.max(0);
    let (h, m, s, mm) = (ms / 3_600_000, ms / 60_000 % 60, ms / 1000 % 60, ms % 1000);
    format!("{h:02}:{m:02}:{s:02}.{mm:03}")
}

/// Machine-readable: the meeting, its transcript and its notes together.
#[derive(Serialize)]
struct JsonExport<'a> {
    meeting: &'a crate::db::meetings::Meeting,
    transcript: Vec<JsonLine>,
    notes: Option<&'a crate::live_notes::doc::NoteDoc>,
}

#[derive(Serialize)]
struct JsonLine {
    id: String,
    speaker: String,
    text: String,
    timestamp_ms: i64,
}

#[cfg(test)]
mod tests {
    use super::*;

    use rusqlite::params;
    use crate::live_notes::doc::{BlockKind, NoteDoc};
    use crate::workspace::test_support::*;

    fn db() -> Connection {
        let conn = memory_db();
        crate::db::workspace_migrations::run(&conn, None).unwrap();
        conn
    }

    /// A meeting filed in `workspace_id` (workspace migrations have run).
    fn seed_meeting(conn: &Connection, workspace_id: &str) -> String {
        let meeting = meetings::create_meeting(conn, "Sync").unwrap();
        conn.execute(
            "UPDATE meetings SET workspace_id = ?1 WHERE id = ?2",
            params![workspace_id, meeting.id],
        )
        .unwrap();
        meeting.id
    }

    fn add_segment(conn: &Connection, meeting_id: &str, id: &str, speaker: &str, text: &str, ms: i64) {
        conn.execute(
            "INSERT INTO transcript_segments (id, meeting_id, text, speaker, speaker_id, timestamp_ms, is_final, created_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, 1, ?7)",
            params![id, meeting_id, text, speaker, speaker, ms, "2026-01-01T00:00:00Z"],
        )
        .unwrap();
        conn.execute(
            "INSERT OR IGNORE INTO meeting_speakers (id, meeting_id, speaker_id, display_name, source, segment_count, word_count, talk_time_ms)
             VALUES (?1, ?2, ?3, ?4, 'fixed', 0, 0, 0)",
            params![uuid::Uuid::new_v4().to_string(), meeting_id, speaker, speaker],
        )
        .unwrap();
    }

    fn add_notes(conn: &Connection, meeting_id: &str) {
        let mut doc = NoteDoc::new();
        let topic = doc.user_add(BlockKind::Topic, None, "Planning", 0).unwrap();
        doc.user_add(BlockKind::Bullet, Some(&topic), "Buy milk", 1000).unwrap();
        notes_db::save_notes(conn, meeting_id, &doc, "done", 0, 0, 0).unwrap();
    }

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("nexq-export-meeting-{name}-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn exports_transcript_and_notes_as_markdown() {
        let conn = db();
        let meeting_id = seed_meeting(&conn, "w1");
        add_segment(&conn, &meeting_id, "s1", "You", "Hello", 1000);
        add_segment(&conn, &meeting_id, "s2", "Them", "We ship", 2000);
        add_notes(&conn, &meeting_id);

        let folder = temp_dir("md");
        let path = export_meeting(&conn, &folder, &[], &meeting_id, "w1", "md").unwrap();
        assert_eq!(path.file_name().unwrap(), "Sync.md");
        assert!(path.exists());

        let content = std::fs::read_to_string(&path).unwrap();
        assert!(content.contains("# Sync"));
        assert!(content.contains("Workspace w1"));
        assert!(content.contains("## Transcript"));
        assert!(content.contains("[00:01] You: Hello"));
        assert!(content.contains("[00:02] Them: We ship"));
        assert!(content.contains("## Notes"));
        assert!(content.contains("## Planning"));
        assert!(content.contains("- Buy milk"));
        let _ = std::fs::remove_dir_all(&folder);
    }

    #[test]
    fn only_exports_a_meeting_filed_in_the_requested_workspace() {
        let conn = db();
        let meeting_id = seed_meeting(&conn, "w1");
        let folder = temp_dir("ws");
        let err = export_meeting(&conn, &folder, &[], &meeting_id, "w2", "md").unwrap_err();
        assert!(err.is("export.notInWorkspace"), "{err}");
        assert!(!folder.join("Sync.md").exists());
    }

    #[test]
    fn unknown_meeting_is_export_meeting_gone() {
        let conn = db();
        let folder = temp_dir("gone");
        let err = export_meeting(&conn, &folder, &[], "no-such-meeting", "w1", "md").unwrap_err();
        assert!(err.is("export.meetingGone"), "{err}");
    }

    #[test]
    fn srt_vtt_and_json_are_readable_outside_the_product() {
        let conn = db();
        let meeting_id = seed_meeting(&conn, "w1");
        add_segment(&conn, &meeting_id, "s1", "You", "Hello", 1000);
        let folder = temp_dir("fmts");

        let srt = export_meeting(&conn, &folder, &[], &meeting_id, "w1", "srt").unwrap();
        let srt_text = std::fs::read_to_string(&srt).unwrap();
        assert!(srt_text.contains("-->"));
        assert!(srt_text.contains("Hello"));

        let vtt = export_meeting(&conn, &folder, &[], &meeting_id, "w1", "vtt").unwrap();
        let vtt_text = std::fs::read_to_string(&vtt).unwrap();
        assert!(vtt_text.starts_with("WEBVTT"));
        assert!(vtt_text.contains("-->"));

        let json = export_meeting(&conn, &folder, &[], &meeting_id, "w1", "json").unwrap();
        let json_text = std::fs::read_to_string(&json).unwrap();
        let parsed: serde_json::Value = serde_json::from_str(&json_text).unwrap();
        assert_eq!(parsed["meeting"]["title"], "Sync");
        assert_eq!(parsed["transcript"][0]["text"], "Hello");
        assert!(parsed["notes"].is_null(), "no notes were saved for this meeting");
        let _ = std::fs::remove_dir_all(&folder);
    }

    #[test]
    fn a_meeting_without_notes_exports_its_transcript() {
        let conn = db();
        let meeting_id = seed_meeting(&conn, "w1");
        add_segment(&conn, &meeting_id, "s1", "You", "Hello", 1000);
        let folder = temp_dir("none");
        let path = export_meeting(&conn, &folder, &[], &meeting_id, "w1", "md").unwrap();
        let content = std::fs::read_to_string(&path).unwrap();
        assert!(content.contains("## Transcript"));
        assert!(!content.contains("## Notes"));
        let _ = std::fs::remove_dir_all(&folder);
    }
}
