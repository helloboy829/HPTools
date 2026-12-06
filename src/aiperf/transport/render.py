"""Render an already-bound RequestStep, preserving ordered HTTP values."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

from aiperf.requests.models import BodyKind, MultipartPart, RequestStep
from aiperf.transport.models import TargetPolicy, TransportError, checked_url

_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_SECRET = re.compile(r"\{\{secrets\.([A-Za-z_][A-Za-z0-9_]*)\}\}")
_MANAGED_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "trailer",
        "te",
    }
)


@dataclass(frozen=True, slots=True, repr=False)
class PreparedRequest:
    method: str
    url: str
    headers: tuple[tuple[str, str], ...]
    data: bytes | None = field(default=None)
    parts: tuple[MultipartPart, ...] = ()


def resolve_text(
    value: str, secrets: Mapping[str, str], *, allow_closing_braces: bool = False
) -> str:
    def substitute(match: re.Match[str]) -> str:
        name = match.group(1)
        if (
            name not in secrets
            or not isinstance(secrets[name], str)
            or not secrets[name]
        ):
            raise TransportError("CREDENTIAL_MISSING", "required_secret_unavailable")
        return secrets[name]

    result = _SECRET.sub(substitute, value)
    if "{{" in result or (not allow_closing_braces and "}}" in result):
        raise TransportError("REQUEST_BUILD_ERROR", "unresolved_template")
    return result


def _resolve_json(value: object, secrets: Mapping[str, str]) -> object:
    if isinstance(value, str):
        # Strings that contain encoded nested JSON can legitimately end in }}.
        return resolve_text(value, secrets, allow_closing_braces=True)
    if isinstance(value, dict):
        if any(not isinstance(key, str) or "{{" in key or "}}" in key for key in value):
            raise TransportError("REQUEST_BUILD_ERROR", "invalid_json_keys")
        return {key: _resolve_json(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_json(item, secrets) for item in value]
    if value is None or type(value) in (int, float, bool):
        return value
    raise TransportError("REQUEST_BUILD_ERROR", "invalid_json_value")


def prepare_request(
    step: RequestStep,
    *,
    target_policy: TargetPolicy,
    base_url: str | None = None,
    secrets: Mapping[str, str] | None = None,
) -> PreparedRequest:
    """Only explicit secret references expand; no shell or arbitrary templates."""

    if not isinstance(step, RequestStep):
        raise TypeError("step must be a RequestStep")
    secrets = secrets if secrets is not None else {}
    if not isinstance(secrets, Mapping) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in secrets.items()
    ):
        raise ValueError("secrets must be a mapping of strings")
    try:
        if "{{" in step.url or "}}" in step.url:
            raise TransportError("REQUEST_BUILD_ERROR", "url_templates_not_allowed")
        if base_url is not None:
            checked_url(base_url)
            if urlsplit(base_url).query or "?" in base_url:
                raise TransportError("REQUEST_BUILD_ERROR", "invalid_base_url")
        if (
            step.url.startswith("//")
            or "\\" in step.url
            or any(ord(char) <= 32 or ord(char) == 127 for char in step.url)
        ):
            raise TransportError("REQUEST_BUILD_ERROR", "invalid_http_url")
        if urlsplit(step.url).scheme:
            url = step.url
        elif base_url is not None:
            url = urljoin(base_url.rstrip("/") + "/", step.url)
        else:
            raise TransportError("REQUEST_BUILD_ERROR", "absolute_url_required")
        target_policy.check(url)
        parts = urlsplit(url)
        if any("{{" in item.name or "}}" in item.name for item in step.query):
            raise TransportError(
                "REQUEST_BUILD_ERROR", "query_name_templates_not_allowed"
            )
        extra_query = urlencode(
            [(item.name, resolve_text(item.value, secrets)) for item in step.query]
        )
        query = "&".join(value for value in (parts.query, extra_query) if value)
        url = urlunsplit((parts.scheme, parts.netloc, parts.path or "/", query, ""))

        headers: list[tuple[str, str]] = []
        for item in step.headers:
            if (
                not _HEADER_NAME.fullmatch(item.name)
                or item.name.lower() in _MANAGED_HEADERS
                or item.name.lower().startswith("proxy-")
            ):
                raise TransportError("REQUEST_BUILD_ERROR", "invalid_or_managed_header")
            value = resolve_text(item.value, secrets)
            if any(ord(char) < 32 or ord(char) == 127 for char in value):
                raise TransportError("REQUEST_BUILD_ERROR", "invalid_header_value")
            headers.append((item.name, value))
        content_types = [
            value for name, value in headers if name.lower() == "content-type"
        ]
        if len(content_types) > 1:
            raise TransportError("REQUEST_BUILD_ERROR", "duplicate_content_type")

        body = step.body
        data: bytes | None = None
        multipart: tuple[MultipartPart, ...] = ()
        default_type: str | None = None
        if body.kind is BodyKind.JSON:
            data = json.dumps(
                _resolve_json(body.value, secrets),
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            default_type = "application/json"
        elif body.kind is BodyKind.FORM:
            if not isinstance(body.value, tuple) or any(
                not isinstance(pair, tuple)
                or len(pair) != 2
                or any(not isinstance(value, str) for value in pair)
                for pair in body.value
            ):
                raise TransportError("REQUEST_BUILD_ERROR", "invalid_form_body")
            if any("{{" in name or "}}" in name for name, value in body.value):
                raise TransportError(
                    "REQUEST_BUILD_ERROR", "form_name_templates_not_allowed"
                )
            data = urlencode(
                [(name, resolve_text(value, secrets)) for name, value in body.value]
            ).encode("ascii")
            default_type = "application/x-www-form-urlencoded"
        elif body.kind is BodyKind.TEXT:
            if not isinstance(body.value, str):
                raise TransportError("REQUEST_BUILD_ERROR", "invalid_text_body")
            data = resolve_text(body.value, secrets).encode("utf-8")
            default_type = "text/plain; charset=utf-8"
        elif body.kind is BodyKind.BINARY:
            if isinstance(body.value, bytes):
                data = body.value
            elif isinstance(body.value, str):
                data = resolve_text(body.value, secrets).encode("utf-8")
            else:
                raise TransportError("REQUEST_BUILD_ERROR", "invalid_binary_body")
            default_type = "application/octet-stream"
        elif body.kind is BodyKind.MULTIPART:
            if body.value is not None or content_types:
                raise TransportError(
                    "REQUEST_BUILD_ERROR", "multipart_boundary_is_managed"
                )
            resolved_parts = []
            for part in body.parts:
                if any(ord(char) < 32 or ord(char) == 127 for char in part.name) or any(
                    char in part.name for char in '"\\'
                ):
                    raise TransportError(
                        "REQUEST_BUILD_ERROR", "invalid_multipart_name"
                    )
                if part.is_file:
                    if (
                        not re.fullmatch(r"[a-f0-9]{64}", part.value)
                        or not part.filename
                        or any(
                            ord(char) < 32 or ord(char) == 127 or char in '/\\"'
                            for char in part.filename
                        )
                    ):
                        raise TransportError(
                            "REQUEST_BUILD_ERROR", "managed_asset_id_required"
                        )
                    resolved_parts.append(part)
                else:
                    resolved_parts.append(
                        MultipartPart(part.name, resolve_text(part.value, secrets))
                    )
            multipart = tuple(resolved_parts)
        if default_type is not None and not content_types:
            headers.append(("Content-Type", default_type))
        return PreparedRequest(step.method, url, tuple(headers), data, multipart)
    except TransportError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise TransportError(
            "REQUEST_BUILD_ERROR", "request_could_not_be_encoded"
        ) from None
