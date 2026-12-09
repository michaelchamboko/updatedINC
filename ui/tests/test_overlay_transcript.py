"""Overlay live transcript: You/Them lines, append, mute, thread-safe marshal."""

from __future__ import annotations

import queue
import threading

from nexq_ui.facade import FacadeClient, Event, TranscriptSegment
from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.overlay.shell import OverlayShell
from nexq_ui.overlay.transcript import (
    THEM_ACCENT,
    YOU_ACCENT,
    TranscriptView,
)
from tests.fake_sidecar import FakeSidecar


def _segment(
    segment_id: str,
    speaker: str,
    text: str,
    *,
    is_final: bool = True,
    timestamp_ms: int = 0,
) -> TranscriptSegment:
    return TranscriptSegment(
        id=segment_id,
        text=text,
        speaker=speaker,
        timestamp_ms=timestamp_ms,
        is_final=is_final,
        confidence=1.0,
    )


def _wait_status(link: SidecarLink, expected: str, timeout: float = 2.0) -> None:
    seen = threading.Event()
    if link.status == expected:
        return

    def watch(status: str) -> None:
        if status == expected:
            seen.set()

    unsubscribe = link.on_status(watch)
    try:
        if link.status != expected:
            assert seen.wait(timeout), f"link never reported {expected!r}, got {link.status!r}"
    finally:
        unsubscribe()


def _segment_of(event: Event) -> TranscriptSegment:
    assert isinstance(event.payload, dict)
    return TranscriptSegment.from_payload(event.payload)


# --- visual distinction (AC 1) ---


def test_you_and_them_lines_are_visually_distinct(qapp) -> None:  # noqa: ANN001
    view = TranscriptView()
    view.report_segment(_segment("a", "You", "Can you hear me?"))
    view.report_segment(_segment("b", "Them", "Yes, loud and clear."))
    qapp.processEvents()

    you, them = view.lines()
    assert you.speaker == "You"
    assert them.speaker == "Them"
    assert you.accent == YOU_ACCENT
    assert them.accent == THEM_ACCENT
    assert you.accent != them.accent


def test_partials_are_styled_different_from_finals(qapp) -> None:  # noqa: ANN001
    view = TranscriptView()
    view.report_segment(_segment("a", "You", "working on it", is_final=False))
    qapp.processEvents()
    partial = view.lines()[0]
    assert partial.is_final is False
    assert partial.accent == YOU_ACCENT

    view.report_segment(_segment("a", "You", "Working on it now.", is_final=True))
    qapp.processEvents()
    final = view.lines()[0]
    assert final.is_final is True
    assert final.accent == YOU_ACCENT


# --- append and partial update-in-place (AC 2 surface) ---


def test_new_final_segments_append(qapp) -> None:  # noqa: ANN001
    view = TranscriptView()
    view.report_segment(_segment("a", "You", "First"))
    view.report_segment(_segment("b", "Them", "Second"))
    view.report_segment(_segment("c", "You", "Third"))
    qapp.processEvents()
    assert [line.text for line in view.lines()] == ["First", "Second", "Third"]


def test_partials_update_in_place_by_segment_id(qapp) -> None:  # noqa: ANN001
    view = TranscriptView()
    view.report_segment(_segment("a", "You", "Hel", is_final=False))
    view.report_segment(_segment("a", "You", "Hello", is_final=False))
    view.report_segment(_segment("a", "You", "Hello there.", is_final=True))
    qapp.processEvents()
    lines = view.lines()
    assert len(lines) == 1, "partials must update the same row, not append"
    assert lines[0].text == "Hello there."
    assert lines[0].is_final is True


# --- non-blocking marshal (AC 2) ---


def test_report_segment_from_a_reader_thread_reaches_the_model_via_signal(
    qapp,
) -> None:  # noqa: ANN001
    """Reader thread only emits the signal; widgets update on the Qt thread."""
    view = TranscriptView()
    done = threading.Event()

    def reader_thread() -> None:
        view.report_segment(_segment("a", "Them", "From the reader thread"))
        done.set()

    thread = threading.Thread(target=reader_thread, name="facade-reader", daemon=True)
    thread.start()
    assert done.wait(2), "report_segment must return without waiting on the UI"
    thread.join(timeout=2)
    # Queued connection: deliver on the Qt thread (no sleep — processEvents).
    qapp.processEvents()
    assert [line.text for line in view.lines()] == ["From the reader thread"]


def test_sidecar_events_land_in_the_transcript_without_touching_widgets_off_thread(
    qapp, fake_sidecar: FakeSidecar  # noqa: ANN001
) -> None:
    shell = OverlayShell()
    link = SidecarLink(fake_sidecar.port)
    shell.set_link(link)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        client = link.client
        assert client is not None
        client.start_meeting()
        # Subscribe before push so we can wait for reader-thread delivery.
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        assert fake_sidecar.push_you_segment("Hello from Them's sidecar", 10, is_final=True)
        event = events.get(timeout=2)
        assert event.event == "transcript_final"
        assert _segment_of(event).text == "Hello from Them's sidecar"
        qapp.processEvents()
        lines = shell.transcript.lines()
        assert len(lines) == 1
        assert lines[0].speaker == "You"
        assert lines[0].text == "Hello from Them's sidecar"
    finally:
        link.close()


# --- muted side (AC 3) ---


def test_muted_side_is_visibly_muted_and_unmute_restores(qapp) -> None:  # noqa: ANN001
    view = TranscriptView()
    view.report_segment(_segment("a", "You", "Secret plan"))
    view.report_segment(_segment("b", "Them", "Open remark"))
    qapp.processEvents()

    view.set_side_muted("you", True)
    qapp.processEvents()
    you, them = view.lines()
    assert you.muted is True
    assert you.accent != YOU_ACCENT, "muted You must lose its live accent"
    assert them.muted is False
    assert them.accent == THEM_ACCENT

    view.set_side_muted("you", False)
    qapp.processEvents()
    you, them = view.lines()
    assert you.muted is False
    assert you.accent == YOU_ACCENT
    assert them.muted is False


def test_set_mute_on_the_shell_uses_the_verb_response_and_dims_that_side(
    qapp, fake_sidecar: FakeSidecar  # noqa: ANN001
) -> None:
    shell = OverlayShell()
    link = SidecarLink(fake_sidecar.port)
    shell.set_link(link)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        client = link.client
        assert client is not None
        client.start_meeting()
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        assert fake_sidecar.push_you_segment("You line", 1, is_final=True)
        assert fake_sidecar.push_them_segment("Them line", 2, is_final=True)
        for _ in range(2):
            event = events.get(timeout=2)
            assert event.event == "transcript_final"
        qapp.processEvents()

        shell.set_mute("you", True)
        assert client.is_muted("you") is True
        assert client.is_muted("them") is False
        lines = shell.transcript.lines()
        assert {line.speaker: line.muted for line in lines} == {"You": True, "Them": False}

        shell.set_mute("you", False)
        assert client.is_muted("you") is False
        assert all(line.muted is False for line in shell.transcript.lines())
    finally:
        link.close()


def test_client_tracks_set_mute_responses(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        client.handshake()
        assert client.is_muted("you") is False
        assert client.is_muted("them") is False
        assert client.set_mute("you", True) == {"side": "you", "muted": True}
        assert client.is_muted("you") is True
        assert client.is_muted("them") is False
        client.set_mute("them", True)
        assert client.is_muted("them") is True
        client.set_mute("you", False)
        assert client.is_muted("you") is False
        assert client.is_muted("them") is True
