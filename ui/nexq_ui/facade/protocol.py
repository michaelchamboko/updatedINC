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
