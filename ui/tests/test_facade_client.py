"""FacadeClient against FakeSidecar: connect, handshake, request/response, events."""

from __future__ import annotations

import queue
import threading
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
            client.request("start_meeting")
        assert excinfo.value.code == "unknown_verb"
        assert excinfo.value.message == "unknown verb: start_meeting"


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
