"""Validated HTTP limits, explicitly authorized origins and bounded facts."""

from dataclasses import dataclass, field
import ipaddress
import json
from math import isfinite
import re
from urllib.parse import urlsplit

from aiperf.errors import AIperfError


class TransportError(AIperfError):
    """A transport diagnostic which never includes request/response contents."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(
            code, "HTTP operation could not be completed", {"reason": reason}
        )


def checked_url(value: str) -> tuple[str, str, int]:
    """Validate an absolute HTTP URL and return its canonical origin."""

    try:
        if not isinstance(value, str) or not value:
            raise ValueError
        if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
            raise ValueError
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or "#" in value
        ):
            raise ValueError
        host = parts.hostname.encode("idna").decode("ascii").lower()
        if ":" in host:
            ipaddress.IPv6Address(host)
        elif not re.fullmatch(r"[a-z0-9.-]+", host):
            raise ValueError
        port = (
            parts.port
            if parts.port is not None
            else (443 if parts.scheme == "https" else 80)
        )
        if not 1 <= port <= 65535:
            raise ValueError
        return parts.scheme, host, port
    except (ValueError, UnicodeError):
        raise TransportError("REQUEST_BUILD_ERROR", "invalid_http_url") from None


@dataclass(frozen=True, slots=True)
class TargetPolicy:
    """A caller-confirmed list of exact scheme/host/port origins; no discovery."""

    allowed_origins: tuple[str, ...] = field(repr=False)
    authorization_acknowledged: bool

    def __post_init__(self) -> None:
        if self.authorization_acknowledged is not True:
            raise ValueError("target authorization must be explicitly acknowledged")
        if not isinstance(self.allowed_origins, tuple) or not self.allowed_origins:
            raise ValueError("allowed_origins must be a nonempty tuple")
        origins = []
        for value in self.allowed_origins:
            origins.append(checked_url(value))
            parts = urlsplit(value)
            if parts.path not in {"", "/"} or parts.query or "?" in value:
                raise ValueError("allowed origins must not include paths or queries")
        if len(origins) != len(set(origins)):
            raise ValueError("allowed origins must be unique")

    def check(self, url: str) -> None:
        if checked_url(url) not in tuple(
            checked_url(value) for value in self.allowed_origins
        ):
            raise TransportError("TARGET_NOT_AUTHORIZED", "origin_not_allowed")


@dataclass(frozen=True, slots=True)
class TransportLimits:
    """All capacity values are explicit caller configuration, not product defaults."""

    connect_timeout_seconds: float
    total_timeout_seconds: float
    max_response_cache_bytes: int
    max_response_bytes: int
    max_connections: int

    def __post_init__(self) -> None:
        for name in ("connect_timeout_seconds", "total_timeout_seconds"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not isfinite(value)
                or value <= 0
            ):
                raise ValueError("timeouts must be finite positive numbers")
        if self.connect_timeout_seconds > self.total_timeout_seconds:
            raise ValueError("connect timeout must not exceed total timeout")
        for name in (
            "max_response_cache_bytes",
            "max_response_bytes",
            "max_connections",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError("capacity values must be positive integers")
        if self.max_response_cache_bytes > self.max_response_bytes:
            raise ValueError(
                "response cache must not exceed the complete response limit"
            )
        if self.max_connections > 100:
            raise ValueError("maximum connections must not exceed 100")


@dataclass(frozen=True, slots=True)
class HttpResponseFacts:
    """Raw bounded response facts, with no implicit success or AI quality claim."""

    http_status: int
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    body: bytes = field(repr=False)
    received_bytes: int
    body_truncated: bool
    response_complete: bool
    elapsed_ms: float
    response_headers_ms: float
    first_body_byte_ms: float | None

    def __post_init__(self) -> None:
        if type(self.http_status) is not int or not 100 <= self.http_status <= 599:
            raise ValueError("HTTP status must be an integer between 100 and 599")
        if not isinstance(self.headers, tuple) or any(
            not isinstance(pair, tuple)
            or len(pair) != 2
            or any(not isinstance(item, str) for item in pair)
            for pair in self.headers
        ):
            raise ValueError("headers must be a tuple of string pairs")
        if (
            not isinstance(self.body, bytes)
            or type(self.received_bytes) is not int
            or self.received_bytes < len(self.body)
        ):
            raise ValueError("response bytes must be consistent")
        if (
            type(self.body_truncated) is not bool
            or type(self.response_complete) is not bool
        ):
            raise ValueError("response flags must be boolean")
        if self.body_truncated != (self.received_bytes > len(self.body)):
            raise ValueError("truncated flag must describe the cached body")
        for value in (
            self.elapsed_ms,
            self.response_headers_ms,
            self.first_body_byte_ms,
        ):
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (float, int))
                or not isfinite(value)
                or value < 0
            ):
                raise ValueError("response timings must be finite nonnegative numbers")
        if self.response_headers_ms > self.elapsed_ms or (
            self.first_body_byte_ms is not None
            and not self.response_headers_ms
            <= self.first_body_byte_ms
            <= self.elapsed_ms
        ):
            raise ValueError("response timing order is invalid")

    def json_body(self) -> object:
        """Decode exactly one complete JSON value; never guess a partial result."""

        if self.body_truncated or not self.response_complete:
            raise TransportError("RESPONSE_PARSE_ERROR", "complete_json_not_cached")

        def unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
            result: dict[str, object] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError
                result[key] = value
            return result

        def finite_float(value: str) -> float:
            result = float(value)
            if not isfinite(result):
                raise ValueError
            return result

        def reject_constant(value: str) -> object:
            raise ValueError

        try:
            return json.loads(
                self.body.decode("utf-8-sig"),
                object_pairs_hook=unique_pairs,
                parse_float=finite_float,
                parse_constant=reject_constant,
            )
        except (ValueError, UnicodeError, RecursionError):
            raise TransportError("RESPONSE_PARSE_ERROR", "invalid_json_body") from None
