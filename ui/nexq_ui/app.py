"""Application entry: Qt app with floating overlay, system tray, and Sidecar link."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nexq_ui.overlay.link import SidecarLink
    from nexq_ui.overlay.shell import OverlayShell
    from nexq_ui.tray import TrayIcon


def _parse_port(args: list[str]) -> int | None:
    """Read `--port N` from args; None when absent."""
    for i, arg in enumerate(args):
        if arg == "--port" and i + 1 < len(args):
            try:
                return int(args[i + 1])
            except ValueError:
                return None
    return None


def wire_tray_actions(
    tray: TrayIcon, *, overlay: OverlayShell, link: SidecarLink | None
) -> None:
    """Wire the T28 tray hooks: overlay visibility, You mute, and meeting start.

    Settings stays a T30 seam. Quit is wired separately (it needs the app).
    """
    from nexq_ui.tray import (
        make_start_meeting_handler,
        make_toggle_mute_handler,
        make_toggle_overlay_handler,
    )

    tray.set_toggle_overlay_handler(make_toggle_overlay_handler(overlay=overlay))
    tray.set_toggle_mute_handler(
        make_toggle_mute_handler(tray=tray, overlay=overlay, link=link)
    )
    tray.set_start_meeting_handler(make_start_meeting_handler(tray=tray, link=link))


def main(argv: list[str] | None = None) -> int:
    """Start the UI. Returns a process exit code.

    The overlay is created without a parent so it outlives a launcher window
    (AC 2). Pass `--port N` to connect to a Sidecar on that Facade port.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    port = _parse_port(args)
    # Import Qt here so `python -c "import nexq_ui.app"` stays light until run.
    from PySide6.QtWidgets import QApplication

    app = QApplication([sys.argv[0], *args])
    app.setApplicationName("NexQ Native")
    app.setOrganizationName("NexQ Native")

    from nexq_ui.overlay.link import SidecarLink
    from nexq_ui.overlay.shell import OverlayShell
    from nexq_ui.tray import TrayIcon, make_quit_handler, sync_meeting_state

    overlay = OverlayShell()
    link = SidecarLink(port) if port is not None else None
    if link is not None:
        overlay.set_link(link)
        link.start()

    tray = TrayIcon()
    wire_tray_actions(tray, overlay=overlay, link=link)
    tray.set_quit_handler(
        make_quit_handler(app=app, overlay=overlay, tray=tray, link=link)
    )
    if link is not None:
        link.on_status(lambda status: sync_meeting_state(tray, link, status))
        sync_meeting_state(tray, link, link.status)
    tray.show()
    overlay.show()
    try:
        return app.exec()
    finally:
        if link is not None:
            link.close()
        tray.hide()


if __name__ == "__main__":
    raise SystemExit(main())