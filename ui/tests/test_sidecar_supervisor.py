"""Sidecar process supervision: start, watch death, restart, and clean stop."""

from __future__ import annotations

import threading

from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.sidecar_supervisor import (
    STATUS_EXITED,
    STATUS_RUNNING,
    STATUS_STARTING,
    STATUS_STOPPED,
    SidecarSupervisor,
    default_sidecar_command,
)
from tests.fake_process import FakeProcess
from tests.fake_sidecar import FakeSidecar


def _wait_status(supervisor: SidecarSupervisor, expected: str, timeout: float = 2.0) -> None:
    """Block until the supervisor reports `expected` (event-wait style, no sleep)."""
    seen = threading.Event()
    if supervisor.status == expected:
        return

    def watch(status: str) -> None:
        if status == expected:
            seen.set()

    unsubscribe = supervisor.on_status(watch)
    try:
        if supervisor.status != expected:
            assert seen.wait(timeout), (
                f"supervisor never reported {expected!r}, got {supervisor.status!r}"
            )
    finally:
        unsubscribe()


def _wait_link_status(link: SidecarLink, expected: str, timeout: float = 2.0) -> None:
    seen = threading.Event()
    if link.status == expected:
        return

    def watch(status: str) -> None:
        if status == expected:
            seen.set()

    unsubscribe = link.on_status(watch)
    try:
        if link.status != expected:
            assert seen.wait(timeout), f"link never reported {expected!r}, got {link.status!r}"
    finally:
        unsubscribe()


class FakeProcessFactory:
    """Popen stand-in: hands out prepared FakeProcess stubs in order."""

    def __init__(self, *processes: FakeProcess) -> None:
        self._processes = list(processes)
        self.commands: list[list[str]] = []

    def __call__(self, command, **kwargs):  # noqa: ANN001, ARG002
        self.commands.append(list(command))
        if not self._processes:
            raise AssertionError("FakeProcessFactory exhausted")
        return self._processes.pop(0)


# --- start: read the listening port and report running ---


def test_start_reports_the_listening_port_and_running_status() -> None:
    proc = FakeProcess(port=4242)
    supervisor = SidecarSupervisor(["fake-sidecar"], popen=FakeProcessFactory(proc))
    try:
        assert supervisor.start() == 4242
        assert supervisor.port == 4242
        assert supervisor.status == STATUS_RUNNING
    finally:
        supervisor.stop()


def test_start_reports_the_starting_status_first() -> None:
    proc = FakeProcess(port=4242)
    supervisor = SidecarSupervisor(["fake-sidecar"], popen=FakeProcessFactory(proc))
    seen: list[str] = []
    supervisor.on_status(seen.append)
    try:
        supervisor.start()
        assert seen == [STATUS_STARTING, STATUS_RUNNING]
    finally:
        supervisor.stop()


def test_start_passes_the_command_to_the_process_layer() -> None:
    proc = FakeProcess(port=1)
    factory = FakeProcessFactory(proc)
    supervisor = SidecarSupervisor(["C:\\bin\\nexq-core.exe", "--flag"], popen=factory)
    try:
        supervisor.start()
        assert factory.commands == [["C:\\bin\\nexq-core.exe", "--flag"]]
    finally:
        supervisor.stop()


# --- death detection: the process dying is surfaced as exited ---


def test_process_death_is_reported_as_exited_with_the_return_code() -> None:
    proc = FakeProcess(port=4242)
    supervisor = SidecarSupervisor(["fake-sidecar"], popen=FakeProcessFactory(proc))
    try:
        supervisor.start()
        proc.simulate_exit(3)
        _wait_status(supervisor, STATUS_EXITED)
        assert supervisor.returncode == 3
    finally:
        supervisor.stop()


def test_status_subscribers_see_the_exit_transition() -> None:
    proc = FakeProcess(port=4242)
    supervisor = SidecarSupervisor(["fake-sidecar"], popen=FakeProcessFactory(proc))
    seen: list[str] = []
    done = threading.Event()

    def watch(status: str) -> None:
        seen.append(status)
        if status == STATUS_EXITED:
            done.set()

    supervisor.on_status(watch)
    try:
        supervisor.start()
        proc.simulate_exit(1)
        assert done.wait(2), f"exit never reported, saw {seen!r}"
        assert STATUS_EXITED in seen
    finally:
        supervisor.stop()


# --- restart: a new process comes up and reports a new port ---


