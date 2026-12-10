"""Answer pane: streamed answer text for the current ask (T26).

Tokens accumulate into the in-progress text — space-joined word chunks,
matching the T22 seam's reconstruction (``" ".join(tokens) == end.text``).
``answer_end`` settles the pane: ``text`` replaces the in-progress text with
the final answer, ``cancelled`` clears the partial, and ``error`` shows a
clear failure message. The transcript pane is a separate widget and is never
touched from here.

One answer session shows at a time — the latest (by event arrival): a token
or end for a different ``answer_id`` supersedes whatever is displayed. A
token for a session that already ended is ignored (one end per session).

Widget work happens only on the Qt thread — ``report_token`` /
``report_end`` are safe from the Facade reader thread and marshal via
Signal, matching TranscriptView.report_segment.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from nexq_ui.facade import AnswerEnd, AnswerToken, ErrorBody

STATUS_EMPTY = "empty"
STATUS_STREAMING = "streaming"
STATUS_FINAL = "final"
STATUS_ERROR = "error"
STATUS_CANCELLED = "cancelled"

PARTIAL_BODY = "#A8A8A8"
FINAL_BODY = "#E8E8E8"
ERROR_BODY = "#E06C75"


@dataclass(frozen=True)
class AnswerState:
    """Current answer pane content, exposed for tests and later panes."""

    answer_id: str | None
    """None when no answer has been shown yet."""
    text: str
    """Progressive answer text, the final answer, or the error message."""
    status: str
    """empty | streaming | final | error | cancelled."""
    error: ErrorBody | None
    """Provider failure body when status is ``error``, else None."""
    sources: list
    """Source references the answer drew on, empty when none are available."""


class AnswerView(QWidget):
    """Streamed answer text for the current ask (one session at a time)."""

    _token_applied = Signal(object)
    _end_applied = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("overlayAnswer")
        self._answer_id: str | None = None
        self._text = ""
        self._status = STATUS_EMPTY
        self._error: ErrorBody | None = None
        self._sources: list = []

        self._body = QLabel("", self)
        self._body.setObjectName("answerText")
        self._body.setWordWrap(True)
        self._sources_label = QLabel("", self)
        self._sources_label.setObjectName("answerSources")
        self._sources_label.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._body)
        layout.addWidget(self._sources_label)
        self._apply_style()
        self._token_applied.connect(self._apply_token)
        self._end_applied.connect(self._apply_end)

    def report_token(self, token: AnswerToken) -> None:
        """Append one streamed token; safe from any thread (signal to the Qt thread)."""
        self._token_applied.emit(token)

    def report_end(self, end: AnswerEnd) -> None:
        """Settle the answer (final / cancelled / error); safe from any thread."""
        self._end_applied.emit(end)

    def state(self) -> AnswerState:
        """Current pane content (test surface, not a Qt dump)."""
        return AnswerState(
            answer_id=self._answer_id,
            text=self._text,
            status=self._status,
            error=self._error,
            sources=list(self._sources),
        )

    def _apply_token(self, token: AnswerToken) -> None:
        if token.answer_id == self._answer_id:
            if self._status != STATUS_STREAMING:
                return  # settled session: one end per session, ignore late tokens
            self._text = f"{self._text} {token.token}" if self._text else token.token
        else:
            # A new ask supersedes whatever the pane shows.
            self._answer_id = token.answer_id
            self._text = token.token
            self._sources = []
        self._status = STATUS_STREAMING
        self._error = None
        self._body.setText(self._text)
        self._sources_label.setText("")
        self._apply_style()

    def _apply_end(self, end: AnswerEnd) -> None:
        self._answer_id = end.answer_id
        self._error = None
        if end.cancelled:
            self._text = ""
            self._status = STATUS_CANCELLED
        elif end.error is not None:
            self._error = end.error
            self._text = self.tr("Answer failed: {0}").format(end.error.message)
            self._status = STATUS_ERROR
        else:
            self._text = end.text or ""
            self._status = STATUS_FINAL
        self._sources = list(end.sources)
        if self._sources:
            titles = [str(source.get("title", "")) for source in self._sources if source.get("title")]
            self._sources_label.setText("Sources: " + " · ".join(titles))
        else:
            self._sources_label.setText("")
        self._body.setText(self._text)
        self._apply_style()

    def _apply_style(self) -> None:
        if self._status == STATUS_ERROR:
            body = ERROR_BODY
        elif self._status == STATUS_STREAMING:
            body = PARTIAL_BODY
        else:
            body = FINAL_BODY
        self._body.setStyleSheet(f"color: {body};")
