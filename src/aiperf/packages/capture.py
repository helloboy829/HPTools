"""Stream one effect Run into a versioned, independently verifiable capture ZIP."""

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import io
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4
from zipfile import ZipFile, ZIP_STORED

from aiperf.assets import AssetRecord, AssetStore
from aiperf.application.serialization import (
    assert_no_literal_credentials,
    decode_workflow,
    workflow_document,
)
from aiperf.packages.common import (
    BoundedArchive,
    PackageError,
    PackageLimits,
    digest_stream,
    publish,
    referenced_assets,
    require,
    safe_name,
)
from aiperf.persistence.run_store import RunStore, canonical, utc_now
from aiperf.reporting import effect_records, summarize


@contextmanager
def artifact_source(root: Path, artifact: dict):
    require(
        isinstance(artifact, dict)
        and set(artifact)
        == {
            "artifact_id",
            "storage_ref",
            "size_bytes",
            "source_bytes",
            "sha256",
            "complete",
        },
        "invalid_artifact_metadata",
    )
    identity = artifact["artifact_id"]
    require(
        isinstance(identity, str) and bool(re.fullmatch(r"[a-f0-9]{32}", identity)),
        "invalid_artifact_identity",
    )
    require(
        artifact["storage_ref"] == f"responses/{identity}.bin",
        "invalid_artifact_reference",
    )
    require(
        type(artifact["size_bytes"]) is int
        and artifact["size_bytes"] >= 0
        and type(artifact["source_bytes"]) is int
        and artifact["source_bytes"] >= 0
        and type(artifact["complete"]) is bool
        and isinstance(artifact["sha256"], str)
        and bool(re.fullmatch(r"[a-f0-9]{64}", artifact["sha256"])),
        "invalid_artifact_metadata",
    )
    path = root / artifact["storage_ref"]
    require(
        not path.is_symlink() and not path.parent.is_symlink(), "unsafe_artifact_path"
    )
    try:
        require(
            path.resolve(strict=True).is_relative_to(root.resolve()),
            "unsafe_artifact_path",
        )
        source = path.open("rb")
    except OSError:
        raise PackageError("ARTIFACT_UNAVAILABLE", "artifact_missing") from None
    try:
        count, digest = digest_stream(source, max_bytes=artifact["size_bytes"])
        if count != artifact["size_bytes"] or digest != artifact["sha256"]:
            raise PackageError("ARTIFACT_UNAVAILABLE", "artifact_hash_mismatch")
        source.seek(0)
        yield source
    except PackageError as error:
        if error.code == "PACKAGE_LIMIT_EXCEEDED":
            raise PackageError(
                "ARTIFACT_UNAVAILABLE", "artifact_size_changed"
            ) from None
        raise
    finally:
        source.close()


class _Writer:
    def __init__(self, archive, limits):
        self.archive = archive
        self.limits = limits
        self.entries = {}
        self.total = 0

    def add(
        self,
        name,
        source,
        *,
        complete=True,
        media_type="application/octet-stream",
        expected=None,
        payload=True,
    ):
        safe_name(name)
        require(name not in self.entries, "duplicate_payload")
        if len(self.entries) + 1 + (2 if payload else 0) > self.limits.max_files:
            raise PackageError("PACKAGE_LIMIT_EXCEEDED", "file_count_limit")
        count = 0
        digest = hashlib.sha256()
        with self.archive.open(name, "w", force_zip64=True) as target:
            while chunk := source.read(64 * 1024):
                count += len(chunk)
                if (
                    count > self.limits.max_file_bytes
                    or self.total + len(chunk) > self.limits.max_total_bytes
                ):
                    raise PackageError("PACKAGE_LIMIT_EXCEEDED", "payload_size_limit")
                self.total += len(chunk)
                digest.update(chunk)
                target.write(chunk)
        entry = {
            "path": name,
            "size_bytes": count,
            "sha256": digest.hexdigest(),
            "media_type": media_type,
            "complete": complete,
        }
        if expected is not None:
            require(
                (count, entry["sha256"]) == expected, "source_changed_during_export"
            )
        self.entries[name] = entry
        return entry


