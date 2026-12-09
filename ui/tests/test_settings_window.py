"""T30 settings window shell: STT, providers, and paths placeholders.

Stub only — fields are visible and editable in-session. No persistence (T31).
Closing the window must leave the Meeting and the overlay alone.
"""

from __future__ import annotations

import threading

from PySide6.QtGui import QAction
from PySide6.QtWidgets import QLineEdit, QWidget

from nexq_ui.app import wire_tray_actions
from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.overlay.shell import OverlayShell
from nexq_ui.settings import SettingsWindow, make_open_settings_handler
from nexq_ui.tray.tray import (
    TrayIcon,
    make_start_meeting_handler,
)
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


def _action_by_name(tray: TrayIcon, name: str) -> QAction:
    menu = tray.menu()
    assert menu is not None
    for action in menu.actions():
        if not action.isSeparator() and action.objectName() == name:
            return action
    raise AssertionError(f"no menu action named {name!r}")


def _field(window: SettingsWindow, name: str) -> QLineEdit:
    found = window.findChild(QLineEdit, name)
    assert found is not None, f"no line edit named {name!r}"
    return found


# --- the shell exposes three placeholder sections with editable fields ---


def test_settings_window_has_stt_providers_and_paths_sections(qapp) -> None:  # noqa: ANN001
    window = SettingsWindow()
    try:
        assert window.objectName() == "settingsWindow"
        for name in (
            "settingsSttGroup",
            "settingsProvidersGroup",
            "settingsPathsGroup",
        ):
            assert window.findChild(QWidget, name) is not None, name
    finally:
        window.close()


def test_settings_fields_are_visible_and_editable(qapp) -> None:  # noqa: ANN001
    window = SettingsWindow()
    window.show()
    try:
        for name, value in (
            ("settingsSttModel", "whisper-small"),
            ("settingsSttLanguage", "en"),
            ("settingsProvidersName", "openai"),
            ("settingsProvidersApiKey", "sk-test"),
            ("settingsPathsSidecar", "C:/bin/nexq-sidecar"),
            ("settingsPathsModels", "C:/models"),
        ):
            field = _field(window, name)
            assert field.isVisible() is True
            assert field.isReadOnly() is False
            field.setText(value)
            qapp.processEvents()
            assert field.text() == value
        assert _field(window, "settingsProvidersApiKey").echoMode() == (
            QLineEdit.EchoMode.Password
        )
    finally:
        window.close()


def test_settings_ok_and_close_buttons_just_close(qapp) -> None:  # noqa: ANN001
    window = SettingsWindow()
    window.show()
    try:
        ok = window.findChild(QWidget, "settingsOk")
        assert ok is not None
        ok.click()
        qapp.processEvents()
        assert window.isVisible() is False

        window.show()
        qapp.processEvents()
        close = window.findChild(QWidget, "settingsClose")
        assert close is not None
        close.click()
        qapp.processEvents()
        assert window.isVisible() is False
    finally:
        window.close()


# --- open path: tray hook shows and focuses the window, idempotent ---


def test_open_settings_handler_shows_the_window(qapp) -> None:  # noqa: ANN001
    window = SettingsWindow()
    open_settings = make_open_settings_handler(settings=window)
    try:
        open_settings()
        qapp.processEvents()
        assert window.isVisible() is True
    finally:
        window.close()


def test_open_settings_handler_reopens_after_close_without_leaking(qapp) -> None:  # noqa: ANN001
    window = SettingsWindow()
    open_settings = make_open_settings_handler(settings=window)
    try:
        open_settings()
        qapp.processEvents()
        first = window
        window.close()
        qapp.processEvents()
        assert window.isVisible() is False

        open_settings()
        qapp.processEvents()
        assert window.isVisible() is True
        # Same instance is reused; open never builds a second window.
        assert window is first
    finally:
        window.close()


def test_tray_settings_menu_item_opens_the_window(qapp) -> None:  # noqa: ANN001
    overlay = OverlayShell()
    window = SettingsWindow()
    tray = TrayIcon()
    wire_tray_actions(tray, overlay=overlay, link=None, settings=window)
    try:
        _action_by_name(tray, "traySettings").trigger()
        qapp.processEvents()
        assert window.isVisible() is True
    finally:
        window.close()
        overlay.close()
        tray.hide()


# --- closing settings does not tear down the Meeting or the overlay ---


def test_closing_settings_leaves_the_meeting_and_overlay_running(
    qapp, fake_sidecar: FakeSidecar  # noqa: ANN001
) -> None:
    link = SidecarLink(fake_sidecar.port)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        overlay = OverlayShell()
        overlay.set_link(link)
        overlay.show()
        window = SettingsWindow()
        tray = TrayIcon()
        tray.set_start_meeting_handler(make_start_meeting_handler(tray=tray, link=link))
        wire_tray_actions(tray, overlay=overlay, link=link, settings=window)
        try:
            _action_by_name(tray, "trayStartMeeting").trigger()
            qapp.processEvents()
            assert tray.meeting_active is True

            _action_by_name(tray, "traySettings").trigger()
            qapp.processEvents()
            assert window.isVisible() is True

            window.close()
            qapp.processEvents()
            assert window.isVisible() is False
            assert overlay.isVisible() is True
            assert tray.meeting_active is True
            client = link.client
            assert client is not None
            assert client.meeting_status()["state"] == "active"

            # Reopening still works after the close.
            _action_by_name(tray, "traySettings").trigger()
            qapp.processEvents()
            assert window.isVisible() is True
        finally:
            window.close()
            tray.hide()
            overlay.close()
    finally:
        link.close()
