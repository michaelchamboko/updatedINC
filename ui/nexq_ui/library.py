"""Library tools: the workspace's saved folders, servers and notes.

A read-only list of what ``list_library`` returns. Top-level by design:
closing the library window cannot tear down the overlay or a meeting.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nexq_ui.facade import FacadeClient, FacadeError


class LibraryWindow(QWidget):
    """The workspace's library: saved folders, servers and notes.

    Reloads from the Sidecar whenever it opens. The list is read-only here;
    filing and unfiling happen elsewhere in the product.
    """

    def __init__(self, client: FacadeClient | None = None) -> None:
        # Deliberately no parent parameter: Qt would then own us under
        # another window and tear us down with it.
        super().__init__(None)
        self._client = client
        self.setWindowTitle(self.tr("Library"))
        self.setObjectName("libraryWindow")
        self.setMinimumSize(520, 300)

        layout = QVBoxLayout(self)

        self._table = QTableWidget(0, 4, self)
        self._table.setHorizontalHeaderLabels(
            [self.tr("Kind"), self.tr("Name"), self.tr("Workspaces"), self.tr("Filed")]
        )
        self._table.verticalHeader().hide()
        self._table.setSelectionMode(
            QTableWidget.SelectionMode.NoSelection
        )
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col in (0, 2, 3):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)

        self._message = QLabel("", self)
        self._message.setObjectName("libraryMessage")
        self._message.setWordWrap(True)
        self._message.hide()
        layout.addWidget(self._message)

        layout.addWidget(self._table, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close = QPushButton(self.tr("Close"), self)
        close.setObjectName("libraryClose")
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._load()

    def _load(self) -> None:
        if self._client is None:
            self._show_message(self.tr("Sidecar not connected"))
            return
        try:
            items = self._client.list_library()
        except FacadeError as err:
            self._show_message(err.message)
            self._draw([])
            return
        if not isinstance(items, list):
            items = []
        self._message.hide()
        self._message.setText("")
        self._draw(items)

    def _draw(self, items: list[dict[str, Any]]) -> None:
        self._table.setRowCount(0)
        for item in items:
            row = self._table.rowCount()
            self._table.insertRow(row)
            self._table.setItem(row, 0, QTableWidgetItem(str(item.get("kind", ""))))
            self._table.setItem(row, 1, QTableWidgetItem(str(item.get("name", ""))))
            workspaces = item.get("workspace_ids") or []
            self._table.setItem(row, 2, QTableWidgetItem(", ".join(str(w) for w in workspaces)))
            self._table.setItem(
                row, 3, QTableWidgetItem(self.tr("No") if item.get("unfiled") else self.tr("Yes"))
            )

    def _show_message(self, text: str) -> None:
        self._message.setText(text)
        self._message.show()
