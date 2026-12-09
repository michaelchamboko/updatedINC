"""System tray icon and menu: alpha.1 actions, idle vs meeting, clean quit.

Python owns the tray (no Tauri tray returns). Menu items for overlay, mute,
start meeting, and settings call optional hooks. Quit (T27) tears down the UI
and the SidecarLink; the overlay, mute, and meeting hooks (T28) come from the
handler factories below and are wired in app.py. Settings (T30) opens the
stub settings window via a factory in nexq_ui.settings.
Restart Sidecar (T29) respawns a supervised Sidecar and re-handshakes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

from nexq_ui.facade import FacadeError
from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.overlay.shell import OverlayShell
from nexq_ui.tray.icons import icon_for_meeting

if TYPE_CHECKING:
    from nexq_ui.sidecar_supervisor import SidecarSupervisor


class TrayIcon(QObject):
    """QSystemTrayIcon plus the alpha.1 menu actions and Restart Sidecar.

    Cross-thread state updates go through Signal, matching
    OverlayShell.report_status and TranscriptView.report_segment.
    """

    _meeting_applied = Signal(bool)
    _muted_applied = Signal(bool)
    _sidecar_dead_applied = Signal(bool)

    def __init__(
        self,
        *,
        on_toggle_overlay: Callable[[], None] | None = None,
        on_toggle_mute: Callable[[], None] | None = None,
        on_start_meeting: Callable[[], None] | None = None,
        on_restart_sidecar: Callable[[], None] | None = None,
        on_open_settings: Callable[[], None] | None = None,
        on_quit: Callable[[], None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._meeting_active = False
        self._on_toggle_overlay = on_toggle_overlay
        self._on_toggle_mute = on_toggle_mute
        self._on_start_meeting = on_start_meeting
        self._on_restart_sidecar = on_restart_sidecar
        self._on_open_settings = on_open_settings
        self._on_quit = on_quit

        self._tray = QSystemTrayIcon(icon_for_meeting(False), self)
        self._tray.setToolTip(self.tr("NexQ Native"))
        # Python-owned: QMenu cannot take QSystemTrayIcon as a Qt parent.
        self._menu = QMenu()
        self._mute_action: QAction | None = None
        self._build_menu()
        self._tray.setContextMenu(self._menu)
        self._meeting_applied.connect(self._apply_meeting_active)
        self._muted_applied.connect(self._apply_you_muted)
        self._sidecar_dead_applied.connect(self._apply_sidecar_dead)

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

    def toolTip(self) -> str:
        """The current tray tooltip (test surface; reflects Sidecar death)."""
        return self._tray.toolTip()

    def set_meeting_active(self, active: bool) -> None:
        """Switch the idle vs meeting icon; safe from any thread."""
        self._meeting_applied.emit(active)

    def set_you_muted(self, muted: bool) -> None:
        """Check or uncheck the Mute action; safe from any thread.

        Mute state comes from the ``set_mute`` verb response via
        ``FacadeClient.is_muted``; there is no mute event on the wire.
        """
        self._muted_applied.emit(muted)

    def set_sidecar_dead(self, dead: bool) -> None:
        """Flag a dead Sidecar in the tooltip; safe from any thread."""
        self._sidecar_dead_applied.emit(dead)

    def set_quit_handler(self, handler: Callable[[], None]) -> None:
        """Replace the Quit hook (used by app wiring and tests)."""
        self._on_quit = handler

    def set_toggle_overlay_handler(self, handler: Callable[[], None]) -> None:
        """Replace the toggle-overlay hook (used by app wiring and tests)."""
        self._on_toggle_overlay = handler

    def set_toggle_mute_handler(self, handler: Callable[[], None]) -> None:
        """Replace the toggle-mute hook (used by app wiring and tests)."""
        self._on_toggle_mute = handler

    def set_start_meeting_handler(self, handler: Callable[[], None]) -> None:
        """Replace the start-meeting hook (used by app wiring and tests)."""
        self._on_start_meeting = handler

    def set_restart_sidecar_handler(self, handler: Callable[[], None]) -> None:
        """Replace the restart-sidecar hook (used by app wiring and tests)."""
        self._on_restart_sidecar = handler

    def set_open_settings_handler(self, handler: Callable[[], None]) -> None:
        """Replace the open-settings hook (used by app wiring and tests)."""
        self._on_open_settings = handler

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
        mute.setCheckable(True)
        mute.triggered.connect(self._handle_mute)
        self._mute_action = mute

        start = self._menu.addAction(self.tr("Start Meeting"))
        start.setObjectName("trayStartMeeting")
        start.triggered.connect(self._handle_start_meeting)

        restart = self._menu.addAction(self.tr("Restart Sidecar"))
        restart.setObjectName("trayRestartSidecar")
        restart.triggered.connect(self._handle_restart_sidecar)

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

    def _handle_restart_sidecar(self) -> None:
        if self._on_restart_sidecar is not None:
            self._on_restart_sidecar()

    def _handle_settings(self) -> None:
        if self._on_open_settings is not None:
            self._on_open_settings()

    def _handle_quit(self) -> None:
        if self._on_quit is not None:
            self._on_quit()

    def _apply_meeting_active(self, active: bool) -> None:
        self._meeting_active = active
        self._tray.setIcon(icon_for_meeting(active))

    def _apply_you_muted(self, muted: bool) -> None:
        if self._mute_action is not None:
            self._mute_action.setChecked(muted)

    def _apply_sidecar_dead(self, dead: bool) -> None:
        if dead:
            self._tray.setToolTip(self.tr("NexQ Native - Sidecar exited"))
        else:
            self._tray.setToolTip(self.tr("NexQ Native"))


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


def make_toggle_overlay_handler(*, overlay: QWidget) -> Callable[[], None]:
    """Build the toggle-overlay hook: show or hide the Floating overlay (T28)."""

    def toggle_overlay() -> None:
        overlay.setVisible(not overlay.isVisible())

    return toggle_overlay


def make_toggle_mute_handler(
    *, tray: TrayIcon, overlay: OverlayShell, link: SidecarLink | None
) -> Callable[[], None]:
    """Build the toggle-mute hook: mute You via the Facade verb (T28).

    Tracks the verb response via ``FacadeClient.is_muted`` (no mute event on
    the wire), then refreshes the menu check state and dims the overlay lines.
    The menu is re-checked from the tracked state every call because a
    checkable action toggles itself before the hook runs.
    """

    def toggle_mute() -> None:
        client = link.client if link is not None else None
        if client is None:
            tray.set_you_muted(False)
            overlay.transcript.set_side_muted("you", False)
            return
        try:
            client.set_mute("you", not client.is_muted("you"))
        except (OSError, ConnectionError, TimeoutError, FacadeError):
            pass
        muted = client.is_muted("you")
        tray.set_you_muted(muted)
        overlay.transcript.set_side_muted("you", muted)

    return toggle_mute


def make_start_meeting_handler(
    *, tray: TrayIcon, link: SidecarLink | None
) -> Callable[[], None]:
    """Build the start-meeting hook: begin capture and flip the tray (T28).

    ``start_meeting`` on the wire starts capture (readiness events follow on
    the same connection); a successful start flips the tray to meeting state.
    """

    def start_meeting() -> None:
        client = link.client if link is not None else None
        if client is None:
            return
        try:
            client.start_meeting()
        except (OSError, ConnectionError, TimeoutError, FacadeError):
            return
        tray.set_meeting_active(True)

    return start_meeting


def make_restart_sidecar_handler(
    *, supervisor: SidecarSupervisor | None, link: SidecarLink | None
) -> Callable[[], None]:
    """Build the restart-sidecar hook: respawn and re-handshake (T29).

    `SidecarSupervisor.restart` returns the new Facade port; the link retargets
    and its reconnect loop handshakes on the fresh connection. A missing
    supervisor (external `--port` mode) makes this a no-op.
    """

    def restart_sidecar() -> None:
        if supervisor is None:
            return
        try:
            port = supervisor.restart()
        except (OSError, RuntimeError, TimeoutError):
            return
        if link is not None:
            link.retarget(port)

    return restart_sidecar


def make_quit_handler(
    *,
    app: QApplication,
    overlay: QWidget,
    tray: TrayIcon,
    link: SidecarLink | None,
    supervisor: SidecarSupervisor | None = None,
) -> Callable[[], None]:
    """Build the Quit teardown: stop the Sidecar child, close the SidecarLink,
    hide the tray, exit Qt.

    Safe to call more than once; SidecarSupervisor.stop and SidecarLink.close
    are idempotent and the widgets accept repeated hide/close.
    """

    def quit_handler() -> None:
        if supervisor is not None:
            supervisor.stop()
        if link is not None:
            link.close()
        tray.hide()
        overlay.close()
        app.quit()

    return quit_handler