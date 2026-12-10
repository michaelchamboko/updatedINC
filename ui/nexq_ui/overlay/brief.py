"""Brief pane: what the Workspace already knows about the topic, with start/pause/resume/stop controls.

The brief is driven by two Facade events: ``brief_sheet`` (the current topic
card and its grounded facts) and ``brief_state`` (off/waiting/on/running/
paused/capped/error/finished plus the actions the person may take). Widget
work happens only on the Qt thread; ``report_sheet`` / ``report_state`` are
safe from the Facade reader thread and marshal via Signal, matching
TranscriptView.report_segment.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from nexq_ui.facade import FacadeClient, FacadeError

STATUS_OFF = "off"
STATUS_WAITING = "waiting"
STATUS_ON = "on"
STATUS_RUNNING = "running"
STATUS_PAUSED = "paused"
STATUS_CAPPED = "capped"
STATUS_ERROR = "error"
STATUS_FINISHED = "finished"

_LOOKING = "Looking for what the workspace knows about the topic…"


@dataclass(frozen=True)
class BriefFact:
    """One grounded fact the workspace knows about the current topic."""

    text: str
    source: str


@dataclass(frozen=True)
class BriefSheet:
    """The current topic card: topic name, one-line takeaway, grounded facts."""

    now: str
    """What is being discussed: the topic's name."""
    takeaway: str
    """The one line to remember about the topic."""
    facts: list[BriefFact]


@dataclass(frozen=True)
class BriefState:
    """Current brief content and the actions the person may take (test surface)."""

    meeting_id: str | None
    status: str
    reason: str | None
    can: list[str]
    sheet: BriefSheet | None