def export_capture(
    store: RunStore,
    destination: Path,
    limits: PackageLimits,
    *,
    include_assets: bool = False,
    asset_store: AssetStore | None = None,
    allow_missing: bool = False,
) -> dict:
    """No network calls; a failed export never changes Run outcomes or retries."""
    if (
        not isinstance(destination, Path)
        or not destination.is_absolute()
        or not isinstance(limits, PackageLimits)
    ):
        raise ValueError("export requires an absolute destination and validated limits")
    if type(include_assets) is not bool or type(allow_missing) is not bool:
        raise ValueError("export flags must be boolean")
    snapshot, snapshot_hash = store.snapshot()
    require(
        snapshot.get("format") == "aiperf-local-effect/1",
        "only_effect_runs_can_be_exported",
    )
    workflow_document(decode_workflow(snapshot["workflow"]))
    for case in snapshot["cases"]:
        assert_no_literal_credentials(case)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination = destination.parent.resolve() / destination.name
    require(
        not destination.is_relative_to(store.root.resolve()), "destination_inside_run"
    )
    if asset_store is not None:
        require(
            not destination.is_relative_to(asset_store.root.resolve()),
            "destination_inside_asset_store",
        )
    if destination.exists() or destination.is_symlink():
        raise PackageError("EXPORT_EXISTS", "destination_exists")
    require(
        not include_assets or isinstance(asset_store, AssetStore),
        "asset_store_required",
    )
    summary = summarize(store)
    record_count = attempt_count = step_count = missing = 0
    artifacts_complete = True
    selected = {}
    artifact_states = {}
    try:
        with tempfile.TemporaryDirectory(
            prefix="capture-export-", dir=destination.parent
        ) as temporary:
            staging = Path(temporary)
            archive_path = staging / "capture.zip"
            with archive_path.open("w+b") as handle:
                with ZipFile(
                    BoundedArchive(handle, limits.max_archive_bytes),
                    "w",
                    compression=ZIP_STORED,
                ) as archive:
                    writer = _Writer(archive, limits)
                    writer.add(
                        "snapshot.json",
                        io.BytesIO(canonical(snapshot)),
                        media_type="application/json",
                    )
                    for name, rows in (
                        ("dataset.jsonl", iter(snapshot["cases"])),
                        ("attempts.jsonl", store.iter_attempts()),
                    ):
                        file = staging / name
                        with file.open("wb") as target:
                            for row in rows:
                                if name == "attempts.jsonl":
                                    row = dict(row, run_id=snapshot["run_id"])
                                    if row["status"] == "running":
                                        row["status"] = "interrupted"
                                        row["error_code"] = "INTERRUPTED"
                                    attempt_count += 1
                                data = canonical(row) + b"\n"
                                if target.tell() + len(data) > limits.max_file_bytes:
                                    raise PackageError(
                                        "PACKAGE_LIMIT_EXCEEDED", "metadata_size_limit"
                                    )
                                target.write(data)
                        with file.open("rb") as source:
                            writer.add(name, source, media_type="application/x-ndjson")
                    steps_file = staging / "steps.jsonl"
                    with steps_file.open("wb") as target:
                        for step in store.iter_records():
                            step = deepcopy(step)
                            step["run_id"] = snapshot["run_id"]
                            if step["status"] == "running":
                                step["status"] = "interrupted"
                            key = (step["case_id"], step["attempt_index"])
                            selected[key] = (
                                selected.get(key, True)
                                and step["status"] == "completed"
                            )
                            for field, folder in (
                                ("input", "inputs"),
                                ("output", "outputs"),
                            ):
                                artifact = step.get(field)
                                if artifact is None:
                                    selected[key] = False
                                    continue
                                reference = (
                                    f"{folder}/{artifact.get('artifact_id', '')}.bin"
                                )
                                available = True
                                previous = artifact_states.get(reference)
                                if previous is not None:
                                    require(
                                        previous[0] == artifact,
                                        "conflicting_artifact_metadata",
                                    )
                                    available = previous[1]
                                else:
                                    try:
                                        with artifact_source(
                                            store.root, artifact
                                        ) as source:
                                            writer.add(
                                                reference,
                                                source,
                                                complete=artifact["complete"],
                                                expected=(
                                                    artifact["size_bytes"],
                                                    artifact["sha256"],
                                                ),
                                            )
                                    except PackageError as error:
                                        if (
                                            not allow_missing
                                            or error.code != "ARTIFACT_UNAVAILABLE"
                                        ):
                                            raise
                                        available = False
                                        missing += 1
                                    artifact_states[reference] = (
                                        deepcopy(artifact),
                                        available,
                                    )
                                step[field] = dict(
                                    artifact, storage_ref=reference, available=available
                                )
                                selected[key] = (
                                    selected[key] and available and artifact["complete"]
                                )
                                artifacts_complete = (
                                    artifacts_complete
                                    and available
                                    and artifact["complete"]
                                )
                            data = canonical(step) + b"\n"
                            if target.tell() + len(data) > limits.max_file_bytes:
                                raise PackageError(
                                    "PACKAGE_LIMIT_EXCEEDED", "metadata_size_limit"
                                )
                            target.write(data)
                            step_count += 1
                    with steps_file.open("rb") as source:
                        writer.add(
                            "steps.jsonl", source, media_type="application/x-ndjson"
                        )
                    records_file = staging / "records.jsonl"
                    all_collected = True
                    with records_file.open("wb") as target:
                        for record in effect_records(store, snapshot):
                            record_count += 1
                            record["collection_complete"] = record[
                                "status"
                            ] == "completed" and selected.get(
                                (record["case_id"], record["selected_attempt_index"]),
                                False,
                            )
                            all_collected = (
                                all_collected and record["collection_complete"]
                            )
                            data = canonical(record) + b"\n"
                            if target.tell() + len(data) > limits.max_file_bytes:
                                raise PackageError(
                                    "PACKAGE_LIMIT_EXCEEDED", "metadata_size_limit"
                                )
                            target.write(data)
                    with records_file.open("rb") as source:
                        writer.add(
                            "records.jsonl", source, media_type="application/x-ndjson"
                        )
                    writer.add(
                        "summary.json",
                        io.BytesIO(canonical(summary)),
                        media_type="application/json",
                    )
                    if include_assets:
                        references = referenced_assets(snapshot)
                        for identity, metadata in sorted(
                            snapshot["transport"]["assets"].items()
                        ):
                            if identity not in references:
                                continue
                            record = AssetRecord(**metadata)
                            require(
                                identity == record.asset_id, "asset_identity_mismatch"
                            )
                            with asset_store.open(record) as source:
                                writer.add(
                                    f"assets/{identity}",
                                    source,
                                    expected=(record.size_bytes, record.sha256),
                                )
                    manifest = {
                        "format": "aiperf-capture",
                        "schema_version": "1.3",
                        "package_id": uuid4().hex,
                        "run_id": snapshot["run_id"],
                        "created_at_utc": utc_now(),
                        "test_kind": "effect",
                        "source_snapshot_sha256": snapshot_hash,
                        "all_cases_collected": all_collected,
                        "capture_complete": all_collected and artifacts_complete,
                        "record_count": record_count,
                        "attempt_count": attempt_count,
                        "step_count": step_count,
                        "missing_artifacts": missing,
                        "assets_included": include_assets,
                        "files": list(writer.entries.values()),
                    }
                    manifest_entry = writer.add(
                        "manifest.json",
                        io.BytesIO(canonical(manifest)),
                        media_type="application/json",
                        payload=False,
                    )
                    checksums = "".join(
                        f"{entry['sha256']}  {entry['path']}\n"
                        for entry in (*manifest["files"], manifest_entry)
                    )
                    writer.add(
                        "checksums.sha256",
                        io.BytesIO(checksums.encode("utf-8")),
                        media_type="text/plain",
                        payload=False,
                    )
                handle.flush()
                os.fsync(handle.fileno())
            from aiperf.packages.validation import validate_capture

            validate_capture(archive_path, limits)
            publish(archive_path, destination)
        return {
            "run_id": snapshot["run_id"],
            "package_id": manifest["package_id"],
            "capture_complete": manifest["capture_complete"],
            "all_cases_collected": all_collected,
            "record_count": record_count,
            "missing_artifacts": missing,
            "size_bytes": destination.stat().st_size,
        }
    except PackageError:
        raise
    except (OSError, ValueError, TypeError, KeyError):
        raise PackageError("EXPORT_FAILED", "capture_could_not_be_published") from None
