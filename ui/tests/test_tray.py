"""System tray icon and menu: idle vs meeting state, alpha.1 actions, clean quit."""

from __future__ import annotations

import threading

from PySide6.QtGui import QAction, QIcon

from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.overlay.shell import OverlayShell
from nexq_ui.tray.icons import icon_for_meeting, make_idle_icon, make_meeting_icon
from nexq_ui.tray.tray import TrayIcon, make_quit_handler, sync_meeting_state
from tests.fake_sidecar import FakeSidecar


def _wait_status(link: SidecarLink, expected: str, timeout: float = 2.0) -> None:
    """Block until the link reports `expected` (existing event-wait style)."""
    seen = threading.Event()
    if link.status == expected:
        return

    def watch(status: str) -> None:
        if status == expected:
            seen.set()

    unsubscribe = link.on_status(watch)
    try:
        if link.status != expected:
            assert seen.wait(timeout), f"link never reported {expected!r}, got {link.status!r}"
    finally:
        unsubscribe()


def _menu_actions(tray: TrayIcon) -> list[QAction]:
    menu = tray.menu()
    assert menu is not None
    return [action for action in menu.actions() if not action.isSeparator()]


def _action_by_name(tray: TrayIcon, name: str) -> QAction:
    for action in _menu_actions(tray):
        if action.objectName() == name:
            return action
    raise AssertionError(f"no menu action named {name!r}")


# --- icon state: idle vs meeting ---


def test_idle_and_meeting_icons_are_distinct_qicons(qapp) -> None:  # noqa: ANN001
    idle = make_idle_icon()
    meeting = make_meeting_icon()
    assert isinstance(idle, QIcon)
    assert isinstance(meeting, QIcon)
    assert not idle.isNull()
    assert not meeting.isNull()
    assert idle.cacheKey() != meeting.cacheKey()


def test_icon_for_meeting_selects_the_state_icon(qapp) -> None:  # noqa: ANN001
    assert icon_for_meeting(False).cacheKey() == make_idle_icon().cacheKey()
    assert icon_for_meeting(True).cacheKey() == make_meeting_icon().cacheKey()


def test_tray_icon_shows_idle_then_meeting_state(qapp) -> None:  # noqa: ANN001
    tray = TrayIcon()
    try:
        assert tray.meeting_active is False
        idle_key = tray.icon().cacheKey()
        tray.set_meeting_active(True)
        qapp.processEvents()
        assert tray.meeting_active is True
        meeting_key = tray.icon().cacheKey()
        assert meeting_key != idle_key
        tray.set_meeting_active(False)
        qapp.processEvents()
        assert tray.meeting_active is False
        assert tray.icon().cacheKey() == idle_key
    finally:
        tray.hide()


def test_set_meeting_active_from_a_reader_thread_reaches_the_icon_via_signal(
    qapp,
) -> None:  # noqa: ANN001
    tray = TrayIcon()
    done = threading.Event()
    try:

        def reader_thread() -> None:
            tray.set_meeting_active(True)
            done.set()

        thread = threading.Thread(target=reader_thread, name="facade-reader", daemon=True)
        thread.start()
        assert done.wait(2), "set_meeting_active must return without waiting on the UI"
        thread.join(timeout=2)
        qapp.processEvents()
        assert tray.meeting_active is True
    finally:
        tray.hide()


# --- menu lists the alpha.1 actions plus Restart Sidecar ---


def test_menu_lists_overlay_mute_start_meeting_restart_settings_quit(qapp) -> None:  # noqa: ANN001
    tray = TrayIcon()
    try:
        names = [action.objectName() for action in _menu_actions(tray)]
        assert names == [
            "trayOverlay",
            "trayMute",
            "trayStartMeeting",
            "trayRestartSidecar",
            "traySettings",
            "trayQuit",
        ]
        texts = [action.text() for action in _menu_actions(tray)]
        assert texts == [
            tray.tr("Show Overlay"),
            tray.tr("Mute"),
            tray.tr("Start Meeting"),
            tray.tr("Restart Sidecar"),
            tray.tr("Settings"),
            tray.tr("Quit"),
        ]
    finally:
        tray.hide()


