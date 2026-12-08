"""Wire-shape goldens pinned to core/src/facade.rs.

The Rust unit tests assert these exact JSON lines. If a Python encoding
drifts from one of them, the two sides of the Facade seam have diverged.
"""

from __future__ import annotations

from nexq_ui.facade import (
    ErrorBody,
    Event,
    HandshakeResult,
    Request,
    Response,
    parse_line,
)


def test_request_line_matches_rust_golden() -> None:
    # core/src/facade.rs: request_line_is_one_json_object_with_stable_keys
    line = Request(id="r1", verb="ping").to_line()
    assert line == '{"id":"r1","verb":"ping"}'


def test_request_line_keeps_explicit_params() -> None:
    line = Request(id=42, verb="handshake", params={"protocol": 1}).to_line()
    assert line == '{"id":42,"verb":"handshake","params":{"protocol":1}}'


def test_success_response_omits_error() -> None:
    # core/src/facade.rs: response_echoes_id_and_marks_success
    line = Response(id="r1", ok=True, result={"pong": True}).to_line()
    assert line == '{"id":"r1","ok":true,"result":{"pong":true}}'


def test_error_response_omits_result() -> None:
    # core/src/facade.rs: unknown_verb_is_a_failed_response_that_echoes_id
    line = Response(
        id="u1",
        ok=False,
        error=ErrorBody("unknown_verb", "unknown verb: start_meeting"),
    ).to_line()
    assert (
        line
        == '{"id":"u1","ok":false,"error":{"code":"unknown_verb",'
        '"message":"unknown verb: start_meeting"}}'
    )


def test_event_line_matches_rust_shape() -> None:
    # core/src/facade.rs: tcp_connection_serves_sequential_requests_and_pushed_events
    line = Event(event="probe", payload={"n": 7}).to_line()
    assert line == '{"event":"probe","payload":{"n":7}}'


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
    # Keys and order of core/src/facade.rs::HandshakeResult.
    value = {
        "session_id": "s-1",
        "protocol": 1,
        "server": "nexq-core",
        "server_version": "3.7.0",
        "client": "nexq-ui",
        "client_version": "0.1.0",
    }
    result = HandshakeResult.from_value(value)
    assert result == HandshakeResult(
        session_id="s-1",
        protocol=1,
        server="nexq-core",
        server_version="3.7.0",
        client="nexq-ui",
        client_version="0.1.0",
    )
