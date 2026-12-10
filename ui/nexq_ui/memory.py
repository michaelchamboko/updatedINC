"""Workspace memory suggestions: propose what to remember, then confirm or dismiss.

A suggestion is only a proposal until the person saves it. Saving writes it to
Workspace Memory; dismissing throws it away without persisting anything.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nexq_ui.facade import FacadeClient, FacadeError


@dataclass(frozen=True)
class MemoryItem:
    """One memory item as the Facade returns it."""

    id: str
    kind: str
    title: str
    text: str
    source_meeting: str | None
    source_ms: int | None
    status: str
    # The suggested claim was not found in the meeting's transcript (the UI says so).
    unsupported: bool = False


class MemorySuggestions(QWidget):
    """The workspace's suggested memory: one row per proposal with Save / Dismiss.

    Save confirms a proposal (writes it to Workspace Memory). Dismiss rejects it
    and nothing is persisted. The list reloads from the Sidecar after every change.
    """

    saved = Signal(str)
    dismissed = Signal(str)
    failed = Signal(str)
    source_link_clicked = Signal(str, int)

    def __init__(
        self,
        client: FacadeClient,
        workspace_id: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._client = client
        self._workspace_id = workspace_id
        self._items: list[MemoryItem] = []
        self._meeting_id: str | None = None

        self._table = QTableWidget(0, 6, self)
        self._table.setHorizontalHeaderLabels(
            [self.tr("Kind"), self.tr("Title"), self.tr("Text"), self.tr("Source"), self.tr("Save"), self.tr("Dismiss")]
        )
        self._table.verticalHeader().hide()
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for col in (0, 3, 4, 5):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)

        self._suggest_btn = QPushButton(self.tr("Suggest from this meeting"), self)
        self._suggest_btn.setObjectName("memorySuggest")
        self._suggest_btn.setEnabled(False)

        layout = QVBoxLayout(self)
        layout.addWidget(self._table, 1)
        layout.addWidget(self._suggest_btn)

        self._suggest_btn.clicked.connect(self._on_suggest_clicked)
        self._table.cellClicked.connect(self._on_cell_clicked)

    def set_meeting(self, meeting_id: str | None) -> None:
        """Name the meeting the suggest button reads from; enables the button."""
        self._meeting_id = meeting_id
        self._suggest_btn.setEnabled(meeting_id is not None)

    def load(self) -> None:
        """Fetch the workspace's saved and suggested items and redraw the list."""
        try:
            result = self._client.list_memory(self._workspace_id)
        except FacadeError as err:
            self.failed.emit(err.message)
            return
        raw = result if isinstance(result, list) else (result or {}).get("items", [])
        self._items = [
            MemoryItem(
                id=str(it.get("id", "")),
                kind=str(it.get("kind", "")),
                title=str(it.get("title", "")),
                text=str(it.get("text", "")),
                source_meeting=it.get("source_meeting"),
                source_ms=it.get("source_ms"),
                status=str(it.get("status", "")),
                unsupported=bool(it.get("unsupported", False)),
            )
            for it in raw
            if it.get("status") == "suggested"
        ]
        self._draw()

    def suggest(self, meeting_id: str | None = None) -> None:
        """Ask the Sidecar to propose memory from a meeting, then reload."""
        target = meeting_id if meeting_id is not None else self._meeting_id
        if target is None:
            return
        try:
            self._client.suggest_memory(self._workspace_id, target)
        except FacadeError as err:
            self.failed.emit(err.message)
            return
        self.load()

    def _on_suggest_clicked(self) -> None:
        self.suggest()

    def _draw(self) -> None:
        self._table.setRowCount(0)
        for item in self._items:
            row = self._table.rowCount()
            self._table.insertRow(row)
            self._table.setItem(row, 0, QTableWidgetItem(item.kind))
            self._table.setItem(row, 1, QTableWidgetItem(item.title))
            self._table.setItem(row, 2, QTableWidgetItem(item.text))
            source = QTableWidgetItem(item.source_meeting or "")
            if item.unsupported:
                # A broken transcript link is reported on the source cell, not silently ignored.
                source.setToolTip(self.tr("Source not found in transcript"))
                source.setForeground(QColor("#C0392B"))
            self._table.setItem(row, 3, source)
            save = QPushButton(self.tr("Save"), self)
            save.setObjectName("memorySave")
            save.clicked.connect(lambda checked, i=item.id: self._save(i))
            dismiss = QPushButton(self.tr("Dismiss"), self)
            dismiss.setObjectName("memoryDismiss")
            dismiss.clicked.connect(lambda checked, i=item.id: self._dismiss(i))
            self._table.setCellWidget(row, 4, save)
            self._table.setCellWidget(row, 5, dismiss)

    def _on_cell_clicked(self, row: int, column: int) -> None:
        if column != 3:
            return
        item = self._items[row]
        if item.source_meeting and item.source_ms is not None:
            self.source_link_clicked.emit(item.source_meeting, item.source_ms)

    def _save(self, item_id: str) -> None:
        try:
            self._client.resolve_memory(item_id, "save")
        except FacadeError as err:
            self.failed.emit(err.message)
            return
        self.saved.emit(item_id)
        self.load()

    def _dismiss(self, item_id: str) -> None:
        try:
            self._client.resolve_memory(item_id, "dismiss")
        except FacadeError as err:
            self.failed.emit(err.message)
            return
        self.dismissed.emit(item_id)
        self.load()
