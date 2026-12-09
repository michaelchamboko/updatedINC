"""Floating overlay shell: window chrome, lifecycle, Sidecar connection health."""

from __future__ import annotations

import threading

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QLabel

from nexq_ui.overlay.link import (
    STATUS_CONNECTED,
    STATUS_CONNECTING,
    STATUS_DISCONNECTED,
    SidecarLink,
)
from nexq_ui.overlay.shell import OverlayShell
from tests.fake_sidecar import FakeSidecar


def _wait_status(link: SidecarLink, expected: str, timeout: float = 2.0) -> None:
    """Block until the link reports `expected` (existing event-wait style)."""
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


def test_link_connects_and_handshakes(fake_sidecar: FakeSidecar) -> None:
    link = SidecarLink(fake_sidecar.port)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        assert link.client is not None
    finally:
        link.close()


def test_link_reports_disconnected_when_the_sidecar_dies(
    fake_sidecar: FakeSidecar,
) -> None:
    link = SidecarLink(fake_sidecar.port)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        fake_sidecar.stop()
        _wait_status(link, STATUS_DISCONNECTED)
    finally:
        link.close()


def test_link_reconnects_when_the_sidecar_returns(fake_sidecar: FakeSidecar) -> None:
    port = fake_sidecar.port
    link = SidecarLink(port, backoff_base=0.05)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        fake_sidecar.stop()
        _wait_status(link, STATUS_DISCONNECTED)
        revived = FakeSidecar(port=port)
        revived.start()
        try:
            _wait_status(link, STATUS_CONNECTED)
            assert link.client is not None
        finally:
            revived.stop()
    finally:
        link.close()


def test_link_without_reconnect_reports_disconnected_and_stays_there(
    fake_sidecar: FakeSidecar,
) -> None:
    port = fake_sidecar.port
    link = SidecarLink(port, reconnect=False, backoff_base=0.05)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        fake_sidecar.stop()
        _wait_status(link, STATUS_DISCONNECTED)
        revived = FakeSidecar(port=port)
        revived.start()
        try:
            still = threading.Event()
            link.on_status(lambda status: still.set())
            assert not still.wait(0.3), "reconnect=False must not come back"
            assert link.status == STATUS_DISCONNECTED
        finally:
            revived.stop()
    finally:
        link.close()


def test_link_close_stops_reconnecting(fake_sidecar: FakeSidecar) -> None:
    link = SidecarLink(fake_sidecar.port, backoff_base=0.05)
    link.start()
    _wait_status(link, STATUS_CONNECTED)
    link.close()
    assert link.client is None
    fake_sidecar.stop()
    # close() must have stopped the loop: no reconnect, no crash.
    assert link.status != STATUS_CONNECTING


def test_link_close_is_safe_before_start() -> None:
    link = SidecarLink(1)
    link.close()
    assert link.status == STATUS_DISCONNECTED


# --- window chrome and lifecycle (Qt, offscreen) ---


def test_overlay_is_frameless_always_on_top_and_tool(qapp) -> None:  # noqa: ANN001
    shell = OverlayShell()
    flags = shell.windowFlags()
    assert flags & Qt.WindowType.FramelessWindowHint
    assert flags & Qt.WindowType.WindowStaysOnTopHint
    assert flags & Qt.WindowType.Tool


def test_overlay_is_top_level_with_no_parent(qapp) -> None:  # noqa: ANN001
    shell = OverlayShell()
    assert shell.parent() is None
    assert shell.isWindow()


def test_overlay_drag_moves_the_window(qapp) -> None:  # noqa: ANN001
    shell = OverlayShell()
    shell.move(100, 100)

    def mouse(kind: QEvent.Type, x: int, y: int, buttons: Qt.MouseButton) -> QMouseEvent:
        return QMouseEvent(
            kind,
            QPointF(x, y),
            QPointF(x + 100, y + 100),
            Qt.MouseButton.LeftButton,
            buttons,
            Qt.KeyboardModifier.NoModifier,
        )

    shell.mousePressEvent(
        mouse(QEvent.Type.MouseButtonPress, 10, 10, Qt.MouseButton.LeftButton)
    )
    shell.mouseMoveEvent(
        mouse(QEvent.Type.MouseMove, 40, 30, Qt.MouseButton.LeftButton)
    )
    assert shell.pos().x() == 130
    assert shell.pos().y() == 120


def test_overlay_status_label_reports_sidecar_state(qapp) -> None:  # noqa: ANN001
    shell = OverlayShell()
    label = shell.findChild(QLabel, "overlayStatus")
    assert label is not None
    assert "not connected" in label.text()
    shell.report_status(STATUS_CONNECTING)
    assert "Connecting" in label.text()
    shell.report_status(STATUS_CONNECTED)
    assert "connected" in label.text()
    shell.report_status(STATUS_DISCONNECTED)
    assert "not connected" in label.text()


def test_killing_the_sidecar_reports_disconnected_in_the_overlay(
    qapp, fake_sidecar: FakeSidecar  # noqa: ANN001
) -> None:
    shell = OverlayShell()
    link = SidecarLink(fake_sidecar.port)
    # Register the shell first so its queued label update lands before the
    # waiter below fires (callbacks run in registration order).
    shell.set_link(link)
    seen = threading.Event()
    link.on_status(
        lambda status: seen.set() if status == STATUS_DISCONNECTED else None
    )
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        fake_sidecar.stop()
        assert seen.wait(2), "link must report disconnected"
        qapp.processEvents()
        label = shell.findChild(QLabel, "overlayStatus")
        assert label is not None
        assert "not connected" in label.text()
    finally:
        link.close()
