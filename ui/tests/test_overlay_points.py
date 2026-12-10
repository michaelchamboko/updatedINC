"""Overlay talking points pane: per-workspace notes, scrolled as you speak, ticked off reversibly."""

from __future__ import annotations

import queue
import threading

from nexq_ui.facade import Event, TranscriptSegment
from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.overlay.points import PointsView
from nexq_ui.overlay.shell import OverlayShell
from tests.fake_sidecar import FakeSidecar


def _points(workspace_id="ws1", current=None, points=None):
    return {
        "workspace_id": workspace_id,
        "current": current,
        "points": points or [
            {"id": "p1", "title": "Open with the news", "text": "Open with the news", "ticked": False},
            {"id": "p2", "title": "Revenue is up 12%", "text": "Revenue is up 12%", "ticked": False},
            {"id": "p3", "title": "Ask for the budget", "text": "Ask for the budget", "ticked": True},
        ],
    }


def _segment(speaker="You", text="hello there", is_final=True, segment_id="seg-1"):
    return {
        "segment": {
            "id": segment_id,
            "text": text,
            "speaker": speaker,
            "timestamp_ms": 100,
            "is_final": is_final,
            "confidence": 1.0,
        }
    }


def _titles(state):
    return [point.title for point in state.points]


def _ticked(state):
    return {point.id: point.ticked for point in state.points}


# --- unit: the pane starts empty and shows nothing until a points list arrives ---


def test_points_start_empty(qapp) -> None:  # noqa: ANN001
    view = PointsView(object())
    assert view.state().points == []
    assert view.state().current is None
    assert view.state().meeting_id is None


# --- AC 1: talking points belong to a workspace ---


def test_points_list_shows_workspace_points(qapp) -> None:  # noqa: ANN001
    view = PointsView(object())
    view.report_points(_points())
    qapp.processEvents()
    state = view.state()
    assert state.workspace_id == "ws1"
    assert _titles(state) == ["Open with the news", "Revenue is up 12%", "Ask for the budget"]
    assert _ticked(state) == {"p1": False, "p2": False, "p3": True}
    assert state.current is None


def test_points_list_replaces_the_previous_list(qapp) -> None:  # noqa: ANN001
    view = PointsView(object())
    view.report_points(_points(points=[{"id": "a", "title": "One", "text": "One", "ticked": False}]))
    view.report_points(
        _points(points=[{"id": "b", "title": "Two", "text": "Two", "ticked": True}], current=0)
    )
    qapp.processEvents()
    state = view.state()
    assert _titles(state) == ["Two"]
    assert _ticked(state) == {"b": True}
    assert state.current == 0


# --- AC 2: the list advances as You speak ---


def test_you_segment_advances_to_next_unticked_point(qapp) -> None:  # noqa: ANN001
    view = PointsView(object())
    view.report_points(_points())
    qapp.processEvents()
    assert view.state().current is None

    view.report_segment(TranscriptSegment.from_payload(_segment(segment_id="seg-1")))
    qapp.processEvents()
    assert view.state().current == 0, "first You segment lands on the first unticked point"

    view.report_segment(TranscriptSegment.from_payload(_segment(segment_id="seg-2")))
    qapp.processEvents()
    assert view.state().current == 1, "the next You segment moves past the ticked third point"


def test_their_segment_does_not_advance_the_list(qapp) -> None:  # noqa: ANN001
    view = PointsView(object())
    view.report_points(_points())
    qapp.processEvents()
    view.report_segment(TranscriptSegment.from_payload(_segment(speaker="Them")))
    qapp.processEvents()
    assert view.state().current is None, "only You speaking advances the talking points"


def test_partial_segment_does_not_advance_the_list(qapp) -> None:  # noqa: ANN001
    view = PointsView(object())
    view.report_points(_points())
    qapp.processEvents()
    view.report_segment(TranscriptSegment.from_payload(_segment(is_final=False)))
    qapp.processEvents()
    assert view.state().current is None, "only final You segments advance the talking points"


def test_advance_skips_ticked_points(qapp) -> None:  # noqa: ANN001
    view = PointsView(object())
    view.report_points(
        _points(
            points=[
                {"id": "a", "title": "A", "text": "A", "ticked": True},
                {"id": "b", "title": "B", "text": "B", "ticked": False},
            ]
        )
    )
    qapp.processEvents()
    view.report_segment(TranscriptSegment.from_payload(_segment(segment_id="seg-1")))
    qapp.processEvents()
    assert view.state().current == 1, "advancing skips points already ticked"


# --- AC 3: tick state is visible and reversible ---


def test_point_tick_is_visible_and_reversible(qapp) -> None:  # noqa: ANN001
    view = PointsView(object())
    view.report_points(_points())
    qapp.processEvents()
    assert view.state().points[0].ticked is False

    view.report_point_ticked({"point_id": "p1", "ticked": True})
    qapp.processEvents()
    assert view.state().points[0].ticked is True, "a voice tick shows as ticked"

    view.report_point_ticked({"point_id": "p1", "ticked": False})
    qapp.processEvents()
    assert view.state().points[0].ticked is False, "a tick can be turned off again"


def test_ticking_the_last_point_marks_all_said(qapp) -> None:  # noqa: ANN001
    view = PointsView(object())
    view.report_points(
        _points(points=[{"id": "p1", "title": "Only", "text": "Only", "ticked": False}])
    )
    qapp.processEvents()
    view.report_point_ticked({"point_id": "p1", "ticked": True})
    qapp.processEvents()
    assert all(point.ticked for point in view.state().points)
    assert view.state().current is None, "nothing left to advance to once all is said"


# --- through the shell and FakeSidecar ---


def _wait_event(events: queue.Queue[Event], event: str, timeout: float = 2.0) -> Event:
    while True:
        got = events.get(timeout=timeout)
        if got.event == event:
            return got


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


def test_points_list_renders_through_the_shell(qapp, fake_sidecar: FakeSidecar) -> None:  # noqa: ANN001
    shell = OverlayShell()
    link = SidecarLink(fake_sidecar.port)
    shell.set_link(link)
    link.start()
    _wait_status(link, STATUS_CONNECTED)
    try:
        client = link.client
        assert client is not None
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        meeting = client.start_meeting(title="Budget review")
        shell.points.set_meeting(meeting["meeting_id"])
        fake_sidecar.emit("points_list", _points())
        _wait_event(events, "points_list")
        qapp.processEvents()
        state = shell.points.state()
        assert state.workspace_id == "ws1"
        assert _titles(state) == ["Open with the news", "Revenue is up 12%", "Ask for the budget"]
    finally:
        link.close()


def test_tick_toggle_sends_point_tick_and_is_reversible(qapp, fake_sidecar: FakeSidecar) -> None:  # noqa: ANN001
    shell = OverlayShell()
    link = SidecarLink(fake_sidecar.port)
    shell.set_link(link)
    link.start()
    _wait_status(link, STATUS_CONNECTED)
    try:
        client = link.client
        assert client is not None
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        meeting = client.start_meeting(title="Budget review")
        mid = meeting["meeting_id"]
        shell.points.set_meeting(mid)
        fake_sidecar.emit("points_list", _points())
        _wait_event(events, "points_list")
        qapp.processEvents()

        row = shell.points._rows["p1"]
        assert not row._tick.isChecked()

        row._tick.click()
        assert ("point_tick", "p1", True) in fake_sidecar.point_calls
        assert shell.points.state().points[0].ticked is True

        row._tick.click()
        assert ("point_tick", "p1", False) in fake_sidecar.point_calls
        assert shell.points.state().points[0].ticked is False
    finally:
        link.close()
