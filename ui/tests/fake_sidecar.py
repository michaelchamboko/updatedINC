"""Fake Sidecar for pytest: localhost Facade server, no audio, no models, no Rust.

Mirrors core/src/facade.rs::Facade dispatch for the verbs the UI needs today
(handshake, ping) plus test-supplied handlers, and pushes typed events on the
same JSON-lines connection.
"""

from __future__ import annotations

import json
import socket
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from nexq_ui.facade import PROTOCOL, SERVER_NAME, ErrorBody, Event, Response

Handler = Callable[[dict[str, Any]], Any]


class FakeSidecar:
    """Start one in tests and point a FacadeClient at its port."""

    def __init__(self, server_version: str = "0.0.0-fake", port: int = 0) -> None:
        self.server_version = server_version
        self._bind_port = port
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._conns: list[socket.socket] = []
        self._write_lock = threading.Lock()
        self._handlers: dict[str, Handler] = {}
        self._stop = threading.Event()
        # Meeting session record (T16): idle until start_meeting, active until stop_meeting.
        self._meeting_id: str | None = None
        self._meeting_title: str = ""
        self._meeting_workspace_id: str | None = None
        self._meeting_start_time: str = ""
        # Workspaces (T36): "general" always exists and is never archived or deleted.
        self._workspaces: dict[str, dict[str, Any]] = {
            "general": {
                "id": "general",
                "name": "General",
                "archived": False,
                "is_default": True,
            }
        }
        self._workspace_counter = 0
        # Meeting ids filed in each workspace (for the delete guard and count).
        self._meetings_by_workspace: dict[str, list[str]] = {}
        # Every meeting that has been started: id -> {id, title, start_time,
        # workspace_id, end_time}. Finished meetings stay listed.
        self._meetings: dict[str, dict[str, Any]] = {}
        # Library roots filed per workspace (T38): workspace_id -> [{kind, ref_id, label}].
        self._library: dict[str, list[dict[str, Any]]] = {}
        # Every library item ever added: (kind, ref_id) -> label.
        self._library_items: dict[tuple[str, str], str | None] = {}
        # Saved sources the library and indexer read (kind -> ids).
        self._sources: dict[str, list[str]] = {"folder": ["f1"], "server": []}
        # Workspaces rescanned on demand (T38).
        self._rescanned: list[str] = []
        # Library snippets (T39): id -> {id, workspace_id, title, markdown}.
        self._snippets: dict[str, dict[str, Any]] = {}
        self._snippet_workspaces: dict[str, list[str]] = {}
        self._segment_counter = 0
        self._you_muted = False
        self._them_muted = False
        # Answer sessions (T21): one per successful ask, id carries into T22 events.
        self._answers: list[dict[str, Any]] = []
        self._answer_counter = 0
        # Brief control calls (T43): (verb, meeting_id) in receipt order.
        self._brief_calls: list[tuple[str, str]] = []
        # Talking point ticks (T44): (point_id, ticked) in receipt order.
        self._point_calls: list[tuple[str, str, bool]] = []
        # Workspace memory suggestions: workspace_id -> [{id, kind, title, text,
        # source_meeting, source_ms, status}]. status is "suggested" | "saved".
        self._memory: dict[str, list[dict[str, Any]]] = {}
        self._suggest_calls: list[dict[str, Any]] = []
        self._resolve_calls: list[dict[str, Any]] = []
        self._memory_counter = 0

    @property
    def answers(self) -> list[dict[str, Any]]:
        """Answer session records created by ``ask``, in creation order."""
        return list(self._answers)

    @property
    def brief_calls(self) -> list[tuple[str, str]]:
        """Brief control calls received: ``("brief_start"|...|"brief_stop", meeting_id)``."""
        return list(self._brief_calls)

    @property
    def point_calls(self) -> list[tuple[str, str, bool]]:
        """Talking point tick calls received: ``("point_tick", point_id, ticked)``."""
        return list(self._point_calls)

    @property
    def suggests(self) -> list[dict[str, Any]]:
        """``suggest_memory`` requests received, in order."""
        return list(self._suggest_calls)

    @property
    def resolves(self) -> list[dict[str, Any]]:
        """``resolve_memory`` requests received, in order."""
        return list(self._resolve_calls)

    def set_suggestions(self, workspace_id: str, items: list[dict[str, Any]]) -> None:
        """Seed the fake with suggested memory items for a workspace (tests only)."""
        self._memory[workspace_id] = [
            {**item, "status": "suggested", "id": item.get("id", f"mem-{self._memory_counter + i}")}
            for i, item in enumerate(items)
        ]
        self._memory_counter += len(items)

    def memory_items(self, workspace_id: str) -> list[dict[str, Any]]:
        """The workspace's saved and suggested items (dismissed stay hidden)."""
        return [it for it in self._memory.get(workspace_id, []) if it["status"] != "dismissed"]

    def saved_items(self, workspace_id: str) -> list[dict[str, Any]]:
        """The workspace's saved memory items."""
        return [it for it in self._memory.get(workspace_id, []) if it["status"] == "saved"]

    def _emit_memory_changed(self, workspace_id: str) -> None:
        self.emit("memory_changed", {"workspace_id": workspace_id})

    def start(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", self._bind_port))
        listener.listen()
        self._listener = listener
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="fake-sidecar", daemon=True
        )
        self._accept_thread.start()

    @property
    def port(self) -> int:
        if self._listener is None:
            raise RuntimeError("FakeSidecar is not started")
        return self._listener.getsockname()[1]

    def stop(self) -> None:
        self._stop.set()
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        with self._write_lock:
            for conn in self._conns:
                # shutdown wakes each serve thread's recv; close alone would not.
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    conn.close()
                except OSError:
                    pass
            self._conns.clear()
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2)
            self._accept_thread = None

    def set_handler(self, verb: str, handler: Handler) -> None:
        """Answer `verb` with `handler(params) -> result` instead of unknown_verb."""
        self._handlers[verb] = handler

    def set_library_sources(self, folders: list[str], servers: list[str]) -> None:
        """Configure which folders/servers the fake treats as saved sources."""
        self._sources = {"folder": list(folders), "server": list(servers)}

    def push_you_segment(
        self,
        text: str,
        timestamp_ms: int,
        *,
        is_final: bool = False,
        confidence: float = 1.0,
        segment_id: str | None = None,
    ) -> bool:
        """Push one You (mic) transcript segment — the fixture path, no live mic."""
        return self.push_segment(
            "You",
            text,
            timestamp_ms,
            is_final=is_final,
            confidence=confidence,
            segment_id=segment_id,
        )

    def push_them_segment(
        self,
        text: str,
        timestamp_ms: int,
        *,
        is_final: bool = False,
        confidence: float = 1.0,
        segment_id: str | None = None,
    ) -> bool:
        """Push one Them (system/call audio) transcript segment — no live capture."""
        return self.push_segment(
            "Them",
            text,
            timestamp_ms,
            is_final=is_final,
            confidence=confidence,
            segment_id=segment_id,
        )

    def push_segment(
        self,
        speaker: str,
        text: str,
        timestamp_ms: int,
        *,
        is_final: bool = False,
        confidence: float = 1.0,
        segment_id: str | None = None,
    ) -> bool:
        """Push one transcript segment for `speaker` (You or Them).

        Mirrors the Facade seam: emits `transcript_update` (partial) or
        `transcript_final` with the golden `segment` shape while a Meeting is
        active. Returns False (and emits nothing) when no meeting is active.
        """
        if self._meeting_id is None:
            return False
        if speaker == "You" and self._you_muted:
            return False
        if speaker == "Them" and self._them_muted:
            return False
        self._segment_counter += 1
        if segment_id is None:
            segment_id = f"seg-{self._segment_counter}"
        event = "transcript_final" if is_final else "transcript_update"
        self.emit(
            event,
            {
                "segment": {
                    "id": segment_id,
                    "text": text,
                    "speaker": speaker,
                    "timestamp_ms": timestamp_ms,
                    "is_final": is_final,
                    "confidence": confidence,
                }
            },
        )
        return True


    def stream_answer(self, answer_id: str) -> bool:
        """Stream one answer session's text as tokens then ``answer_end``.

        Mirrors core/src/facade.rs::stream_answer (T22 seam). Returns False
        when the session is unknown or already ended.
        """
        session = self._find_answer(answer_id)
        if session is None:
            return False
        if session["status"] != "streaming":
            return False
        session["status"] = "done"
        text = session["text"]
        for token in self._chunk_text(text):
            self.emit("answer_token", {"answer_id": answer_id, "token": token})
        self.emit(
            "answer_end",
            {
                "answer_id": answer_id,
                "cancelled": False,
                "error": None,
                "text": text,
                "sources": session.get("sources", []),
            },
        )
        return True

    def cancel_answer(self, answer_id: str) -> bool:
        """Cancel an in-flight answer: no more tokens, end with cancelled=True."""
        session = self._find_answer(answer_id)
        if session is None or session["status"] != "streaming":
            return False
        session["status"] = "cancelled"
        self.emit(
            "answer_end",
            {
                "answer_id": answer_id,
                "cancelled": True,
                "error": None,
                "text": None,
                "sources": session.get("sources", []),
            },
        )
        return True

    def _find_answer(self, answer_id: str) -> dict[str, Any] | None:
        for a in self._answers:
            if a["id"] == answer_id:
                return a
        return None

    @staticmethod
    def _chunk_text(text: str) -> list[str]:
        words = text.split(" ")
        chunks = []
        i = 0
        while i < len(words):
            end = min(i + 2, len(words))
            chunk = " ".join(words[i:end])
            if chunk:
                chunks.append(chunk)
            i = end
        return chunks

    def emit(self, event: str, payload: Any = None) -> None:
        """Push one typed event to every connected client."""
        line = (Event(event=event, payload=payload).to_line() + "\n").encode()
        with self._write_lock:
            for conn in self._conns:
                try:
                    conn.sendall(line)
                except OSError:
                    pass

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()  # type: ignore[union-attr]
            except OSError:
                return
            # Register before serving so emit() reaches the client as soon as
            # it is accepted, not only once the serve thread starts.
            with self._write_lock:
                self._conns.append(conn)
            thread = threading.Thread(
                target=self._serve_conn, args=(conn,), name="fake-sidecar-conn", daemon=True
            )
            thread.start()

    def _serve_conn(self, conn: socket.socket) -> None:
        # Raw recv + line split (same reason as FacadeClient._read_loop).
        buf = b""
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    text = raw.decode("utf-8", errors="replace")
                    if not text.strip():
                        continue
                    reply = self._handle_line(text)
                    if reply is not None:
                        with self._write_lock:
                            conn.sendall((reply + "\n").encode())
        except OSError:
            pass
        finally:
            with self._write_lock:
                if conn in self._conns:
                    self._conns.remove(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _handle_line(self, line: str) -> str | None:
        text = line.strip()
        if not text:
            return None
        try:
            value = json.loads(text)
        except ValueError as err:
            return _fail(None, "parse_error", f"not a JSON object: {err}").to_line()
        if not isinstance(value, dict):
            return _fail(None, "bad_request", "message must be a JSON object").to_line()
        id_ = value.get("id")
        verb = value.get("verb")
        if not isinstance(verb, str):
            verb = ""
        params = value.get("params")
        if not isinstance(params, dict):
            params = {}
        if verb == "handshake":
            return self._handshake(id_, params)
        if verb == "ping":
            return Response(id=id_, ok=True, result={"pong": True}).to_line()
        if verb == "start_meeting":
            return self._start_meeting(id_, params)
        if verb == "stop_meeting":
            return self._stop_meeting(id_, params)
        if verb == "meeting_status":
            return self._meeting_status(id_)
        if verb == "set_mute":
            return self._set_mute(id_, params)
        if verb == "ask":
            return self._ask(id_, params)
        if verb == "cancel_answer":
            return self._cancel_answer(id_, params)
        if verb == "brief_start":
            return self._brief_start(id_, params)
        if verb == "brief_stop":
            return self._brief_stop(id_, params)
        if verb == "brief_pause":
            return self._brief_pause(id_, params)
        if verb == "brief_resume":
            return self._brief_resume(id_, params)
        if verb == "point_tick":
            return self._point_tick(id_, params)
        if verb == "list_memory":
            return self._list_memory(id_, params)
        if verb == "suggest_memory":
            return self._suggest_memory(id_, params)
        if verb == "resolve_memory":
            return self._resolve_memory(id_, params)
        if verb == "list_meetings":
            return self._list_meetings(id_, params)
        if verb == "workspaces":
            return self._workspaces_verb(id_, params)
        if verb == "create_workspace":
            return self._create_workspace(id_, params)
        if verb == "update_workspace":
            return self._update_workspace(id_, params)
        if verb == "archive_workspace":
            return self._archive_workspace(id_, params)
        if verb == "delete_workspace":
            return self._delete_workspace(id_, params)
        if verb == "list_library":
            return self._list_library(id_, params)
        if verb == "add_workspace_item":
            return self._add_workspace_item(id_, params)
        if verb == "remove_workspace_item":
            return self._remove_workspace_item(id_, params)
        if verb == "get_index_status":
            return self._get_index_status(id_, params)
        if verb == "rescan_workspace":
            return self._rescan_workspace(id_, params)
        if verb == "search":
            return self._search(id_, params)
        if verb == "add_workspace_text":
            return self._add_workspace_text(id_, params)
        if verb == "update_workspace_note":
            return self._update_workspace_note(id_, params)
        if verb == "get_workspace_note":
            return self._get_workspace_note(id_, params)
        if verb == "":
            return _fail(id_, "bad_request", "missing verb").to_line()
        handler = self._handlers.get(verb)
        if handler is not None:
            return Response(id=id_, ok=True, result=handler(params)).to_line()
        return _fail(id_, "unknown_verb", f"unknown verb: {verb}").to_line()

    def _start_meeting(self, id_: Any, params: dict[str, Any]) -> str:
        if self._meeting_id is not None:
            return _fail(
                id_,
                "meeting_already_active",
                f"meeting {self._meeting_id} is already active",
            ).to_line()
        title = params.get("title")
        if not isinstance(title, str) or not title:
            title = "Meeting"
        workspace_id = params.get("workspace_id")
        if not isinstance(workspace_id, str):
            workspace_id = None
        self._meeting_id = str(uuid.uuid4())
        self._meeting_title = title
        self._meeting_workspace_id = workspace_id
        self._meeting_start_time = _now_rfc3339()
        self._meetings[self._meeting_id] = {
            "id": self._meeting_id,
            "title": self._meeting_title,
            "start_time": self._meeting_start_time,
            "workspace_id": self._meeting_workspace_id,
            "end_time": None,
        }
        if workspace_id is not None and workspace_id in self._workspaces:
            self._meetings_by_workspace.setdefault(workspace_id, []).append(
                self._meeting_id
            )
        self._emit_capture_start()
        return Response(
            id=id_,
            ok=True,
            result={
                "meeting_id": self._meeting_id,
                "start_time": self._meeting_start_time,
                "title": self._meeting_title,
                "workspace_id": self._meeting_workspace_id,
            },
        ).to_line()

    def _stop_meeting(self, id_: Any, params: dict[str, Any]) -> str:
        if self._meeting_id is None:
            return _fail(id_, "no_active_meeting", "no meeting is active").to_line()
        asked = params.get("meeting_id")
        if isinstance(asked, str) and asked != self._meeting_id:
            return _fail(
                id_,
                "meeting_not_found",
                f"meeting {asked} is not the active meeting",
            ).to_line()
        meeting_id = self._meeting_id
        ws_id = self._meeting_workspace_id
        end_time = _now_rfc3339()
        self._meeting_id = None
        self._meeting_title = ""
        self._meeting_workspace_id = None
        self._meeting_start_time = ""
        record = self._meetings.get(meeting_id)
        if record is not None:
            record["end_time"] = end_time
        if ws_id is not None:
            listed = self._meetings_by_workspace.get(ws_id)
            if listed is not None and meeting_id in listed:
                listed.remove(meeting_id)
        self._emit_capture_stop()
        return Response(
            id=id_,
            ok=True,
            result={"meeting_id": meeting_id, "end_time": end_time},
        ).to_line()

    def _emit_capture_start(self) -> None:
        """Mirror the Facade seam: readiness events for You and Them."""
        for side, device in (("you", "Default Microphone"), ("them", "System Audio")):
            self.emit(
                "audio_capture_status",
                {"side": side, "state": "starting", "device": device, "message": ""},
            )
        for side, device in (("you", "Default Microphone"), ("them", "System Audio")):
            self.emit(
                "audio_capture_status",
                {"side": side, "state": "ready", "device": device, "message": ""},
            )
        self.emit(
            "them_source_status",
            {
                "mode": "all",
                "state": "all",
                "app_name": None,
                "exe": None,
                "note": None,
                "meeting_only": False,
            },
        )
        for side in ("you", "them"):
            self.emit(
                "stt_connection_status",
                {"side": side, "provider": "", "state": "connected", "message": ""},
            )

    def _emit_capture_stop(self) -> None:
        """Mirror the Facade seam: capture stopped."""
        for side, device in (("you", "Default Microphone"), ("them", "System Audio")):
            self.emit(
                "audio_capture_status",
                {"side": side, "state": "stopped", "device": device, "message": ""},
            )
        for side in ("you", "them"):
            self.emit(
                "stt_connection_status",
                {"side": side, "provider": "", "state": "disconnected", "message": ""},
            )

    def _meeting_status(self, id_: Any) -> str:
        if self._meeting_id is None:
            return Response(
                id=id_, ok=True, result={"meeting_id": None, "state": "idle"}
            ).to_line()
        return Response(
            id=id_,
            ok=True,
            result={"meeting_id": self._meeting_id, "state": "active"},
        ).to_line()

    def _set_mute(self, id_: Any, params: dict[str, Any]) -> str:
        """Mute or unmute one stream; mirrors core/src/facade.rs::set_mute."""
        side = params.get("side")
        if not isinstance(side, str):
            return _fail(id_, "bad_request", "missing side").to_line()
        if side not in ("you", "them"):
            return _fail(id_, "invalid_side", f"unknown side: {side}").to_line()
        muted = params.get("muted")
        if not isinstance(muted, bool):
            return _fail(id_, "bad_request", "missing muted").to_line()
        if side == "you":
            self._you_muted = muted
        else:
            self._them_muted = muted
        return Response(id=id_, ok=True, result={"side": side, "muted": muted}).to_line()

    def _ask(self, id_: Any, params: dict[str, Any]) -> str:
        """Create an answer session; mirrors core/src/facade.rs::ask (T21)."""
        known = ("question", "meeting_id", "workspace_id")
        for key in params:
            if key not in known:
                return _fail(id_, "bad_request", f"unknown field: {key}").to_line()
        question = params.get("question")
        if not isinstance(question, str) or not question.strip():
            return _fail(id_, "bad_request", "missing question").to_line()
        meeting_raw = params.get("meeting_id")
        if meeting_raw is not None and (
            not isinstance(meeting_raw, str) or not meeting_raw
        ):
            return _fail(
                id_, "bad_request", "meeting_id must be a non-empty string"
            ).to_line()
        workspace_raw = params.get("workspace_id")
        if workspace_raw is not None and (
            not isinstance(workspace_raw, str) or not workspace_raw
        ):
            return _fail(
                id_, "bad_request", "workspace_id must be a non-empty string"
            ).to_line()
        meeting_id = meeting_raw if isinstance(meeting_raw, str) else None
        workspace_id = workspace_raw if isinstance(workspace_raw, str) else None
        if meeting_id is None and workspace_id is None:
            return _fail(id_, "bad_request", "missing scope").to_line()
        if meeting_id is not None:
            if self._meeting_id is None:
                return _fail(id_, "no_active_meeting", "no meeting is active").to_line()
            if self._meeting_id != meeting_id:
                return _fail(
                    id_,
                    "meeting_not_found",
                    f"meeting {meeting_id} is not the active meeting",
                ).to_line()
        self._answer_counter += 1
        answer_id = f"ans-{self._answer_counter}"
        # Stub provider: deterministic, no cloud credentials (T23 routes real ones).
        text = f"Stub answer: {question}"
        # Provenance: a workspace-scoped answer rests on what retrieval found.
        sources: list[dict[str, object]] = []
        if workspace_id is not None:
            sources = [
                {
                    "kind": "document",
                    "ref_id": "d1",
                    "title": "Pricing plan",
                    "snippet": "the budget was agreed",
                }
            ]
        self._answers.append(
            {
                "id": answer_id,
                "question": question,
                "meeting_id": meeting_id,
                "workspace_id": workspace_id,
                "status": "streaming",
                "text": text,
                "error": None,
                "sources": sources,
            }
        )
        return Response(id=id_, ok=True, result={"answer_id": answer_id}).to_line()


    def _cancel_answer(self, id_: Any, params: dict[str, Any]) -> str:
        """Cancel an in-flight answer; mirrors core/src/facade.rs::cancel_answer_verb."""
        answer_id = params.get("answer_id")
        if not isinstance(answer_id, str) or not answer_id:
            return _fail(id_, "bad_request", "missing answer_id").to_line()
        if self.cancel_answer(answer_id):
            return Response(
                id=id_, ok=True, result={"answer_id": answer_id, "cancelled": True}
            ).to_line()
        return _fail(
            id_, "answer_not_found", f"answer {answer_id} is not in flight"
        ).to_line()

    # --- T43: brief controls ---

    def _brief_start(self, id_: Any, params: dict[str, Any]) -> str:
        mid = self._meeting_id_param(id_, params)
        if mid is None:
            return _fail(id_, "bad_request", "missing meeting id").to_line()
        self._brief_calls.append(("brief_start", mid))
        return Response(id=id_, ok=True, result={}).to_line()

    def _brief_stop(self, id_: Any, params: dict[str, Any]) -> str:
        mid = self._meeting_id_param(id_, params)
        if mid is None:
            return _fail(id_, "bad_request", "missing meeting id").to_line()
        self._brief_calls.append(("brief_stop", mid))
        return Response(id=id_, ok=True, result={}).to_line()

    def _brief_pause(self, id_: Any, params: dict[str, Any]) -> str:
        mid = self._meeting_id_param(id_, params)
        if mid is None:
            return _fail(id_, "bad_request", "missing meeting id").to_line()
        self._brief_calls.append(("brief_pause", mid))
        return Response(id=id_, ok=True, result={}).to_line()

    def _brief_resume(self, id_: Any, params: dict[str, Any]) -> str:
        mid = self._meeting_id_param(id_, params)
        if mid is None:
            return _fail(id_, "bad_request", "missing meeting id").to_line()
        self._brief_calls.append(("brief_resume", mid))
        return Response(id=id_, ok=True, result={}).to_line()

    @staticmethod
    def _meeting_id_param(id_: Any, params: dict[str, Any]) -> str | None:
        mid = params.get("meeting_id")
        return mid if isinstance(mid, str) and mid else None

    def _point_tick(self, id_: Any, params: dict[str, Any]) -> str:
        mid = self._meeting_id_param(id_, params)
        point_id = params.get("point_id")
        ticked = params.get("ticked")
        if mid is None:
            return _fail(id_, "bad_request", "missing meeting id").to_line()
        if not isinstance(point_id, str) or not point_id:
            return _fail(id_, "bad_request", "missing point id").to_line()
        if not isinstance(ticked, bool):
            return _fail(id_, "bad_request", "missing ticked").to_line()
        self._point_calls.append(("point_tick", point_id, ticked))
        return Response(id=id_, ok=True, result={}).to_line()

    # --- T41: workspace memory suggestions ---

    def _list_memory(self, id_: Any, params: dict[str, Any]) -> str:
        ws = params.get("workspace_id")
        if not isinstance(ws, str) or not ws:
            return _fail(id_, "bad_request", "missing workspace id").to_line()
        return Response(
            id=id_, ok=True, result={"items": self.memory_items(ws)}
        ).to_line()

    def _suggest_memory(self, id_: Any, params: dict[str, Any]) -> str:
        ws = params.get("workspace_id")
        meeting_id = params.get("meeting_id")
        if not isinstance(ws, str) or not ws:
            return _fail(id_, "bad_request", "missing workspace id").to_line()
        if not isinstance(meeting_id, str) or not meeting_id:
            return _fail(id_, "bad_request", "missing meeting id").to_line()
        self._suggest_calls.append(
            {"workspace_id": ws, "meeting_id": meeting_id, "confirm_private": params.get("confirm_private", False)}
        )
        return Response(id=id_, ok=True, result={"items": self.memory_items(ws)}).to_line()

    def _resolve_memory(self, id_: Any, params: dict[str, Any]) -> str:
        item_id = params.get("id")
        action = params.get("action")
        patch = params.get("patch")
        if not isinstance(item_id, str) or not item_id:
            return _fail(id_, "bad_request", "missing id").to_line()
        if action not in ("save", "dismiss"):
            return _fail(id_, "bad_request", "unknown action").to_line()
        self._resolve_calls.append({"id": item_id, "action": action, "patch": patch})
        for ws, items in self._memory.items():
            for item in items:
                if item["id"] == item_id:
                    if action == "save":
                        item["status"] = "saved"
                        if isinstance(patch, dict):
                            item["title"] = patch.get("title", item["title"])
                            item["text"] = patch.get("text", item["text"])
                            item["kind"] = patch.get("kind", item["kind"])
                    else:
                        item["status"] = "dismissed"
                    self._emit_memory_changed(ws)
                    return Response(id=id_, ok=True, result={}).to_line()
        return _fail(id_, "memory.notFound", f"memory item {item_id} is not known").to_line()

    def add_meeting(
        self,
        meeting_id: str,
        title: str,
        start_time: str,
        workspace_id: str | None = None,
        *,
        end_time: str | None = None,
    ) -> None:
        """Seed a finished meeting record (tests only)."""
        self._meetings[meeting_id] = {
            "id": meeting_id,
            "title": title,
            "start_time": start_time,
            "workspace_id": workspace_id,
            "end_time": end_time,
        }

    def _list_meetings(self, id_: Any, params: dict[str, Any]) -> str:
        """List meetings, newest first, filtered by workspace and start date."""
        workspace = params.get("workspace_id")
        after = params.get("after")
        before = params.get("before")
        listed = [
            m
            for m in self._meetings.values()
            if (workspace is None or m["workspace_id"] == workspace)
            and (after is None or str(m["start_time"])[:10] >= after)
            and (before is None or str(m["start_time"])[:10] <= before)
        ]
        listed.sort(key=lambda m: str(m["start_time"]), reverse=True)
        return Response(id=id_, ok=True, result={"meetings": listed}).to_line()

    # --- T36: workspace CRUD, mirroring core/src/facade.rs ---

    def _workspaces_verb(self, id_: Any, params: dict[str, Any]) -> str:
        include_archived = params.get("include_archived")
        if not isinstance(include_archived, bool):
            include_archived = False
        listed = [
            ws
            for ws in self._workspaces.values()
            if include_archived or not ws["archived"]
        ]
        return Response(id=id_, ok=True, result={"workspaces": listed}).to_line()

    def _create_workspace(self, id_: Any, params: dict[str, Any]) -> str:
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return _fail(id_, "workspace.nameRequired", "Give the workspace a name.").to_line()
        if len(name) > 80:
            return _fail(id_, "workspace.nameTooLong", "Keep the name under 80 characters.").to_line()
        wid = str(uuid.uuid4())
        self._workspace_counter += 1
        self._workspaces[wid] = {
            "id": wid,
            "name": name.strip(),
            "archived": False,
            "is_default": False,
            "sort": self._workspace_counter,
        }
        self._meetings_by_workspace[wid] = []
        return Response(id=id_, ok=True, result={"workspace": self._workspaces[wid]}).to_line()

    def _update_workspace(self, id_: Any, params: dict[str, Any]) -> str:
        wid = params.get("id")
        if not isinstance(wid, str) or not wid:
            return _fail(id_, "bad_request", "missing workspace id").to_line()
        ws = self._workspaces.get(wid)
        if ws is None:
            return _fail(id_, "workspace.gone", "This workspace no longer exists.").to_line()
        if "name" in params:
            name = params["name"]
            if not isinstance(name, str) or not name.strip():
                return _fail(id_, "workspace.nameRequired", "Give the workspace a name.").to_line()
            ws["name"] = name.strip()
        if "archived" in params:
            ws["archived"] = bool(params["archived"])
        return Response(id=id_, ok=True, result={"workspace": ws}).to_line()

    def _archive_workspace(self, id_: Any, params: dict[str, Any]) -> str:
        wid = params.get("id")
        if not isinstance(wid, str) or not wid:
            return _fail(id_, "bad_request", "missing workspace id").to_line()
        archived = params.get("archived")
        if not isinstance(archived, bool):
            return _fail(id_, "bad_request", "missing archived").to_line()
        if wid == "general":
            return _fail(id_, "workspace.generalCantArchive", "General can't be archived.").to_line()
        ws = self._workspaces.get(wid)
        if ws is None:
            return _fail(id_, "workspace.gone", "This workspace no longer exists.").to_line()
        ws["archived"] = archived
        return Response(id=id_, ok=True, result={"workspace": ws}).to_line()

    def _delete_workspace(self, id_: Any, params: dict[str, Any]) -> str:
        wid = params.get("id")
        if not isinstance(wid, str) or not wid:
            return _fail(id_, "bad_request", "missing workspace id").to_line()
        if wid == "general":
            return _fail(id_, "workspace.generalCantDelete", "General can't be deleted.").to_line()
        # A meeting active in this workspace blocks deletion.
        if self._meeting_workspace_id == wid:
            return _fail(
                id_,
                "workspace.meetingRunning",
                f"A meeting is running in this workspace. End it first.",
            ).to_line()
        ws = self._workspaces.pop(wid, None)
        if ws is None:
            return _fail(id_, "workspace.gone", "This workspace no longer exists.").to_line()
        deleted = len(self._meetings_by_workspace.pop(wid, []))
        return Response(id=id_, ok=True, result={"deleted": deleted}).to_line()

    # --- T38: library roots and index status ---

    def _workspaces_for(self, kind: str, ref_id: str) -> list[str]:
        found: list[str] = []
        for ws, items in self._library.items():
            if any(it["kind"] == kind and it["ref_id"] == ref_id for it in items):
                found.append(ws)
        return sorted(found)

    def _list_library(self, id_: Any, params: dict[str, Any]) -> str:
        out: list[dict[str, Any]] = []
        for (kind, ref_id), label in self._library_items.items():
            workspaces = self._workspaces_for(kind, ref_id)
            out.append(
                {
                    "kind": kind,
                    "ref_id": ref_id,
                    "name": label or ref_id,
                    "status": "ready",
                    "detail": None,
                    "tokens": None,
                    "workspace_ids": workspaces,
                    "unfiled": not workspaces,
                }
            )
        return Response(id=id_, ok=True, result=out).to_line()

    def _add_workspace_item(self, id_: Any, params: dict[str, Any]) -> str:
        ws = params.get("id")
        kind = params.get("kind")
        ref_id = params.get("ref_id")
        if (
            not isinstance(ws, str)
            or not ws
            or kind not in ("folder", "server")
            or not isinstance(ref_id, str)
            or not ref_id
        ):
            return _fail(id_, "bad_request", "missing workspace id, kind or ref_id").to_line()
        if ws not in self._workspaces:
            return _fail(id_, "workspace.gone", "This workspace no longer exists.").to_line()
        if ref_id not in self._sources.get(kind, []):
            return _fail(
                id_, "workspace.itemNotInSources", "That folder or server is not in your saved sources."
            ).to_line()
        label = params.get("label")
        if not isinstance(label, str):
            label = None
        self._library_items[(kind, ref_id)] = label
        self._library.setdefault(ws, []).append({"kind": kind, "ref_id": ref_id, "label": label})
        return Response(id=id_, ok=True, result={}).to_line()

    def _remove_workspace_item(self, id_: Any, params: dict[str, Any]) -> str:
        ws = params.get("id")
        kind = params.get("kind")
        ref_id = params.get("ref_id")
        if (
            not isinstance(ws, str)
            or not ws
            or kind not in ("folder", "server")
            or not isinstance(ref_id, str)
            or not ref_id
        ):
            return _fail(id_, "bad_request", "missing workspace id, kind or ref_id").to_line()
        items = self._library.get(ws, [])
        self._library[ws] = [it for it in items if not (it["kind"] == kind and it["ref_id"] == ref_id)]
        return Response(id=id_, ok=True, result={}).to_line()

    def _get_index_status(self, id_: Any, params: dict[str, Any]) -> str:
        ws = params.get("id")
        if not isinstance(ws, str) or not ws:
            return _fail(id_, "bad_request", "missing workspace id").to_line()
        return Response(
            id=id_,
            ok=True,
            result={
                "workspace_id": ws,
                "state": "idle",
                "done": 0,
                "total": 0,
                "passages": 0,
                "skipped": [],
                "last_indexed_at": None,
                "folders": [],
            },
        ).to_line()

    def _rescan_workspace(self, id_: Any, params: dict[str, Any]) -> str:
        ws = params.get("id")
        if not isinstance(ws, str) or not ws or ws not in self._workspaces:
            return _fail(id_, "workspace.gone", "This workspace no longer exists.").to_line()
        self._rescanned.append(ws)
        return Response(id=id_, ok=True, result={}).to_line()

    # --- T39: library snippets and search ---

    def _search(self, id_: Any, params: dict[str, Any]) -> str:
        ws = params.get("id")
        query = params.get("query")
        if not isinstance(ws, str) or not ws:
            return _fail(id_, "bad_request", "missing workspace id").to_line()
        if not isinstance(query, str):
            return _fail(id_, "bad_request", "missing query").to_line()
        hits = [
            {
                "kind": "document",
                "ref_id": sid,
                "title": snippet["title"],
                "text": snippet["markdown"],
            }
            for sid, snippet in self._snippets.items()
            if snippet["workspace_id"] == ws and query.lower() in snippet["markdown"].lower()
        ]
        return Response(id=id_, ok=True, result=hits).to_line()

    def _add_workspace_text(self, id_: Any, params: dict[str, Any]) -> str:
        ws = params.get("id")
        title = params.get("title")
        markdown = params.get("markdown")
        if not isinstance(ws, str) or not ws or ws not in self._workspaces:
            return _fail(id_, "workspace.gone", "This workspace no longer exists.").to_line()
        if not isinstance(title, str) or not title:
            return _fail(id_, "bad_request", "missing title").to_line()
        if not isinstance(markdown, str):
            return _fail(id_, "bad_request", "missing markdown").to_line()
        sid = str(uuid.uuid4())
        self._snippets[sid] = {"id": sid, "workspace_id": ws, "title": title, "markdown": markdown}
        self._snippet_workspaces.setdefault(ws, []).append(sid)
        return Response(id=id_, ok=True, result={"id": sid}).to_line()

    def _update_workspace_note(self, id_: Any, params: dict[str, Any]) -> str:
        ref_id = params.get("ref_id")
        title = params.get("title")
        markdown = params.get("markdown")
        if not isinstance(ref_id, str) or not ref_id:
            return _fail(id_, "bad_request", "missing ref_id").to_line()
        snippet = self._snippets.get(ref_id)
        if snippet is None:
            return _fail(id_, "library.noteGone", "This note is gone.").to_line()
        if not isinstance(markdown, str) or not markdown.strip():
            return _fail(id_, "library.noteNeedsText", "A note needs text.").to_line()
        if isinstance(title, str):
            snippet["title"] = title
        snippet["markdown"] = markdown
        return Response(id=id_, ok=True, result={}).to_line()

    def _get_workspace_note(self, id_: Any, params: dict[str, Any]) -> str:
        ref_id = params.get("ref_id")
        if not isinstance(ref_id, str) or not ref_id:
            return _fail(id_, "bad_request", "missing ref_id").to_line()
        snippet = self._snippets.get(ref_id)
        if snippet is None:
            return _fail(id_, "library.noteGone", "This note is gone.").to_line()
        return Response(
            id=id_, ok=True, result={"title": snippet["title"], "text": snippet["markdown"]}
        ).to_line()

    def _handshake(self, id_: Any, params: dict[str, Any]) -> str:
        asked = params.get("protocol")
        # core/src/facade.rs only rejects a mismatched unsigned protocol number.
        if isinstance(asked, int) and not isinstance(asked, bool) and asked != PROTOCOL:
            return _fail(
                id_,
                "protocol_mismatch",
                f"client speaks protocol {asked}, server speaks {PROTOCOL}",
            ).to_line()
        session_id = str(uuid.uuid4())
        return Response(
            id=id_,
            ok=True,
            result={
                "session_id": session_id,
                "protocol": PROTOCOL,
                "server": SERVER_NAME,
                "server_version": self.server_version,
                "client": str(params.get("client", "")),
                "client_version": str(params.get("client_version", "")),
            },
        ).to_line()


def _now_rfc3339() -> str:
    """RFC3339 timestamp with whole seconds and +00:00 (matches the wire goldens)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _fail(id_: Any, code: str, message: str) -> Response:
    return Response(id=id_, ok=False, error=ErrorBody(code, message))
