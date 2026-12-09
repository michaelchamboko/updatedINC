"""Floating overlay window shell (always-on-top meeting HUD)."""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from nexq_ui.overlay.link import (
    STATUS_CONNECTED,
    STATUS_CONNECTING,
    SidecarLink,
)


class OverlayShell(QWidget):
    """Always-on-top HUD: transcript and answer panes land here later.

    Top-level by design: this widget never takes a parent, so closing the
    launcher cannot destroy the overlay (spec user story 23).
    """

    _status_applied = Signal(str)

    def __init__(self) -> None:
        # Deliberately no parent parameter: Qt would then own us under a
        # launcher window and tear us down with it (AC 2).
        super().__init__(None)
        self.setWindowTitle(self.tr("NexQ Native"))
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setMinimumSize(360, 200)

        layout = QVBoxLayout(self)
        title = QLabel(self.tr("NexQ Native"), self)
        title.setObjectName("overlayTitle")
        status = QLabel(self.tr("Sidecar not connected"), self)
        status.setObjectName("overlayStatus")
        layout.addWidget(title)
        layout.addWidget(status)

        self._status_label = status
        self._drag_origin: QPoint | None = None
        self._status_applied.connect(self._apply_status)

    def set_link(self, link: SidecarLink) -> None:
        """Mirror the link's connection status into the status label.

        Safe to call from any thread via the link's callbacks.
        """
        link.on_status(self.report_status)
        self._apply_status(link.status)

    def report_status(self, status: str) -> None:
        """Show a Sidecar connection status; safe from any thread."""
        self._status_applied.emit(status)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = (
                event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            )
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            self._drag_origin is not None
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            self.move(event.globalPosition().toPoint() - self._drag_origin)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _apply_status(self, status: str) -> None:
        self._status_label.setText(self._status_text(status))

    def _status_text(self, status: str) -> str:
        if status == STATUS_CONNECTING:
            return self.tr("Connecting to Sidecar\u2026")
        if status == STATUS_CONNECTED:
            return self.tr("Sidecar connected")
        return self.tr("Sidecar not connected")
