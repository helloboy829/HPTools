"""Workspace-local, editable dataset catalog with optional source revisions."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from uuid import uuid4

from aiperf.datasets.models import DatasetFormat
from aiperf.datasets.reader import iter_dataset_cases

_ID = re.compile(r"^[0-9a-f]{32}$")
_HASH = re.compile(r"^[0-9a-f]{64}$")
_FORMAT_SUFFIX = {
    DatasetFormat.CSV: "csv",
    DatasetFormat.JSON: "json",
    DatasetFormat.JSONL: "jsonl",
}
_MANIFEST_FIELDS = {
    "format",
    "dataset_id",
    "name",
    "source_format",
    "source_sha256",
    "case_count",
    "created_at_utc",
    "updated_at_utc",
    "revisions",
}


@dataclass(frozen=True, slots=True)
class DatasetRevision:
    revision_id: str
    source_sha256: str
    source_format: DatasetFormat
    case_count: int
    created_at_utc: str


@dataclass(frozen=True, slots=True)
class DatasetRecord:
    dataset_id: str
    name: str
    source_format: DatasetFormat
    source_sha256: str
    case_count: int
    created_at_utc: str
    updated_at_utc: str
    revisions: tuple[DatasetRevision, ...] = ()


class DatasetCatalog:
    """Persist editable datasets below an explicit root; revisions are opt-in.

    Source blobs are content-addressed and manifests are atomically replaced. A
    Run must persist its own snapshot; it must not depend on the current catalog
    pointer continuing to reference the same source.
    """

    def __init__(
        self,
        root: Path,
        *,
        max_source_bytes: int = 32 * 1024 * 1024,
        max_cases: int = 100_000,
    ) -> None:
        if not isinstance(root, Path) or not root.is_absolute():
            raise ValueError("dataset catalog root must be an absolute Path")
        if type(max_source_bytes) is not int or max_source_bytes < 1:
            raise ValueError("max_source_bytes must be a positive integer")
        if type(max_cases) is not int or max_cases < 1:
            raise ValueError("max_cases must be a positive integer")
        self.root = root
        self.max_source_bytes = max_source_bytes
        self.max_cases = max_cases
        self._lock = threading.RLock()

    def create(
        self, name: str, source_format: DatasetFormat, source: bytes
    ) -> DatasetRecord:
        if not isinstance(source, bytes):
            raise TypeError("dataset source must be bytes")
        with tempfile.TemporaryDirectory(prefix="aiperf-dataset-create-") as temporary:
            source_path = Path(temporary) / "source"
            source_path.write_bytes(source)
            return self.create_from_path(name, source_format, source_path)

    def create_from_path(
        self, name: str, source_format: DatasetFormat, source_path: Path
    ) -> DatasetRecord:
        name = self._validate_name(name)
        source_format = self._format(source_format)
        case_count, source_hash = self._validate_source_path(source_path, source_format)
        now = self._now()
        record = DatasetRecord(
            uuid4().hex, name, source_format, source_hash, case_count, now, now
        )
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            if self.root.is_symlink() or self.root.resolve(strict=True) != self.root:
                raise ValueError("dataset catalog root is invalid")
            destination = self.root / record.dataset_id
            with tempfile.TemporaryDirectory(
                prefix=".creating-", dir=self.root
            ) as temporary:
                staged = Path(temporary)
                self._store_source_path(staged, source_path, source_hash, source_format)
                self._write_manifest(staged, record)
                os.replace(staged, destination)
        return record

    def update(
        self,
        dataset_id: str,
        source_format: DatasetFormat,
        source: bytes,
        *,
        save_revision: bool = False,
        name: str | None = None,
    ) -> DatasetRecord:
        if not isinstance(source, bytes):
            raise TypeError("dataset source must be bytes")
        with tempfile.TemporaryDirectory(prefix="aiperf-dataset-update-") as temporary:
            source_path = Path(temporary) / "source"
            source_path.write_bytes(source)
            return self.update_from_path(
                dataset_id,
                source_format,
                source_path,
                save_revision=save_revision,
                name=name,
            )

    def update_from_path(
        self,
        dataset_id: str,
        source_format: DatasetFormat,
        source_path: Path,
        *,
        save_revision: bool = False,
        name: str | None = None,
    ) -> DatasetRecord:
        self._validate_id(dataset_id)
        if type(save_revision) is not bool:
            raise ValueError("save_revision must be a boolean")
        source_format = self._format(source_format)
        case_count, source_hash = self._validate_source_path(source_path, source_format)
        with self._lock:
            directory = self._dataset_dir(dataset_id)
            previous = self.get(dataset_id)
            revisions = list(previous.revisions)
            if save_revision:
                revisions.append(
                    DatasetRevision(
                        uuid4().hex,
                        previous.source_sha256,
                        previous.source_format,
                        previous.case_count,
                        self._now(),
                    )
                )
            updated = DatasetRecord(
                dataset_id,
                previous.name if name is None else self._validate_name(name),
                source_format,
                source_hash,
                case_count,
                previous.created_at_utc,
                self._now(),
                tuple(revisions),
            )
            self._store_source_path(directory, source_path, source_hash, source_format)
            self._write_manifest(directory, updated)
            self._collect_unreferenced_sources(directory, updated)
            return updated

    def get(self, dataset_id: str) -> DatasetRecord:
        self._validate_id(dataset_id)
        directory = self._dataset_dir(dataset_id)
        manifest_path = directory / "manifest.json"
        if (
            manifest_path.is_symlink()
            or manifest_path.resolve(strict=True) != manifest_path
        ):
            raise ValueError("dataset manifest path is invalid")
        document = self._read_manifest(manifest_path)
        if document["dataset_id"] != dataset_id:
            raise ValueError("dataset manifest identity mismatch")
        return self._record(document)

    def list(self) -> tuple[DatasetRecord, ...]:
        if not self.root.exists():
            return ()
        if self.root.is_symlink() or self.root.resolve(strict=True) != self.root:
            raise ValueError("dataset catalog root is invalid")
        records = []
        for directory in self.root.iterdir():
            if not _ID.fullmatch(directory.name):
                continue
            records.append(self.get(directory.name))
        return tuple(
            sorted(records, key=lambda item: (item.name.casefold(), item.dataset_id))
        )

    def read_source(self, dataset_id: str, *, revision_id: str | None = None) -> bytes:
        record = self.get(dataset_id)
        if revision_id is None:
            digest, source_format = record.source_sha256, record.source_format
        else:
            self._validate_id(revision_id)
            revision = next(
                (item for item in record.revisions if item.revision_id == revision_id),
                None,
            )
            if revision is None:
                raise KeyError("dataset revision is unavailable")
            digest, source_format = revision.source_sha256, revision.source_format
        path = self._source_path(self._dataset_dir(dataset_id), digest, source_format)
        if path.is_symlink() or path.resolve(strict=True) != path:
            raise ValueError("dataset source path is invalid")
        data = path.read_bytes()
        if (
            len(data) > self.max_source_bytes
            or hashlib.sha256(data).hexdigest() != digest
        ):
            raise ValueError("dataset source integrity check failed")
        return data

    def _validate_source_path(
        self, source_path: Path, source_format: DatasetFormat
    ) -> tuple[int, str]:
        if not isinstance(source_path, Path) or not source_path.is_absolute():
            raise ValueError("dataset source path must be absolute")
        if source_path.is_symlink() or not source_path.is_file():
            raise ValueError("dataset source must be a regular file")
        root = source_path.parent.resolve(strict=True)
        if source_path.resolve(strict=True) != source_path:
            raise ValueError("dataset source path is invalid")
        digest = hashlib.sha256()
        total = 0
        with source_path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                total += len(chunk)
                if total > self.max_source_bytes:
                    raise ValueError("dataset source exceeds configured size limit")
                digest.update(chunk)
        count = 0
        for _case in iter_dataset_cases(source_path, source_format, dataset_root=root):
            count += 1
            if count > self.max_cases:
                raise ValueError("dataset exceeds configured case limit")
        if count == 0:
            raise ValueError("dataset must contain at least one case")
        return count, digest.hexdigest()

    def _dataset_dir(self, dataset_id: str, *, create: bool = False) -> Path:
        directory = self.root / dataset_id
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
            if self.root.is_symlink() or self.root.resolve(strict=True) != self.root:
                raise ValueError("dataset catalog root is invalid")
            directory.mkdir(exist_ok=False)
        if (
            directory.is_symlink()
            or not directory.is_dir()
            or directory.resolve(strict=True) != directory
        ):
            raise ValueError("dataset directory is invalid")
        return directory

    def _store_source_path(
        self,
        directory: Path,
        source_path: Path,
        digest: str,
        source_format: DatasetFormat,
    ) -> None:
        path = self._source_path(directory, digest, source_format)
        if path.exists():
            if path.is_symlink() or self._hash_file(path) != digest:
                raise ValueError("content-addressed dataset source is invalid")
            return
        descriptor, temporary_name = tempfile.mkstemp(prefix="source-", dir=directory)
        temporary = Path(temporary_name)
        copied_digest = hashlib.sha256()
        total = 0
        try:
            with (
                source_path.open("rb") as source,
                os.fdopen(descriptor, "wb") as target,
            ):
                while chunk := source.read(1024 * 1024):
                    total += len(chunk)
                    if total > self.max_source_bytes:
                        raise ValueError("dataset source exceeds configured size limit")
                    copied_digest.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            if copied_digest.hexdigest() != digest:
                raise ValueError("dataset source changed during import")
            try:
                os.link(temporary, path)
            except FileExistsError:
                if path.is_symlink() or self._hash_file(path) != digest:
                    raise ValueError("content-addressed dataset source is invalid")
            except OSError:
                if path.exists():
                    raise
                os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def _hash_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    def _collect_unreferenced_sources(
        self, directory: Path, record: DatasetRecord
    ) -> None:
        referenced = {(record.source_sha256, record.source_format)}
        referenced.update(
            (revision.source_sha256, revision.source_format)
            for revision in record.revisions
        )
        for path in directory.iterdir():
            if path.name == "manifest.json" or path.name.startswith(
                ("manifest-", "source-")
            ):
                continue
            suffix = path.suffix.lstrip(".")
            if suffix not in _FORMAT_SUFFIX.values():
                continue
            try:
                source_format = DatasetFormat(suffix)
            except ValueError:
                continue
            if (path.stem, source_format) not in referenced:
                if path.is_symlink():
                    raise ValueError("dataset source path is invalid")
                path.unlink(missing_ok=True)

    @staticmethod
    def _source_path(
        directory: Path, digest: str, source_format: DatasetFormat
    ) -> Path:
        if not _HASH.fullmatch(digest):
            raise ValueError("invalid dataset source hash")
        return directory / (digest + "." + _FORMAT_SUFFIX[source_format])

    def _write_manifest(self, directory: Path, record: DatasetRecord) -> None:
        document = {
            "format": "aiperf-dataset/1",
            "dataset_id": record.dataset_id,
            "name": record.name,
            "source_format": record.source_format.value,
            "source_sha256": record.source_sha256,
            "case_count": record.case_count,
            "created_at_utc": record.created_at_utc,
            "updated_at_utc": record.updated_at_utc,
            "revisions": [
                {
                    "revision_id": item.revision_id,
                    "source_sha256": item.source_sha256,
                    "source_format": item.source_format.value,
                    "case_count": item.case_count,
                    "created_at_utc": item.created_at_utc,
                }
                for item in record.revisions
            ],
        }
        payload = json.dumps(
            document,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        descriptor, temporary_name = tempfile.mkstemp(prefix="manifest-", dir=directory)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as target:
                target.write(payload)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, directory / "manifest.json")
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def _read_manifest(path: Path) -> dict:
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate manifest field")
                result[key] = value
            return result

        with path.open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("dataset manifest exceeds size limit")
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        if not isinstance(document, dict) or set(document) != _MANIFEST_FIELDS:
            raise ValueError("dataset manifest fields are invalid")
        if document["format"] != "aiperf-dataset/1":
            raise ValueError("unsupported dataset manifest")
        return document

    @staticmethod
    def _record(document: dict) -> DatasetRecord:
        if not isinstance(document["revisions"], list):
            raise ValueError("dataset revisions are invalid")
        revisions = []
        for item in document["revisions"]:
            if not isinstance(item, dict) or set(item) != {
                "revision_id",
                "source_sha256",
                "source_format",
                "case_count",
                "created_at_utc",
            }:
                raise ValueError("dataset revision fields are invalid")
            revisions.append(
                DatasetRevision(
                    item["revision_id"],
                    item["source_sha256"],
                    DatasetFormat(item["source_format"]),
                    item["case_count"],
                    item["created_at_utc"],
                )
            )
        revisions = tuple(revisions)
        record = DatasetRecord(
            document["dataset_id"],
            DatasetCatalog._validate_name(document["name"]),
            DatasetFormat(document["source_format"]),
            document["source_sha256"],
            document["case_count"],
            document["created_at_utc"],
            document["updated_at_utc"],
            revisions,
        )
        DatasetCatalog._validate_id(record.dataset_id)
        for revision in revisions:
            DatasetCatalog._validate_id(revision.revision_id)
            if (
                not _HASH.fullmatch(revision.source_sha256)
                or type(revision.case_count) is not int
                or revision.case_count < 1
            ):
                raise ValueError("dataset revision metadata is invalid")
        if (
            not _HASH.fullmatch(record.source_sha256)
            or type(record.case_count) is not int
            or record.case_count < 1
        ):
            raise ValueError("dataset metadata is invalid")
        return record

    @staticmethod
    def _validate_id(dataset_id: str) -> None:
        if not isinstance(dataset_id, str) or not _ID.fullmatch(dataset_id):
            raise ValueError("invalid dataset identifier")

    @staticmethod
    def _validate_name(name: str) -> str:
        if not isinstance(name, str):
            raise TypeError("dataset name must be a string")
        name = name.strip()
        if not name or len(name) > 200 or any(ord(char) < 32 for char in name):
            raise ValueError("dataset name must contain 1..200 printable characters")
        return name

    @staticmethod
    def _format(source_format: DatasetFormat) -> DatasetFormat:
        try:
            return DatasetFormat(source_format)
        except (ValueError, TypeError):
            raise ValueError("unsupported dataset format") from None

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
