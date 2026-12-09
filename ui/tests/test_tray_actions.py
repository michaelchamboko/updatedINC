"""T28 tray actions: overlay visibility toggle, You mute, and meeting start.

End to end from the tray menu: the actions call the Facade verbs on the
existing wire (set_mute, start_meeting) and refresh the menu/tray state.
"""

from __future__ import annotations

import queue
import threading

from PySide6.QtGui import QAction

from nexq_ui.app import wire_tray_actions
from nexq_ui.facade import Event, FacadeError
from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.overlay.shell import OverlayShell
from nexq_ui.tray.tray import (
    TrayIcon,
    make_start_meeting_handler,
    make_toggle_mute_handler,
    make_toggle_overlay_handler,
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


# --- toggle overlay shows/hides the Floating overlay ---


def test_toggle_overlay_handler_shows_and_hides_the_overlay(qapp) -> None:  # noqa: ANN001
    overlay = OverlayShell()
    overlay.show()
    try:
        toggle = make_toggle_overlay_handler(overlay=overlay)
        toggle()
        qapp.processEvents()
        assert overlay.isVisible() is False
        toggle()
        qapp.processEvents()
        assert overlay.isVisible() is True
    finally:
        overlay.close()


def test_overlay_menu_action_toggles_overlay_visibility(qapp) -> None:  # noqa: ANN001
    overlay = OverlayShell()
    overlay.show()
    tray = TrayIcon()
    tray.set_toggle_overlay_handler(make_toggle_overlay_handler(overlay=overlay))
    try:
        _action_by_name(tray, "trayOverlay").trigger()
        qapp.processEvents()
        assert overlay.isVisible() is False
        _action_by_name(tray, "trayOverlay").trigger()
        qapp.processEvents()
        assert overlay.isVisible() is True
    finally:
        overlay.close()
        tray.hide()


# --- mute You: Facade verb + menu check state ---


def test_mute_menu_item_is_checkable_and_tracks_set_you_muted(qapp) -> None:  # noqa: ANN001
    tray = TrayIcon()
    try:
        mute = _action_by_name(tray, "trayMute")
        assert mute.isCheckable() is True
        assert mute.isChecked() is False
        tray.set_you_muted(True)
        qapp.processEvents()
        assert mute.isChecked() is True
        tray.set_you_muted(False)
        qapp.processEvents()
        assert mute.isChecked() is False
    finally:
        tray.hide()


def test_toggle_mute_handler_calls_the_verb_and_updates_menu_and_overlay(
    qapp, fake_sidecar: FakeSidecar  # noqa: ANN001
) -> None:
    link = SidecarLink(fake_sidecar.port)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        overlay = OverlayShell()
        overlay.set_link(link)
        tray = TrayIcon()
        tray.set_toggle_mute_handler(
            make_toggle_mute_handler(tray=tray, overlay=overlay, link=link)
        )
        try:
            client = link.client
            assert client is not None
            client.start_meeting()
            assert fake_sidecar.push_you_segment("You line", 1, is_final=True)
            assert fake_sidecar.push_them_segment("Them line", 2, is_final=True)
            qapp.processEvents()

            mute = _action_by_name(tray, "trayMute")
            mute.trigger()
            qapp.processEvents()
            assert client.is_muted("you") is True
            assert client.is_muted("them") is False
            assert mute.isChecked() is True
            lines = overlay.transcript.lines()
            assert {line.speaker: line.muted for line in lines} == {
                "You": True,
                "Them": False,
            }

            mute.trigger()
            qapp.processEvents()
            assert client.is_muted("you") is False
            assert mute.isChecked() is False
            assert all(line.muted is False for line in overlay.transcript.lines())
        finally:
            tray.hide()
    finally:
        link.close()


def test_toggle_mute_handler_without_a_link_is_a_noop(qapp) -> None:  # noqa: ANN001
    overlay = OverlayShell()
    tray = TrayIcon()
    tray.set_toggle_mute_handler(
        make_toggle_mute_handler(tray=tray, overlay=overlay, link=None)
    )
    try:
        mute = _action_by_name(tray, "trayMute")
        mute.trigger()
        qapp.processEvents()
        assert mute.isChecked() is False
    finally:
        overlay.close()
        tray.hide()


def test_toggle_mute_handler_restores_the_menu_when_the_verb_fails(
    qapp, fake_sidecar: FakeSidecar, monkeypatch  # noqa: ANN001
) -> None:
    """A checkable action toggles itself first; a failed verb must not drift the menu."""
    link = SidecarLink(fake_sidecar.port)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        overlay = OverlayShell()
        overlay.set_link(link)
        tray = TrayIcon()
        tray.set_toggle_mute_handler(
            make_toggle_mute_handler(tray=tray, overlay=overlay, link=link)
        )
        try:
            client = link.client
            assert client is not None

            def boom(side: str, muted: bool) -> None:
                raise FacadeError("sidecar_error", "set_mute failed")

            monkeypatch.setattr(client, "set_mute", boom)
            mute = _action_by_name(tray, "trayMute")
            mute.trigger()
            qapp.processEvents()
            assert mute.isChecked() is False
        finally:
            tray.hide()
    finally:
        link.close()


# --- start meeting: begins capture and flips tray state ---


def test_start_meeting_handler_begins_capture_and_flips_the_tray(
    qapp, fake_sidecar: FakeSidecar  # noqa: ANN001
) -> None:
    link = SidecarLink(fake_sidecar.port)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        tray = TrayIcon()
        tray.set_start_meeting_handler(make_start_meeting_handler(tray=tray, link=link))
        try:
            client = link.client
            assert client is not None
            events: queue.Queue[Event] = queue.Queue()
            client.on_event(events.put)

            _action_by_name(tray, "trayStartMeeting").trigger()
            qapp.processEvents()

            assert tray.meeting_active is True
            assert client.meeting_status()["state"] == "active"
            seen = []
            while not events.empty():
                seen.append(events.get_nowait().event)
            assert "audio_capture_status" in seen
        finally:
            tray.hide()
    finally:
        link.close()


def test_start_meeting_handler_without_a_link_is_a_noop(qapp) -> None:  # noqa: ANN001
    tray = TrayIcon()
    tray.set_start_meeting_handler(make_start_meeting_handler(tray=tray, link=None))
    try:
        _action_by_name(tray, "trayStartMeeting").trigger()
        qapp.processEvents()
        assert tray.meeting_active is False
    finally:
        tray.hide()


# --- app wiring: the menu drives the real handlers end to end ---


def test_wire_tray_actions_drives_overlay_mute_and_meeting_from_the_menu(
    qapp, fake_sidecar: FakeSidecar  # noqa: ANN001
) -> None:
    link = SidecarLink(fake_sidecar.port)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        overlay = OverlayShell()
        overlay.set_link(link)
        overlay.show()
        tray = TrayIcon()
        wire_tray_actions(tray, overlay=overlay, link=link)
        try:
            _action_by_name(tray, "trayOverlay").trigger()
            qapp.processEvents()
            assert overlay.isVisible() is False

            mute = _action_by_name(tray, "trayMute")
            mute.trigger()
            qapp.processEvents()
            client = link.client
            assert client is not None
            assert client.is_muted("you") is True
            assert mute.isChecked() is True

            _action_by_name(tray, "trayStartMeeting").trigger()
            qapp.processEvents()
            assert tray.meeting_active is True
            assert client.meeting_status()["state"] == "active"
        finally:
            tray.hide()
    finally:
        link.close()
        overlay.close()
