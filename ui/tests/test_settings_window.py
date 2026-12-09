"""Settings window: T30 shell plus T31 local persistence.

Fields load from a local store when the window opens. OK validates, saves,
and closes. Close / window X discard unsaved edits. Closing the window must
leave the Meeting and the overlay alone.
"""

from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtGui import QAction
from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton, QWidget

from nexq_ui.app import wire_tray_actions
from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.overlay.shell import OverlayShell
from nexq_ui.settings import SettingsStore, SettingsWindow, make_open_settings_handler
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


def test_settings_ok_and_close_buttons_close_the_window(qapp) -> None:  # noqa: ANN001
    # No store and empty fields: OK still closes (nothing to save).
    window = SettingsWindow()
    window.show()
    try:
        ok = window.findChild(QPushButton, "settingsOk")
        assert ok is not None
        ok.click()
        qapp.processEvents()
        assert window.isVisible() is False

        window.show()
        qapp.processEvents()
        close = window.findChild(QPushButton, "settingsClose")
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


# --- T31: local persistence, validation, OK saves / Close discards ---


def _message(window: SettingsWindow) -> QLabel:
    found = window.findChild(QLabel, "settingsValidationMessage")
    assert found is not None, "no inline validation message label"
    return found


def _fill_valid(window: SettingsWindow, *, models_dir: Path) -> None:
    """Fill the six fields with values that pass validation."""
    _field(window, "settingsSttModel").setText("whisper-small")
    _field(window, "settingsSttLanguage").setText("en-US")
    _field(window, "settingsProvidersName").setText("openai")
    _field(window, "settingsProvidersApiKey").setText("sk-test")
    sidecar = models_dir / "nexq-core.exe"
    if not sidecar.is_file():
        sidecar.write_bytes(b"")
    _field(window, "settingsPathsSidecar").setText(str(sidecar))
    _field(window, "settingsPathsModels").setText(str(models_dir))


def test_window_loads_saved_values_when_it_opens(
    qapp, tmp_path: Path  # noqa: ANN001
) -> None:
    store = SettingsStore(path=tmp_path / "settings.json")
    store.save(
        {
            "stt_model": "whisper-small",
            "stt_language": "en",
            "providers_name": "openai",
            "providers_api_key": "sk-saved",
            "paths_sidecar": "",
            "paths_models": "",
        }
    )
    window = SettingsWindow(store=store)
    try:
        window.show()
        qapp.processEvents()
        assert _field(window, "settingsSttModel").text() == "whisper-small"
        assert _field(window, "settingsSttLanguage").text() == "en"
        assert _field(window, "settingsProvidersName").text() == "openai"
        assert _field(window, "settingsProvidersApiKey").text() == "sk-saved"
        assert _field(window, "settingsPathsSidecar").text() == ""
        assert _field(window, "settingsPathsModels").text() == ""
    finally:
        window.close()


def test_ok_saves_and_closes(qapp, tmp_path: Path) -> None:  # noqa: ANN001
    store = SettingsStore(path=tmp_path / "settings.json")
    window = SettingsWindow(store=store)
    window.show()
    try:
        _fill_valid(window, models_dir=tmp_path)
        ok = window.findChild(QPushButton, "settingsOk")
        assert ok is not None
        ok.click()
        qapp.processEvents()
        assert window.isVisible() is False
        saved = store.load()
        assert saved["stt_model"] == "whisper-small"
        assert saved["providers_api_key"] == "sk-test"
    finally:
        window.close()


def test_invalid_value_shows_a_message_and_neither_saves_nor_closes(
    qapp, tmp_path: Path  # noqa: ANN001
) -> None:
    store = SettingsStore(path=tmp_path / "settings.json")
    window = SettingsWindow(store=store)
    window.show()
    try:
        _fill_valid(window, models_dir=tmp_path)
        _field(window, "settingsPathsModels").setText(str(tmp_path / "missing-dir"))
        ok = window.findChild(QPushButton, "settingsOk")
        assert ok is not None
        ok.click()
        qapp.processEvents()
        assert window.isVisible() is True
        message = _message(window)
        assert message.isVisible() is True
        assert message.text()
        assert "missing-dir" in message.text() or "directory" in message.text().lower()
        assert store.load() == {}
    finally:
        window.close()


def test_close_discards_unsaved_edits(qapp, tmp_path: Path) -> None:  # noqa: ANN001
    store = SettingsStore(path=tmp_path / "settings.json")
    window = SettingsWindow(store=store)
    window.show()
    try:
        _field(window, "settingsSttModel").setText("never-saved")
        close = window.findChild(QPushButton, "settingsClose")
        assert close is not None
        close.click()
        qapp.processEvents()
        assert window.isVisible() is False
        assert store.load() == {}
    finally:
        window.close()


def test_edited_values_reload_after_relaunch(
    qapp, tmp_path: Path  # noqa: ANN001
) -> None:
    store_path = tmp_path / "settings.json"
    first = SettingsWindow(store=SettingsStore(path=store_path))
    first.show()
    try:
        _fill_valid(first, models_dir=tmp_path)
        ok = first.findChild(QPushButton, "settingsOk")
        assert ok is not None
        ok.click()
        qapp.processEvents()
    finally:
        first.close()

    # A new window over the same store is the next launch.
    second = SettingsWindow(store=SettingsStore(path=store_path))
    second.show()
    try:
        qapp.processEvents()
        assert _field(second, "settingsSttModel").text() == "whisper-small"
        assert _field(second, "settingsSttLanguage").text() == "en-US"
        assert _field(second, "settingsProvidersName").text() == "openai"
        assert _field(second, "settingsProvidersApiKey").text() == "sk-test"
        assert _field(second, "settingsPathsModels").text() == str(tmp_path)
    finally:
        second.close()


def test_open_handler_reloads_saved_values_into_the_fields(
    qapp, tmp_path: Path  # noqa: ANN001
) -> None:
    store = SettingsStore(path=tmp_path / "settings.json")
    window = SettingsWindow(store=store)
    open_settings = make_open_settings_handler(settings=window)
    try:
        open_settings()
        qapp.processEvents()
        _field(window, "settingsSttModel").setText("edited-then-closed")
        window.close()
        qapp.processEvents()
        store.save(
            {
                "stt_model": "from-store",
                "stt_language": "",
                "providers_name": "",
                "providers_api_key": "",
                "paths_sidecar": "",
                "paths_models": "",
            }
        )
        open_settings()
        qapp.processEvents()
        assert _field(window, "settingsSttModel").text() == "from-store"
    finally:
        window.close()