def test_restart_spawns_a_new_process_and_reports_the_new_port() -> None:
    first = FakeProcess(port=1111)
    second = FakeProcess(port=2222)
    factory = FakeProcessFactory(first, second)
    supervisor = SidecarSupervisor(["fake-sidecar"], popen=factory)
    try:
        assert supervisor.start() == 1111
        first.simulate_exit(1)
        _wait_status(supervisor, STATUS_EXITED)
        assert supervisor.restart() == 2222
        assert supervisor.port == 2222
        assert supervisor.status == STATUS_RUNNING
        assert supervisor.returncode is None
    finally:
        supervisor.stop()


def test_restart_replaces_a_still_running_process() -> None:
    first = FakeProcess(port=1111)
    second = FakeProcess(port=2222)
    supervisor = SidecarSupervisor(
        ["fake-sidecar"], popen=FakeProcessFactory(first, second)
    )
    try:
        assert supervisor.start() == 1111
        assert supervisor.restart() == 2222
        assert first.terminate_calls >= 1 or first.kill_calls >= 1
        assert supervisor.port == 2222
    finally:
        supervisor.stop()


# --- stop: no orphans, idempotent, deliberate stop is not a crash ---


def test_stop_terminates_the_child_and_is_idempotent() -> None:
    proc = FakeProcess(port=4242)
    supervisor = SidecarSupervisor(["fake-sidecar"], popen=FakeProcessFactory(proc))
    supervisor.start()
    supervisor.stop()
    assert proc.terminate_calls == 1
    assert supervisor.status == STATUS_STOPPED
    assert supervisor._proc is None  # noqa: SLF001
    supervisor.stop()
    assert proc.terminate_calls == 1


def test_stop_kills_a_child_that_ignores_terminate() -> None:
    proc = FakeProcess(port=4242, ignores_terminate=True)
    supervisor = SidecarSupervisor(
        ["fake-sidecar"], popen=FakeProcessFactory(proc), stop_timeout=0.2
    )
    supervisor.start()
    supervisor.stop()
    assert proc.terminate_calls == 1
    assert proc.kill_calls == 1
    assert proc.poll() is not None


def test_stop_does_not_report_a_crash() -> None:
    proc = FakeProcess(port=4242)
    supervisor = SidecarSupervisor(["fake-sidecar"], popen=FakeProcessFactory(proc))
    seen: list[str] = []
    supervisor.on_status(seen.append)
    supervisor.start()
    supervisor.stop()
    assert STATUS_EXITED not in seen
    assert supervisor.status == STATUS_STOPPED


def test_stop_before_start_is_safe() -> None:
    supervisor = SidecarSupervisor(["fake-sidecar"], popen=FakeProcessFactory())
    supervisor.stop()
    assert supervisor.status == STATUS_STOPPED