class BriefView(QWidget):
    """The brief panel in the overlay: topic card plus start/pause/resume/stop."""

    _sheet_applied = Signal(object)
    _state_applied = Signal(object)

    def __init__(self, client: FacadeClient | None, meeting_id: str | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("overlayBrief")
        self._client = client
        self._meeting_id = meeting_id
        self._status_text = ""
        self._sheet: BriefSheet | None = None

        self._status = QLabel(self.tr("Brief off"), self)
        self._status.setObjectName("briefStatus")
        self._topic = QLabel(self.tr("—"), self)
        self._topic.setObjectName("briefTopic")
        self._takeaway = QLabel(self.tr(""), self)
        self._takeaway.setObjectName("briefTakeaway")
        self._takeaway.setWordWrap(True)
        self._facts = QLabel(self.tr(""), self)
        self._facts.setObjectName("briefFacts")
        self._facts.setWordWrap(True)

        self._start = QPushButton(self.tr("Start"), self)
        self._start.setObjectName("briefStart")
        self._pause = QPushButton(self.tr("Pause"), self)
        self._pause.setObjectName("briefPause")
        self._resume = QPushButton(self.tr("Resume"), self)
        self._resume.setObjectName("briefResume")
        self._stop = QPushButton(self.tr("Stop"), self)
        self._stop.setObjectName("briefStop")

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.addWidget(self._start)
        controls.addWidget(self._pause)
        controls.addWidget(self._resume)
        controls.addWidget(self._stop)
        controls.addStretch(1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._status)
        layout.addWidget(self._topic)
        layout.addWidget(self._takeaway)
        layout.addWidget(self._facts)
        layout.addLayout(controls)

        self._state = BriefState(
            meeting_id=meeting_id, status=STATUS_OFF, reason=None, can=[], sheet=None
        )
        self._start.clicked.connect(self._do_start)
        self._pause.clicked.connect(self._do_pause)
        self._resume.clicked.connect(self._do_resume)
        self._stop.clicked.connect(self._do_stop)
        self._sheet_applied.connect(self._apply_sheet)
        self._state_applied.connect(self._apply_state)
        self._apply_state()

    # --- public, thread-safe ---
    def set_client(self, client: FacadeClient | None) -> None:
        """Set (or replace) the Facade client used by the control buttons."""
        self._client = client
        self._apply_state()

    def set_meeting(self, meeting_id: str) -> None:
        """Bind the brief to a meeting so the control verbs can address it."""
        self._meeting_id = meeting_id
        self._state = replace(self._state, meeting_id=meeting_id)
        self._apply_state()

    def report_sheet(self, payload: dict) -> None:
        """Show one ``brief_sheet`` event; safe from any thread."""
        self._sheet_applied.emit(payload)

    def report_state(self, payload: dict) -> None:
        """Show one ``brief_state`` event; safe from any thread."""
        self._state_applied.emit(payload)

    def state(self) -> BriefState:
        """Current brief content (test surface, not a Qt dump)."""
        return self._state

    # --- actions ---
    def _do_start(self) -> None:
        self._call("brief_start")

    def _do_pause(self) -> None:
        self._call("brief_pause")

    def _do_resume(self) -> None:
        self._call("brief_resume")

    def _do_stop(self) -> None:
        self._call("brief_stop")

    def _call(self, verb: str) -> None:
        if self._client is None or self._meeting_id is None:
            return
        try:
            getattr(self._client, verb)(self._meeting_id)
        except (OSError, ConnectionError, TimeoutError, FacadeError):
            pass

    # --- rendering ---
    def _apply_sheet(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        if bool(payload.get("hidden", False)) or payload.get("sheet") is None:
            self._sheet = None
        else:
            sheet = payload["sheet"]
            self._sheet = BriefSheet(
                now=str(sheet.get("now", "")),
                takeaway=str(sheet.get("takeaway", "")),
                facts=[
                    BriefFact(text=str(f.get("text", "")), source=str(f.get("source", "")))
                    for f in (sheet.get("facts") or [])
                ],
            )
        self._state = replace(self._state, sheet=self._sheet)
        self._refresh_text()

    def _apply_state(self, payload: object = None) -> None:
        if isinstance(payload, dict):
            self._state = BriefState(
                meeting_id=self._meeting_id,
                status=str(payload.get("status", STATUS_OFF)),
                reason=self._opt_str(payload.get("reason")),
                can=list(payload.get("can") or []),
                sheet=self._state.sheet,
            )
        self._refresh_buttons()
        self._refresh_text()

    def _refresh_buttons(self) -> None:
        can = set(self._state.can)
        if not can and self._state.status == STATUS_OFF:
            # No state event received yet: a fresh brief is off and startable.
            can = {"start"}
        started = self._state.status != STATUS_OFF
        self._start.setEnabled("start" in can)
        self._pause.setEnabled("pause" in can)
        self._resume.setEnabled("resume" in can)
        self._stop.setEnabled(started)

    def _refresh_text(self) -> None:
        status = self._state.status
        reason = self._state.reason
        if status == STATUS_OFF:
            text = self.tr("Brief off")
        elif status == STATUS_WAITING:
            text = self.tr("Brief waiting for the first words")
        elif status == STATUS_ON:
            text = self.tr("Brief on")
        elif status == STATUS_RUNNING:
            text = self.tr("Brief running")
        elif status == STATUS_PAUSED:
            text = self.tr("Brief paused")
        elif status == STATUS_CAPPED:
            text = self.tr("Brief at cap")
        elif status == STATUS_ERROR:
            text = self.tr("Brief error")
        elif status == STATUS_FINISHED:
            text = self.tr("Brief finished")
        else:
            text = self.tr("Brief {0}").format(status)
        if reason:
            text = f"{text} — {reason}"
        self._status.setText(text)

        if self._sheet is None:
            self._topic.setText(self.tr(_LOOKING))
            self._takeaway.setText("")
            self._facts.setText("")
            return
        self._topic.setText(self._sheet.now or self.tr("—"))
        lines = [self._sheet.takeaway] if self._sheet.takeaway else []
        lines += [f"{fact.text} ({fact.source})" for fact in self._sheet.facts]
        self._takeaway.setText("")
        self._facts.setText("\n".join(lines))

    @staticmethod
    def _opt_str(value: object) -> str | None:
        return str(value) if value is not None else None
