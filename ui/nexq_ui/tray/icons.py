"""Tray icon bitmaps: idle vs meeting, drawn locally with QPainter."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

# HUD palette, matching the overlay accents.
IDLE_FILL = "#4A90D9"
MEETING_FILL = "#E06C75"
GLYPH = "#F0F0F0"
SIZE = 32

_cache: dict[tuple[str, int], QIcon] = {}


def make_idle_icon(size: int = SIZE) -> QIcon:
    """Round blue mark for the idle (no meeting) tray state."""
    return _cached_icon(fill=IDLE_FILL, size=size)


def make_meeting_icon(size: int = SIZE) -> QIcon:
    """Round red mark for the in-meeting tray state."""
    return _cached_icon(fill=MEETING_FILL, size=size)


def icon_for_meeting(active: bool, size: int = SIZE) -> QIcon:
    """Select the idle or meeting icon for `active`."""
    return make_meeting_icon(size) if active else make_idle_icon(size)


def _cached_icon(*, fill: str, size: int) -> QIcon:
    key = (fill, size)
    icon = _cache.get(key)
    if icon is None:
        icon = _draw_icon(fill=fill, size=size)
        _cache[key] = icon
    return icon


def _draw_icon(*, fill: str, size: int) -> QIcon:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        margin = max(1, size // 10)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(fill))
        painter.drawEllipse(margin, margin, size - 2 * margin, size - 2 * margin)
        # Simple N glyph so the mark reads as NexQ at tray size.
        painter.setBrush(QColor(GLYPH))
        painter.setPen(QPen(QColor(GLYPH), max(1, size // 12)))
        unit = size / 32.0
        path = QPainterPath()
        path.moveTo(10 * unit, 22 * unit)
        path.lineTo(10 * unit, 10 * unit)
        path.lineTo(22 * unit, 22 * unit)
        path.lineTo(22 * unit, 10 * unit)
        painter.drawPath(path)
    finally:
        painter.end()
    return QIcon(pixmap)