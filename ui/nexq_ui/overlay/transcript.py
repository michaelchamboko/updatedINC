"""Live transcript pane: You and Them lines in a lightweight HUD.

Partials (``is_final: false``) update the line in place by segment id; a
final settles that line. Widget work happens only on the Qt thread —
``report_segment`` is safe from the Facade reader thread and marshals via
Signal, matching OverlayShell.report_status.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from nexq_ui.facade import TranscriptSegment

# GLOSSARY: You (mic) and Them (system/call audio) stay visually distinct.
YOU_ACCENT = "#6CB6FF"
THEM_ACCENT = "#E8A87C"
MUTED_ACCENT = "#888888"
PARTIAL_BODY = "#A8A8A8"
FINAL_BODY = "#E8E8E8"


@dataclass(frozen=True)
class TranscriptLine:
    """One rendered transcript row, exposed for tests and later panes."""

    id: str
    speaker: str
    """``You`` or ``Them``."""
    text: str
    is_final: bool
    muted: bool
    accent: str
    """Badge color: You blue, Them amber, grey when that side is muted."""


class TranscriptView(QWidget):
    """Scrollable-looking list of live You/Them segments (no answer pane)."""

    _segment_applied = Signal(object)
    lines_changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("overlayTranscript")
        self._rows: dict[str, _LineRow] = {}
        self._order: list[str] = []
        self._muted = {"you": False, "them": False}
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(2)
        self._layout.addStretch(1)
        self._segment_applied.connect(self._apply_segment)

    def report_segment(self, segment: TranscriptSegment) -> None:
        """Show one segment; safe from any thread (signal to the Qt thread)."""
        self._segment_applied.emit(segment)

    def set_side_muted(self, side: str, muted: bool) -> None:
        """Mute or unmute one stream (``you``/``them``); its lines dim."""
        key = side.lower()
        if key not in self._muted:
            return
        self._muted[key] = muted
        for segment_id in self._order:
            row = self._rows[segment_id]
            row.set_muted(self._muted[_speaker_key(row.speaker)])
        self.lines_changed.emit()

    def lines(self) -> list[TranscriptLine]:
        """Current rows in append order (test/T26 surface, not a Qt dump)."""
        return [self._rows[segment_id].to_line() for segment_id in self._order]

    def _apply_segment(self, segment: TranscriptSegment) -> None:
        muted = self._muted.get(_speaker_key(segment.speaker), False)
        row = self._rows.get(segment.id)
        if row is None:
            row = _LineRow(segment, muted)
            self._rows[segment.id] = row
            self._order.append(segment.id)
            self._layout.insertWidget(self._layout.count() - 1, row)
        else:
            row.update_segment(segment, muted)
        self.lines_changed.emit()


class _LineRow(QWidget):
    """One transcript line: speaker badge + text (HUD style)."""

    def __init__(self, segment: TranscriptSegment, muted: bool) -> None:
        super().__init__()
        self.setObjectName("transcriptLine")
        self._id = segment.id
        self._speaker = segment.speaker
        self._is_final = segment.is_final
        self._muted = muted
        self._text = segment.text

        self._badge = QLabel(segment.speaker, self)
        self._badge.setObjectName("transcriptSpeaker")
        self._badge.setMinimumWidth(42)
        self._body = QLabel(segment.text, self)
        self._body.setObjectName("transcriptText")
        self._body.setWordWrap(True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(8)
        layout.addWidget(self._badge, 0, Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self._body, 1)
        self._apply_style()

    @property
    def speaker(self) -> str:
        return self._speaker

    def update_segment(self, segment: TranscriptSegment, muted: bool) -> None:
        self._text = segment.text
        self._is_final = segment.is_final
        self._muted = muted
        self._body.setText(segment.text)
        self._apply_style()

    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        self._apply_style()

    def to_line(self) -> TranscriptLine:
        return TranscriptLine(
            id=self._id,
            speaker=self._speaker,
            text=self._text,
            is_final=self._is_final,
            muted=self._muted,
            accent=self._accent(),
        )

    def _accent(self) -> str:
        if self._muted:
            return MUTED_ACCENT
        return YOU_ACCENT if self._speaker == "You" else THEM_ACCENT

    def _apply_style(self) -> None:
        accent = self._accent()
        body = MUTED_ACCENT if self._muted else (
            FINAL_BODY if self._is_final else PARTIAL_BODY
        )
        self._badge.setStyleSheet(f"color: {accent}; font-weight: 600;")
        self._body.setStyleSheet(f"color: {body};")


def _speaker_key(speaker: str) -> str:
    return speaker.lower()
