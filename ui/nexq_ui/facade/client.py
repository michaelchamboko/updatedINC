"""The one Facade client: UI code has no other socket handling.

Connects to the Sidecar's localhost TCP JSON-lines endpoint, performs the
handshake, sends requests and resolves them by id, and delivers typed events
to subscribers. See ADR 0001 and core/src/facade.rs for the wire protocol.
"""

from __future__ import annotations

import socket
import threading
from concurrent.futures import Future
from typing import Any, Callable

from nexq_ui import __version__
from nexq_ui.facade.protocol import (
    PROTOCOL,
    ErrorBody,
    Event,
    FacadeError,
    HandshakeResult,
    Request,
    Response,
    parse_line,
)

CLIENT_NAME = "nexq-ui"
DEFAULT_TIMEOUT = 5.0

EventCallback = Callable[[Event], None]


class FacadeClient:
    """JSON-lines Facade connection to the Sidecar (or a fake one in tests)."""

    def __init__(
        self,
        port: int,
        host: str = "127.0.0.1",
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._port = port
        self._host = host
        self._timeout = timeout
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._send_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[Any, Future[Any]] = {}
        self._callbacks: list[EventCallback] = []
        self._disconnect_callbacks: list[Callable[[], None]] = []
        self._closing = False
        self._next_id = 0
        self._session_id: str | None = None
        self._muted: dict[str, bool] = {}

    @property
    def session_id(self) -> str | None:
        """Session id from the handshake, if any."""
        return self._session_id

    def connect(self) -> None:
        sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
        sock.settimeout(None)  # reads block; request() carries the timeouts
        self._sock = sock
        self._thread = threading.Thread(
            target=self._read_loop, args=(sock,), name="facade-reader", daemon=True
        )
        self._thread.start()

    def handshake(
        self, client: str = CLIENT_NAME, client_version: str | None = None
    ) -> HandshakeResult:
        """Identify this client and agree on the protocol revision."""
        result = self.request(
            "handshake",
            {
                "client": client,
                "client_version": __version__ if client_version is None else client_version,
                "protocol": PROTOCOL,
            },
        )
        handshake = HandshakeResult.from_value(result)
        self._session_id = handshake.session_id
        return handshake

    def ping(self) -> Any:
        """Health check; returns {"pong": true}."""
        return self.request("ping")

    def start_meeting(
        self, title: str | None = None, workspace_id: str | None = None
    ) -> Any:
        """Start a Meeting session; returns {meeting_id, start_time, title, workspace_id}."""
        params: dict[str, Any] = {}
        if title is not None:
            params["title"] = title
        if workspace_id is not None:
            params["workspace_id"] = workspace_id
        return self.request("start_meeting", params or None)

    def stop_meeting(self, meeting_id: str) -> Any:
        """Stop the Meeting session; returns {meeting_id, end_time}."""
        return self.request("stop_meeting", {"meeting_id": meeting_id})

    def meeting_status(self) -> Any:
        """Idle vs active Meeting; returns {meeting_id, state}."""
        return self.request("meeting_status")

    def workspaces(self, include_archived: bool = False) -> Any:
        """List workspaces; archived ones are hidden unless requested."""
        return self.request("workspaces", {"include_archived": include_archived})

    def create_workspace(self, name: str, **fields: Any) -> Any:
        """Create a workspace; returns {"workspace": {...}}."""
        params: dict[str, Any] = {"name": name}
        params.update(fields)
        return self.request("create_workspace", params)

    def update_workspace(self, workspace_id: str, **fields: Any) -> Any:
        """Change the fields present (a name change is the rename)."""
        params: dict[str, Any] = {"id": workspace_id}
        params.update(fields)
        return self.request("update_workspace", params)

    def archive_workspace(self, workspace_id: str, archived: bool) -> Any:
        """Archive or restore a workspace; returns {"workspace": {...}}."""
        return self.request("archive_workspace", {"id": workspace_id, "archived": archived})

    def delete_workspace(self, workspace_id: str, mode: str = "move") -> Any:
        """Delete a workspace explicitly; returns {"deleted": <meeting count>}."""
        return self.request("delete_workspace", {"id": workspace_id, "mode": mode})

    def list_library(self) -> Any:
        """List the library: documents, folders, servers and the workspaces using them."""
        return self.request("list_library")

    def add_workspace_item(
        self, workspace_id: str, kind: str, ref_id: str, label: str | None = None
    ) -> Any:
        """File a saved folder or server in a workspace (library root).

        The item must already be in the saved sources, else ``FacadeError`` with
        ``workspace.itemNotInSources``.
        """
        params: dict[str, Any] = {"id": workspace_id, "kind": kind, "ref_id": ref_id}
        if label is not None:
            params["label"] = label
        return self.request("add_workspace_item", params)

    def remove_workspace_item(self, workspace_id: str, kind: str, ref_id: str) -> Any:
        """Unfile a library item from a workspace."""
        return self.request(
            "remove_workspace_item", {"id": workspace_id, "kind": kind, "ref_id": ref_id}
        )

    def get_index_status(self, workspace_id: str) -> Any:
        """How the workspace's library index is doing (idle / indexing / paused)."""
        return self.request("get_index_status", {"id": workspace_id})

    def rescan_workspace(self, workspace_id: str) -> Any:
        """Scan this workspace's material again now."""
        return self.request("rescan_workspace", {"id": workspace_id})

    def search(self, workspace_id: str, query: str) -> Any:
        """Search this workspace's Library content; results never leave it."""
        return self.request("search", {"id": workspace_id, "query": query})

    def add_workspace_text(
        self, workspace_id: str, title: str, markdown: str
    ) -> Any:
        """Save pasted text as a library note (a snippet); returns {"id": <note id>}."""
        return self.request(
            "add_workspace_text",
            {"id": workspace_id, "title": title, "markdown": markdown},
        )

    def update_workspace_note(self, ref_id: str, title: str, markdown: str) -> Any:
        """Save an edited note's title and text; returns {}."""
        return self.request(
            "update_workspace_note",
            {"ref_id": ref_id, "title": title, "markdown": markdown},
        )

    def get_workspace_note(self, ref_id: str) -> Any:
        """A note as the edit dialog shows it: {"title", "text"}."""
        return self.request("get_workspace_note", {"ref_id": ref_id})

    def set_mute(self, side: str, muted: bool) -> Any:
        """Mute or unmute one stream (``you`` or ``them``); returns {side, muted}.

        Tracks the verb response so the UI can render a muted side without
        a separate mute event (there is none on the wire).
        """
        result = self.request("set_mute", {"side": side, "muted": muted})
        if isinstance(result, dict):
            result_side = result.get("side")
            result_muted = result.get("muted")
            if isinstance(result_side, str) and isinstance(result_muted, bool):
                self._muted[result_side] = result_muted
        return result

    def is_muted(self, side: str) -> bool:
        """Whether the last successful ``set_mute`` marked `side` muted."""
        return self._muted.get(side, False)

    def ask(
        self,
        question: str,
        meeting_id: str | None = None,
        workspace_id: str | None = None,
    ) -> Any:
        """Ask a question in meeting/workspace scope; returns {answer_id}."""
        params: dict[str, Any] = {"question": question}
        if meeting_id is not None:
            params["meeting_id"] = meeting_id
        if workspace_id is not None:
            params["workspace_id"] = workspace_id
        return self.request("ask", params)


    def cancel_answer(self, answer_id: str) -> Any:
        """Cancel an in-flight answer; returns {answer_id, cancelled}."""
        return self.request("cancel_answer", {"answer_id": answer_id})

    def list_workspace_chats(self, workspace_id: str) -> Any:
        """List the chat threads of a workspace; returns {"chats": [...]}."""
        return self.request("list_chats", {"workspace_id": workspace_id})

    def list_meetings(
        self,
        workspace_id: str | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> Any:
        """List meetings, newest first, optionally filtered by workspace and
        start date (``after`` / ``before`` as ``YYYY-MM-DD``)."""
        params: dict[str, str] = {}
        if workspace_id is not None:
            params["workspace_id"] = workspace_id
        if after is not None:
            params["after"] = after
        if before is not None:
            params["before"] = before
        return self.request("list_meetings", params or None)

    def create_workspace_chat(
        self,
        workspace_id: str,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> Any:
        """Start a chat thread in a workspace; returns {"chat": {...}}."""
        params: dict[str, Any] = {"workspace_id": workspace_id}
        if provider is not None:
            params["provider"] = provider
        if model is not None:
            params["model"] = model
        if effort is not None:
            params["effort"] = effort
        return self.request("create_chat", params)

    def export_meeting(
        self, meeting_id: str, workspace_id: str, extension: str = "md"
    ) -> Any:
        """Export a meeting's transcript and notes; returns {"path": <file path>}.

        The meeting must be filed in ``workspace_id``; the Sidecar writes into
        the export folder it keeps and never overwrites an existing file.
        """
        return self.request(
            "export_meeting",
            {
                "meeting_id": meeting_id,
                "workspace_id": workspace_id,
                "extension": extension,
            },
        )

    def brief_start(self, meeting_id: str) -> Any:
        """Start the brief for a meeting; returns {}."""
        return self.request("brief_start", {"meeting_id": meeting_id})

    def brief_stop(self, meeting_id: str) -> Any:
        """Stop the brief for a meeting; returns {}."""
        return self.request("brief_stop", {"meeting_id": meeting_id})

    def brief_pause(self, meeting_id: str) -> Any:
        """Pause the brief for a meeting; returns {}."""
        return self.request("brief_pause", {"meeting_id": meeting_id})

    def brief_resume(self, meeting_id: str) -> Any:
        """Resume the brief for a meeting; returns {}."""
        return self.request("brief_resume", {"meeting_id": meeting_id})

    def point_tick(self, meeting_id: str, point_id: str, ticked: bool) -> Any:
        """Tick or un-tick one talking point in a meeting; returns {}."""
        return self.request(
            "point_tick", {"meeting_id": meeting_id, "point_id": point_id, "ticked": ticked}
        )

    def suggest_memory(
        self, workspace_id: str, meeting_id: str, confirm_private: bool = False
    ) -> Any:
        """Propose memory items from an ended meeting; returns the suggestions."""
        return self.request(
            "suggest_memory",
            {
                "workspace_id": workspace_id,
                "meeting_id": meeting_id,
                "confirm_private": confirm_private,
            },
        )

    def list_memory(self, workspace_id: str) -> Any:
        """The workspace's saved and suggested memory items, newest first."""
        return self.request("list_memory", {"workspace_id": workspace_id})

    def resolve_memory(self, item_id: str, action: str, patch: dict[str, Any] | None = None) -> Any:
        """Approve (``save``) or dismiss (``dismiss``) one suggestion, with optional edits."""
        params: dict[str, Any] = {"id": item_id, "action": action}
        if patch is not None:
            params["patch"] = patch
        return self.request("resolve_memory", params)

    def shutdown(self) -> Any:
        """Ask the Sidecar to exit cleanly; returns {"stopping": true}.

        The Sidecar replies, then the process ends with code 0 (the smoke
        pack's release gate, T32).
        """
        return self.request("shutdown")

    def request(
        self, verb: str, params: dict[str, Any] | None = None, timeout: float | None = None
    ) -> Any:
        """Send one request and await its result.

        Raises FacadeError when the Sidecar answers ok=false, TimeoutError when
        no answer arrives, and ConnectionError when the connection is gone.
        """
        sock = self._sock
        if sock is None:
            raise ConnectionError("not connected")
        with self._pending_lock:
            self._next_id += 1
            req_id = self._next_id
            future: Future[Any] = Future()
            self._pending[req_id] = future
        try:
            with self._send_lock:
                sock.sendall(
                    (Request(id=req_id, verb=verb, params=params).to_line() + "\n").encode()
                )
        except OSError as err:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise ConnectionError("connection lost") from err
        try:
            return future.result(timeout if timeout is not None else self._timeout)
        finally:
            with self._pending_lock:
                self._pending.pop(req_id, None)

    def on_event(self, callback: EventCallback) -> Callable[[], None]:
        """Subscribe to typed events. Returns an unsubscribe callable."""
        self._callbacks.append(callback)

        def unsubscribe() -> None:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

        return unsubscribe

    def on_disconnect(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to unexpected connection loss (not explicit close).

        Returns an unsubscribe callable. Callbacks run on the reader thread.
        """
        self._disconnect_callbacks.append(callback)

        def unsubscribe() -> None:
            if callback in self._disconnect_callbacks:
                self._disconnect_callbacks.remove(callback)

        return unsubscribe

    def close(self) -> None:
        self._closing = True
        sock, self._sock = self._sock, None
        thread, self._thread = self._thread, None
        if sock is not None:
            # shutdown wakes the reader thread's recv; close alone would not.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
        if thread is not None:
            thread.join(timeout=self._timeout)
        self._fail_pending(ConnectionError("connection closed"))

    def __enter__(self) -> FacadeClient:
        if self._sock is None:
            self.connect()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _read_loop(self, sock: socket.socket) -> None:
        # Raw recv + line split: a socket.makefile read is not woken by
        # shutdown() on Windows, and closing the buffered reader deadlocks
        # against the blocked read.
        buf = b""
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    msg = parse_line(raw.decode("utf-8", errors="replace"))
                    if isinstance(msg, Event):
                        self._dispatch(msg)
                    elif isinstance(msg, Response):
                        self._resolve(msg)
        except OSError:
            pass
        self._fail_pending(ConnectionError("connection closed"))
        if not self._closing:
            for callback in list(self._disconnect_callbacks):
                try:
                    callback()
                except Exception:
                    pass

    def _dispatch(self, event: Event) -> None:
        for callback in list(self._callbacks):
            try:
                callback(event)
            except Exception:
                pass

    def _resolve(self, response: Response) -> None:
        with self._pending_lock:
            future = self._pending.pop(response.id, None)
        if future is None:
            return
        if response.ok:
            future.set_result(response.result)
        else:
            error = response.error or ErrorBody("unknown", "request failed")
            future.set_exception(FacadeError(error.code, error.message))

    def _fail_pending(self, error: Exception) -> None:
        with self._pending_lock:
            pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(error)
