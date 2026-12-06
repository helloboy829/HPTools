"""Independent, bounded validation of capture 1.3, with no extraction or network."""

from collections import Counter
from datetime import datetime, timedelta
from math import isfinite
import re
import sqlite3
import stat
from pathlib import Path
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED, ZIP_STORED
from zlib import error as ZlibError

from aiperf.application.serialization import (
    assert_no_literal_credentials,
    decode_workflow,
    workflow_document,
)
from aiperf.assets import AssetRecord
from aiperf.packages.common import (
    PackageError,
    PackageLimits,
    digest_stream,
    referenced_assets,
    require,
    safe_name,
    strict_json,
)
from aiperf.persistence.run_store import canonical
from aiperf.workflows.models import identifier


_METADATA = {
    "snapshot.json",
    "dataset.jsonl",
    "records.jsonl",
    "attempts.jsonl",
    "steps.jsonl",
    "summary.json",
}
_MANIFEST = {
    "format",
    "schema_version",
    "package_id",
    "run_id",
    "created_at_utc",
    "test_kind",
    "source_snapshot_sha256",
    "capture_complete",
    "all_cases_collected",
    "record_count",
    "attempt_count",
    "step_count",
    "missing_artifacts",
    "assets_included",
    "files",
}
_ARTIFACT = {
    "artifact_id",
    "storage_ref",
    "size_bytes",
    "source_bytes",
    "sha256",
    "complete",
    "available",
}


def _utc(value, *, nullable=False):
    if value is None and nullable:
        return
    require(isinstance(value, str), "invalid_timestamp")
    require(
        datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset()
        == timedelta(0),
        "timestamp_must_be_utc",
    )


