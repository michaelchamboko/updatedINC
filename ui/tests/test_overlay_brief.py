"""Overlay brief pane: what the Workspace knows about the topic, with start/pause/resume/stop controls."""

from __future__ import annotations

import queue
import threading

from nexq_ui.facade import Event
from nexq_ui.overlay.brief import (
    STATUS_CAPPED,
    STATUS_ERROR,
    STATUS_FINISHED,
    STATUS_OFF,
    STATUS_ON,
    STATUS_PAUSED,
    STATUS_RUNNING,
    STATUS_WAITING,
    BriefView,
)
from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.overlay.shell import OverlayShell
from tests.fake_sidecar import FakeSidecar


def _sheet(now="Acme pricing", takeaway="Acme pays $1,200 per seat", facts=None, hidden=False):
    return {
        "meeting_id": "m1",
        "hidden": hidden,
        "sheet": None if hidden else {
            "now": now,
            "takeaway": takeaway,
            "topic_id": 1,
            "facts": facts or [
                {"text": "Acme pays $1,200 per seat", "source": "Pricing doc"},
                {"text": "Globex pays $900", "source": "Pricing doc"},
            ],
            "earlier": [],
            "generated_at": 1,
        },
        "history": [],
    }


def _state(status=STATUS_OFF, can=None, reason=None):
    return {
        "meeting_id": "m1",
        "status": status,
        "reason": reason,
        "can": can or [],
        "tokens_used": 0,
        "cap": 1000,
    }


def _click(button) -> None:
    button.click()


# --- unit: the pane starts off and shows nothing until a sheet arrives ---


def test_brief_starts_off_with_no_sheet(qapp) -> None:  # noqa: ANN001
    client = object()  # not connected; buttons only fire when a meeting is set
    view = BriefView(client)
    assert view.state().status == STATUS_OFF
    assert view.state().sheet is None
    assert view._start.isEnabled()
    assert not view._pause.isEnabled()
    assert not view._resume.isEnabled()
    assert not view._stop.isEnabled()
    assert "off" in view._status.text().lower()


# --- AC 1: the brief shows what the Workspace already knows about the topic ---


def test_brief_sheet_shows_topic_takeaway_and_facts(qapp) -> None:  # noqa: ANN001
    view = BriefView(object())
    view.report_sheet(_sheet())
    qapp.processEvents()
    state = view.state()
    assert state.sheet is not None
    assert state.sheet.now == "Acme pricing"
    assert state.sheet.takeaway == "Acme pays $1,200 per seat"
    assert [f.text for f in state.sheet.facts] == [
        "Acme pays $1,200 per seat",
        "Globex pays $900",
    ]
    assert "Acme pricing" in view._topic.text()
    assert "Acme pays $1,200 per seat" in view._facts.text()


def test_brief_hidden_sheet_means_looking(qapp) -> None:  # noqa: ANN001
    view = BriefView(object())
    view.report_sheet(_sheet(hidden=True))
    qapp.processEvents()
    assert view.state().sheet is None
    assert "Looking" in view._topic.text()


# --- AC 2: pause stops auto-advance without losing place ---


def test_brief_state_running_enables_pause_and_keeps_sheet(qapp) -> None:  # noqa: ANN001
    view = BriefView(object())
    view.report_sheet(_sheet())
    view.report_state(_state(STATUS_RUNNING, can=["pause"]))
    qapp.processEvents()
    assert view.state().status == STATUS_RUNNING
    assert view._pause.isEnabled()
    assert not view._resume.isEnabled()
    assert view.state().sheet is not None, "the sheet stays in place while paused"


def test_brief_state_paused_enables_resume(qapp) -> None:  # noqa: ANN001
    view = BriefView(object())
    view.report_state(_state(STATUS_PAUSED, can=["resume", "update"]))
    qapp.processEvents()
    assert view.state().status == STATUS_PAUSED
    assert view._resume.isEnabled()
    assert not view._pause.isEnabled()


def test_brief_state_off_disables_stop(qapp) -> None:  # noqa: ANN001
    view = BriefView(object())
    view.report_state(_state(STATUS_OFF, can=["start"]))
    qapp.processEvents()
    assert view.state().status == STATUS_OFF
    assert not view._stop.isEnabled()


# --- AC 3: stop ends brief injection into answers ---


