"""Floating overlay window shell (always-on-top meeting HUD)."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget


class OverlayShell(QWidget):
    """Always-on-top HUD: transcript and answer panes land here later."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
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