def _error(value):
    require(
        value is None
        or isinstance(value, str)
        and bool(re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", value)),
        "invalid_error_code",
    )


def _rows(archive, name, limits):
    with archive.open(name) as source:
        while line := source.readline(min(limits.max_file_bytes, 16 * 1024 * 1024) + 1):
            require(
                len(line) <= min(limits.max_file_bytes, 16 * 1024 * 1024)
                and line.endswith(b"\n"),
                "invalid_or_oversized_jsonl_record",
            )
            value = strict_json(line)
            require(isinstance(value, dict), "jsonl_record_not_object")
            yield value


def validate_capture(path: Path, limits: PackageLimits) -> dict:
    if (
        not isinstance(path, Path)
        or not path.is_absolute()
        or not isinstance(limits, PackageLimits)
    ):
        raise ValueError(
            "validation requires an absolute package path and validated limits"
        )
    try:
        db = sqlite3.connect("")
    except sqlite3.Error:
        raise PackageError(
            "CAPTURE_INVALID", "validation_scratch_database_unavailable"
        ) from None
    try:
        require(not path.is_symlink() and path.is_file(), "invalid_archive_path")
        if path.stat().st_size > limits.max_archive_bytes:
            raise PackageError("PACKAGE_LIMIT_EXCEEDED", "archive_size_limit")
        with ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > limits.max_files:
                raise PackageError("PACKAGE_LIMIT_EXCEEDED", "file_count_limit")
            normalized = set()
            members = {}
            total = 0
            for info in infos:
                require(info.orig_filename == info.filename, "invalid_member_path")
                normalized_name = safe_name(info.filename)
                require(
                    normalized_name not in normalized, "duplicate_or_casefolded_member"
                )
                normalized.add(normalized_name)
                require(
                    not info.is_dir()
                    and stat.S_IFMT(info.external_attr >> 16) in {0, stat.S_IFREG}
                    and not info.flag_bits & 1,
                    "links_directories_or_encryption_not_supported",
                )
                require(
                    info.compress_type in {ZIP_STORED, ZIP_DEFLATED},
                    "unsupported_compression",
                )
                total += info.file_size
                if (
                    info.file_size > limits.max_file_bytes
                    or total > limits.max_total_bytes
                    or info.file_size / max(1, info.compress_size)
                    > limits.max_compression_ratio
                ):
                    raise PackageError(
                        "PACKAGE_LIMIT_EXCEEDED",
                        "expanded_size_or_compression_ratio_limit",
                    )
                require(
                    info.filename in _METADATA | {"manifest.json", "checksums.sha256"}
                    or bool(
                        re.fullmatch(
                            r"(?:inputs|outputs)/[a-f0-9]{32}\.bin|assets/[a-f0-9]{64}",
                            info.filename,
                        )
                    ),
                    "unknown_payload_path",
                )
                members[info.filename] = info
            require(
                _METADATA | {"manifest.json", "checksums.sha256"} <= members.keys(),
                "required_file_missing",
            )
            manifest = strict_json(archive.read("manifest.json"))
            require(
                isinstance(manifest, dict) and set(manifest) == _MANIFEST,
                "invalid_manifest_fields",
            )
            require(
                manifest["format"] == "aiperf-capture"
                and manifest["schema_version"] == "1.3"
                and manifest["test_kind"] == "effect",
                "unsupported_capture_version",
            )
            identifier(manifest["run_id"])
            require(
                isinstance(manifest["package_id"], str)
                and bool(re.fullmatch(r"[a-f0-9]{32}", manifest["package_id"])),
                "invalid_package_id",
            )
            created = datetime.fromisoformat(
                manifest["created_at_utc"].replace("Z", "+00:00")
            )
            require(created.utcoffset() == timedelta(0), "timestamp_must_be_utc")
            require(
                all(
                    type(manifest[k]) is bool
                    for k in (
                        "capture_complete",
                        "all_cases_collected",
                        "assets_included",
                    )
                ),
                "invalid_manifest_flags",
            )
            require(
                all(
                    type(manifest[k]) is int and manifest[k] >= 0
                    for k in (
                        "record_count",
                        "attempt_count",
                        "step_count",
                        "missing_artifacts",
                    )
                ),
                "invalid_manifest_counts",
            )
            require(isinstance(manifest["files"], list), "invalid_file_manifest")
            files = {}
            for entry in manifest["files"]:
                require(
                    isinstance(entry, dict)
                    and set(entry)
                    == {"path", "size_bytes", "sha256", "media_type", "complete"},
                    "invalid_file_entry",
                )
                name = entry["path"]
                require(
                    name in members
                    and name not in files
                    and name not in {"manifest.json", "checksums.sha256"},
                    "file_membership_mismatch",
                )
                require(
                    type(entry["size_bytes"]) is int
                    and entry["size_bytes"] >= 0
                    and type(entry["complete"]) is bool
                    and isinstance(entry["media_type"], str)
                    and bool(entry["media_type"])
                    and isinstance(entry["sha256"], str)
                    and bool(re.fullmatch(r"[a-f0-9]{64}", entry["sha256"])),
                    "invalid_file_metadata",
                )
                files[name] = entry
            require(
                set(files) == set(members) - {"manifest.json", "checksums.sha256"},
                "undeclared_or_missing_file",
            )
            hashes = {}
            for name in members:
                with archive.open(name) as source:
                    size, digest = digest_stream(
                        source, max_bytes=limits.max_file_bytes
                    )
                require(size == members[name].file_size, "declared_zip_size_mismatch")
                hashes[name] = digest
                if name in files:
                    require(
                        size == files[name]["size_bytes"]
                        and digest == files[name]["sha256"],
                        "payload_hash_mismatch",
                    )
            checksums = {}
            for line in archive.read("checksums.sha256").decode("utf-8").splitlines():
                match = re.fullmatch(r"([a-f0-9]{64})  (.+)", line)
                require(
                    match is not None and match[2] not in checksums,
                    "invalid_checksum_manifest",
                )
                checksums[match[2]] = match[1]
            require(
                checksums
                == {
                    name: digest
                    for name, digest in hashes.items()
                    if name != "checksums.sha256"
                },
                "checksum_manifest_mismatch",
            )
            require(
                all(files[name]["complete"] for name in _METADATA),
                "metadata_must_be_complete",
            )
            snapshot = strict_json(archive.read("snapshot.json"))
            require(
                isinstance(snapshot, dict)
                and snapshot.get("format") == "aiperf-local-effect/1"
                and snapshot.get("run_id") == manifest["run_id"]
                and hashes["snapshot.json"] == manifest["source_snapshot_sha256"],
                "source_snapshot_mismatch",
            )
            spec = decode_workflow(snapshot["workflow"])
            workflow_document(spec)
            cases = snapshot["cases"]
            require(isinstance(cases, list) and bool(cases), "empty_or_invalid_dataset")
            case_ids = set()
            ordinals = {}
            for case in cases:
                require(
                    isinstance(case, dict)
                    and isinstance(case.get("case_id"), str)
                    and bool(case["case_id"].strip())
                    and case["case_id"] not in case_ids,
                    "invalid_or_duplicate_case",
                )
                assert_no_literal_credentials(case)
                require(
                    type(case.get("ordinal")) is int and case["ordinal"] >= 1,
                    "invalid_case_ordinal",
                )
                case_ids.add(case["case_id"])
                ordinals[case["case_id"]] = case["ordinal"]
            dataset = _rows(archive, "dataset.jsonl", limits)
            for case in cases:
                require(next(dataset, None) == case, "dataset_snapshot_mismatch")
            require(
                next(dataset, None) is None and manifest["record_count"] == len(cases),
                "dataset_count_mismatch",
            )
            db.executescript("""
                CREATE TABLE attempts(case_id TEXT, ix INTEGER, status TEXT, error TEXT, PRIMARY KEY(case_id,ix));
                CREATE TABLE steps(case_id TEXT, ix INTEGER, step_id TEXT, status TEXT, complete INTEGER, PRIMARY KEY(case_id,ix,step_id));
                CREATE TABLE logical(case_id TEXT PRIMARY KEY, status TEXT, selected INTEGER, complete INTEGER, attempts INTEGER);
                CREATE TABLE refs(path TEXT PRIMARY KEY, metadata TEXT, available INTEGER);
            """)
            attempt_count = 0
            for attempt in _rows(archive, "attempts.jsonl", limits):
                require(
                    set(attempt)
                    == {
                        "run_id",
                        "case_id",
                        "attempt_index",
                        "status",
                        "error_code",
                        "started_utc",
                        "finished_utc",
                        "next_retry_utc",
                    }
                    and attempt["run_id"] == manifest["run_id"]
                    and attempt["case_id"] in case_ids
                    and type(attempt["attempt_index"]) is int
                    and attempt["attempt_index"] >= 1
                    and attempt["status"] in {"completed", "failed", "interrupted"},
                    "invalid_attempt_record",
                )
                db.execute(
                    "INSERT INTO attempts VALUES (?,?,?,?)",
                    (
                        attempt["case_id"],
                        attempt["attempt_index"],
                        attempt["status"],
                        attempt["error_code"],
                    ),
                )
                _utc(attempt["started_utc"])
                _utc(attempt["finished_utc"], nullable=True)
                _utc(attempt["next_retry_utc"], nullable=True)
                _error(attempt["error_code"])
                require(
                    (attempt["status"] == "completed")
                    == (attempt["error_code"] is None),
                    "attempt_error_status_mismatch",
                )
                if attempt["status"] == "completed":
                    require(
                        attempt["finished_utc"] is not None
                        and attempt["next_retry_utc"] is None,
                        "invalid_completed_attempt",
                    )
                attempt_count += 1
            require(
                attempt_count == manifest["attempt_count"], "attempt_count_mismatch"
            )
            step_ids = {s.step_id for s in spec.request.steps}
            step_count = 0
            step_counts = Counter()
            http_requests = artifact_bytes = 0
            all_artifacts_complete = True
            for step in _rows(archive, "steps.jsonl", limits):
                require(
                    set(step)
                    <= {
                        "run_id",
                        "case_id",
                        "attempt_index",
                        "step_id",
                        "status",
                        "input",
                        "output",
                        "http_status",
                        "error_code",
                        "received_bytes",
                        "response_complete",
                        "elapsed_ms",
                        "network_attempted",
                    },
                    "unknown_step_fields",
                )
                require(
                    step.get("run_id") == manifest["run_id"]
                    and step.get("case_id") in case_ids
                    and type(step.get("attempt_index")) is int
                    and step.get("step_id") in step_ids
                    and step.get("status")
                    in {"completed", "failed", "skipped", "interrupted"},
                    "invalid_step_record",
                )
                require(
                    db.execute(
                        "SELECT 1 FROM attempts WHERE case_id=? AND ix=?",
                        (step["case_id"], step["attempt_index"]),
                    ).fetchone()
                    is not None,
                    "step_without_attempt",
                )
                complete = step["status"] == "completed"
                _error(step.get("error_code"))
                if "http_status" in step and step["http_status"] is not None:
                    require(
                        type(step["http_status"]) is int
                        and 100 <= step["http_status"] <= 599,
                        "invalid_http_status",
                    )
                if "received_bytes" in step:
                    require(
                        type(step["received_bytes"]) is int
                        and step["received_bytes"] >= 0,
                        "invalid_received_bytes",
                    )
                if "elapsed_ms" in step:
                    require(
                        type(step["elapsed_ms"]) in (int, float)
                        and isfinite(step["elapsed_ms"])
                        and step["elapsed_ms"] >= 0,
                        "invalid_step_duration",
                    )
                for flag in ("response_complete", "network_attempted"):
                    if flag in step:
                        require(type(step[flag]) is bool, "invalid_step_flag")
                if step["status"] == "completed":
                    allowed = next(
                        (
                            p.allowed_statuses
                            for p in spec.policies
                            if p.step_id == step["step_id"]
                        ),
                        range(200, 300),
                    )
                    require(
                        step.get("http_status") in allowed
                        and step.get("response_complete") is True
                        and step.get("error_code") is None,
                        "invalid_completed_step",
                    )
                if step["status"] == "skipped":
                    require(
                        not step.get("network_attempted")
                        and step.get("input") is None
                        and step.get("output") is None,
                        "skipped_step_has_side_effects",
                    )
                for field, folder in (("input", "inputs"), ("output", "outputs")):
                    artifact = step.get(field)
                    if artifact is None:
                        complete = False
                        continue
                    require(
                        isinstance(artifact, dict)
                        and set(artifact) == _ARTIFACT
                        and type(artifact["available"]) is bool
                        and type(artifact["complete"]) is bool
                        and type(artifact["size_bytes"]) is int
                        and artifact["size_bytes"] >= 0
                        and type(artifact["source_bytes"]) is int
                        and artifact["source_bytes"] >= 0,
                        "invalid_artifact_record",
                    )
                    name = artifact["storage_ref"]
                    require(
                        isinstance(artifact["artifact_id"], str)
                        and bool(re.fullmatch(r"[a-f0-9]{32}", artifact["artifact_id"]))
                        and name == f"{folder}/{artifact['artifact_id']}.bin",
                        "artifact_path_mismatch",
                    )
                    require(
                        isinstance(artifact["sha256"], str)
                        and bool(re.fullmatch(r"[a-f0-9]{64}", artifact["sha256"])),
                        "invalid_artifact_hash",
                    )
                    require(
                        (name in files) == artifact["available"],
                        "artifact_availability_mismatch",
                    )
                    if artifact["available"]:
                        entry = files[name]
                        require(
                            entry["sha256"] == artifact["sha256"]
                            and entry["size_bytes"] == artifact["size_bytes"]
                            and entry["complete"] == artifact["complete"],
                            "artifact_manifest_mismatch",
                        )
                    metadata = canonical(artifact).decode()
                    prior = db.execute(
                        "SELECT metadata FROM refs WHERE path=?", (name,)
                    ).fetchone()
                    require(
                        prior is None or prior[0] == metadata,
                        "conflicting_artifact_reference",
                    )
                    if prior is None:
                        artifact_bytes += artifact["size_bytes"]
                    db.execute(
                        "INSERT OR IGNORE INTO refs VALUES (?,?,?)",
                        (name, metadata, artifact["available"]),
                    )
                    complete = (
                        complete and artifact["available"] and artifact["complete"]
                    )
                    all_artifacts_complete = (
                        all_artifacts_complete
                        and artifact["available"]
                        and artifact["complete"]
                    )
                db.execute(
                    "INSERT INTO steps VALUES (?,?,?,?,?)",
                    (
                        step["case_id"],
                        step["attempt_index"],
                        step["step_id"],
                        step["status"],
                        complete,
                    ),
                )
                step_count += 1
                step_counts[step["status"]] += 1
                http_requests += bool(step.get("network_attempted"))
            require(step_count == manifest["step_count"], "step_count_mismatch")
            for case_id, ix, status, count, completed_steps, failed_steps in db.execute(
                "SELECT a.case_id,a.ix,a.status,count(s.step_id),sum(s.status='completed'),sum(s.status='failed') FROM attempts a LEFT JOIN steps s ON a.case_id=s.case_id AND a.ix=s.ix GROUP BY a.case_id,a.ix"
            ):
                if status in {"completed", "failed"}:
                    require(count == len(step_ids), "terminal_attempt_steps_missing")
                if status == "completed":
                    require(
                        completed_steps == len(step_ids),
                        "completed_attempt_contains_failed_step",
                    )
                if status == "failed":
                    require(bool(failed_steps), "failed_attempt_has_no_failed_step")
            reference_names = {
                row[0] for row in db.execute("SELECT path FROM refs WHERE available=1")
            }
            require(
                reference_names
                == {name for name in files if name.startswith(("inputs/", "outputs/"))},
                "unreferenced_artifact_file",
            )
            require(
                db.execute("SELECT count(*) FROM refs WHERE available=0").fetchone()[0]
                == manifest["missing_artifacts"],
                "missing_artifact_count_mismatch",
            )
            record_count = completed_cases = collected_cases = 0
            logical_counts = Counter()
            retry_attempts = 0
            for record in _rows(archive, "records.jsonl", limits):
                require(
                    set(record)
                    == {
                        "run_id",
                        "case_id",
                        "ordinal",
                        "status",
                        "selected_attempt_index",
                        "attempt_count",
                        "error_code",
                        "evaluation_status",
                        "collection_complete",
                    }
                    and record["run_id"] == manifest["run_id"]
                    and record["case_id"] in case_ids
                    and record["evaluation_status"] == "NOT_EVALUATED"
                    and type(record["collection_complete"]) is bool,
                    "invalid_logical_record",
                )
                history = db.execute(
                    "SELECT ix,status,error FROM attempts WHERE case_id=? ORDER BY ix",
                    (record["case_id"],),
                ).fetchall()
                _error(record["error_code"])
                require(
                    type(record["ordinal"]) is int
                    and record["ordinal"] == ordinals[record["case_id"]],
                    "logical_ordinal_mismatch",
                )
                require(
                    [a[0] for a in history] == list(range(1, len(history) + 1))
                    and type(record["attempt_count"]) is int
                    and record["attempt_count"] == len(history),
                    "invalid_attempt_sequence",
                )
                chosen = next(
                    (ix for ix, status, _ in history if status == "completed"), None
                )
                require(
                    sum(status == "completed" for _, status, _ in history) <= 1
                    and (chosen is None or chosen == len(history)),
                    "attempts_continue_after_success",
                )
                expected_status = (
                    "completed"
                    if chosen
                    else "not_started"
                    if not history
                    else "interrupted"
                    if history[-1][1] == "interrupted"
                    else "failed"
                )
                require(
                    record["status"] == expected_status
                    and record["selected_attempt_index"] == chosen
                    and (
                        chosen is None or type(record["selected_attempt_index"]) is int
                    ),
                    "logical_outcome_mismatch",
                )
                require(
                    chosen is None or record["error_code"] is None,
                    "completed_case_has_error",
                )
                require(
                    record["error_code"]
                    == (None if chosen is not None or not history else history[-1][2]),
                    "logical_error_mismatch",
                )
                good_steps = (
                    db.execute(
                        "SELECT count(*) FROM steps WHERE case_id=? AND ix=? AND complete=1",
                        (record["case_id"], chosen),
                    ).fetchone()[0]
                    if chosen
                    else 0
                )
                expected_complete = chosen is not None and good_steps == len(step_ids)
                require(
                    record["collection_complete"] == expected_complete,
                    "logical_collection_mismatch",
                )
                db.execute(
                    "INSERT INTO logical VALUES (?,?,?,?,?)",
                    (
                        record["case_id"],
                        record["status"],
                        chosen,
                        expected_complete,
                        len(history),
                    ),
                )
                logical_counts[expected_status] += 1
                retry_attempts += max(0, len(history) - 1)
                record_count += 1
                completed_cases += chosen is not None
                collected_cases += expected_complete
            require(record_count == len(cases), "logical_record_count_mismatch")
            require(
                manifest["all_cases_collected"] == (collected_cases == len(cases))
                and manifest["capture_complete"]
                == (collected_cases == len(cases) and all_artifacts_complete),
                "capture_completeness_mismatch",
            )
            summary = strict_json(archive.read("summary.json"))
            require(isinstance(summary, dict), "invalid_summary")
            stored_status = summary.get("stored_status")
            require(
                stored_status in {"running", "completed", "failed", "interrupted"},
                "invalid_summary_status",
            )
            require(
                stored_status != "completed" or completed_cases == len(cases),
                "completed_run_has_unfinished_cases",
            )
            expected_summary = {
                "run_id": manifest["run_id"],
                "snapshot_sha256": manifest["source_snapshot_sha256"],
                "stored_status": stored_status,
                "status": "interrupted"
                if stored_status == "running"
                else stored_status,
                "test_kind": "effect",
                "artifact_integrity": "not_checked",
                "case_count": len(cases),
                "completed_cases": completed_cases,
                "failed_cases": logical_counts["failed"],
                "interrupted_cases": logical_counts["interrupted"],
                "not_started_cases": logical_counts["not_started"],
                "total_attempts": attempt_count,
                "retry_attempts": retry_attempts,
                "http_requests": http_requests,
                "step_counts": dict(step_counts),
                "recorded_artifact_bytes": artifact_bytes,
                "evaluation_status": "NOT_EVALUATED",
                "lineage": snapshot.get("lineage"),
            }
            require(
                canonical(summary) == canonical(expected_summary),
                "summary_record_mismatch",
            )
            expected_assets = (
                referenced_assets(snapshot) if manifest["assets_included"] else set()
            )
            require(
                {name for name in files if name.startswith("assets/")}
                == {f"assets/{identity}" for identity in expected_assets},
                "asset_membership_mismatch",
            )
            for identity in expected_assets:
                asset = AssetRecord(**snapshot["transport"]["assets"][identity])
                entry = files[f"assets/{identity}"]
                require(
                    asset.asset_id == identity
                    and asset.sha256 == entry["sha256"]
                    and asset.size_bytes == entry["size_bytes"]
                    and entry["complete"],
                    "asset_metadata_mismatch",
                )
            return {
                "format": "aiperf-capture",
                "schema_version": "1.3",
                "run_id": manifest["run_id"],
                "package_id": manifest["package_id"],
                "capture_complete": manifest["capture_complete"],
                "all_cases_collected": manifest["all_cases_collected"],
                "record_count": record_count,
                "attempt_count": attempt_count,
                "step_count": step_count,
                "missing_artifacts": manifest["missing_artifacts"],
                "file_count": len(members),
                "total_bytes": total,
            }
    except PackageError:
        raise
    except (
        OSError,
        BadZipFile,
        ZlibError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        sqlite3.Error,
        RuntimeError,
        OverflowError,
        RecursionError,
    ):
        raise PackageError("CAPTURE_INVALID", "malformed_or_corrupt_capture") from None
    finally:
        db.close()
