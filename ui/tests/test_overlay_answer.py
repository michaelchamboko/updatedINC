"""Overlay answer pane: streamed tokens, final replace, error message, cancel."""

from __future__ import annotations

import queue
import threading

from nexq_ui.facade import AnswerEnd, AnswerToken, ErrorBody, Event
from nexq_ui.overlay.answer import (
    STATUS_CANCELLED,
    STATUS_EMPTY,
    STATUS_ERROR,
    STATUS_FINAL,
    STATUS_STREAMING,
    AnswerView,
)
from nexq_ui.overlay.link import STATUS_CONNECTED, SidecarLink
from nexq_ui.overlay.shell import OverlayShell
from tests.fake_sidecar import FakeSidecar


def _token(answer_id: str, text: str) -> AnswerToken:
    return AnswerToken(answer_id=answer_id, token=text)


def _end(
    answer_id: str,
    *,
    text: str | None = None,
    cancelled: bool = False,
    error: ErrorBody | None = None,
    sources: list | None = None,
) -> AnswerEnd:
    return AnswerEnd(
        answer_id=answer_id,
        cancelled=cancelled,
        text=text,
        error=error,
        sources=sources or [],
    )


def _wait_status(link: SidecarLink, expected: str, timeout: float = 2.0) -> None:
    """Block until the link reports `expected` (existing event-wait style)."""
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


def _wait_answer_end(events: queue.Queue[Event]) -> AnswerEnd:
    """Block until an answer_end event arrives (Queue.get style, no sleeps)."""
    while True:
        event = events.get(timeout=2.0)
        if event.event == "answer_end":
            assert isinstance(event.payload, dict)
            return AnswerEnd.from_value(event.payload)


# --- AC 1: token stream renders incrementally ---


def test_tokens_render_incrementally(qapp) -> None:  # noqa: ANN001
    view = AnswerView()
    assert view.state().status == STATUS_EMPTY

    view.report_token(_token("ans-1", "The budget"))
    qapp.processEvents()
    state = view.state()
    assert state.answer_id == "ans-1"
    assert state.text == "The budget"
    assert state.status == STATUS_STREAMING

    view.report_token(_token("ans-1", "was agreed"))
    qapp.processEvents()
    state = view.state()
    assert state.text == "The budget was agreed"
    assert state.status == STATUS_STREAMING


def test_report_token_from_a_reader_thread_reaches_the_pane_via_signal(
    qapp,
) -> None:  # noqa: ANN001
    """Reader thread only emits the signal; widgets update on the Qt thread."""
    view = AnswerView()
    done = threading.Event()

    def reader_thread() -> None:
        view.report_token(_token("ans-1", "From the reader thread"))
        done.set()

    thread = threading.Thread(target=reader_thread, name="facade-reader", daemon=True)
    thread.start()
    assert done.wait(2), "report_token must return without waiting on the UI"
    thread.join(timeout=2)
    qapp.processEvents()
    assert view.state().text == "From the reader thread"


# --- AC 2: final answer replaces the in-progress text ---


def test_final_answer_replaces_the_in_progress_text(qapp) -> None:  # noqa: ANN001
    view = AnswerView()
    view.report_token(_token("ans-1", "The budget"))
    view.report_token(_token("ans-1", "was agreed"))
    qapp.processEvents()
    assert view.state().text == "The budget was agreed"

    view.report_end(_end("ans-1", text="It was agreed to cap the budget."))
    qapp.processEvents()
    state = view.state()
    assert state.text == "It was agreed to cap the budget."
    assert state.status == STATUS_FINAL
    assert state.error is None


def test_end_sources_are_shown_in_the_pane(qapp) -> None:  # noqa: ANN001
    view = AnswerView()
    view.report_end(
        _end(
            "ans-1",
            text="It was agreed to cap the budget.",
            sources=[
                {"kind": "document", "ref_id": "d1", "title": "Pricing", "snippet": "zebracanary pricing plan"},
                {"kind": "transcript", "ref_id": "m1", "title": "Budget call", "snippet": "the budget was agreed"},
            ],
        )
    )
    qapp.processEvents()
    state = view.state()
    assert state.status == STATUS_FINAL
    assert [source["title"] for source in state.sources] == ["Pricing", "Budget call"]
    assert state.sources[0]["snippet"] == "zebracanary pricing plan"
    label = view._sources_label.text()
    assert "Pricing" in label
    assert "Budget call" in label


def test_cancelled_end_clears_the_partial(qapp) -> None:  # noqa: ANN001
    view = AnswerView()
    view.report_token(_token("ans-1", "Half-written"))
    qapp.processEvents()
    assert view.state().text == "Half-written"

    view.report_end(_end("ans-1", cancelled=True))
    qapp.processEvents()
    state = view.state()
    assert state.text == "", "no leftover partial after cancel"
    assert state.status == STATUS_CANCELLED


# --- AC 3: errors show a clear message ---


def test_error_end_shows_a_clear_message(qapp) -> None:  # noqa: ANN001
    view = AnswerView()
    view.report_token(_token("ans-1", "Partial"))
    qapp.processEvents()

    view.report_end(
        _end("ans-1", error=ErrorBody("provider_failed", "stub provider is not configured"))
    )
    qapp.processEvents()
    state = view.state()
    assert state.status == STATUS_ERROR
    assert "stub provider is not configured" in state.text
    assert state.error is not None
    assert state.error.code == "provider_failed"


# --- AC 4: multiple asks follow answer_id ---


