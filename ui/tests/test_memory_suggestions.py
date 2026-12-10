"""Workspace memory suggestions: appear after a meeting, confirm-to-save, dismiss persists nothing.

The fake Sidecar stands in for the Rust Sidecar (there is no real one in pytest).
Each test drives the Facade client and the memory widget the same way the app does.
"""

from __future__ import annotations

from PySide6.QtWidgets import QPushButton

from nexq_ui.facade import FacadeClient
from nexq_ui.memory import MemorySuggestions
from tests.fake_sidecar import FakeSidecar

WORKSPACE = "general"
MEETING = "m1"


def _suggested(item_id: str, title: str, text: str, kind: str = "fact") -> dict:
    return {
        "id": item_id,
        "kind": kind,
        "title": title,
        "text": text,
        "source_meeting": MEETING,
        "source_ms": 60_000,
        "status": "suggested",
    }


def _client(fake_sidecar: FakeSidecar) -> FacadeClient:
    client = FacadeClient(fake_sidecar.port)
    client.connect()
    client.handshake()
    return client


def test_suggestions_appear_after_a_meeting(qapp, fake_sidecar: FakeSidecar) -> None:
    fake_sidecar.set_suggestions(WORKSPACE, [_suggested("mem-1", "Acme renewal", "Renew at 1,200 per seat.")])
    client = _client(fake_sidecar)
    try:
        memory = MemorySuggestions(client, WORKSPACE)
        memory.set_meeting(MEETING)
        memory.load()

        assert memory._table.rowCount() == 1
        assert memory.findChild(QPushButton, "memorySave") is not None
        assert memory.findChild(QPushButton, "memoryDismiss") is not None
    finally:
        client.close()


def test_save_confirms_writes_to_memory(qapp, fake_sidecar: FakeSidecar) -> None:
    fake_sidecar.set_suggestions(WORKSPACE, [_suggested("mem-1", "Acme renewal", "Renew at 1,200 per seat.")])
    client = _client(fake_sidecar)
    try:
        memory = MemorySuggestions(client, WORKSPACE)
        memory.load()

        save_btn = memory.findChild(QPushButton, "memorySave")
        assert save_btn is not None
        save_btn.click()

        # Confirm writes to Workspace Memory: the item is now saved.
        saved = [it for it in fake_sidecar.saved_items(WORKSPACE) if it["id"] == "mem-1"]
        assert len(saved) == 1
        assert saved[0]["status"] == "saved"
        # And it is no longer listed as a suggestion.
        assert memory._table.rowCount() == 0

        resolves = fake_sidecar.resolves
        assert len(resolves) == 1
        assert resolves[0]["action"] == "save"
        assert resolves[0]["id"] == "mem-1"
    finally:
        client.close()


def test_dismiss_persists_nothing(qapp, fake_sidecar: FakeSidecar) -> None:
    fake_sidecar.set_suggestions(WORKSPACE, [_suggested("mem-1", "Acme renewal", "Renew at 1,200 per seat.")])
    client = _client(fake_sidecar)
    try:
        memory = MemorySuggestions(client, WORKSPACE)
        memory.load()

        dismiss_btn = memory.findChild(QPushButton, "memoryDismiss")
        assert dismiss_btn is not None
        dismiss_btn.click()

        # Dismiss does not persist anything: nothing is saved.
        assert fake_sidecar.saved_items(WORKSPACE) == []
        # And the suggestion is no longer listed.
        assert memory._table.rowCount() == 0

        resolves = fake_sidecar.resolves
        assert len(resolves) == 1
        assert resolves[0]["action"] == "dismiss"
        assert resolves[0]["id"] == "mem-1"
    finally:
        client.close()


def test_suggest_memory_sends_workspace_and_meeting(qapp, fake_sidecar: FakeSidecar) -> None:
    client = _client(fake_sidecar)
    try:
        memory = MemorySuggestions(client, WORKSPACE)
        memory.set_meeting(MEETING)
        memory._on_suggest_clicked()

        assert fake_sidecar.suggests == [
            {"workspace_id": WORKSPACE, "meeting_id": MEETING, "confirm_private": False}
        ]
    finally:
        client.close()


def test_saving_a_memory_records_its_transcript_source_pointer(qapp, fake_sidecar: FakeSidecar) -> None:
    fake_sidecar.set_suggestions(WORKSPACE, [_suggested("mem-1", "Acme renewal", "Renew at 1,200 per seat.")])
    client = _client(fake_sidecar)
    try:
        memory = MemorySuggestions(client, WORKSPACE)
        memory.load()

        save_btn = memory.findChild(QPushButton, "memorySave")
        assert save_btn is not None
        save_btn.click()

        saved = fake_sidecar.saved_items(WORKSPACE)
        assert len(saved) == 1
        assert saved[0]["id"] == "mem-1"
        assert saved[0]["status"] == "saved"
        # The source pointer (the transcript moment) is recorded on the saved item.
        assert saved[0]["source_meeting"] == MEETING
        assert saved[0]["source_ms"] == 60_000
    finally:
        client.close()


def test_clicking_the_source_emits_the_transcript_link(qapp, fake_sidecar: FakeSidecar) -> None:
    fake_sidecar.set_suggestions(WORKSPACE, [_suggested("mem-1", "Acme renewal", "Renew at 1,200 per seat.")])
    client = _client(fake_sidecar)
    try:
        memory = MemorySuggestions(client, WORKSPACE)
        memory.load()
        assert memory._table.rowCount() == 1

        emitted: list[tuple[str, int]] = []
        memory.source_link_clicked.connect(lambda meeting, ms: emitted.append((meeting, ms)))

        # Click the Source column of the only row: the UI offers to open that transcript moment.
        memory._table.cellClicked.emit(0, 3)

        assert emitted == [(MEETING, 60_000)]
    finally:
        client.close()


def test_clicking_a_source_without_moment_emits_nothing(qapp, fake_sidecar: FakeSidecar) -> None:
    fake_sidecar.set_suggestions(
        WORKSPACE,
        [{**_suggested("mem-1", "Acme renewal", "Renew at 1,200 per seat."), "source_ms": None}],
    )
    client = _client(fake_sidecar)
    try:
        memory = MemorySuggestions(client, WORKSPACE)
        memory.load()
        assert memory._table.rowCount() == 1

        emitted: list[tuple[str, int]] = []
        memory.source_link_clicked.connect(lambda meeting, ms: emitted.append((meeting, ms)))

        memory._table.cellClicked.emit(0, 3)

        assert emitted == []
    finally:
        client.close()


def test_a_broken_transcript_source_is_reported_not_ignored(qapp, fake_sidecar: FakeSidecar) -> None:
    fake_sidecar.set_suggestions(
        WORKSPACE,
        [{**_suggested("mem-1", "Acme renewal", "Renew at 1,200 per seat."), "unsupported": True}],
    )
    client = _client(fake_sidecar)
    try:
        memory = MemorySuggestions(client, WORKSPACE)
        memory.load()
        assert memory._table.rowCount() == 1

        source = memory._table.item(0, 3)
        assert source is not None
        assert source.text() == MEETING
        # The broken link is reported on the source cell, not silently ignored.
        assert source.toolTip() == "Source not found in transcript"
    finally:
        client.close()
