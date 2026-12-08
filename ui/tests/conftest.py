"""Shared pytest fixtures for the UI tests."""

from __future__ import annotations

import os

import pytest

# Keep Qt off the real desktop during tests.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def fake_sidecar():
    from tests.fake_sidecar import FakeSidecar

    server = FakeSidecar()
    server.start()
    yield server
    server.stop()
