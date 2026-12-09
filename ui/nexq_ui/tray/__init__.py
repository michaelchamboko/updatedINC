"""System tray package: icon, menu, and clean quit for the alpha.1 actions."""

from nexq_ui.tray.icons import icon_for_meeting, make_idle_icon, make_meeting_icon
from nexq_ui.tray.tray import TrayIcon, make_quit_handler, sync_meeting_state

__all__ = [
    "TrayIcon",
    "icon_for_meeting",
    "make_idle_icon",
    "make_meeting_icon",
    "make_quit_handler",
    "sync_meeting_state",
]