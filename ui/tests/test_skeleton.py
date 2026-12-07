"""Smoke tests for the UI package skeleton."""

from __future__ import annotations


def test_package_imports() -> None:
    import nexq_ui

    assert nexq_ui.__version__


def test_main_is_callable() -> None:
    from nexq_ui import app

    assert callable(app.main)


def test_overlay_shell_constructs_offscreen(qapp) -> None:  # noqa: ANN001
    from nexq_ui.overlay.shell import OverlayShell

    shell = OverlayShell()
    assert shell.windowTitle()
    assert shell.minimumWidth() >= 360
