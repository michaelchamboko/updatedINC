"""Application entry: builds the Qt app and shows the floating overlay shell."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    """Start the UI. Returns a process exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    # Import Qt here so `python -c "import nexq_ui.app"` stays light until run.
    from PySide6.QtWidgets import QApplication

    app = QApplication([sys.argv[0], *args])
    app.setApplicationName("NexQ Native")
    app.setOrganizationName("NexQ Native")

    from nexq_ui.overlay.shell import OverlayShell

    overlay = OverlayShell()
    overlay.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
