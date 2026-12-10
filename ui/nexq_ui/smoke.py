"""Sidecar smoke pack: the release gate for a packaged Sidecar (T32).

Starts the packaged binary, completes a handshake, exchanges one known verb
(``start_meeting``), observes one typed event, then asks the Sidecar to shut
down and waits for a clean exit. Any failure names the step and exits
non-zero, so CI reports exactly where the gate broke.

Run ``python -m nexq_ui.smoke [path-to-sidecar]``. The default binary is the
release build (``target/release/nexq-core.exe``) — the packaged Sidecar, never
the dev build; a debug binary only runs when passed explicitly.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Sequence

from nexq_ui.facade import (
    PROTOCOL,
    SERVER_NAME,
    Event,
    FacadeClient,
    FacadeError,
)

DEFAULT_TIMEOUT = 10.0

# The typed events one start_meeting pushes (the first is always
# audio_capture_status; the set tolerates a reorder of the start emissions).
START_EVENTS = ("audio_capture_status", "them_source_status", "stt_connection_status")

# What the process layer must expose (subprocess.Popen or a test stub).
PopenFactory = Callable[..., Any]


class SmokeFailure(Exception):
    """A failed smoke step: which step broke, and why."""

    def __init__(self, step: str, message: str) -> None:
        super().__init__(f"{step}: {message}")
        self.step = step
        self.message = message


def default_sidecar_path() -> Path:
    """The packaged Sidecar under the workspace ``target/release`` directory."""
    repo = Path(__file__).resolve().parents[2]
    release = repo / "target" / "release"
    for name in ("nexq-core.exe", "nexq.exe", "nexq-core", "nexq"):
        candidate = release / name
        if candidate.is_file():
            return candidate
    return release / "nexq-core.exe"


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


def _wait_for_listening(proc: Any, timeout: float) -> int:
    """Read the Sidecar's stdout until it reports its Facade port.

    Raises SmokeFailure("listening") on timeout or when the process closes
    stdout (usually = dying) without reporting a port.
    """
    found: queue.Queue[int | None] = queue.Queue()

    def scan() -> None:
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
                port = _listening_port(line.rstrip("\n"))
                if port is not None:
                    found.put(port)
                    return
            found.put(None)  # stdout ended without a listening line
        except (OSError, ValueError):
            found.put(None)

    threading.Thread(target=scan, name="smoke-listening", daemon=True).start()
    try:
        port = found.get(timeout=timeout)
    except queue.Empty:
        raise SmokeFailure("listening", f"no listening line within {timeout}s") from None
    if port is None:
        code = proc.poll()
        raise SmokeFailure(
            "listening", f"sidecar exited before reporting a port (code {code})"
        )
    return port


def run_smoke(
    command: Sequence[str],
    *,
    popen: PopenFactory | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[str]:
    """Run the smoke sequence against one Sidecar command; return its steps.

    Raises SmokeFailure naming the step that broke. Always leaves no
    Sidecar process behind.
    """
    spawn = popen if popen is not None else _default_popen
    steps: list[str] = []
    proc: Any = None
    client: FacadeClient | None = None
    try:
        try:
            proc = spawn(
                list(command),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as err:
            raise SmokeFailure("start", f"cannot start {command[0]}: {err}") from err
        steps.append("start")

        port = _wait_for_listening(proc, timeout)
        steps.append("listening")

        client = FacadeClient(port, timeout=timeout)
        try:
            client.connect()
        except OSError as err:
            raise SmokeFailure("connect", f"cannot reach 127.0.0.1:{port}: {err}") from err
        steps.append("connect")

        events: list[Event] = []
        got_event = threading.Event()

        def on_event(event: Event) -> None:
            events.append(event)
            got_event.set()

        client.on_event(on_event)

        try:
            handshake = client.handshake(client="nexq-smoke")
        except (FacadeError, TimeoutError, ConnectionError, KeyError, TypeError, ValueError) as err:
            raise SmokeFailure("handshake", str(err)) from err
        if handshake.protocol != PROTOCOL or handshake.server != SERVER_NAME:
            raise SmokeFailure(
                "handshake",
                f"unexpected handshake: protocol {handshake.protocol}, server {handshake.server!r}",
            )
        if not handshake.session_id:
            raise SmokeFailure("handshake", "handshake returned no session_id")
        steps.append("handshake")

        try:
            result = client.start_meeting(title="Smoke pack")
        except (FacadeError, TimeoutError, ConnectionError) as err:
            raise SmokeFailure("verb", str(err)) from err
        if not isinstance(result, dict) or not str(result.get("meeting_id") or ""):
            raise SmokeFailure("verb", f"start_meeting returned no meeting_id: {result!r}")
        steps.append("verb")

        if not got_event.wait(timeout):
            raise SmokeFailure("event", f"no typed event within {timeout}s")
        first = events[0]
        if first.event not in START_EVENTS:
            raise SmokeFailure("event", f"unexpected event {first.event!r}")
        steps.append("event")

        try:
            stopping = client.shutdown()
        except (FacadeError, TimeoutError, ConnectionError) as err:
            raise SmokeFailure("shutdown", str(err)) from err
        if not isinstance(stopping, dict) or stopping.get("stopping") is not True:
            raise SmokeFailure("shutdown", f"unexpected shutdown result: {stopping!r}")
        steps.append("shutdown")

        client.close()
        client = None
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise SmokeFailure("exit", f"sidecar still running after {timeout}s") from None
        if code != 0:
            raise SmokeFailure("exit", f"sidecar exited with code {code}")
        steps.append("exit")
        return steps
    finally:
        if client is not None:
            client.close()
        _reap(proc)


def _reap(proc: Any) -> None:
    """Leave no Sidecar behind: terminate a live child, then kill it."""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: run the smoke pack against the packaged (or given) Sidecar."""
    args = list(sys.argv[1:] if argv is None else argv)
    command = [args[0]] if args else [str(default_sidecar_path())]
    try:
        steps = run_smoke(command)
    except SmokeFailure as failure:
        print(f"smoke failed at step '{failure.step}': {failure.message}", file=sys.stderr)
        return 1
    print("smoke passed: " + " -> ".join(steps))
    return 0


if __name__ == "__main__":
    sys.exit(main())
