"""Application entry: Qt app with floating overlay, system tray, and Sidecar link."""

from __future__ import annotations

import sys
from typing import Callable, TYPE_CHECKING

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget

    from nexq_ui.overlay.link import SidecarLink
    from nexq_ui.overlay.shell import OverlayShell
    from nexq_ui.sidecar_supervisor import SidecarSupervisor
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
    tray: TrayIcon,
    *,
    overlay: OverlayShell,
    link: SidecarLink | None,
    settings: QWidget | None = None,
    supervisor: SidecarSupervisor | None = None,
) -> None:
    """Wire the tray hooks: overlay visibility, You mute, meeting start (T28),
    open settings (T30), and restart Sidecar (T29).

    Restart Sidecar is wired when a supervisor is present. Settings is wired
    when a settings window is present. Quit is wired separately (it needs the
    app).
    """
    from nexq_ui.settings import make_open_settings_handler
    from nexq_ui.tray import (
        make_restart_sidecar_handler,
        make_start_meeting_handler,
        make_toggle_mute_handler,
        make_toggle_overlay_handler,
    )

    tray.set_toggle_overlay_handler(make_toggle_overlay_handler(overlay=overlay))
    tray.set_toggle_mute_handler(
        make_toggle_mute_handler(tray=tray, overlay=overlay, link=link)
    )
    tray.set_start_meeting_handler(make_start_meeting_handler(tray=tray, link=link))
    tray.set_restart_sidecar_handler(
        make_restart_sidecar_handler(supervisor=supervisor, link=link)
    )
    if settings is not None:
        tray.set_open_settings_handler(make_open_settings_handler(settings=settings))


def _wire_supervisor_status(
    supervisor: SidecarSupervisor, *, overlay: OverlayShell, tray: TrayIcon
) -> None:
    """Show Sidecar death in the overlay and the tray tooltip (T29)."""
    from nexq_ui.sidecar_supervisor import STATUS_EXITED, STATUS_STARTING

    def on_status(status: str) -> None:
        dead = status == STATUS_EXITED
        if dead:
            overlay.report_process_exited()
        elif status == STATUS_STARTING:
            overlay.report_process_running()
        tray.set_sidecar_dead(dead)

    supervisor.on_status(on_status)


def _on_link_connected(launcher: QWidget, link: SidecarLink) -> "Callable[[str], None]":
    """Attach the launcher's Facade client once the link is connected."""

    def apply(status: str) -> None:
        from nexq_ui.overlay.link import STATUS_CONNECTED

        if status == STATUS_CONNECTED and link.client is not None:
            setter = getattr(launcher, "set_link_client", None)
            if setter is not None:
                setter(link.client)

    return apply


def main(argv: list[str] | None = None) -> int:
    """Start the UI. Returns a process exit code.

    The overlay is created without a parent so it outlives a launcher window
    (AC 2). Pass `--port N` to connect to an already-running Sidecar. Without
    `--port`, the Sidecar is spawned and supervised (T29).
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
    from nexq_ui.library import LibraryWindow
    from nexq_ui.launcher import LauncherWindow
    from nexq_ui.settings import SettingsStore, SettingsWindow, make_open_settings_handler
    from nexq_ui.sidecar_supervisor import SidecarSupervisor, default_sidecar_command
    from nexq_ui.tray import (
        TrayIcon,
        make_quit_handler,
        sync_meeting_state,
    )

    overlay = OverlayShell()
    settings = SettingsWindow(store=SettingsStore())
    library = LibraryWindow()
    launcher = LauncherWindow(
        client=None,
        on_open_settings=make_open_settings_handler(settings=settings),
        on_open_library=lambda: library.show(),
    )
    supervisor: SidecarSupervisor | None = None
    link: SidecarLink | None = None
    if port is None:
        command = default_sidecar_command()
        if command is not None:
            supervisor = SidecarSupervisor(command)
            try:
                port = supervisor.start()
            except (OSError, RuntimeError, TimeoutError):
                supervisor = None
                port = None
    if port is not None:
        link = SidecarLink(port)
        overlay.set_link(link)
        link.start()

    tray = TrayIcon()
    wire_tray_actions(
        tray, overlay=overlay, link=link, settings=settings, supervisor=supervisor
    )
    if supervisor is not None:
        _wire_supervisor_status(supervisor, overlay=overlay, tray=tray)
    tray.set_quit_handler(
        make_quit_handler(
            app=app, overlay=overlay, tray=tray, link=link, supervisor=supervisor
        )
    )
    if link is not None:
        link.on_status(lambda status: sync_meeting_state(tray, link, status))
        link.on_status(_on_link_connected(launcher, link))
        sync_meeting_state(tray, link, link.status)
    tray.show()
    overlay.show()
    launcher.show()
    try:
        return app.exec()
    finally:
        if supervisor is not None:
            supervisor.stop()
        if link is not None:
            link.close()
        settings.close()
        library.close()
        launcher.close()
        tray.hide()


if __name__ == "__main__":
    raise SystemExit(main())