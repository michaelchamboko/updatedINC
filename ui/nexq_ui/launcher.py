"""Launcher: meetings list and workspace switcher (T51).

Lists meetings, filterable by Workspace and start date, and lets a person
switch which workspace new meetings are filed in. Setup entry points open
Settings and the Library. Top-level by design: closing the launcher cannot
tear down the overlay or a running meeting.
"""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QDate, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDateEdit,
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


class LauncherWindow(QWidget):
    """Meetings list, workspace switcher, and setup entry points.

    Meetings reload from the Sidecar whenever the window opens. The active
    workspace (chosen in the switcher) is passed to `start_meeting` so new
    meetings are filed there.
    """

    started = Signal(str)
    """Emitted with a meeting id when the person starts a meeting."""

    def __init__(
        self,
        *,
        client: FacadeClient | None = None,
        on_open_settings: Callable[[], None] | None = None,
        on_open_library: Callable[[], None] | None = None,
    ) -> None:
        # Deliberately no Qt parent: Qt would own us under another window and
        # tear us down with it.
        super().__init__(None)
        self._client = client
        self._active_workspace_id: str | None = None
        self._workspace_names: dict[str, str] = {}
        self.setWindowTitle(self.tr("NexQ Native"))
        self.setObjectName("launcherWindow")
        self.setMinimumSize(700, 420)

        layout = QVBoxLayout(self)

        # ── Workspace switcher ────────────────────────────────────────
        switcher = QHBoxLayout()
        switcher.addWidget(QLabel(self.tr("Workspace"), self))
        self._workspace_box = QComboBox(self)
        self._workspace_box.setObjectName("launcherWorkspace")
        self._workspace_box.currentIndexChanged.connect(self._on_workspace_changed)
        switcher.addWidget(self._workspace_box, 1)
        switcher.addStretch(1)
        layout.addLayout(switcher)

        # ── Meetings list ─────────────────────────────────────────────
        filter_bar = QHBoxLayout()
        filter_bar.addWidget(QLabel(self.tr("Filter by workspace"), self))
        self._filter_workspace = QComboBox(self)
        self._filter_workspace.setObjectName("launcherFilterWorkspace")
        filter_bar.addWidget(self._filter_workspace, 1)
        filter_bar.addWidget(QLabel(self.tr("From"), self))
        self._from_date = QDateEdit(self)
        self._from_date.setObjectName("launcherFromDate")
        self._from_date.setDisplayFormat("yyyy-MM-dd")
        self._from_date.setDate(QDate.currentDate())
        filter_bar.addWidget(self._from_date)
        filter_bar.addWidget(QLabel(self.tr("To"), self))
        self._to_date = QDateEdit(self)
        self._to_date.setObjectName("launcherToDate")
        self._to_date.setDisplayFormat("yyyy-MM-dd")
        self._to_date.setDate(QDate.currentDate())
        filter_bar.addWidget(self._to_date)
        refresh = QPushButton(self.tr("Refresh"), self)
        refresh.setObjectName("launcherRefresh")
        refresh.clicked.connect(self._on_refresh_clicked)
        filter_bar.addWidget(refresh)
        layout.addLayout(filter_bar)

        self._table = QTableWidget(0, 4, self)
        self._table.setHorizontalHeaderLabels(
            [self.tr("Started"), self.tr("Title"), self.tr("Workspace"), self.tr("")]
        )
        self._table.verticalHeader().hide()
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col in (0, 2, 3):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self._table, 1)

        self._message = QLabel("", self)
        self._message.setObjectName("launcherMessage")
        self._message.setWordWrap(True)
        self._message.hide()
        layout.addWidget(self._message)

        # ── Actions ───────────────────────────────────────────────────
        actions = QHBoxLayout()
        actions.addStretch(1)
        self._start_btn = QPushButton(self.tr("Start Meeting"), self)
        self._start_btn.setObjectName("launcherStartMeeting")
        self._start_btn.clicked.connect(self._on_start_clicked)
        actions.addWidget(self._start_btn)
        open_settings = QPushButton(self.tr("Settings"), self)
        open_settings.setObjectName("launcherOpenSettings")
        if on_open_settings is not None:
            open_settings.clicked.connect(on_open_settings)
        actions.addWidget(open_settings)
        open_library = QPushButton(self.tr("Library"), self)
        open_library.setObjectName("launcherOpenLibrary")
        if on_open_library is not None:
            open_library.clicked.connect(on_open_library)
        actions.addWidget(open_library)
        layout.addLayout(actions)
        self.reload()

    # ── public surface ──────────────────────────────────────────────

    def set_link_client(self, client: FacadeClient | None) -> None:
        """Attach the Facade client once it is live (set from the link thread)."""
        self._client = client
        self.reload()

    def reload(self) -> None:
        """Load workspaces and meetings from the Sidecar and redraw."""
        self._load_workspaces()
        self._load_meetings()

    # ── internal ────────────────────────────────────────────────────

    def _load_workspaces(self) -> None:
        if self._client is None:
            return
        try:
            result = self._client.workspaces()
        except FacadeError as err:
            self._show_message(err.message)
            return
        workspaces = result.get("workspaces", []) if isinstance(result, dict) else []
        # Keep the active filter choice across reloads.
        kept = self._filter_workspace.currentData()
        self._workspace_box.blockSignals(True)
        self._filter_workspace.blockSignals(True)
        self._workspace_box.clear()
        self._filter_workspace.clear()
        self._workspace_box.addItem(self.tr("General (default)"), None)
        self._filter_workspace.addItem(self.tr("All workspaces"), None)
        self._workspace_names = {}
        for ws in workspaces:
            wid = str(ws.get("id", ""))
            name = str(ws.get("name") or wid)
            self._workspace_names[wid] = name
            self._workspace_box.addItem(name, wid)
            self._filter_workspace.addItem(name, wid)
        if kept is not None:
            for index in range(self._filter_workspace.count()):
                if self._filter_workspace.itemData(index) == kept:
                    self._filter_workspace.setCurrentIndex(index)
                    break
        self._workspace_box.blockSignals(False)
        self._filter_workspace.blockSignals(False)

    def _load_meetings(self) -> None:
        if self._client is None:
            self._show_message(self.tr("Sidecar not connected"))
            return
        ws_id = self._filter_workspace.currentData()
        after = self._from_date.date().toString("yyyy-MM-dd")
        before = self._to_date.date().toString("yyyy-MM-dd")
        try:
            result = self._client.list_meetings(
                workspace_id=str(ws_id) if ws_id is not None else None,
                after=after,
                before=before,
            )
        except FacadeError as err:
            self._show_message(err.message)
            return
        meetings = result.get("meetings", []) if isinstance(result, dict) else []
        self._message.hide()
        self._message.setText("")
        self._draw(meetings)

    def _draw(self, meetings: list[dict]) -> None:
        self._table.setRowCount(0)
        for meeting in meetings:
            row = self._table.rowCount()
            self._table.insertRow(row)
            started = str(meeting.get("start_time", ""))[:16].replace("T", " ")
            title = str(meeting.get("title", ""))
            wid = str(meeting.get("workspace_id") or "")
            ws_name = self._workspace_names.get(wid, wid or self.tr("General"))
            mid = str(meeting.get("id", ""))
            self._table.setItem(row, 0, QTableWidgetItem(started))
            self._table.setItem(row, 1, QTableWidgetItem(title))
            self._table.setItem(row, 2, QTableWidgetItem(ws_name))
            start = QPushButton(self.tr("Open"), self)
            start.setObjectName("launcherOpenMeeting")
            start.clicked.connect(lambda checked, m=mid: self._on_open_clicked(m))
            self._table.setCellWidget(row, 3, start)

    def _show_message(self, text: str) -> None:
        self._message.setText(text)
        self._message.show()

    def _on_workspace_changed(self, index: int) -> None:
        wid = self._workspace_box.itemData(index)
        self._active_workspace_id = str(wid) if wid is not None else None

    def _on_refresh_clicked(self) -> None:
        self.reload()

    def _on_start_clicked(self) -> None:
        if self._client is None:
            return
        try:
            result = self._client.start_meeting(
                workspace_id=self._active_workspace_id,
            )
        except FacadeError:
            return
        meeting_id = str(result.get("meeting_id", "")) if isinstance(result, dict) else ""
        if meeting_id:
            self.started.emit(meeting_id)

    def _on_open_clicked(self, meeting_id: str) -> None:
        """Open a past meeting: placeholder until the meeting viewer exists.

        The row's Open button is wired so the list is not inert; opening a
        meeting's transcript lands in a later ticket.
        """
        pass

