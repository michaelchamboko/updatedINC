"""Facade wire protocol: one JSON object per line, matching core/src/facade.rs.

Request:  {"id":...,"verb":...,"params":{...}}   (params omitted when unset)
Response: {"id":...,"ok":true,"result":...} or {"id":...,"ok":false,"error":{...}}
Event:    {"event":...,"payload":...}
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

PROTOCOL = 1
"""Protocol revision this client speaks (core/src/facade.rs::PROTOCOL)."""

SERVER_NAME = "nexq-core"
"""Server name reported in the handshake (core/src/facade.rs::SERVER_NAME)."""


class FacadeError(Exception):
    """A failed Facade response (ok=false)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ErrorBody:
    code: str
    message: str


@dataclass(frozen=True)
class Request:
    id: Any
    verb: str
    params: Any = None

    def to_line(self) -> str:
        obj: dict[str, Any] = {"id": self.id, "verb": self.verb}
        if self.params is not None:
            obj["params"] = self.params
        return _dump(obj)


@dataclass(frozen=True)
class Response:
    id: Any
    ok: bool
    result: Any = None
    error: ErrorBody | None = None

    def to_line(self) -> str:
        obj: dict[str, Any] = {"id": self.id, "ok": self.ok}
        if self.error is not None:
            obj["error"] = {"code": self.error.code, "message": self.error.message}
        else:
            obj["result"] = self.result
        return _dump(obj)


@dataclass(frozen=True)
class Event:
    event: str
    payload: Any = None

    def to_line(self) -> str:
        return _dump({"event": self.event, "payload": self.payload})


@dataclass(frozen=True)
class HandshakeResult:
    session_id: str
    protocol: int
    server: str
    server_version: str
    client: str
    client_version: str

    @classmethod
    def from_value(cls, value: dict[str, Any]) -> HandshakeResult:
        return cls(
            session_id=str(value["session_id"]),
            protocol=int(value["protocol"]),
            server=str(value["server"]),
            server_version=str(value["server_version"]),
            client=str(value.get("client", "")),
            client_version=str(value.get("client_version", "")),
        )


@dataclass(frozen=True)
class AudioCaptureStatus:
    """Payload of an ``audio_capture_status`` event."""

    side: str
    """``you`` (mic) or ``them`` (system audio)."""
    state: str
    """``starting`` | ``ready`` | ``failed`` | ``stopped`` | ``recovering`` | ``recovered`` | ``lost``."""
    device: str
    message: str

    @classmethod
    def from_value(cls, value: dict[str, Any]) -> AudioCaptureStatus:
        return cls(
            side=str(value["side"]),
            state=str(value["state"]),
            device=str(value["device"]),
            message=str(value.get("message", "")),
        )


@dataclass(frozen=True)
class ThemSourceStatus:
    """Payload of a ``them_source_status`` event."""

    mode: str
    """``all`` | ``call_app_auto`` | ``app``."""
    state: str
    """``all`` | ``capturing`` | ``no_audio`` | ``closed``."""
    app_name: str | None
    exe: str | None
    note: str | None
    meeting_only: bool

    @classmethod
    def from_value(cls, value: dict[str, Any]) -> ThemSourceStatus:
        return cls(
            mode=str(value["mode"]),
            state=str(value["state"]),
            app_name=_opt_str(value.get("app_name")),
            exe=_opt_str(value.get("exe")),
            note=_opt_str(value.get("note")),
            meeting_only=bool(value.get("meeting_only", False)),
        )


@dataclass(frozen=True)
class TranscriptSegment:
    """The ``segment`` of a ``transcript_update`` / ``transcript_final`` event."""

    id: str
    text: str
    speaker: str
    """``You`` (mic) or ``Them`` (system audio)."""
    timestamp_ms: int
    is_final: bool
    """False for a partial (``transcript_update``), True once settled (``transcript_final``)."""
    confidence: float

    @classmethod
    def from_value(cls, value: dict[str, Any]) -> TranscriptSegment:
        return cls(
            id=str(value["id"]),
            text=str(value["text"]),
            speaker=str(value["speaker"]),
            timestamp_ms=int(value["timestamp_ms"]),
            is_final=bool(value["is_final"]),
            confidence=float(value["confidence"]),
        )

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> TranscriptSegment:
        """Parse the event payload ``{"segment": {...}}``."""
        return cls.from_value(payload["segment"])


@dataclass(frozen=True)
class SttConnectionStatus:
    """Payload of a ``stt_connection_status`` event."""

    side: str
    """``you`` (mic) or ``them`` (system audio)."""
    provider: str
    state: str
    """``connecting`` | ``connected`` | ``disconnected`` | ``error`` | ``paused``."""
    message: str

    @classmethod
    def from_value(cls, value: dict[str, Any]) -> SttConnectionStatus:
        return cls(
            side=str(value["side"]),
            provider=str(value.get("provider", "")),
            state=str(value["state"]),
            message=str(value.get("message", "")),
        )



@dataclass(frozen=True)
class AnswerToken:
    """Payload of an ``answer_token`` event (T22)."""

    answer_id: str
    token: str
    """Text delta to append to the progressive answer."""

    @classmethod
    def from_value(cls, value: dict[str, Any]) -> AnswerToken:
        return cls(
            answer_id=str(value["answer_id"]),
            token=str(value["token"]),
        )


@dataclass(frozen=True)
class AnswerEnd:
    """Payload of an ``answer_end`` event (T22).

    Exactly one per answer session: success (``text`` set), provider failure
    (``error`` set), or cancellation (``cancelled`` True).
    """

    answer_id: str
    cancelled: bool
    text: str | None
    """Full answer text on success; None on error or cancel."""
    error: ErrorBody | None
    """Provider failure (``code`` / ``message``) when the stream failed."""
    sources: list[dict]
    """Source references the answer drew on, empty when none are available."""

    @classmethod
    def from_value(cls, value: dict[str, Any]) -> AnswerEnd:
        error = value.get("error")
        return cls(
            answer_id=str(value["answer_id"]),
            cancelled=bool(value["cancelled"]),
            text=_opt_str(value.get("text")),
            error=ErrorBody(code=str(error["code"]), message=str(error["message"]))
            if isinstance(error, dict)
            else None,
            sources=list(value.get("sources") or []),
        )


def _opt_str(value: Any) -> str | None:
    return str(value) if value is not None else None


def parse_line(text: str) -> Event | Response | None:
    """Parse one server line. None when it is neither an event nor a response."""
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    if "event" in value:
        return Event(event=str(value["event"]), payload=value.get("payload"))
    if "ok" in value:
        error = value.get("error")
        return Response(
            id=value.get("id"),
            ok=bool(value["ok"]),
            result=value.get("result"),
            error=ErrorBody(code=str(error["code"]), message=str(error["message"]))
            if isinstance(error, dict)
            else None,
        )
    return None


def _dump(obj: dict[str, Any]) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
