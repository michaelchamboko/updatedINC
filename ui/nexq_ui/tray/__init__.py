"""System tray package: icon, menu, and clean quit for the alpha.1 actions."""

from nexq_ui.tray.icons import icon_for_meeting, make_idle_icon, make_meeting_icon
from nexq_ui.tray.tray import (
    TrayIcon,
    make_quit_handler,
    make_restart_sidecar_handler,
    make_start_meeting_handler,
    make_toggle_mute_handler,
    make_toggle_overlay_handler,
    sync_meeting_state,
)

__all__ = [
    "TrayIcon",
    "icon_for_meeting",
    "make_idle_icon",
    "make_meeting_icon",
    "make_quit_handler",
    "make_restart_sidecar_handler",
    "make_start_meeting_handler",
    "make_toggle_mute_handler",
    "make_toggle_overlay_handler",
    "sync_meeting_state",
]