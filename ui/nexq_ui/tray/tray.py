"""System tray icon and menu: alpha.1 actions, idle vs meeting, clean quit.

Python owns the tray (no Tauri tray returns). Menu items for overlay, mute,
start meeting, and settings are listed here and call optional hooks so T28
and T30 can wire the full actions; only Quit is fully implemented in T27 and
tears down the UI and the SidecarLink cleanly.
"""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

from nexq_ui.facade import FacadeError
from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.tray.icons import icon_for_meeting


class TrayIcon(QObject):
    """QSystemTrayIcon plus the five alpha.1 menu actions.

    Cross-thread state updates go through Signal, matching
    OverlayShell.report_status and TranscriptView.report_segment.
    """

    _meeting_applied = Signal(bool)

    def __init__(
        self,
        *,
        on_toggle_overlay: Callable[[], None] | None = None,
        on_toggle_mute: Callable[[], None] | None = None,
        on_start_meeting: Callable[[], None] | None = None,
        on_open_settings: Callable[[], None] | None = None,
        on_quit: Callable[[], None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._meeting_active = False
        self._on_toggle_overlay = on_toggle_overlay
        self._on_toggle_mute = on_toggle_mute
        self._on_start_meeting = on_start_meeting
        self._on_open_settings = on_open_settings
        self._on_quit = on_quit

        self._tray = QSystemTrayIcon(icon_for_meeting(False), self)
        self._tray.setToolTip(self.tr("NexQ Native"))
        # Python-owned: QMenu cannot take QSystemTrayIcon as a Qt parent.
        self._menu = QMenu()
        self._build_menu()
        self._tray.setContextMenu(self._menu)
        self._meeting_applied.connect(self._apply_meeting_active)

    def menu(self) -> QMenu:
        """The tray context menu (test surface; the OS shows it on click)."""
        return self._menu

    @property
    def meeting_active(self) -> bool:
        """Whether the tray is showing the in-meeting icon."""
        return self._meeting_active

    def icon(self) -> QIcon:
        """The current tray icon (idle or meeting)."""
        return self._tray.icon()

    def set_meeting_active(self, active: bool) -> None:
        """Switch the idle vs meeting icon; safe from any thread."""
        self._meeting_applied.emit(active)

    def set_quit_handler(self, handler: Callable[[], None]) -> None:
        """Replace the Quit hook (used by app wiring and tests)."""
        self._on_quit = handler

    def show(self) -> None:
        """Show the tray icon."""
        self._tray.show()

    def hide(self) -> None:
        """Hide the tray icon (idempotent; used during quit teardown)."""
        self._tray.hide()

    def isVisible(self) -> bool:
        """Whether the tray icon is currently shown."""
        return self._tray.isVisible()

    def _build_menu(self) -> None:
        overlay = self._menu.addAction(self.tr("Show Overlay"))
        overlay.setObjectName("trayOverlay")
        overlay.triggered.connect(self._handle_overlay)

        mute = self._menu.addAction(self.tr("Mute"))
        mute.setObjectName("trayMute")
        mute.triggered.connect(self._handle_mute)

        start = self._menu.addAction(self.tr("Start Meeting"))
        start.setObjectName("trayStartMeeting")
        start.triggered.connect(self._handle_start_meeting)

        settings = self._menu.addAction(self.tr("Settings"))
        settings.setObjectName("traySettings")
        settings.triggered.connect(self._handle_settings)

        self._menu.addSeparator()

        quit_action = self._menu.addAction(self.tr("Quit"))
        quit_action.setObjectName("trayQuit")
        quit_action.triggered.connect(self._handle_quit)

    def _handle_overlay(self) -> None:
        if self._on_toggle_overlay is not None:
            self._on_toggle_overlay()

    def _handle_mute(self) -> None:
        if self._on_toggle_mute is not None:
            self._on_toggle_mute()

    def _handle_start_meeting(self) -> None:
        if self._on_start_meeting is not None:
            self._on_start_meeting()

    def _handle_settings(self) -> None:
        if self._on_open_settings is not None:
            self._on_open_settings()

    def _handle_quit(self) -> None:
        if self._on_quit is not None:
            self._on_quit()

    def _apply_meeting_active(self, active: bool) -> None:
        self._meeting_active = active
        self._tray.setIcon(icon_for_meeting(active))


def sync_meeting_state(tray: TrayIcon, link: SidecarLink, status: str) -> None:
    """Point the tray icon at idle vs meeting from the Facade meeting state.

    Uses ``meeting_status`` on the existing wire (no new event). Safe from the
    link thread: only ``tray.set_meeting_active`` touches Qt, and that is
    signal-marshalled.
    """
    if status != STATUS_CONNECTED:
        return
    client = link.client
    if client is None:
        return
    try:
        result = client.meeting_status()
    except (OSError, ConnectionError, TimeoutError, FacadeError):
        return
    if isinstance(result, dict):
        tray.set_meeting_active(result.get("state") == "active")


def make_quit_handler(
    *,
    app: QApplication,
    overlay: QWidget,
    tray: TrayIcon,
    link: SidecarLink | None,
) -> Callable[[], None]:
    """Build the Quit teardown: close the SidecarLink, hide the tray, exit Qt.

    Safe to call more than once; SidecarLink.close is idempotent and the
    widgets accept repeated hide/close.
    """

    def quit_handler() -> None:
        if link is not None:
            link.close()
        tray.hide()
        overlay.close()
        app.quit()

    return quit_handler