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
from typing import Any, Callable

from nexq_ui.facade import PROTOCOL, SERVER_NAME, ErrorBody, Event, Response

Handler = Callable[[dict[str, Any]], Any]


class FakeSidecar:
    """Start one in tests and point a FacadeClient at its port."""

    def __init__(self, server_version: str = "0.0.0-fake") -> None:
        self.server_version = server_version
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._conns: list[socket.socket] = []
        self._write_lock = threading.Lock()
        self._handlers: dict[str, Handler] = {}
        self._stop = threading.Event()

    def start(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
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
        if verb == "":
            return _fail(id_, "bad_request", "missing verb").to_line()
        handler = self._handlers.get(verb)
        if handler is not None:
            return Response(id=id_, ok=True, result=handler(params)).to_line()
        return _fail(id_, "unknown_verb", f"unknown verb: {verb}").to_line()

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


def _fail(id_: Any, code: str, message: str) -> Response:
    return Response(id=id_, ok=False, error=ErrorBody(code, message))
