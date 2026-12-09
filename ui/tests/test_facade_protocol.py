"""Wire-shape goldens pinned to core/src/facade.rs and contracts/fixtures/facade_*.json.

The goldens lock the alpha.1 Facade request, response, and event shapes. If a
Python encoding drifts from one of them, the two sides of the Facade seam have
diverged and a shape change without a golden update fails the suite.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from nexq_ui.facade import (
    ErrorBody,
    Event,
    FacadeClient,
    HandshakeResult,
    Request,
    Response,
    parse_line,
)

FIXTURES = Path(__file__).resolve().parents[2] / "contracts" / "fixtures"

# Alpha.1 verb set (handshake/ping implemented; the rest are contract-first for T16-T22).
ALPHA1_REQUESTS = (
    "facade_request_handshake",
    "facade_request_ping",
    "facade_request_start_meeting",
    "facade_request_stop_meeting",
    "facade_request_meeting_status",
    "facade_request_ask",
    "facade_request_set_mute",
    "facade_request_cancel_answer",
)
ALPHA1_RESPONSES = (
    "facade_response_handshake",
    "facade_response_ping",
    "facade_response_start_meeting",
    "facade_response_stop_meeting",
    "facade_response_meeting_status_idle",
    "facade_response_meeting_status_active",
    "facade_response_ask",
    "facade_response_set_mute",
    "facade_response_error_unknown_verb",
    "facade_response_error_protocol_mismatch",
    "facade_response_cancel_answer",
)
ALPHA1_EVENTS = (
    "facade_event_listening",
    "facade_event_audio_capture_status",
    "facade_event_them_source_status",
    "facade_event_transcript_update",
    "facade_event_transcript_final",
    "facade_event_stt_connection_status",
    "facade_event_answer_token",
    "facade_event_answer_end",
    "facade_event_answer_end_error",
)


def load_golden(name: str) -> dict[str, Any]:
    text = (FIXTURES / f"{name}.json").read_text(encoding="utf-8")
    value = json.loads(text)
    assert isinstance(value, dict), f"{name}.json must be a JSON object"
    return value


def request_from_golden(name: str) -> Request:
    g = load_golden(name)
    return Request(id=g["id"], verb=g["verb"], params=g.get("params"))


def response_from_golden(name: str) -> Response:
    g = load_golden(name)
    error = g.get("error")
    return Response(
        id=g["id"],
        ok=bool(g["ok"]),
        result=g.get("result"),
        error=ErrorBody(code=error["code"], message=error["message"])
        if isinstance(error, dict)
        else None,
    )


def event_from_golden(name: str) -> Event:
    g = load_golden(name)
    return Event(event=g["event"], payload=g.get("payload"))


def test_envelope_line_shapes() -> None:
    """Envelope rules stay pinned: omit unset fields, one object per line."""
    assert Request(id="r1", verb="ping").to_line() == '{"id":"r1","verb":"ping"}'
    assert (
        Request(id=42, verb="handshake", params={"protocol": 1}).to_line()
        == '{"id":42,"verb":"handshake","params":{"protocol":1}}'
    )
    assert (
        Response(id="r1", ok=True, result={"pong": True}).to_line()
        == '{"id":"r1","ok":true,"result":{"pong":true}}'
    )
    assert (
        Response(
            id="u1",
            ok=False,
            error=ErrorBody("unknown_verb", "unknown verb: not_a_verb"),
        ).to_line()
        == '{"id":"u1","ok":false,"error":{"code":"unknown_verb",'
        '"message":"unknown verb: not_a_verb"}}'
    )
    assert Event(event="probe", payload={"n": 7}).to_line() == '{"event":"probe","payload":{"n":7}}'


def test_alpha1_request_encoders_match_goldens() -> None:
    for name in ALPHA1_REQUESTS:
        golden = load_golden(name)
        line = request_from_golden(name).to_line()
        assert json.loads(line) == golden, f"{name}: encoder drifted from golden"


def test_alpha1_response_encoders_match_goldens() -> None:
    for name in ALPHA1_RESPONSES:
        golden = load_golden(name)
        line = response_from_golden(name).to_line()
        assert json.loads(line) == golden, f"{name}: encoder drifted from golden"


def test_alpha1_event_encoders_match_goldens() -> None:
    for name in ALPHA1_EVENTS:
        golden = load_golden(name)
        line = event_from_golden(name).to_line()
        assert json.loads(line) == golden, f"{name}: encoder drifted from golden"


def test_alpha1_goldens_round_trip_through_parse_line() -> None:
    for name in ALPHA1_RESPONSES:
        golden = load_golden(name)
        parsed = parse_line(json.dumps(golden, separators=(",", ":")))
        assert parsed == response_from_golden(name), f"{name}: parse_line lost the response shape"
    for name in ALPHA1_EVENTS:
        golden = load_golden(name)
        parsed = parse_line(json.dumps(golden, separators=(",", ":")))
        assert parsed == event_from_golden(name), f"{name}: parse_line lost the event shape"


def test_alpha1_goldens_cover_the_verb_and_event_set() -> None:
    """A new alpha.1 case without a golden fails here; a stale golden name too."""
    expected = set(ALPHA1_REQUESTS) | set(ALPHA1_RESPONSES) | set(ALPHA1_EVENTS)
    on_disk = {p.stem for p in FIXTURES.glob("facade_*.json")}
    assert expected == on_disk, (
        "facade goldens out of sync with the alpha.1 set:\n"
        f"  missing: {sorted(expected - on_disk)}\n"
        f"  extra:   {sorted(on_disk - expected)}"
    )


def test_parse_line_distinguishes_responses_from_events() -> None:
    response = parse_line('{"id":1,"ok":true,"result":{"pong":true}}')
    assert response == Response(id=1, ok=True, result={"pong": True})
    event = parse_line('{"event":"probe","payload":{"n":7}}')
    assert event == Event(event="probe", payload={"n": 7})
    assert parse_line("not-json") is None
    assert parse_line('{"unrelated":true}') is None


def test_parse_line_reads_an_error_body() -> None:
    parsed = parse_line(
        '{"id":null,"ok":false,"error":{"code":"parse_error","message":"not a JSON object: oops"}}'
    )
    assert parsed == Response(
        id=None,
        ok=False,
        error=ErrorBody("parse_error", "not a JSON object: oops"),
    )


def test_numeric_ids_survive_a_round_trip() -> None:
    parsed = parse_line(Response(id=42, ok=True, result={"pong": True}).to_line())
    assert isinstance(parsed, Response)
    assert parsed.id == 42


def test_handshake_result_parses_the_rust_shape() -> None:
    golden = load_golden("facade_response_handshake")
    result = HandshakeResult.from_value(golden["result"])
    assert result == HandshakeResult(
        session_id="s-1",
        protocol=1,
        server="nexq-core",
        server_version="3.7.0",
        client="nexq-ui",
        client_version="0.1.0",
    )


def test_fake_sidecar_handshake_matches_golden() -> None:
    """The fake (what tests run against) speaks the same handshake shape."""
    from tests.fake_sidecar import FakeSidecar

    server = FakeSidecar(server_version="3.7.0")
    server.start()
    try:
        with FacadeClient(server.port) as client:
            result = client.handshake()
        golden = load_golden("facade_response_handshake")["result"]
        # session_id is a fresh UUID on both sides: pin the shape, not the value.
        assert result.session_id
        assert result.protocol == golden["protocol"]
        assert result.server == golden["server"]
        assert result.server_version == golden["server_version"]
        assert result.client == golden["client"]
        assert result.client_version == golden["client_version"]
    finally:
        server.stop()


def test_shape_change_without_golden_update_fails() -> None:
    """A field added to an encoder (not the golden) is drift and must fail."""
    drifted = Request(id="r1", verb="ping", params={"extra": True})
    assert json.loads(drifted.to_line()) != load_golden("facade_request_ping")


def test_audio_capture_status_model_parses_golden() -> None:
    from nexq_ui.facade import AudioCaptureStatus

    golden = load_golden("facade_event_audio_capture_status")
    status = AudioCaptureStatus.from_value(golden["payload"])
    assert status.side == "you"
    assert status.state == "recovered"
    assert status.device == "Default Microphone"
    assert status.message == ""


def test_transcript_segment_model_parses_both_goldens() -> None:
    from nexq_ui.facade import TranscriptSegment

    update = load_golden("facade_event_transcript_update")
    assert update["event"] == "transcript_update"
    seg = TranscriptSegment.from_payload(update["payload"])
    assert seg == TranscriptSegment(
        id="seg-1",
        text="Hello",
        speaker="You",
        timestamp_ms=1200,
        is_final=False,
        confidence=0.92,
    )

    final = load_golden("facade_event_transcript_final")
    assert final["event"] == "transcript_final"
    seg = TranscriptSegment.from_payload(final["payload"])
    assert seg == TranscriptSegment(
        id="seg-2",
        text="Hello there",
        speaker="Them",
        timestamp_ms=2400,
        is_final=True,
        confidence=0.88,
    )


def test_them_source_status_model_parses_golden() -> None:
    from nexq_ui.facade import ThemSourceStatus

    golden = load_golden("facade_event_them_source_status")
    status = ThemSourceStatus.from_value(golden["payload"])
    assert status.mode == "app"
    assert status.state == "capturing"
    assert status.app_name == "Zoom"
    assert status.exe == "Zoom.exe"
    assert status.note is None
    assert status.meeting_only is True