def test_brief_stop_moves_to_off(qapp) -> None:  # noqa: ANN001
    view = BriefView(object())
    view.report_state(_state(STATUS_RUNNING, can=["pause"]))
    view.report_state(_state(STATUS_OFF, can=["start"]))
    qapp.processEvents()
    assert view.state().status == STATUS_OFF
    assert view._start.isEnabled()
    assert not view._stop.isEnabled()


# --- reason surfacing ---


def test_brief_reason_is_shown(qapp) -> None:  # noqa: ANN001
    view = BriefView(object())
    view.report_state(_state(STATUS_ERROR, can=["try_again", "update"], reason="provider failed"))
    qapp.processEvents()
    assert "provider failed" in view._status.text()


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


def test_brief_sheet_renders_through_the_shell(qapp, fake_sidecar: FakeSidecar) -> None:  # noqa: ANN001
    shell = OverlayShell()
    link = SidecarLink(fake_sidecar.port)
    shell.set_link(link)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        client = link.client
        assert client is not None
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        meeting = client.start_meeting(title="Budget review")
        shell.brief.set_meeting(meeting["meeting_id"])
        fake_sidecar.emit("brief_sheet", _sheet())
        _wait_event(events, "brief_sheet")
        qapp.processEvents()
        state = shell.brief.state()
        assert state.sheet is not None
        assert state.sheet.now == "Acme pricing"
        assert "Acme pricing" in shell.brief._topic.text()
    finally:
        link.close()


def test_brief_state_renders_through_the_shell(qapp, fake_sidecar: FakeSidecar) -> None:  # noqa: ANN001
    shell = OverlayShell()
    link = SidecarLink(fake_sidecar.port)
    shell.set_link(link)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        client = link.client
        assert client is not None
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        meeting = client.start_meeting(title="Budget review")
        shell.brief.set_meeting(meeting["meeting_id"])
        fake_sidecar.emit("brief_state", _state(STATUS_PAUSED, can=["resume"]))
        _wait_event(events, "brief_state")
        qapp.processEvents()
        assert shell.brief.state().status == STATUS_PAUSED
        assert shell.brief._resume.isEnabled()
    finally:
        link.close()


def test_brief_start_pause_resume_stop_send_their_verbs(qapp, fake_sidecar: FakeSidecar) -> None:  # noqa: ANN001
    shell = OverlayShell()
    link = SidecarLink(fake_sidecar.port)
    shell.set_link(link)
    link.start()
    try:
        _wait_status(link, STATUS_CONNECTED)
        client = link.client
        assert client is not None
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        meeting = client.start_meeting(title="Budget review")
        mid = meeting["meeting_id"]
        shell.brief.set_meeting(mid)

        # fresh brief: start available, pause/resume/stop not yet
        assert shell.brief._start.isEnabled()
        assert not shell.brief._pause.isEnabled()
        assert not shell.brief._resume.isEnabled()
        assert not shell.brief._stop.isEnabled()

        _click(shell.brief._start)
        assert ("brief_start", mid) in fake_sidecar.brief_calls

        # started: pause becomes available
        fake_sidecar.emit("brief_state", _state(STATUS_RUNNING, can=["pause"]))
        _wait_event(events, "brief_state")
        qapp.processEvents()
        assert shell.brief._pause.isEnabled()
        assert shell.brief.state().status == STATUS_RUNNING

        _click(shell.brief._pause)
        assert ("brief_pause", mid) in fake_sidecar.brief_calls

        # paused: resume available
        fake_sidecar.emit("brief_state", _state(STATUS_PAUSED, can=["resume", "update"]))
        _wait_event(events, "brief_state")
        qapp.processEvents()
        assert shell.brief._resume.isEnabled()
        assert shell.brief.state().status == STATUS_PAUSED

        _click(shell.brief._resume)
        assert ("brief_resume", mid) in fake_sidecar.brief_calls

        # running again: stop available
        fake_sidecar.emit("brief_state", _state(STATUS_RUNNING, can=["pause"]))
        _wait_event(events, "brief_state")
        qapp.processEvents()
        assert shell.brief._stop.isEnabled()

        _click(shell.brief._stop)
        assert ("brief_stop", mid) in fake_sidecar.brief_calls
    finally:
        link.close()
