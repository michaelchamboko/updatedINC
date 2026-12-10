"""Floating overlay window shell (always-on-top meeting HUD)."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from nexq_ui.facade import AnswerEnd, AnswerToken, Event, TranscriptSegment
from nexq_ui.overlay.answer import AnswerView
from nexq_ui.overlay.brief import BriefView
from nexq_ui.overlay.link import (
    STATUS_CONNECTED,
    STATUS_CONNECTING,
    SidecarLink,
)
from nexq_ui.overlay.points import PointsView
from nexq_ui.overlay.transcript import TranscriptView


class OverlayShell(QWidget):
    """Always-on-top HUD: live transcript and streamed answers.

    Top-level by design: this widget never takes a parent, so closing the
    launcher cannot destroy the overlay (spec user story 23).
    """

    _status_applied = Signal(str)
    _process_dead_applied = Signal(bool)

    def __init__(self) -> None:
        # Deliberately no parent parameter: Qt would then own us under a
        # launcher window and tear us down with it.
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
        transcript = TranscriptView(self)
        transcript.setObjectName("overlayTranscript")
        answer = AnswerView(self)
        answer.setObjectName("overlayAnswer")
        self._brief = BriefView(None)
        layout.addWidget(title)
        layout.addWidget(status)
        layout.addWidget(transcript, 1)
        layout.addWidget(answer, 1)
        layout.addWidget(self._brief)
        self._points = PointsView(None)
        layout.addWidget(self._points)

        self._status_label = status
        self._transcript = transcript
        self._answer = answer
        self._drag_origin: QPoint | None = None
        self._link: SidecarLink | None = None
        self._unsubscribe_events: Callable[[], None] | None = None
        self._process_dead = False
        self._last_status = ""
        self._status_applied.connect(self._apply_status)
        self._process_dead_applied.connect(self._apply_process_dead)

    @property
    def transcript(self) -> TranscriptView:
        """The live You/Them transcript pane."""
        return self._transcript

    @property
    def answer(self) -> AnswerView:
        """The streamed-answer pane for the current ask."""
        return self._answer

    @property
    def brief(self) -> BriefView:
        """The brief pane: topic card and start/pause/resume/stop controls."""
        return self._brief

    @property
    def points(self) -> PointsView:
        """The talking points pane: per-workspace notes, ticked off as you speak."""
        return self._points

    def set_link(self, link: SidecarLink) -> None:
        """Mirror the link's connection status and subscribe to live events.

        Safe to call from any thread via the link's callbacks.
        """
        self._link = link
        link.on_status(self._on_link_status)
        self._apply_status(link.status)
        self._brief.set_client(link.client)
        self._points.set_client(link.client)
        self._resubscribe_client()

    def report_status(self, status: str) -> None:
        """Show a Sidecar connection status; safe from any thread."""
        self._status_applied.emit(status)

    def report_process_exited(self) -> None:
        """Show a sticky 'Sidecar exited' banner until the Facade is back."""
        self._process_dead_applied.emit(True)

    def report_process_running(self) -> None:
        """Clear the exit banner (after a restart); safe from any thread."""
        self._process_dead_applied.emit(False)

    def set_mute(self, side: str, muted: bool) -> None:
        """Mute or unmute one stream (``you``/``them``) and dim its lines.

        Mute state comes from the ``set_mute`` verb response via
        ``FacadeClient.is_muted``; there is no mute event on the wire.
        """
        client = self._link.client if self._link is not None else None
        if client is not None:
            client.set_mute(side, muted)
            muted = client.is_muted(side)
        self._transcript.set_side_muted(side, muted)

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

    def _on_link_status(self, status: str) -> None:
        self.report_status(status)
        # Subscribe on the link thread as soon as a live client exists:
        # waiting for the Qt thread would miss early transcript events.
        self._resubscribe_client()

    def _resubscribe_client(self) -> None:
        if self._unsubscribe_events is not None:
            self._unsubscribe_events()
            self._unsubscribe_events = None
        client = self._link.client if self._link is not None else None
        if client is not None:
            self._brief.set_client(client)
            self._points.set_client(client)
            self._unsubscribe_events = client.on_event(self._on_facade_event)

    def _on_facade_event(self, event: Event) -> None:
        """Reader thread: parse here, widgets only via Signal."""
        if not isinstance(event.payload, dict):
            return
        if event.event in ("transcript_update", "transcript_final"):
            try:
                segment = TranscriptSegment.from_payload(event.payload)
            except (KeyError, TypeError, ValueError):
                return
            self._transcript.report_segment(segment)
            self._points.report_segment(segment)
        elif event.event == "answer_token":
            try:
                token = AnswerToken.from_value(event.payload)
            except (KeyError, TypeError, ValueError):
                return
            self._answer.report_token(token)
        elif event.event == "answer_end":
            try:
                end = AnswerEnd.from_value(event.payload)
            except (KeyError, TypeError, ValueError):
                return
            self._answer.report_end(end)
        elif event.event == "brief_sheet":
            if isinstance(event.payload, dict):
                self._brief.report_sheet(event.payload)
        elif event.event == "brief_state":
            if isinstance(event.payload, dict):
                self._brief.report_state(event.payload)
        elif event.event == "points_list":
            if isinstance(event.payload, dict):
                self._points.report_points(event.payload)
        elif event.event == "point_ticked":
            if isinstance(event.payload, dict):
                self._points.report_point_ticked(event.payload)

    def _apply_status(self, status: str) -> None:
        self._last_status = status
        if self._process_dead:
            self._status_label.setText(self.tr("Sidecar exited"))
        else:
            self._status_label.setText(self._status_text(status))

    def _apply_process_dead(self, dead: bool) -> None:
        self._process_dead = dead
        self._apply_status(self._last_status)

    def _status_text(self, status: str) -> str:
        if status == STATUS_CONNECTING:
            return self.tr("Connecting to Sidecar\u2026")
        if status == STATUS_CONNECTED:
            return self.tr("Sidecar connected")
        return self.tr("Sidecar not connected")
