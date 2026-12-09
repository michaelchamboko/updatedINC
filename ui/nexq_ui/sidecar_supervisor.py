"""Supervise the Sidecar child process: start, watch death, restart, stop.

The UI owns the Sidecar as a child process so a crash is visible and
recoverable rather than a quiet freeze. The Sidecar reports its Facade port
on stdout (`{"event":"listening",...}` — core/src/facade.rs::report_port);
this module reads that line, then watches the process and surfaces exit.

No Qt here so the logic runs headless in tests; pass a Popen-shaped factory
(`popen`) to fake the process layer.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Sequence

STATUS_STARTING = "starting"
STATUS_RUNNING = "running"
STATUS_EXITED = "exited"
STATUS_STOPPED = "stopped"

StatusCallback = Callable[[str], None]

# What the process layer must expose (subprocess.Popen or a test stub).
PopenFactory = Callable[..., Any]


def _default_popen(command: Sequence[str], **kwargs: Any) -> Any:
    """subprocess.Popen with a hidden console on Windows."""
    if os.name == "nt":
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    return subprocess.Popen(command, **kwargs)


def _listening_port(line: str) -> int | None:
    """Parse one stdout line; return the port of a `listening` event, else None."""
    try:
        value = json.loads(line)
    except ValueError:
        return None
    if not isinstance(value, dict) or value.get("event") != "listening":
        return None
    port = value.get("port")
    if isinstance(port, int) and not isinstance(port, bool):
        return port
    return None


def default_sidecar_command() -> list[str] | None:
    """Locate the Sidecar binary: NEXQ_SIDECAR env, else beside the UI or core build."""
    env = os.environ.get("NEXQ_SIDECAR")
    if env:
        return [env]
    names = ("nexq-core.exe", "nexq.exe", "nexq-core", "nexq")
    bases = [Path(sys.executable).resolve().parent]
    repo = Path(__file__).resolve().parents[2]
    bases += [repo / "core" / "target" / p for p in ("release", "debug")]
    for base in bases:
        for name in names:
            candidate = base / name
            if candidate.is_file():
                return [str(candidate)]
    return None


class SidecarSupervisor:
    """Owns one Sidecar child process at a time.

    `start` spawns the process and returns the Facade port from its
    `listening` line. `restart` swaps in a fresh process (a crash gets a new
    port). `stop` terminates then kills the child — it must be safe to call
    more than once and must leave no process behind.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        popen: PopenFactory | None = None,
        start_timeout: float = 10.0,
        stop_timeout: float = 2.0,
    ) -> None:
        self._command = list(command)
        self._popen: PopenFactory = popen if popen is not None else _default_popen
        self._start_timeout = start_timeout
        self._stop_timeout = stop_timeout
        self._proc: Any = None
        self._watch_thread: threading.Thread | None = None
        self._port: int | None = None
        self._returncode: int | None = None
        self._status = STATUS_STOPPED
        self._callbacks: list[StatusCallback] = []
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._stopping = threading.Event()

    @property
    def status(self) -> str:
        """Last reported status: starting, running, exited, or stopped."""
        return self._status

    @property
    def port(self) -> int | None:
        """The Facade port of the current child, once it reported one."""
        return self._port

    @property
    def returncode(self) -> int | None:
        """Exit code of the last child that died, else None."""
        return self._returncode

    @property
    def command(self) -> list[str]:
        """The command used to spawn the Sidecar."""
        return list(self._command)

    def on_status(self, callback: StatusCallback) -> Callable[[], None]:
        """Subscribe to status changes. Returns an unsubscribe callable."""
        self._callbacks.append(callback)

        def unsubscribe() -> None:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

        return unsubscribe

    def start(self) -> int:
        """Spawn the Sidecar and return its Facade port.

        Raises TimeoutError when no `listening` line arrives in time and
        RuntimeError when the child dies before reporting one.
        """
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                raise RuntimeError("SidecarSupervisor already running")
        self._stopping.clear()
        self._ready.clear()
        self._port = None
        self._returncode = None
        self._set_status(STATUS_STARTING)
        proc = self._popen(
            self._command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        with self._lock:
            self._proc = proc
        self._watch_thread = threading.Thread(
            target=self._watch, args=(proc,), name="sidecar-supervisor", daemon=True
        )
        self._watch_thread.start()
        if not self._ready.wait(self._start_timeout):
            self.stop()
            raise TimeoutError("Sidecar did not report a listening port in time")
        if self._port is None:
            code = self._returncode
            self.stop()
            raise RuntimeError(f"Sidecar exited before reporting a port (code {code})")
        return self._port

    def restart(self) -> int:
        """Stop the current child (if any) and start a fresh one; return its port."""
        self.stop()
        return self.start()

    def stop(self) -> None:
        """Terminate the child, kill it if it lingers. Idempotent."""
        self._stopping.set()
        with self._lock:
            proc, self._proc = self._proc, None
            thread, self._watch_thread = self._watch_thread, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        if thread is not None:
            thread.join(timeout=self._stop_timeout)
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            if thread is not None:
                thread.join(timeout=self._stop_timeout)
        self._set_status(STATUS_STOPPED)

    def _watch(self, proc: Any) -> None:
        """Read stdout for the listening line, then wait for the process to die."""
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
                if self._port is None:
                    port = _listening_port(line.rstrip("\n"))
                    if port is not None:
                        self._port = port
                        self._set_status(STATUS_RUNNING)
                        self._ready.set()
        except (OSError, ValueError):
            pass
        # Stdout ended: the child closed it (usually = exiting). Reap it, then
        # unblock start() so a death without a port can raise with the code.
        try:
            returncode = proc.wait()
        except (OSError, subprocess.TimeoutExpired):
            returncode = proc.poll()
        self._returncode = returncode
        self._ready.set()
        if not self._stopping.is_set():
            self._set_status(STATUS_EXITED)

    def _set_status(self, status: str) -> None:
        self._status = status
        for callback in list(self._callbacks):
            try:
                callback(status)
            except Exception:
                pass
