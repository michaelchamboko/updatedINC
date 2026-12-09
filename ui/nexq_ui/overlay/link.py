"""Sidecar connection health for the overlay: connect, report, reconnect.

Keeps one FacadeClient connection alive across Sidecar restarts. Reports
plain status strings to subscribers so the overlay shell can show them;
no Qt here so the logic runs headless in tests.
"""

from __future__ import annotations

import threading
from typing import Callable

from nexq_ui.facade import FacadeClient, FacadeError

STATUS_CONNECTING = "connecting"
STATUS_CONNECTED = "connected"
STATUS_DISCONNECTED = "disconnected"

StatusCallback = Callable[[str], None]


class SidecarLink:
    """Owns one Facade connection: handshakes, reports loss, reconnects."""

    def __init__(
        self,
        port: int,
        host: str = "127.0.0.1",
        *,
        reconnect: bool = True,
        backoff_base: float = 0.5,
        backoff_max: float = 8.0,
    ) -> None:
        self._port = port
        self._host = host
        self._reconnect = reconnect
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._client: FacadeClient | None = None
        self._status = STATUS_DISCONNECTED
        self._callbacks: list[StatusCallback] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lost: threading.Event | None = None
        self._thread: threading.Thread | None = None

    @property
    def status(self) -> str:
        """Last reported status: connecting, connected, or disconnected."""
        return self._status

    @property
    def client(self) -> FacadeClient | None:
        """The live client while connected, else None."""
        with self._lock:
            return self._client

    def on_status(self, callback: StatusCallback) -> Callable[[], None]:
        """Subscribe to status changes. Returns an unsubscribe callable."""
        self._callbacks.append(callback)

        def unsubscribe() -> None:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

        return unsubscribe

    def start(self) -> None:
        """Connect and handshake in the background; reconnect on loss."""
        if self._thread is not None:
            raise RuntimeError("SidecarLink already started")
        self._thread = threading.Thread(
            target=self._run, name="sidecar-link", daemon=True
        )
        self._thread.start()

    def retarget(self, port: int) -> None:
        """Point at a new Facade port (after a Sidecar restart) and reconnect.

        The handshake re-runs on the next successful connect. Safe from any
        thread.
        """
        self._port = port
        with self._lock:
            lost = self._lost
        if lost is not None:
            lost.set()
        self._wake.set()

    def close(self) -> None:
        """Stop reconnecting and drop the connection."""
        self._stop.set()
        self._wake.set()
        with self._lock:
            client, self._client = self._client, None
            lost, self._lost = self._lost, None
        if lost is not None:
            lost.set()
        if client is not None:
            client.close()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5.0)

    def _run(self) -> None:
        backoff = self._backoff_base
        while not self._stop.is_set():
            self._set_status(STATUS_CONNECTING)
            client = FacadeClient(self._port, host=self._host)
            # Subscribe before connecting so a loss can never go unnoticed.
            lost = threading.Event()
            unsubscribe = client.on_disconnect(lost.set)
            try:
                client.connect()
                client.handshake()
            except (OSError, ConnectionError, TimeoutError, FacadeError):
                unsubscribe()
                client.close()
                if self._stop.is_set():
                    return
                self._set_status(STATUS_DISCONNECTED)
                if not self._reconnect or self._pause(backoff):
                    return
                backoff = min(backoff * 2, self._backoff_max)
                continue
            backoff = self._backoff_base
            with self._lock:
                if self._stop.is_set():
                    client.close()
                    return
                self._client = client
                self._lost = lost
            self._set_status(STATUS_CONNECTED)
            lost.wait()
            unsubscribe()
            with self._lock:
                self._client = None
                self._lost = None
            client.close()
            if self._stop.is_set():
                return
            self._set_status(STATUS_DISCONNECTED)
            if not self._reconnect or self._pause(backoff):
                return
            backoff = min(backoff * 2, self._backoff_max)

    def _pause(self, backoff: float) -> bool:
        """Wait out a reconnect backoff; True means stop.

        Wakes early on `retarget` so a Sidecar restart re-connects at once.
        """
        self._wake.wait(backoff)
        self._wake.clear()
        return self._stop.is_set()

    def _set_status(self, status: str) -> None:
        self._status = status
        for callback in list(self._callbacks):
            try:
                callback(status)
            except Exception:
                pass