def test_default_sidecar_command_honours_the_env_var(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("NEXQ_SIDECAR", "C:\\bin\\nexq-core.exe")
    assert default_sidecar_command() == ["C:\\bin\\nexq-core.exe"]


# --- acceptance: death is surfaced in the overlay and the tray ---


def test_sidecar_exit_is_surfaced_in_the_overlay(qapp) -> None:  # noqa: ANN001
    from PySide6.QtWidgets import QLabel

    from nexq_ui.overlay.shell import OverlayShell

    proc = FakeProcess(port=4242)
    supervisor = SidecarSupervisor(["fake-sidecar"], popen=FakeProcessFactory(proc))
    overlay = OverlayShell()
    try:
        supervisor.start()
        supervisor.on_status(
            lambda status: overlay.report_process_exited()
            if status == STATUS_EXITED
            else None
        )
        proc.simulate_exit(1)
        _wait_status(supervisor, STATUS_EXITED)
        qapp.processEvents()
        label = overlay.findChild(QLabel, "overlayStatus")
        assert label is not None
        assert "exited" in label.text().lower()
    finally:
        supervisor.stop()
        overlay.close()


def test_sidecar_exit_is_surfaced_in_the_tray_tooltip(qapp) -> None:  # noqa: ANN001
    from nexq_ui.tray.tray import TrayIcon

    tray = TrayIcon()
    try:
        tray.set_sidecar_dead(True)
        qapp.processEvents()
        assert "exited" in tray.toolTip().lower()
        tray.set_sidecar_dead(False)
        qapp.processEvents()
        assert "exited" not in tray.toolTip().lower()
    finally:
        tray.hide()


def test_sticky_exit_banner_survives_link_chatter_until_restart(qapp) -> None:  # noqa: ANN001
    """A crash must not look like a quiet freeze while the link keeps flapping."""
    from PySide6.QtWidgets import QLabel

    from nexq_ui.overlay.shell import OverlayShell

    overlay = OverlayShell()
    try:
        overlay.report_process_exited()
        qapp.processEvents()
        label = overlay.findChild(QLabel, "overlayStatus")
        assert label is not None
        assert "exited" in label.text().lower()
        # Link noise must not clear the banner.
        overlay.report_status("disconnected")
        qapp.processEvents()
        assert "exited" in label.text().lower()
        # A restart clears it.
        overlay.report_process_running()
        qapp.processEvents()
        assert "exited" not in label.text().lower()
    finally:
        overlay.close()


# --- acceptance: restart brings the Facade back and re-handshakes ---


def test_restart_retargets_the_link_and_rehandshakes(
    qapp,  # noqa: ANN001
) -> None:
    """Supervisor restart -> link.retarget -> fresh handshake on the new port."""
    first = FakeSidecar()
    first.start()
    second = FakeSidecar()
    second.start()
    link = SidecarLink(first.port, backoff_base=0.05)
    link.start()
    try:
        _wait_link_status(link, STATUS_CONNECTED)
        first_session = link.client.session_id if link.client else None
        assert first_session is not None

        first.stop()
        _wait_link_status(link, "disconnected")

        # What the restart hook does: new port -> retarget -> reconnect+handshake.
        link.retarget(second.port)
        _wait_link_status(link, STATUS_CONNECTED)
        assert link.client is not None
        assert link.client.session_id is not None
        assert link.client.session_id != first_session
    finally:
        link.close()
        first.stop()
        second.stop()


def test_restart_handler_drives_supervisor_and_link(
    qapp,  # noqa: ANN001
) -> None:
    from nexq_ui.tray.tray import make_restart_sidecar_handler

    first_server = FakeSidecar()
    first_server.start()
    second_server = FakeSidecar()
    second_server.start()
    first = FakeProcess(port=first_server.port)
    second = FakeProcess(port=second_server.port)
    supervisor = SidecarSupervisor(
        ["fake-sidecar"], popen=FakeProcessFactory(first, second)
    )
    link = SidecarLink(first_server.port, backoff_base=0.05)
    link.start()
    try:
        supervisor.start()
        _wait_link_status(link, STATUS_CONNECTED)
        handler = make_restart_sidecar_handler(supervisor=supervisor, link=link)
        handler()
        assert supervisor.port == second_server.port
        assert supervisor.status == STATUS_RUNNING
        _wait_link_status(link, STATUS_CONNECTED)
    finally:
        link.close()
        supervisor.stop()
        first_server.stop()
        second_server.stop()


# --- acceptance: no orphan Sidecars after quit ---


def test_quit_handler_stops_the_supervised_child(qapp) -> None:  # noqa: ANN001
    from nexq_ui.overlay.shell import OverlayShell
    from nexq_ui.tray.tray import TrayIcon, make_quit_handler

    proc = FakeProcess(port=4242)
    supervisor = SidecarSupervisor(["fake-sidecar"], popen=FakeProcessFactory(proc))
    supervisor.start()
    overlay = OverlayShell()
    tray = TrayIcon()
    try:
        handler = make_quit_handler(
            app=qapp, overlay=overlay, tray=tray, link=None, supervisor=supervisor
        )
        handler()
        qapp.processEvents()
        assert proc.poll() is not None, "child must be gone after quit"
        assert proc.terminate_calls + proc.kill_calls >= 1
        assert supervisor.status == STATUS_STOPPED
    finally:
        supervisor.stop()
        overlay.close()
        tray.hide()


def test_quit_handler_kills_a_stubborn_child(qapp) -> None:  # noqa: ANN001
    from nexq_ui.overlay.shell import OverlayShell
    from nexq_ui.tray.tray import TrayIcon, make_quit_handler

    proc = FakeProcess(port=4242, ignores_terminate=True)
    supervisor = SidecarSupervisor(
        ["fake-sidecar"], popen=FakeProcessFactory(proc), stop_timeout=0.2
    )
    supervisor.start()
    overlay = OverlayShell()
    tray = TrayIcon()
    try:
        handler = make_quit_handler(
            app=qapp, overlay=overlay, tray=tray, link=None, supervisor=supervisor
        )
        handler()
        qapp.processEvents()
        assert proc.poll() is not None, "stubborn child must be killed on quit"
        assert proc.kill_calls == 1
    finally:
        supervisor.stop()
        overlay.close()
        tray.hide()
