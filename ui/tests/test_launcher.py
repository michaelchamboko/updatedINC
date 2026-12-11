"""Launcher: meetings list, workspace switcher, and setup entry points (T51).

Meetings list is filterable by Workspace and start date. The workspace
switcher sets the context new meetings are filed in. Settings and Library
buttons open their windows.
"""

from __future__ import annotations

from PySide6.QtCore import QDate
from PySide6.QtWidgets import QPushButton

from nexq_ui.facade import FacadeClient
from nexq_ui.launcher import LauncherWindow
from tests.fake_sidecar import FakeSidecar


def _row_texts(launcher: LauncherWindow) -> list[tuple[str, str, str]]:
    """Read the Started / Title / Workspace columns of every table row."""
    out: list[tuple[str, str, str]] = []
    for row in range(launcher._table.rowCount()):
        cells = []
        for col in range(3):
            item = launcher._table.item(row, col)
            cells.append(item.text() if item is not None else "")
        out.append((cells[0], cells[1], cells[2]))
    return out


def _select_workspace(box, name: str) -> None:
    for index in range(box.count()):
        if box.itemText(index) == name:
            box.setCurrentIndex(index)
            return
    raise AssertionError(f"no workspace named {name!r}")


def _click_button(launcher: LauncherWindow, name: str) -> None:
    btn = launcher.findChild(QPushButton, name)
    assert btn is not None, f"no button named {name!r}"
    btn.click()


def _create(workspace, client: FacadeClient, name: str) -> str:
    result = client.create_workspace(name)
    wid = str(result["workspace"]["id"])
    workspace[name] = wid
    return wid


# --- meetings list: reloads from the Sidecar, newest first ---


def test_launcher_lists_meetings_newest_first(qapp, fake_sidecar: FakeSidecar) -> None:
    workspace: dict[str, str] = {}
    with FacadeClient(fake_sidecar.port) as client:
        client.handshake()
        wa = _create(workspace, client, "ws-a")
        wb = _create(workspace, client, "ws-b")
        fake_sidecar.add_meeting("m1", "First", "2026-03-01T09:00:00+00:00", wa)
        fake_sidecar.add_meeting("m2", "Second", "2026-03-02T10:00:00+00:00", wb)
        launcher = LauncherWindow(client=client)
        try:
            launcher._from_date.setDate(QDate(2026, 1, 1))
            launcher._to_date.setDate(QDate(2026, 12, 31))
            launcher.reload()
            assert _row_texts(launcher) == [
                ("2026-03-02 10:00", "Second", "ws-b"),
                ("2026-03-01 09:00", "First", "ws-a"),
            ]
        finally:
            launcher.close()


def test_launcher_filters_by_workspace_and_QDate(
    qapp, fake_sidecar: FakeSidecar
) -> None:
    workspace: dict[str, str] = {}
    with FacadeClient(fake_sidecar.port) as client:
        client.handshake()
        wa = _create(workspace, client, "ws-a")
        wb = _create(workspace, client, "ws-b")
        fake_sidecar.add_meeting("m1", "First", "2026-03-01T09:00:00+00:00", wa)
        fake_sidecar.add_meeting("m2", "Second", "2026-03-05T10:00:00+00:00", wa)
        fake_sidecar.add_meeting("m3", "Third", "2026-03-03T11:00:00+00:00", wb)
        launcher = LauncherWindow(client=client)
        try:
            # Constrain the date window so today's date does not exclude the
            # seeded March meetings.
            launcher._from_date.setDate(QDate(2026, 1, 1))
            launcher._to_date.setDate(QDate(2026, 12, 31))
            # Filter to workspace ws-a only.
            _select_workspace(launcher._filter_workspace, "ws-a")
            launcher.reload()
            assert [t[1] for t in _row_texts(launcher)] == ["Second", "First"]

            # Filter to the 2026-03-03 date window across workspaces.
            launcher._filter_workspace.setCurrentIndex(0)  # All workspaces
            launcher._from_date.setDate(QDate(2026, 3, 3))
            launcher._to_date.setDate(QDate(2026, 3, 4))
            launcher.reload()
            assert [t[1] for t in _row_texts(launcher)] == ["Third"]

            # No match.
            _select_workspace(launcher._filter_workspace, "ws-b")
            launcher._from_date.setDate(QDate(2026, 3, 4))
            launcher.reload()
            assert _row_texts(launcher) == []
        finally:
            launcher.close()


# --- workspace switcher sets the context new meetings are filed in ---


def test_launcher_start_meeting_files_in_active_workspace(
    qapp, fake_sidecar: FakeSidecar
) -> None:
    workspace: dict[str, str] = {}
    with FacadeClient(fake_sidecar.port) as client:
        client.handshake()
        wb = _create(workspace, client, "ws-b")
        launcher = LauncherWindow(client=client)
        try:
            _select_workspace(launcher._workspace_box, "ws-b")
            assert launcher._active_workspace_id == wb
            started: list[str] = []
            launcher.started.connect(started.append)
            launcher._start_btn.click()
            qapp.processEvents()
            assert started
            meeting = fake_sidecar._meetings[started[0]]
            assert meeting["workspace_id"] == wb
        finally:
            launcher.close()


# --- setup entry points open settings and library ---


def test_launcher_settings_and_library_buttons_call_their_handlers(qapp) -> None:
    opened: list[str] = []
    launcher = LauncherWindow(
        on_open_settings=lambda: opened.append("settings"),
        on_open_library=lambda: opened.append("library"),
    )
    try:
        _click_button(launcher, "launcherOpenSettings")
        _click_button(launcher, "launcherOpenLibrary")
        qapp.processEvents()
        assert opened == ["settings", "library"]
    finally:
        launcher.close()


def test_launcher_shows_until_sidecar_connects(qapp, fake_sidecar: FakeSidecar) -> None:
    launcher = LauncherWindow(client=None)
    try:
        launcher.show()
        launcher.reload()
        qapp.processEvents()
        assert launcher.isVisible()
        # No client yet: the message is shown, the table stays empty.
        assert launcher._message.isVisible()
        assert launcher._message.text() == "Sidecar not connected"
        assert _row_texts(launcher) == []
    finally:
        launcher.close()
