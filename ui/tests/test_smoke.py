"""Sidecar smoke pack tests (T32): the sequence, and every failing step.

The smoke runs against fakes — a FakeSidecar on a port and a FakeProcess
standing in for the packaged binary — so pytest needs no Rust build.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nexq_ui.facade import ErrorBody, Response
from nexq_ui.smoke import SmokeFailure, default_sidecar_path, main, run_smoke
from tests.fake_process import FakeProcess
from tests.fake_sidecar import FakeSidecar


def _spawn_factory(fake: FakeSidecar, holder: dict[str, FakeProcess]):
    def spawn(command: list[str], **kwargs: object) -> FakeProcess:
        proc = FakeProcess(port=fake.port)
        holder["proc"] = proc
        return proc

    return spawn


def _shutdown_exits(fake: FakeSidecar, holder: dict[str, FakeProcess], code: int) -> None:
    def shutdown(params: dict[str, object]) -> dict[str, object]:
        holder["proc"].simulate_exit(code)
        return {"stopping": True}

    fake.set_handler("shutdown", shutdown)


def test_smoke_pack_runs_the_full_sequence(fake_sidecar: FakeSidecar) -> None:
    holder: dict[str, FakeProcess] = {}
    _shutdown_exits(fake_sidecar, holder, 0)

    steps = run_smoke(["fake-nexq"], popen=_spawn_factory(fake_sidecar, holder), timeout=2.0)

    assert steps == [
        "start",
        "listening",
        "connect",
        "handshake",
        "verb",
        "event",
        "shutdown",
        "exit",
    ]


def test_default_binary_is_the_release_build_not_the_dev_build() -> None:
    path = default_sidecar_path()

    repo = Path(__file__).resolve().parents[2]
    assert path.parent == repo / "target" / "release"
    assert "debug" not in path.parts
    assert path.name in ("nexq.exe", "nexq-core.exe", "nexq", "nexq-core")


def test_missing_sidecar_fails_at_start() -> None:
    def spawn(command: list[str], **kwargs: object) -> FakeProcess:
        raise FileNotFoundError(2, "No such file or directory", command[0])

    with pytest.raises(SmokeFailure) as excinfo:
        run_smoke(["C:/nowhere/nexq.exe"], popen=spawn, timeout=1.0)

    assert excinfo.value.step == "start"


def test_death_before_listening_fails_at_the_listening_step() -> None:
    def spawn(command: list[str], **kwargs: object) -> FakeProcess:
        proc = FakeProcess(port=0, lines=[])
        proc.simulate_exit(3)
        return proc

    with pytest.raises(SmokeFailure) as excinfo:
        run_smoke(["fake-nexq"], popen=spawn, timeout=1.0)

    assert excinfo.value.step == "listening"
    assert "3" in excinfo.value.message


def test_failed_handshake_names_the_handshake_step(
    fake_sidecar: FakeSidecar, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(id_: object, params: dict[str, object]) -> str:
        return Response(
            id=id_, ok=False, error=ErrorBody("protocol_mismatch", "no")
        ).to_line()

    monkeypatch.setattr(fake_sidecar, "_handshake", refuse)
    holder: dict[str, FakeProcess] = {}
    _shutdown_exits(fake_sidecar, holder, 0)

    with pytest.raises(SmokeFailure) as excinfo:
        run_smoke(["fake-nexq"], popen=_spawn_factory(fake_sidecar, holder), timeout=2.0)

    assert excinfo.value.step == "handshake"


def test_malformed_handshake_names_the_handshake_step(
    fake_sidecar: FakeSidecar, monkeypatch: pytest.MonkeyPatch
) -> None:
    def malformed(id_: object, params: dict[str, object]) -> str:
        return Response(id=id_, ok=True, result={}).to_line()

    monkeypatch.setattr(fake_sidecar, "_handshake", malformed)
    holder: dict[str, FakeProcess] = {}

    with pytest.raises(SmokeFailure) as excinfo:
        run_smoke(["fake-nexq"], popen=_spawn_factory(fake_sidecar, holder), timeout=2.0)

    assert excinfo.value.step == "handshake"


def test_no_typed_event_names_the_event_step(
    fake_sidecar: FakeSidecar, monkeypatch: pytest.MonkeyPatch
) -> None:
    # start_meeting still answers, but nothing is pushed on the wire.
    monkeypatch.setattr(fake_sidecar, "_emit_capture_start", lambda: None)
    holder: dict[str, FakeProcess] = {}
    _shutdown_exits(fake_sidecar, holder, 0)

    with pytest.raises(SmokeFailure) as excinfo:
        run_smoke(["fake-nexq"], popen=_spawn_factory(fake_sidecar, holder), timeout=0.5)

    assert excinfo.value.step == "event"


def test_non_zero_exit_names_the_exit_step(fake_sidecar: FakeSidecar) -> None:
    holder: dict[str, FakeProcess] = {}
    _shutdown_exits(fake_sidecar, holder, 7)

    with pytest.raises(SmokeFailure) as excinfo:
        run_smoke(["fake-nexq"], popen=_spawn_factory(fake_sidecar, holder), timeout=2.0)

    assert excinfo.value.step == "exit"
    assert "7" in excinfo.value.message


def test_main_prints_the_failing_step_and_returns_non_zero(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["C:/nowhere/nexq.exe"])

    assert code == 1
    err = capsys.readouterr().err
    assert "smoke failed at step 'start'" in err