def test_menu_action_hooks_fire_for_overlay_mute_start_meeting_settings(
    qapp,
) -> None:  # noqa: ANN001
    """T28/T29/T30 seams: the listed actions call their hooks (stubs until those land)."""
    calls: list[str] = []
    tray = TrayIcon(
        on_toggle_overlay=lambda: calls.append("overlay"),
        on_toggle_mute=lambda: calls.append("mute"),
        on_start_meeting=lambda: calls.append("start"),
        on_restart_sidecar=lambda: calls.append("restart"),
        on_open_settings=lambda: calls.append("settings"),
    )
    try:
        _action_by_name(tray, "trayOverlay").trigger()
        _action_by_name(tray, "trayMute").trigger()
        _action_by_name(tray, "trayStartMeeting").trigger()
        _action_by_name(tray, "trayRestartSidecar").trigger()
        _action_by_name(tray, "traySettings").trigger()
        assert calls == ["overlay", "mute", "start", "restart", "settings"]
    finally:
        tray.hide()


# --- quit shuts down UI and Sidecar cleanly ---


def test_quit_action_runs_the_quit_hook(qapp) -> None:  # noqa: ANN001
    calls: list[str] = []
    tray = TrayIcon(on_quit=lambda: calls.append("quit"))
    try:
        _action_by_name(tray, "trayQuit").trigger()
        assert calls == ["quit"]
    finally:
        tray.hide()


def test_quit_shuts_down_ui_and_sidecar_link(qapp, fake_sidecar: FakeSidecar) -> None:  # noqa: ANN001
    link = SidecarLink(fake_sidecar.port)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        overlay = OverlayShell()
        overlay.set_link(link)
        overlay.show()
        tray = TrayIcon()
        tray.show()
        quit_handler = make_quit_handler(app=qapp, overlay=overlay, tray=tray, link=link)
        tray.set_quit_handler(quit_handler)

        _action_by_name(tray, "trayQuit").trigger()
        qapp.processEvents()

        assert link.client is None
        assert tray.isVisible() is False
        assert overlay.isVisible() is False
    finally:
        link.close()
        overlay.close()
        tray.hide()


def test_quit_handler_is_safe_when_link_is_absent(qapp) -> None:  # noqa: ANN001
    overlay = OverlayShell()
    overlay.show()
    tray = TrayIcon()
    tray.show()
    quit_handler = make_quit_handler(app=qapp, overlay=overlay, tray=tray, link=None)
    quit_handler()
    qapp.processEvents()
    assert tray.isVisible() is False
    assert overlay.isVisible() is False
    overlay.close()
    tray.hide()


def test_tray_meeting_state_follows_facade_meeting_status(
    qapp, fake_sidecar: FakeSidecar  # noqa: ANN001
) -> None:
    """Icon state comes from meeting_status on the wire (no new event)."""
    link = SidecarLink(fake_sidecar.port)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        tray = TrayIcon()
        try:
            sync_meeting_state(tray, link, STATUS_CONNECTED)
            qapp.processEvents()
            assert tray.meeting_active is False

            client = link.client
            assert client is not None
            started = client.start_meeting(title="T27")
            sync_meeting_state(tray, link, STATUS_CONNECTED)
            qapp.processEvents()
            assert tray.meeting_active is True

            client.stop_meeting(started["meeting_id"])
            sync_meeting_state(tray, link, STATUS_CONNECTED)
            qapp.processEvents()
            assert tray.meeting_active is False
        finally:
            tray.hide()
    finally:
        link.close()


def test_quit_handler_is_safe_to_run_twice(qapp, fake_sidecar: FakeSidecar) -> None:  # noqa: ANN001
    """Menu quit and the app finally block can both call teardown."""
    link = SidecarLink(fake_sidecar.port)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        overlay = OverlayShell()
        tray = TrayIcon()
        quit_handler = make_quit_handler(app=qapp, overlay=overlay, tray=tray, link=link)
        quit_handler()
        quit_handler()
        qapp.processEvents()
        assert link.client is None
    finally:
        link.close()
        overlay.close()
        tray.hide()