def test_new_ask_supersedes_the_in_progress_answer(qapp) -> None:  # noqa: ANN001
    view = AnswerView()
    view.report_token(_token("ans-1", "First"))
    view.report_token(_token("ans-1", "answer"))
    qapp.processEvents()
    assert view.state().answer_id == "ans-1"

    view.report_token(_token("ans-2", "Second"))
    qapp.processEvents()
    state = view.state()
    assert state.answer_id == "ans-2"
    assert state.text == "Second"
    assert state.status == STATUS_STREAMING


def test_late_token_after_the_end_is_ignored(qapp) -> None:  # noqa: ANN001
    view = AnswerView()
    view.report_token(_token("ans-1", "The"))
    view.report_end(_end("ans-1", text="The final answer."))
    qapp.processEvents()

    view.report_token(_token("ans-1", "stray"))
    qapp.processEvents()
    state = view.state()
    assert state.text == "The final answer."
    assert state.status == STATUS_FINAL


# --- through the shell and FakeSidecar ---


def test_answer_stream_renders_through_the_shell(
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
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        result = client.ask("What was agreed?", workspace_id="w1")
        answer_id = result["answer_id"]

        fake_sidecar.emit("answer_token", {"answer_id": answer_id, "token": "The budget"})
        assert events.get(timeout=2).event == "answer_token"
        qapp.processEvents()
        assert shell.answer.state().text == "The budget"
        assert shell.answer.state().status == STATUS_STREAMING

        fake_sidecar.emit("answer_token", {"answer_id": answer_id, "token": "was agreed"})
        assert events.get(timeout=2).event == "answer_token"
        qapp.processEvents()
        assert shell.answer.state().text == "The budget was agreed"

        fake_sidecar.emit(
            "answer_end",
            {
                "answer_id": answer_id,
                "cancelled": False,
                "error": None,
                "text": "It was agreed to cap the budget.",
            },
        )
        end = _wait_answer_end(events)
        qapp.processEvents()
        assert end.text == "It was agreed to cap the budget."
        assert shell.answer.state().text == "It was agreed to cap the budget."
        assert shell.answer.state().status == STATUS_FINAL
    finally:
        link.close()


def test_stream_answer_sends_tokens_then_final_text(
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
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        result = client.ask("What was agreed?", workspace_id="w1")
        answer_id = result["answer_id"]
        assert fake_sidecar.stream_answer(answer_id)
        end = _wait_answer_end(events)
        qapp.processEvents()
        state = shell.answer.state()
        assert state.answer_id == answer_id
        assert state.text == end.text, "final answer replaces the in-progress text"
        assert state.status == STATUS_FINAL
    finally:
        link.close()


def test_cancelled_answer_leaves_no_partial_through_the_shell(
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
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        result = client.ask("What was agreed?", workspace_id="w1")
        answer_id = result["answer_id"]
        fake_sidecar.emit("answer_token", {"answer_id": answer_id, "token": "Half-written"})
        assert events.get(timeout=2).event == "answer_token"
        qapp.processEvents()
        assert shell.answer.state().text == "Half-written"

        assert fake_sidecar.cancel_answer(answer_id)
        end = _wait_answer_end(events)
        qapp.processEvents()
        assert end.cancelled is True
        assert shell.answer.state().text == "", "no leftover partial after cancel"
        assert shell.answer.state().status == STATUS_CANCELLED
    finally:
        link.close()


def test_error_end_shows_a_message_without_dropping_the_transcript(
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
        meeting = client.start_meeting()
        events: queue.Queue[Event] = queue.Queue()
        client.on_event(events.put)
        assert fake_sidecar.push_you_segment("Budget line one", 1, is_final=True)
        assert fake_sidecar.push_them_segment("Budget line two", 2, is_final=True)
        for _ in range(2):
            assert events.get(timeout=2).event == "transcript_final"
        qapp.processEvents()
        assert [line.text for line in shell.transcript.lines()] == [
            "Budget line one",
            "Budget line two",
        ]

        result = client.ask("What was agreed?", meeting_id=meeting["meeting_id"])
        answer_id = result["answer_id"]
        fake_sidecar.emit("answer_token", {"answer_id": answer_id, "token": "Partial"})
        assert events.get(timeout=2).event == "answer_token"
        fake_sidecar.emit(
            "answer_end",
            {
                "answer_id": answer_id,
                "cancelled": False,
                "error": {
                    "code": "provider_failed",
                    "message": "stub provider is not configured",
                },
                "text": None,
            },
        )
        end = _wait_answer_end(events)
        qapp.processEvents()
        assert end.error is not None

        state = shell.answer.state()
        assert state.status == STATUS_ERROR
        assert "stub provider is not configured" in state.text
        assert [line.text for line in shell.transcript.lines()] == [
            "Budget line one",
            "Budget line two",
        ], "the transcript stays intact when the answer fails"
    finally:
        link.close()


def test_workspace_answer_shows_its_sources_through_the_shell(
    qapp, fake_sidecar: FakeSidecar
) -> None:
    """A workspace-scoped ask streams an answer whose provenance sources render."""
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
        result = client.ask("What was agreed?", workspace_id="w1")
        answer_id = result["answer_id"]
        assert fake_sidecar.stream_answer(answer_id)
        end = _wait_answer_end(events)
        qapp.processEvents()
        assert end.cancelled is False
        assert end.text == "Stub answer: What was agreed?"
        assert [source["title"] for source in end.sources] == ["Pricing plan"]
        state = shell.answer.state()
        assert state.status == STATUS_FINAL
        assert [source["title"] for source in state.sources] == ["Pricing plan"]
        label = shell.answer._sources_label.text()
        assert "Pricing plan" in label
    finally:
        link.close()
