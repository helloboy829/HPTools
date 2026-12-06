"""Resource-bounded, platform-neutral package primitives; no extraction."""

from dataclasses import dataclass
import hashlib
import json
from math import isfinite
import os
from pathlib import PurePosixPath
import re
import unicodedata

from aiperf.errors import AIperfError


class PackageError(AIperfError):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(code, "Capture package operation failed", {"reason": reason})


@dataclass(frozen=True, slots=True)
class PackageLimits:
    max_files: int
    max_file_bytes: int
    max_total_bytes: int
    max_archive_bytes: int
    max_compression_ratio: float

    def __post_init__(self):
        for value in (
            self.max_files,
            self.max_file_bytes,
            self.max_total_bytes,
            self.max_archive_bytes,
        ):
            if type(value) is not int or value < 1:
                raise ValueError("package limits must be positive integers")
        if (
            type(self.max_compression_ratio) not in (int, float)
            or not isfinite(self.max_compression_ratio)
            or self.max_compression_ratio < 1
        ):
            raise ValueError("compression ratio limit must be finite and at least 1")


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise PackageError("CAPTURE_INVALID", reason)


def safe_name(name: str) -> str:
    require(
        isinstance(name, str) and bool(name) and "\\" not in name and ":" not in name,
        "invalid_member_path",
    )
    require(not any(ord(c) < 32 or ord(c) == 127 for c in name), "invalid_member_path")
    path = PurePosixPath(name)
    require(
        not path.is_absolute()
        and str(path) == name
        and all(part not in {"", ".", ".."} for part in path.parts),
        "invalid_member_path",
    )
    require(
        all(
            not p.endswith((" ", "."))
            and not re.fullmatch(
                r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", p, re.I
            )
            and not any(c in '<>"|?*' for c in p)
            for p in path.parts
        ),
        "nonportable_member_path",
    )
    return unicodedata.normalize("NFC", name).casefold()


def strict_json(data: bytes):
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    def number(value):
        parsed = float(value)
        if not isfinite(parsed):
            raise ValueError
        return parsed

    def constant(value):
        raise ValueError

    try:
        return json.loads(
            data.decode("utf-8"),
            object_pairs_hook=pairs,
            parse_float=number,
            parse_constant=constant,
        )
    except (ValueError, UnicodeError, RecursionError):
        raise PackageError("CAPTURE_INVALID", "invalid_json") from None


def referenced_assets(snapshot: dict) -> set[str]:
    allowed = set(snapshot["transport"]["assets"])
    found = set()

    def visit(value):
        if isinstance(value, str) and value in allowed:
            found.add(value)
        elif isinstance(value, dict):
            for item in value.values():
                visit(item)
        elif isinstance(value, (tuple, list)):
            for item in value:
                visit(item)

    visit(snapshot["cases"])
    visit(snapshot["workflow"])
    return found


def digest_stream(source, *, max_bytes: int):
    digest = hashlib.sha256()
    count = 0
    while chunk := source.read(min(64 * 1024, max_bytes - count + 1)):
        count += len(chunk)
        if count > max_bytes:
            raise PackageError("PACKAGE_LIMIT_EXCEEDED", "file_size_limit")
        digest.update(chunk)
    return count, digest.hexdigest()


def publish(temporary, destination):
    try:
        os.link(temporary, destination)
    except FileExistsError:
        raise PackageError("EXPORT_EXISTS", "destination_exists") from None
    except (OSError, NotImplementedError):
        if os.name != "nt":
            raise
        try:
            os.rename(temporary, destination)
        except FileExistsError:
            raise PackageError("EXPORT_EXISTS", "destination_exists") from None
    temporary.unlink(missing_ok=True)


class BoundedArchive:
    def __init__(self, handle, maximum):
        self.handle = handle
        self.maximum = maximum

    def write(self, data):
        if self.handle.tell() + len(data) > self.maximum:
            raise PackageError("PACKAGE_LIMIT_EXCEEDED", "archive_size_limit")
        return self.handle.write(data)

    def seek(self, *args):
        return self.handle.seek(*args)

    def tell(self):
        return self.handle.tell()

    def flush(self):
        return self.handle.flush()
