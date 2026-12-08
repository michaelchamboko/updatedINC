"""Facade: the UI's single doorway to the Sidecar (localhost TCP JSON lines)."""

from nexq_ui.facade.client import CLIENT_NAME, FacadeClient
from nexq_ui.facade.protocol import (
    PROTOCOL,
    SERVER_NAME,
    AudioCaptureStatus,
    ErrorBody,
    Event,
    FacadeError,
    HandshakeResult,
    Request,
    Response,
    SttConnectionStatus,
    ThemSourceStatus,
    TranscriptSegment,
    parse_line,
)

__all__ = [
    "CLIENT_NAME",
    "PROTOCOL",
    "SERVER_NAME",
    "AudioCaptureStatus",
    "ErrorBody",
    "Event",
    "FacadeClient",
    "FacadeError",
    "HandshakeResult",
    "Request",
    "Response",
    "SttConnectionStatus",
    "ThemSourceStatus",
    "TranscriptSegment",
    "parse_line",
]
