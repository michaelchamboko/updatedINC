"""Talking points pane: the workspace's notes in the overlay, ticked off as you speak.

Each row shows one talking point: title, body, and a visible, reversible tick.
The pane is bound to a workspace (the points it lists) and a meeting (whose tick
state it reads and writes). ``points_list`` events populate the list,
``point_ticked`` events move a tick (voice-driven), and ``You`` transcript
segments advance the current point down the list as the person speaks.

Widget work happens only on the Qt thread -- ``report_points``,
``report_point_ticked`` and ``report_segment`` are safe from the Facade reader
thread and marshal via Signal, matching TranscriptView.report_segment.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from nexq_ui.facade import FacadeClient, FacadeError, TranscriptSegment


@dataclass(frozen=True)
class TalkingPoint:
    """One talking point: its id, title, body text, and whether it was said."""

    id: str
    title: str
    text: str
    ticked: bool = False


@dataclass(frozen=True)
class PointsState:
    """Current talking points content (test surface, not a Qt dump)."""

    meeting_id: str | None
    workspace_id: str | None
    points: list[TalkingPoint]
    current: int | None
    """Index of the point the person is speaking to, or None when all is said."""


class _PointRow(QWidget):
    """One talking point row: a reversible tick, the title and the body."""

    ticked = Signal(str, bool)
    """Emitted with the point id and the new tick state when the tick is clicked."""

    def __init__(self, point: TalkingPoint, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._id = point.id
        self._tick = QCheckBox(point.title or self.tr("Untitled note"), self)
        self._tick.setObjectName("pointTick")
        self._tick.setChecked(point.ticked)
        self._body = QLabel(point.text, self)
        self._body.setObjectName("pointBody")
        self._body.setWordWrap(True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(8)
        layout.addWidget(self._tick)
        layout.addWidget(self._body, 1)
        self._tick.toggled.connect(self._on_toggled)

    def set_ticked(self, checked: bool) -> None:
        """Update the tick without firing the toggle signal (voice-driven)."""
        self._tick.blockSignals(True)
        self._tick.setChecked(checked)
        self._tick.blockSignals(False)

    def _on_toggled(self, checked: bool) -> None:
        self.ticked.emit(self._id, checked)


class PointsView(QWidget):
    """Talking points in the overlay: a per-workspace list, ticked off as you speak."""

    _points_applied = Signal(object)
    _ticked_applied = Signal(object)

    def __init__(
        self,
        client: FacadeClient | None,
        meeting_id: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("overlayPoints")
        self._client = client
        self._meeting_id = meeting_id
        self._workspace_id: str | None = None
        self._points: list[TalkingPoint] = []
        self._current: int | None = None
        self._rows: dict[str, _PointRow] = {}

        self._title = QLabel(self.tr("Talking points"), self)
        self._title.setObjectName("pointsTitle")
        self._count = QLabel(self.tr(""), self)
        self._count.setObjectName("pointsCount")
        self._count.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(self._title)
        layout.addWidget(self._count)
        layout.addStretch(1)

        self._state = PointsState(
            meeting_id=meeting_id, workspace_id=None, points=[], current=None
        )
        self._points_applied.connect(self._apply_points)
        self._ticked_applied.connect(self._apply_ticked)
        self._refresh_count()

    # --- public, thread-safe ---
    def set_client(self, client: FacadeClient | None) -> None:
        """Set (or replace) the Facade client used to persist ticks."""
        self._client = client

    def set_meeting(self, meeting_id: str) -> None:
        """Bind the pane to a meeting so its ticks can be saved."""
        self._meeting_id = meeting_id
        self._state = replace(self._state, meeting_id=meeting_id)

    def report_points(self, payload: object) -> None:
        """Show one ``points_list`` event; safe from any thread."""
        self._points_applied.emit(payload)

    def report_point_ticked(self, payload: object) -> None:
        """Move one tick (voice-driven); safe from any thread."""
        self._ticked_applied.emit(payload)

    def report_segment(self, segment: TranscriptSegment) -> None:
        """Advance the current point when ``You`` settle a line of speech."""
        if segment.speaker != "You" or not segment.is_final:
            return
        self._advance()

    def state(self) -> PointsState:
        """Current talking points content (test surface, not a Qt dump)."""
        return PointsState(
            meeting_id=self._state.meeting_id,
            workspace_id=self._state.workspace_id,
            points=list(self._points),
            current=self._state.current,
        )

    # --- actions ---
    def _toggle_tick(self, point_id: str) -> None:
        for index, point in enumerate(self._points):
            if point.id != point_id:
                continue
            new_ticked = not point.ticked
            self._points[index] = replace(point, ticked=new_ticked)
            row = self._rows.get(point_id)
            if row is not None:
                row.set_ticked(new_ticked)
            self._state = replace(self._state, points=list(self._points))
            self._refresh_count()
            self._call("point_tick", point_id, new_ticked)
            return

    def _call(self, verb: str, *args) -> None:
        if self._client is None or self._meeting_id is None:
            return
        try:
            getattr(self._client, verb)(self._meeting_id, *args)
        except (OSError, ConnectionError, TimeoutError, FacadeError):
            pass

    # --- rendering ---
    def _advance(self) -> None:
        if not self._points:
            return
        start = 0 if self._state.current is None else self._state.current + 1
        for index in range(start, len(self._points)):
            if not self._points[index].ticked:
                self._state = replace(self._state, current=index)
                self._highlight_current()
                return
        self._state = replace(self._state, current=None)
        self._highlight_current()

    def _apply_points(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        raw = payload.get("points") or []
        points = [
            TalkingPoint(
                id=str(item.get("id", "")),
                title=str(item.get("title", "")),
                text=str(item.get("text", "")),
                ticked=bool(item.get("ticked", False)),
            )
            for item in raw
        ]
        current = payload.get("current")
        if current is not None:
            try:
                current = int(current)
            except (TypeError, ValueError):
                current = None
            if current is not None and (current < 0 or current >= len(points)):
                current = None
        self._workspace_id = payload.get("workspace_id")
        if self._workspace_id is not None:
            self._workspace_id = str(self._workspace_id)
        self._points = points
        self._state = replace(
            self._state, workspace_id=self._workspace_id, points=list(points), current=current
        )
        self._rebuild_rows()
        self._refresh_count()

    def _apply_ticked(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        point_id = payload.get("point_id")
        ticked = payload.get("ticked")
        if not isinstance(point_id, str) or not isinstance(ticked, bool):
            return
        for index, point in enumerate(self._points):
            if point.id != point_id:
                continue
            if point.ticked == ticked:
                return
            self._points[index] = replace(point, ticked=ticked)
            row = self._rows.get(point_id)
            if row is not None:
                row.set_ticked(ticked)
            self._state = replace(self._state, points=list(self._points))
            self._refresh_count()
            return

    def _rebuild_rows(self) -> None:
        layout = self.layout()
        for widget in list(self._rows.values()):
            layout.removeWidget(widget)
            widget.deleteLater()
        self._rows = {}
        for index, point in enumerate(self._points):
            row = _PointRow(point, self)
            row.ticked.connect(lambda pid, checked: self._toggle_tick(pid))
            self._rows[point.id] = row
            layout.insertWidget(layout.count() - 1, row)
        self._highlight_current()

    def _highlight_current(self) -> None:
        current = self._state.current
        for index, row in enumerate(self._rows.values()):
            row._body.setStyleSheet("font-weight: 600;" if index == current else "")

    def _refresh_count(self) -> None:
        left = sum(1 for point in self._points if not point.ticked)
        if left == 0:
            self._count.setText(self.tr("All said"))
        else:
            self._count.setText(self.tr("{0} left to say").format(left))
