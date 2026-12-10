"""Parse a deliberately small, safe subset of cURL request text."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from aiperf.errors import AIperfError
from aiperf.requests.models import (
    BodyKind,
    MultipartPart,
    NameValue,
    RequestBody,
    RequestSpec,
    RequestStep,
)


class CurlImportError(AIperfError):
    """A safe, credential-free cURL import diagnostic."""

    def __init__(self) -> None:
        super().__init__(
            "CURL_IMPORT_REJECTED", "cURL command could not be safely imported"
        )


@dataclass(frozen=True, slots=True)
class CurlImportResult:
    request: RequestSpec
    warnings: tuple[str, ...] = ()
    credential_refs: tuple[str, ...] = ()
    redirect_requested: bool = False


@dataclass(frozen=True, slots=True)
class CurlDocumentCandidate:
    """One statically recognized command with safe source-location diagnostics."""

    source_start_line: int
    source_end_line: int
    status: str
    result: CurlImportResult | None = field(default=None, repr=False)
    error_code: str | None = None


_OPTIONS_WITH_VALUE = {
    "-X": "request",
    "--request": "request",
    "-H": "header",
    "--header": "header",
    "--url": "url",
    "-d": "data_file",
    "--data": "data_file",
    "--data-raw": "data",
    "--data-binary": "binary",
    "-F": "form",
    "--form": "form",
}
_HTML_SPACE = re.compile(r"(?i)(?:&#x0*20;|&#0*32;|&nbsp;)")
_SENSITIVE_NAME = re.compile(
    r"(?:authorization|cookie|token|secret|password|passwd|api[-_]?key|signature|private[-_]?key|hmac)",
    re.I,
)
_SAFE_SECRET_CHARS = re.compile(r"[^A-Za-z0-9_]+")
_TOKEN_COUNT_FIELDS = frozenset(
    {
        "maxtokens",
        "mintokens",
        "maxnewtokens",
        "minnewtokens",
        "maxcompletiontokens",
        "maxoutputtokens",
        "minoutputtokens",
        "prompttokens",
        "completiontokens",
        "inputtokens",
        "outputtokens",
        "totaltokens",
        "tokencount",
        "tokenlimit",
    }
)


def _reject() -> CurlImportError:
    return CurlImportError()


def _secret_name(name: str) -> str:
    normalized = _SAFE_SECRET_CHARS.sub("_", name.upper()).strip("_")
    return normalized or "IMPORTED_SECRET"


def _is_sensitive_name(name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", name.casefold())
    return normalized not in _TOKEN_COUNT_FIELDS and bool(_SENSITIVE_NAME.search(name))


def _safe_value(name: str, value: str, credential_refs: set[str]) -> tuple[str, bool]:
    if _is_sensitive_name(name):
        secret = _secret_name(name)
        credential_refs.add(secret)
        return "{{secrets." + secret + "}}", True
    return value, False


def _contains_shell_control(command: str) -> bool:
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if quote is not None:
            if char == quote:
                quote = None
            elif quote == '"' and (char == "`" or command.startswith("$(", index)):
                return True
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            index += 1
            continue
        if char in "|&;><`" or command.startswith("$(", index):
            return True
        index += 1
    return False


def _remove_line_continuations(
    command: str, *, remove_inside_single_quotes: bool = False
) -> str:
    """Remove pasted line continuations without evaluating command text.

    POSIX normally treats a backslash-newline inside single quotes literally.
    Some browser/HTML copies apply that formatting inside a quoted JSON body;
    callers may opt into normalizing it after detecting HTML-escaped indentation.
    """

    normalized: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\" and (quote != "'" or remove_inside_single_quotes):
            if command.startswith("\r\n", index + 1):
                index += 3
                continue
            if command.startswith("\n", index + 1):
                index += 2
                continue
            normalized.append(command[index : index + 2])
            index += 2
            continue
        if char in {"'", '"'}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
        normalized.append(char)
        index += 1
    return "".join(normalized)


def _redact_json(value: object, credential_refs: set[str]) -> object:
    if isinstance(value, dict):
        redacted: dict[str, object] = {}
        for key, item in value.items():
            if isinstance(key, str) and _is_sensitive_name(key):
                secret = _secret_name(key)
                credential_refs.add(secret)
                redacted[key] = "{{secrets." + secret + "}}"
            else:
                redacted[key] = _redact_json(item, credential_refs)
        return redacted
    if isinstance(value, list):
        return [_redact_json(item, credential_refs) for item in value]
    return value


def _split_option(token: str) -> tuple[str, str | None]:
    if token.startswith("--") and "=" in token:
        option, value = token.split("=", 1)
        return option, value
    return token, None


def _parse_form(value: str, credential_refs: set[str]) -> MultipartPart:
    if "=" not in value:
        raise _reject()
    name, content = value.split("=", 1)
    if not name or content.startswith("<") or ";type=" in content.lower():
        raise _reject()
    if content.startswith("@"):
        path = content[1:]
        if not path:
            raise _reject()
        filename = (
            PureWindowsPath(path).name if "\\" in path else PurePosixPath(path).name
        )
        if not filename:
            filename = "uploaded-file"
        return MultipartPart(name=name, value=path, is_file=True, filename=filename)
    content, _ = _safe_value(name, content, credential_refs)
    return MultipartPart(name=name, value=content)


def _is_curl_start(line: str) -> bool:
    stripped = line.lstrip()
    return any(
        stripped == prefix
        or stripped.startswith(prefix + " ")
        or stripped.startswith(prefix + "\t")
        for prefix in ("curl", "curl.exe")
    )


def _has_continuation(line: str) -> bool:
    line = line.rstrip()
    if not line:
        return False
    quote: str | None = None
    index = 0
    while index < len(line):
        char = line[index]
        if char == "\\" and quote != "'":
            if index == len(line) - 1:
                return True
            index += 2
            continue
        if char in {"'", '"'}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
        index += 1
    return False


def parse_curl_document(document: str) -> tuple[CurlDocumentCandidate, ...]:
    """Find multiple supported cURL candidates in prose/JSON examples safely.

    Only lines beginning with ``curl`` or ``curl.exe`` are considered. The
    parser never evaluates commands, follows referenced paths, or returns the
    original command text. Continuation lines are included only when the prior
    line has an unquoted POSIX backslash-newline continuation.
    """
    if not isinstance(document, str) or len(document) > 262_144:
        raise ValueError("cURL document must be text no larger than 256 KiB")
    lines = document.splitlines()
    candidates = []
    index = 0
    while index < len(lines):
        if not _is_curl_start(lines[index]):
            index += 1
            continue
        start = index + 1
        command = [lines[index]]
        while _has_continuation(command[-1]) and index + 1 < len(lines):
            index += 1
            command.append(lines[index])
        end = index + 1
        try:
            parsed = parse_curl("\n".join(command))
            candidates.append(CurlDocumentCandidate(start, end, "supported", parsed))
        except (CurlImportError, ValueError, TypeError, RecursionError):
            candidates.append(
                CurlDocumentCandidate(
                    start, end, "unsupported", error_code="CURL_IMPORT_REJECTED"
                )
            )
        index += 1
    return tuple(candidates)


def parse_curl(command: str) -> CurlImportResult:
    """Convert supported cURL request syntax into a request draft, without execution."""

    if not isinstance(command, str) or not command.strip():
        raise _reject()
    had_html_space = bool(_HTML_SPACE.search(command))
    if had_html_space:
        # Rich-text copies sometimes encode indentation as &#x20;. Decode only
        # whitespace entities; arbitrary HTML decoding could alter shell syntax.
        command = _HTML_SPACE.sub(" ", command)
    command, fixed_url_escapes = re.subn(r"(?i)\b(https?)\\://", r"\1://", command)
    command = _remove_line_continuations(
        command, remove_inside_single_quotes=had_html_space
    )
    if _contains_shell_control(command):
        raise _reject()
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        raise _reject() from None
    if not tokens or tokens[0] != "curl":
        raise _reject()

    method: str | None = None
    raw_url: str | None = None
    raw_headers: list[str] = []
    raw_data: list[tuple[str, str]] = []
    raw_forms: list[str] = []
    redirect_requested = False
    insecure_tls_requested = False
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in {"-L", "--location"}:
            redirect_requested = True
            index += 1
            continue
        if token in {"-k", "--insecure"}:
            insecure_tls_requested = True
            index += 1
            continue
        option, inline_value = _split_option(token)
        kind = _OPTIONS_WITH_VALUE.get(option)
        if kind is None:
            if token.startswith("-"):
                raise _reject()
            if raw_url is not None:
                raise _reject()
            raw_url = token
            index += 1
            continue
        if inline_value is None:
            index += 1
            if index >= len(tokens):
                raise _reject()
            value = tokens[index]
        else:
            value = inline_value
        if kind == "request":
            if method is not None:
                raise _reject()
            method = value
        elif kind == "header":
            raw_headers.append(value)
        elif kind == "url":
            if raw_url is not None:
                raise _reject()
            raw_url = value
        elif kind in {"data", "data_file", "binary"}:
            if kind in {"data_file", "binary"} and value.startswith("@"):
                raise _reject()
            raw_data.append((kind, value))
        elif kind == "form":
            raw_forms.append(value)
        index += 1

    if raw_url is None:
        raise _reject()
    try:
        split = urlsplit(raw_url)
        if (
            split.scheme not in {"http", "https"}
            or not split.netloc
            or split.username is not None
            or split.password is not None
        ):
            raise ValueError
        _ = split.port  # Trigger urllib's invalid-port validation without retaining user information.
        if any(char in raw_url for char in "\r\n\t "):
            raise ValueError
        query = tuple(
            NameValue(name, value, _is_sensitive_name(name))
            for name, value in parse_qsl(split.query, keep_blank_values=True)
        )
    except ValueError:
        raise _reject() from None

    credential_refs: set[str] = set()
    safe_query: list[NameValue] = []
    for item in query:
        safe_value, sensitive = _safe_value(item.name, item.value, credential_refs)
        safe_query.append(NameValue(item.name, safe_value, sensitive))

    headers: list[NameValue] = []
    for raw_header in raw_headers:
        if ":" not in raw_header or any(char in raw_header for char in "\r\n"):
            raise _reject()
        name, value = raw_header.split(":", 1)
        name = name.strip()
        value = value.strip()
        if not name or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise _reject()
        safe_value, sensitive = _safe_value(name, value, credential_refs)
        headers.append(NameValue(name, safe_value, sensitive))

    body = RequestBody(BodyKind.NONE)
    warnings: list[str] = []
    if fixed_url_escapes:
        warnings.append(
            "Removed a copied backslash before the HTTP(S) URL scheme separator."
        )
    if insecure_tls_requested:
        warnings.append(
            "The cURL requested insecure TLS (-k/--insecure). Imported requests "
            "keep certificate verification enabled; configure a trusted internal CA if needed."
        )
    if redirect_requested:
        warnings.append(
            "cURL requested redirects; this import records the intent only. "
            "Redirects remain disabled until an authorized target policy is reviewed."
        )
    content_types = [
        header.value.lower()
        for header in headers
        if header.name.lower() == "content-type"
    ]
    has_json_type = any("application/json" in value for value in content_types)
    has_form_type = any(
        "application/x-www-form-urlencoded" in value for value in content_types
    )

    if raw_forms:
        if raw_data:
            raise _reject()
        parts = tuple(_parse_form(value, credential_refs) for value in raw_forms)
        if any(part.is_file for part in parts):
            warnings.append(
                "Multipart file path was retained only as an import hint; select a managed file before execution."
            )
        body = RequestBody(BodyKind.MULTIPART, parts=parts)
    elif raw_data:
        if any(kind == "binary" for kind, _ in raw_data) and (
            len(raw_data) != 1 or raw_forms
        ):
            raise _reject()
        if (
            len(raw_data) == 1
            and raw_data[0][0] == "binary"
            and not has_json_type
            and not has_form_type
        ):
            body = RequestBody(BodyKind.BINARY, value=raw_data[0][1])
        else:
            data_values = [value for _, value in raw_data]
            joined = "&".join(data_values)
            if has_json_type:
                try:
                    parsed = json.loads(joined)
                except (json.JSONDecodeError, TypeError):
                    raise _reject() from None
                else:
                    body = RequestBody(
                        BodyKind.JSON, value=_redact_json(parsed, credential_refs)
                    )
            elif has_form_type:
                safe_form: list[tuple[str, str]] = []
                for name, value in parse_qsl(joined, keep_blank_values=True):
                    safe_value, _ = _safe_value(name, value, credential_refs)
                    safe_form.append((name, safe_value))
                body = RequestBody(BodyKind.FORM, value=tuple(safe_form))
            else:
                body = RequestBody(BodyKind.TEXT, value=joined)

    request_url = urlunsplit((split.scheme, split.netloc, split.path or "/", "", ""))
    if method is None:
        method = "POST" if raw_data or raw_forms else "GET"
    try:
        step = RequestStep(
            step_id="request-1",
            name="Imported cURL request",
            method=method,
            url=request_url,
            query=tuple(safe_query),
            headers=tuple(headers),
            body=body,
        )
        request = RequestSpec((step,))
    except (TypeError, ValueError):
        raise _reject() from None

    return CurlImportResult(
        request=request,
        warnings=tuple(warnings),
        credential_refs=tuple(sorted(credential_refs)),
        redirect_requested=redirect_requested,
    )
