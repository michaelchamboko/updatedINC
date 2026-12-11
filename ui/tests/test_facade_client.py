"""FacadeClient against FakeSidecar: connect, handshake, request/response, events."""

from __future__ import annotations

import queue
import threading
import time
from typing import Any

import pytest

from nexq_ui.facade import PROTOCOL, SERVER_NAME, Event, FacadeClient, FacadeError
from tests.fake_sidecar import FakeSidecar


def test_connect_and_handshake(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        result = client.handshake()
        assert result.protocol == PROTOCOL
        assert result.server == SERVER_NAME
        assert result.server_version
        assert result.session_id
        assert result.client == "nexq-ui"
        assert client.session_id == result.session_id


def test_request_response_round_trip(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        assert client.ping() == {"pong": True}
        assert client.request("ping") == {"pong": True}


def test_failed_response_raises_facade_error(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.request("not_a_verb")
        assert excinfo.value.code == "unknown_verb"
        assert excinfo.value.message == "unknown verb: not_a_verb"


def test_start_stop_and_status_drive_a_meeting_session(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        idle = client.meeting_status()
        assert idle["state"] == "idle"
        assert idle["meeting_id"] is None

        started = client.start_meeting(title="Weekly sync", workspace_id="w1")
        assert started["title"] == "Weekly sync"
        assert started["workspace_id"] == "w1"
        assert started["meeting_id"]
        assert started["start_time"]

        active = client.meeting_status()
        assert active["state"] == "active"
        assert active["meeting_id"] == started["meeting_id"]

        stopped = client.stop_meeting(started["meeting_id"])
        assert stopped["meeting_id"] == started["meeting_id"]
        assert stopped["end_time"]

        assert client.meeting_status()["state"] == "idle"


def test_start_meeting_while_active_fails(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        client.start_meeting(title="First")
        with pytest.raises(FacadeError) as excinfo:
            client.start_meeting(title="Second")
        assert excinfo.value.code == "meeting_already_active"


def test_stop_meeting_without_active_fails(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.stop_meeting("m1")
        assert excinfo.value.code == "no_active_meeting"


def test_meeting_status_matches_protocol_goldens(fake_sidecar: FakeSidecar) -> None:
    from tests.test_facade_protocol import load_golden

    with FacadeClient(fake_sidecar.port) as client:
        idle = client.meeting_status()
        golden_idle = load_golden("facade_response_meeting_status_idle")["result"]
        assert idle == golden_idle

        started = client.start_meeting(title="Weekly sync", workspace_id="w1")
        active = client.meeting_status()
        golden_active = load_golden("facade_response_meeting_status_active")["result"]
        assert active["state"] == golden_active["state"]
        assert active["meeting_id"] == started["meeting_id"]


def test_workspaces_lists_created_and_hides_archived_by_default(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        listed = client.workspaces()
        ids = [w["id"] for w in listed["workspaces"]]
        assert ids == ["general"]

        made = client.create_workspace("First")
        first_id = made["workspace"]["id"]
        client.create_workspace("Second")
        listed = client.workspaces()
        assert len(listed["workspaces"]) == 3
        assert "general" in {w["id"] for w in listed["workspaces"]}
        assert first_id in {w["id"] for w in listed["workspaces"]}

        client.archive_workspace(first_id, True)
        listed = client.workspaces()
        assert len(listed["workspaces"]) == 2
        assert all(not w["archived"] for w in listed["workspaces"])
        listed = client.workspaces(include_archived=True)
        assert any(w["id"] == first_id and w["archived"] for w in listed["workspaces"])


def test_list_meetings_filters_by_workspace_and_date(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        client.handshake()
        made = client.create_workspace("First")
        first_id = made["workspace"]["id"]
        client.create_workspace("Second")
        fake_sidecar.add_meeting("m1", "First", "2026-03-01T09:00:00+00:00", first_id)
        fake_sidecar.add_meeting("m2", "Second", "2026-03-05T10:00:00+00:00", first_id)
        fake_sidecar.add_meeting("m3", "Third", "2026-03-03T11:00:00+00:00", "general")

        by_workspace = client.list_meetings(workspace_id=first_id)
        assert [m["title"] for m in by_workspace["meetings"]] == ["Second", "First"]

        by_date = client.list_meetings(after="2026-03-02", before="2026-03-04")
        assert [m["title"] for m in by_date["meetings"]] == ["Third"]

        none = client.list_meetings(workspace_id="nope")
        assert none["meetings"] == []


def test_create_workspace_refuses_a_blank_name(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.create_workspace("   ")
        assert excinfo.value.code == "workspace.nameRequired"


def test_update_workspace_renames_and_refuses_unknown(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("First")
        wid = made["workspace"]["id"]
        renamed = client.update_workspace(wid, name="Renamed")
        assert renamed["workspace"]["name"] == "Renamed"
        with pytest.raises(FacadeError) as excinfo:
            client.update_workspace("nope", name="X")
        assert excinfo.value.code == "workspace.gone"


def test_archive_workspace_hides_and_refuses_general(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("First")
        wid = made["workspace"]["id"]
        client.archive_workspace(wid, True)
        assert client.workspaces()["workspaces"][0]["id"] == "general"
        with pytest.raises(FacadeError) as excinfo:
            client.archive_workspace("general", True)
        assert excinfo.value.code == "workspace.generalCantArchive"


def test_delete_workspace_removes_and_refuses_while_meeting_active(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("First")
        wid = made["workspace"]["id"]
        client.create_workspace("Second")
        # Deleting a workspace with no meeting in it works.
        deleted = client.delete_workspace(wid)
        assert deleted["deleted"] == 0
        assert not any(w["id"] == wid for w in client.workspaces(include_archived=True)["workspaces"])

        # A meeting active in a workspace blocks its deletion.
        other = client.create_workspace("Other")
        other_id = other["workspace"]["id"]
        client.start_meeting(title="Sync", workspace_id=other_id)
        with pytest.raises(FacadeError) as excinfo:
            client.delete_workspace(other_id)
        assert excinfo.value.code == "workspace.meetingRunning"
        # The meeting's own workspace is still listed.
        assert any(w["id"] == other_id for w in client.workspaces()["workspaces"])


def test_delete_workspace_refuses_general(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.delete_workspace("general", mode="delete")
        assert excinfo.value.code == "workspace.generalCantDelete"


# --- T38: library roots and index status over the Facade ---


def test_list_library_shows_items_and_the_workspaces_using_them(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("A")
        ws = made["workspace"]["id"]
        client.add_workspace_item(ws, "folder", "f1", label="My Notes")
        listed = client.list_library()
        f1 = next(i for i in listed if i["ref_id"] == "f1")
        assert f1["kind"] == "folder"
        assert f1["workspace_ids"] == [ws]


def test_add_workspace_item_files_and_indexes_a_folder(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("A")
        ws = made["workspace"]["id"]
        added = client.add_workspace_item(ws, "folder", "f1")
        assert added == {}


def test_add_workspace_item_refuses_an_item_not_in_sources(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("A")
        ws = made["workspace"]["id"]
        with pytest.raises(FacadeError) as excinfo:
            client.add_workspace_item(ws, "folder", "ghost")
        assert excinfo.value.code == "workspace.itemNotInSources"


def test_add_workspace_item_refuses_bad_fields(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("A")
        ws = made["workspace"]["id"]
        with pytest.raises(FacadeError) as excinfo:
            client.add_workspace_item(ws, "blob", "f1")
        assert excinfo.value.code == "bad_request"
        with pytest.raises(FacadeError) as excinfo:
            client.request("add_workspace_item", {"kind": "folder"})
        assert excinfo.value.code == "bad_request"


def test_remove_workspace_item_unfiles_the_item(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("A")
        ws = made["workspace"]["id"]
        client.add_workspace_item(ws, "folder", "f1")
        assert client.remove_workspace_item(ws, "folder", "f1") == {}
        listed = client.list_library()
        f1 = next(i for i in listed if i["ref_id"] == "f1")
        assert f1["workspace_ids"] == []


def test_get_index_status_reports_the_workspace_index(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("A")
        ws = made["workspace"]["id"]
        status = client.get_index_status(ws)
        assert status["workspace_id"] == ws
        assert status["state"] in ("idle", "indexing", "paused")
        assert status["done"] == 0
        assert status["total"] == 0
        assert status["passages"] == 0
        assert status["folders"] == []


def test_rescan_workspace_queues_a_rescan(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("A")
        ws = made["workspace"]["id"]
        assert client.rescan_workspace(ws) == {}
        assert fake_sidecar._rescanned == [ws]


def test_rescan_workspace_refuses_an_unknown_workspace(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.rescan_workspace("nope")
        assert excinfo.value.code == "workspace.gone"


# --- T39: library snippets and search ---


def test_add_workspace_text_creates_a_snippet_that_can_be_read_and_edited(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("A")
        ws = made["workspace"]["id"]
        created = client.add_workspace_text(ws, "Notes", "# Acme\nThe pricing is settled.")
        assert "id" in created
        note_id = created["id"]
        got = client.get_workspace_note(note_id)
        assert got == {"title": "Notes", "text": "# Acme\nThe pricing is settled."}
        edited = client.update_workspace_note(note_id, "Notes", "# Acme\nThe budget is settled.")
        assert edited == {}
        assert client.get_workspace_note(note_id)["text"] == "# Acme\nThe budget is settled."


def test_update_workspace_note_refuses_empty_text_and_an_unknown_note(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("A")
        ws = made["workspace"]["id"]
        created = client.add_workspace_text(ws, "Notes", "before")
        note_id = created["id"]
        with pytest.raises(FacadeError) as excinfo:
            client.update_workspace_note(note_id, "Notes", "   ")
        assert excinfo.value.code == "library.noteNeedsText"
        with pytest.raises(FacadeError) as excinfo:
            client.update_workspace_note("ghost", "x", "y")
        assert excinfo.value.code == "library.noteGone"


def test_get_workspace_note_refuses_an_unknown_note(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.get_workspace_note("ghost")
        assert excinfo.value.code == "library.noteGone"


def test_search_finds_snippets_in_its_own_workspace_and_not_another(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        w1 = client.create_workspace("One")["workspace"]["id"]
        w2 = client.create_workspace("Two")["workspace"]["id"]
        d1 = client.add_workspace_text(w1, "Pricing", "zebracanary pricing plan")["id"]
        d2 = client.add_workspace_text(w1, "Contract", "契約更新について")["id"]
        client.add_workspace_text(w2, "Other", "unrelated")

        hits_w1 = client.search(w1, "pricing")
        assert [h["ref_id"] for h in hits_w1] == [d1]
        hits_cjk = client.search(w1, "契約更")
        assert [h["ref_id"] for h in hits_cjk] == [d2]
        # scoped to the workspace: w2 holds no snippets matching the query
        assert client.search(w2, "pricing") == []


def test_search_refuses_missing_fields(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        made = client.create_workspace("A")
        ws = made["workspace"]["id"]
        with pytest.raises(FacadeError) as excinfo:
            client.request("search", {"query": "x"})
        assert excinfo.value.code == "bad_request"
        with pytest.raises(FacadeError) as excinfo:
            client.request("search", {"id": ws})
        assert excinfo.value.code == "bad_request"


def test_handshake_rejects_an_unsupported_protocol(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.request("handshake", {"protocol": 99})
        assert excinfo.value.code == "protocol_mismatch"
        assert client.session_id is None


def test_event_subscription_receives_pushed_events(fake_sidecar: FakeSidecar) -> None:
    got: queue.Queue[Event] = queue.Queue()
    with FacadeClient(fake_sidecar.port) as client:
        client.ping()  # readiness: the fake has accepted and registered us
        client.on_event(got.put)
        fake_sidecar.emit("probe", {"n": 7})
        assert got.get(timeout=2) == Event(event="probe", payload={"n": 7})


def test_event_between_request_and_response_is_still_delivered(
    fake_sidecar: FakeSidecar,
) -> None:
    def work(params: dict[str, object]) -> dict[str, object]:
        fake_sidecar.emit("progress", {"pct": 10})
        return {"done": True}

    fake_sidecar.set_handler("work", work)
    got: queue.Queue[Event] = queue.Queue()
    with FacadeClient(fake_sidecar.port) as client:
        client.on_event(got.put)
        assert client.request("work") == {"done": True}
        assert got.get(timeout=2) == Event(event="progress", payload={"pct": 10})


def test_unsubscribed_callback_stops_receiving_events(fake_sidecar: FakeSidecar) -> None:
    got: queue.Queue[Event] = queue.Queue()
    with FacadeClient(fake_sidecar.port) as client:
        client.ping()  # readiness: the fake has accepted and registered us
        unsubscribe = client.on_event(got.put)
        unsubscribe()
        fake_sidecar.emit("probe", {"n": 1})
        client.ping()
        assert got.empty()


def test_custom_handler_answers_a_registered_verb(fake_sidecar: FakeSidecar) -> None:
    fake_sidecar.set_handler("echo", lambda params: params)
    with FacadeClient(fake_sidecar.port) as client:
        assert client.request("echo", {"x": 1}) == {"x": 1}


def test_handshake_params_reach_the_sidecar(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        result = client.handshake(client="my-ui", client_version="9.9.9")
        assert result.client == "my-ui"
        assert result.client_version == "9.9.9"


def test_request_after_close_raises_connection_error(fake_sidecar: FakeSidecar) -> None:
    client = FacadeClient(fake_sidecar.port)
    client.connect()
    client.close()
    with pytest.raises(ConnectionError):
        client.ping()


def test_close_releases_a_pending_request(fake_sidecar: FakeSidecar) -> None:
    entered = threading.Event()
    release = threading.Event()

    def block(params: dict[str, Any]) -> dict[str, Any]:
        entered.set()
        release.wait(5)
        return {}

    fake_sidecar.set_handler("block", block)
    client = FacadeClient(fake_sidecar.port)
    client.connect()
    errors: list[BaseException] = []

    def wait_request() -> None:
        try:
            client.request("block", timeout=5)
        except BaseException as err:  # noqa: BLE001 - recorded for the assertion
            errors.append(err)

    waiter = threading.Thread(target=wait_request)
    waiter.start()
    assert entered.wait(2), "request reached the Sidecar"
    client.close()
    waiter.join(timeout=2)
    release.set()
    assert not waiter.is_alive(), "pending request must not hang on close"
    assert errors and isinstance(errors[0], ConnectionError)


# --- T17: capture and Them-source status events ---


def _collect_events(client: FacadeClient) -> list[Event]:
    """Subscribe and return a list that accumulates events."""
    events: list[Event] = []
    client.on_event(events.append)
    return events


def test_start_meeting_pushes_capture_readiness_events(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        client.start_meeting(title="T")
        # Wait for the capture readiness events (not a raw total: start also
        # emits them_source_status and stt_connection_status).
        for _ in range(50):
            capture = [e for e in events if e.event == "audio_capture_status"]
            them_source = [e for e in events if e.event == "them_source_status"]
            if len(capture) >= 4 and them_source:
                break
            time.sleep(0.05)
        capture = [e for e in events if e.event == "audio_capture_status"]
        them_source = [e for e in events if e.event == "them_source_status"]
        assert len(capture) == 4, f"starting+ready for each side, got {len(capture)}"
        you = [e.payload for e in capture if e.payload["side"] == "you"]
        them = [e.payload for e in capture if e.payload["side"] == "them"]
        assert [p["state"] for p in you] == ["starting", "ready"]
        assert [p["state"] for p in them] == ["starting", "ready"]
        assert len(them_source) == 1
        assert them_source[0].payload["mode"] == "all"
        assert them_source[0].payload["note"] is None


def test_stop_meeting_pushes_capture_stopped_events(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        started = client.start_meeting(title="T")
        events = _collect_events(client)
        client.stop_meeting(started["meeting_id"])
        for _ in range(50):
            capture = [e for e in events if e.event == "audio_capture_status"]
            if len(capture) >= 2:
                break
            time.sleep(0.05)
        capture = [e for e in events if e.event == "audio_capture_status"]
        assert len(capture) == 2, f"stopped for each side, got {len(capture)}"
        for e in capture:
            assert e.payload["state"] == "stopped"


def test_them_source_failure_surfaces_as_typed_event(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        # Tests can push a failure event through the fake Sidecar (no hardware).
        fake_sidecar.emit(
            "them_source_status",
            {
                "mode": "app",
                "state": "all",
                "app_name": None,
                "exe": None,
                "note": "Per-app audio requires Windows 11",
                "meeting_only": False,
            },
        )
        for _ in range(50):
            if events:
                break
            time.sleep(0.05)
        assert events, "failure must arrive as an event, not a silent log"
        e = events[0]
        assert e.event == "them_source_status"
        assert e.payload["note"] == "Per-app audio requires Windows 11"


# --- T18: You (mic) STT segment events ---


def test_you_fixture_segments_produce_visible_segment_events(
    fake_sidecar: FakeSidecar,
) -> None:
    from nexq_ui.facade import TranscriptSegment

    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        started = client.start_meeting(title="T")
        assert started["meeting_id"]
        # Fixture path: push mic segments without a live mic.
        assert fake_sidecar.push_you_segment("Hello", 1200, is_final=False, confidence=0.92)
        assert fake_sidecar.push_you_segment(
            "Hello there", 2400, is_final=True, confidence=0.88, segment_id="seg-2"
        )
        for _ in range(50):
            transcripts = [
                e for e in events if e.event in ("transcript_update", "transcript_final")
            ]
            if len(transcripts) >= 2:
                break
            time.sleep(0.05)

        transcripts = [
            e for e in events if e.event in ("transcript_update", "transcript_final")
        ]
        assert len(transcripts) == 2, f"got {len(transcripts)} transcript events"
        assert transcripts[0].event == "transcript_update"
        assert transcripts[1].event == "transcript_final"

        partial = TranscriptSegment.from_payload(transcripts[0].payload)
        assert partial == TranscriptSegment(
            id="seg-1",
            text="Hello",
            speaker="You",
            timestamp_ms=1200,
            is_final=False,
            confidence=0.92,
        )
        final = TranscriptSegment.from_payload(transcripts[1].payload)
        assert final == TranscriptSegment(
            id="seg-2",
            text="Hello there",
            speaker="You",
            timestamp_ms=2400,
            is_final=True,
            confidence=0.88,
        )


def test_partial_and_final_segments_are_distinguishable(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        client.start_meeting(title="T")
        fake_sidecar.push_you_segment("half a li", 100, is_final=False)
        fake_sidecar.push_you_segment("half a line", 200, is_final=True)
        for _ in range(50):
            transcripts = [
                e for e in events if e.event in ("transcript_update", "transcript_final")
            ]
            if len(transcripts) >= 2:
                break
            time.sleep(0.05)
        transcripts = [
            e for e in events if e.event in ("transcript_update", "transcript_final")
        ]
        assert [e.event for e in transcripts] == [
            "transcript_update",
            "transcript_final",
        ]
        assert transcripts[0].payload["segment"]["is_final"] is False
        assert transcripts[1].payload["segment"]["is_final"] is True


def test_segments_without_an_active_meeting_are_dropped(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        assert fake_sidecar.push_you_segment("Hello", 1200) is False
        client.ping()
        assert not any(
            e.event.startswith("transcript_") for e in events
        ), "no meeting, no segment events"


def test_transcript_event_matches_the_golden_shape(fake_sidecar: FakeSidecar) -> None:
    from tests.test_facade_protocol import load_golden

    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        client.start_meeting(title="T")
        fake_sidecar.push_you_segment(
            "Hello", 1200, is_final=False, confidence=0.92, segment_id="seg-1"
        )
        for _ in range(50):
            if any(e.event == "transcript_update" for e in events):
                break
            time.sleep(0.05)
        update = next(e for e in events if e.event == "transcript_update")
        golden = load_golden("facade_event_transcript_update")
        assert update == Event(
            event=golden["event"], payload=golden["payload"]
        )


def test_typed_models_parse_event_payloads(fake_sidecar: FakeSidecar) -> None:
    from nexq_ui.facade import AudioCaptureStatus, ThemSourceStatus

    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        client.start_meeting(title="T")
        for _ in range(50):
            typed = [
                AudioCaptureStatus.from_value(e.payload)
                for e in events
                if e.event == "audio_capture_status"
            ]
            them = [
                ThemSourceStatus.from_value(e.payload)
                for e in events
                if e.event == "them_source_status"
            ]
            if any(s.side == "you" and s.state == "ready" for s in typed) and them:
                break
            time.sleep(0.05)

    typed = [AudioCaptureStatus.from_value(e.payload) for e in events if e.event == "audio_capture_status"]
    ready_you = next(s for s in typed if s.side == "you" and s.state == "ready")
    assert ready_you.device == "Default Microphone"

    them = [ThemSourceStatus.from_value(e.payload) for e in events if e.event == "them_source_status"]
    assert them[0].mode == "all"
    assert them[0].app_name is None


# --- T19: Them (system) STT segment events ---


def test_them_fixture_segments_produce_visible_segment_events(
    fake_sidecar: FakeSidecar,
) -> None:
    from nexq_ui.facade import TranscriptSegment

    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        started = client.start_meeting(title="T")
        assert started["meeting_id"]
        # Fixture path: push system/call audio segments without live capture.
        assert fake_sidecar.push_them_segment("We ship", 300, is_final=False, confidence=0.7)
        assert fake_sidecar.push_them_segment(
            "We ship on Friday", 900, is_final=True, confidence=0.8, segment_id="seg-2"
        )
        for _ in range(50):
            transcripts = [
                e for e in events if e.event in ("transcript_update", "transcript_final")
            ]
            if len(transcripts) >= 2:
                break
            time.sleep(0.05)

        transcripts = [
            e for e in events if e.event in ("transcript_update", "transcript_final")
        ]
        assert len(transcripts) == 2, f"got {len(transcripts)} transcript events"
        partial = TranscriptSegment.from_payload(transcripts[0].payload)
        assert partial == TranscriptSegment(
            id="seg-1",
            text="We ship",
            speaker="Them",
            timestamp_ms=300,
            is_final=False,
            confidence=0.7,
        )
        final = TranscriptSegment.from_payload(transcripts[1].payload)
        assert final == TranscriptSegment(
            id="seg-2",
            text="We ship on Friday",
            speaker="Them",
            timestamp_ms=900,
            is_final=True,
            confidence=0.8,
        )


def test_you_and_them_streams_stay_independent_when_interleaved(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        client.start_meeting(title="T")
        assert fake_sidecar.push_you_segment("Hello", 100, is_final=False)
        assert fake_sidecar.push_them_segment("We ship", 200, is_final=False)
        assert fake_sidecar.push_you_segment("Hello there", 300, is_final=True)
        assert fake_sidecar.push_them_segment("We ship on Friday", 400, is_final=True)
        for _ in range(50):
            transcripts = [
                e for e in events if e.event in ("transcript_update", "transcript_final")
            ]
            if len(transcripts) >= 4:
                break
            time.sleep(0.05)

        transcripts = [
            e for e in events if e.event in ("transcript_update", "transcript_final")
        ]
        assert len(transcripts) == 4, "no segment dropped across the two streams"
        got = [
            (
                e.payload["segment"]["speaker"],
                e.payload["segment"]["text"],
                e.payload["segment"]["timestamp_ms"],
            )
            for e in transcripts
        ]
        assert got == [
            ("You", "Hello", 100),
            ("Them", "We ship", 200),
            ("You", "Hello there", 300),
            ("Them", "We ship on Friday", 400),
        ], "each segment keeps its own side, text, and timing (no cross-attribution)"


def test_them_final_segment_matches_the_transcript_final_golden(
    fake_sidecar: FakeSidecar,
) -> None:
    from tests.test_facade_protocol import load_golden

    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        client.start_meeting(title="T")
        fake_sidecar.push_them_segment(
            "Hello there", 2400, is_final=True, confidence=0.88, segment_id="seg-2"
        )
        for _ in range(50):
            if any(e.event == "transcript_final" for e in events):
                break
            time.sleep(0.05)
        final = next(e for e in events if e.event == "transcript_final")
        golden = load_golden("facade_event_transcript_final")
        assert final == Event(event=golden["event"], payload=golden["payload"])


def test_them_segments_without_an_active_meeting_are_dropped(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        assert fake_sidecar.push_them_segment("We ship", 300) is False
        client.ping()
        assert not any(
            e.event.startswith("transcript_") for e in events
        ), "no meeting, no Them segment events"


# --- T20: Per-stream mute and STT connection status ---


def test_set_mute_applies_per_side(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        result = client.set_mute("you", True)
        assert result == {"side": "you", "muted": True}
        result = client.set_mute("them", True)
        assert result == {"side": "them", "muted": True}
        result = client.set_mute("you", False)
        assert result == {"side": "you", "muted": False}


def test_set_mute_rejects_a_missing_or_unknown_side(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        try:
            client.request("set_mute", {"muted": True})
        except FacadeError as err:
            assert err.code == "bad_request"
        else:
            raise AssertionError("missing side must fail")
        try:
            client.set_mute("room", True)
        except FacadeError as err:
            assert err.code == "invalid_side"
        else:
            raise AssertionError("unknown side must fail")


def test_a_muted_side_stops_emitting_transcript_segments(
    fake_sidecar: FakeSidecar,
) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        client.start_meeting(title="T")
        client.set_mute("you", True)
        assert fake_sidecar.push_you_segment("skipped", 100) is False
        assert fake_sidecar.push_them_segment("We ship", 200) is True
        for _ in range(50):
            if any(e.event.startswith("transcript_") for e in events):
                break
            time.sleep(0.05)
        transcripts = [e for e in events if e.event.startswith("transcript_")]
        assert len(transcripts) == 1, "only the unmuted side emits"
        assert transcripts[0].payload["segment"]["speaker"] == "Them"


def test_unmute_resumes_transcript_segments(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        client.start_meeting(title="T")
        client.set_mute("them", True)
        assert fake_sidecar.push_them_segment("skipped", 100) is False
        client.set_mute("them", False)
        assert fake_sidecar.push_them_segment("back", 200, is_final=True) is True
        for _ in range(50):
            if any(e.event == "transcript_final" for e in events):
                break
            time.sleep(0.05)
        final = next(e for e in events if e.event == "transcript_final")
        assert final.payload["segment"]["text"] == "back"


def test_stt_connection_status_events_include_the_side_and_state(
    fake_sidecar: FakeSidecar,
) -> None:
    from nexq_ui.facade import SttConnectionStatus

    with FacadeClient(fake_sidecar.port) as client:
        events = _collect_events(client)
        client.start_meeting(title="T")
        for _ in range(50):
            if sum(1 for e in events if e.event == "stt_connection_status") >= 2:
                break
            time.sleep(0.05)
        status = [
            SttConnectionStatus.from_value(e.payload)
            for e in events
            if e.event == "stt_connection_status"
        ]
        assert len(status) >= 2
        sides = {s.side for s in status}
        assert sides == {"you", "them"}
        assert all(s.state == "connected" for s in status[:2])


def test_stt_connection_status_model_parses_golden() -> None:
    from nexq_ui.facade import SttConnectionStatus
    from tests.test_facade_protocol import load_golden

    golden = load_golden("facade_event_stt_connection_status")
    status = SttConnectionStatus.from_value(golden["payload"])
    assert status.side == "you"
    assert status.provider == "deepgram"
    assert status.state == "connected"
    assert status.message == ""


# --- T21: Ask verb and answer session ---


def test_ask_creates_an_answer_session(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        started = client.start_meeting(title="Weekly sync", workspace_id="w1")
        result = client.ask(
            "What was agreed?",
            meeting_id=started["meeting_id"],
            workspace_id="w1",
        )
        assert result == {"answer_id": "ans-1"}
        answers = fake_sidecar.answers
        assert len(answers) == 1
        session = answers[0]
        assert session["id"] == "ans-1"
        assert session["question"] == "What was agreed?"
        assert session["meeting_id"] == started["meeting_id"]
        assert session["workspace_id"] == "w1"
        assert session["status"] == "streaming"
        assert "What was agreed?" in session["text"]


def test_ask_matches_the_response_golden(fake_sidecar: FakeSidecar) -> None:
    from tests.test_facade_protocol import load_golden

    golden = load_golden("facade_response_ask")
    with FacadeClient(fake_sidecar.port) as client:
        started = client.start_meeting()
        result = client.ask("What was agreed?", meeting_id=started["meeting_id"])
        assert result == golden["result"]


def test_ask_stub_answers_without_credentials(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        result = client.ask("Hello?", workspace_id="w1")
        session = fake_sidecar.answers[-1]
        assert session["text"].startswith("Stub answer:")
        assert result["answer_id"] == session["id"]


def test_ask_accepts_workspace_scope_without_a_meeting(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        result = client.ask("Hello?", workspace_id="w1")
        assert result["answer_id"] == "ans-1"
        assert fake_sidecar.answers[0]["meeting_id"] is None


def test_ask_rejects_an_empty_question(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.ask("", workspace_id="w1")
        assert excinfo.value.code == "bad_request"
        assert excinfo.value.message == "missing question"


def test_ask_rejects_missing_scope(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.ask("Hello?")
        assert excinfo.value.code == "bad_request"
        assert excinfo.value.message == "missing scope"


def test_ask_with_meeting_scope_requires_an_active_meeting(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.ask("Hello?", meeting_id="m1")
        assert excinfo.value.code == "no_active_meeting"


def test_ask_with_a_different_meeting_id_fails(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        client.start_meeting()
        with pytest.raises(FacadeError) as excinfo:
            client.ask("Hello?", meeting_id="other")
        assert excinfo.value.code == "meeting_not_found"


def test_ask_rejects_unknown_fields(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.request(
                "ask",
                {"question": "Hello?", "workspace_id": "w1", "extra": 1},
            )
        assert excinfo.value.code == "bad_request"
        assert excinfo.value.message == "unknown field: extra"


# --- T22: Streamed answer token events ---


def test_stream_answer_sends_tokens_then_end(fake_sidecar: FakeSidecar) -> None:
    from nexq_ui.facade import AnswerEnd, AnswerToken

    got: queue.Queue[Event] = queue.Queue()
    with FacadeClient(fake_sidecar.port) as client:
        client.ping()
        client.on_event(got.put)
        result = client.ask("What was agreed?", workspace_id="w1")
        answer_id = result["answer_id"]
        assert fake_sidecar.stream_answer(answer_id), "stream_answer finds the session"

        tokens: list[AnswerToken] = []
        end: AnswerEnd | None = None
        deadline = time.time() + 2
        while time.time() < deadline and end is None:
            try:
                event = got.get(timeout=0.2)
            except queue.Empty:
                continue
            if event.event == "answer_token":
                tokens.append(AnswerToken.from_value(event.payload))
            elif event.event == "answer_end":
                end = AnswerEnd.from_value(event.payload)

        assert end is not None, "answer_end arrives after the tokens"
        assert tokens, "at least one token before the end"
        for token in tokens:
            assert token.answer_id == answer_id
            assert token.token, "token carries a text delta"
        joined = " ".join(t.token for t in tokens)
        assert joined == end.text, "tokens concatenate to the full text"
        assert end.answer_id == answer_id
        assert end.cancelled is False
        assert end.error is None


def test_cancel_answer_stops_the_stream(fake_sidecar: FakeSidecar) -> None:
    from nexq_ui.facade import AnswerEnd

    got: queue.Queue[Event] = queue.Queue()
    with FacadeClient(fake_sidecar.port) as client:
        client.ping()
        client.on_event(got.put)
        result = client.ask("What was agreed?", workspace_id="w1")
        answer_id = result["answer_id"]
        cancel = client.cancel_answer(answer_id)
        assert cancel == {"answer_id": answer_id, "cancelled": True}

        end: AnswerEnd | None = None
        deadline = time.time() + 2
        while time.time() < deadline and end is None:
            try:
                event = got.get(timeout=0.2)
            except queue.Empty:
                continue
            if event.event == "answer_end":
                end = AnswerEnd.from_value(event.payload)

        assert end is not None, "cancel closes the stream with answer_end"
        assert end.cancelled is True
        assert end.text is None
        assert end.error is None
        # No tokens after cancel.
        assert not fake_sidecar.stream_answer(answer_id), "stream_answer refuses a cancelled session"


def test_exactly_one_end_event_per_answer(fake_sidecar: FakeSidecar) -> None:
    from nexq_ui.facade import AnswerEnd

    got: queue.Queue[Event] = queue.Queue()
    with FacadeClient(fake_sidecar.port) as client:
        client.ping()
        client.on_event(got.put)
        result = client.ask("Q?", workspace_id="w1")
        answer_id = result["answer_id"]
        fake_sidecar.stream_answer(answer_id)
        assert not fake_sidecar.stream_answer(answer_id), "second stream is a no-op"
        assert not fake_sidecar.cancel_answer(answer_id), "cancel after end is a no-op"

        ends: list[AnswerEnd] = []
        deadline = time.time() + 1
        while time.time() < deadline:
            try:
                event = got.get(timeout=0.1)
            except queue.Empty:
                break
            if event.event == "answer_end":
                ends.append(AnswerEnd.from_value(event.payload))
        assert len(ends) == 1, "exactly one end event"


def test_cancel_answer_unknown_id_fails(fake_sidecar: FakeSidecar) -> None:
    with FacadeClient(fake_sidecar.port) as client:
        with pytest.raises(FacadeError) as excinfo:
            client.cancel_answer("ans-99")
        assert excinfo.value.code == "answer_not_found"


# --- T49: export transcripts and notes ---


def test_export_meeting_sends_the_meeting_and_its_workspace(fake_sidecar: FakeSidecar) -> None:
    received: dict[str, object] = {}

    def handler(params: dict[str, object]) -> dict[str, str]:
        received.update(params)
        return {"path": "/exports/Sync.md"}

    fake_sidecar.set_handler("export_meeting", handler)
    with FacadeClient(fake_sidecar.port) as client:
        result = client.export_meeting("m1", "w1", "md")
        assert result == {"path": "/exports/Sync.md"}
    assert received == {"meeting_id": "m1", "workspace_id": "w1", "extension": "md"}


def test_export_meeting_defaults_to_markdown(fake_sidecar: FakeSidecar) -> None:
    received: dict[str, object] = {}

    def handler(params: dict[str, object]) -> dict[str, str]:
        received.update(params)
        return {"path": "/exports/Sync.md"}

    fake_sidecar.set_handler("export_meeting", handler)
    with FacadeClient(fake_sidecar.port) as client:
        client.export_meeting("m1", "w1")
    assert received == {"meeting_id": "m1", "workspace_id": "w1", "extension": "md"}


def test_export_meeting_passes_the_requested_extension_through(fake_sidecar: FakeSidecar) -> None:
    received: dict[str, object] = {}

    def handler(params: dict[str, object]) -> dict[str, str]:
        received.update(params)
        return {"path": "/exports/Sync.srt"}

    fake_sidecar.set_handler("export_meeting", handler)
    with FacadeClient(fake_sidecar.port) as client:
        result = client.export_meeting("m1", "w1", "srt")
        assert result == {"path": "/exports/Sync.srt"}
    assert received["extension"] == "srt"


# --- T50: workspace chat threads over the Facade ---


def test_list_workspace_chats_returns_the_workspace_threads(fake_sidecar: FakeSidecar) -> None:
    received: dict[str, object] = {}

    def handler(params: dict[str, object]) -> dict[str, list[object]]:
        received.update(params)
        return {
            "chats": [
                {
                    "id": "chat-1",
                    "workspace_id": "w1",
                    "title": "Pricing",
                    "provider": "claude",
                    "model": "opus",
                    "effort": "deep",
                    "depth": "deep",
                    "include_meetings": True,
                    "message_count": 2,
                    "created_at": 1,
                    "updated_at": 2,
                }
            ]
        }

    fake_sidecar.set_handler("list_chats", handler)
    with FacadeClient(fake_sidecar.port) as client:
        result = client.list_workspace_chats("w1")
    assert result == {
        "chats": [
            {
                "id": "chat-1",
                "workspace_id": "w1",
                "title": "Pricing",
                "provider": "claude",
                "model": "opus",
                "effort": "deep",
                "depth": "deep",
                "include_meetings": True,
                "message_count": 2,
                "created_at": 1,
                "updated_at": 2,
            }
        ]
    }
    assert received == {"workspace_id": "w1"}


def test_create_workspace_chat_makes_a_thread(fake_sidecar: FakeSidecar) -> None:
    received: dict[str, object] = {}

    def handler(params: dict[str, object]) -> dict[str, object]:
        received.update(params)
        return {
            "chat": {
                "id": "chat-1",
                "workspace_id": "w1",
                "title": "",
                "provider": "claude",
                "model": "opus",
                "effort": "deep",
                "depth": "balanced",
                "include_meetings": True,
                "message_count": 0,
                "created_at": 1,
                "updated_at": 2,
            }
        }

    fake_sidecar.set_handler("create_chat", handler)
    with FacadeClient(fake_sidecar.port) as client:
        result = client.create_workspace_chat("w1", provider="claude", model="opus", effort="deep")
    assert result["chat"]["id"] == "chat-1"
    assert received == {
        "workspace_id": "w1",
        "provider": "claude",
        "model": "opus",
        "effort": "deep",
    }


def test_create_workspace_chat_omits_unset_fields(fake_sidecar: FakeSidecar) -> None:
    received: dict[str, object] = {}

    def handler(params: dict[str, object]) -> dict[str, object]:
        received.update(params)
        return {"chat": {"id": "chat-1", "workspace_id": "w1"}}

    fake_sidecar.set_handler("create_chat", handler)
    with FacadeClient(fake_sidecar.port) as client:
        client.create_workspace_chat("w1")
    assert received == {"workspace_id": "w1"}
