"""Stub child process for supervisor tests: no real sidecar, no waiting."""

from __future__ import annotations

import json
import subprocess
import threading
from typing import Any, Sequence


class FakeProcess:
    """Popen-shaped stub: stdout yields lines, exit is simulated.

    ``terminate``/``kill`` record the call and (unless ``ignores_terminate``)
    end the process, so a supervisor can be tested without spawning anything.
    """

    def __init__(
        self,
        port: int = 0,
        *,
        lines: Sequence[str] | None = None,
        ignores_terminate: bool = False,
    ) -> None:
        if lines is None:
            lines = [
                json.dumps({"event": "listening", "host": "127.0.0.1", "port": port})
                + "\n"
            ]
        self.port = port
        self.stdout: Any = iter(list(lines))
        self.ignores_terminate = ignores_terminate
        self.terminate_calls = 0
        self.kill_calls = 0
        self._returncode: int | None = None
        self._exited = threading.Event()

    @property
    def returncode(self) -> int | None:
        return self._returncode

    def poll(self) -> int | None:
        return self._returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self._exited.wait(timeout):
            raise subprocess.TimeoutExpired(cmd="fake-process", timeout=timeout or 0)
        assert self._returncode is not None
        return self._returncode

    def terminate(self) -> None:
        self.terminate_calls += 1
        if not self.ignores_terminate:
            self.simulate_exit(-15)

    def kill(self) -> None:
        self.kill_calls += 1
        self.simulate_exit(-9)

    def simulate_exit(self, returncode: int = 1) -> None:
        """End the stub process; the supervisor's watcher thread wakes up."""
        if self._returncode is None:
            self._returncode = returncode
            self._exited.set()
