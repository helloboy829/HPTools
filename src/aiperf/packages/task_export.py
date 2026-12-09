"""Create canonical, credential-free executable task package 1.2 ZIP files."""

import hashlib
import os
import tempfile
from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from aiperf.application.local_job import prepare_export_job
from aiperf.application.serialization import case_document, workflow_document
from aiperf.assets import AssetRecord, AssetStore
from aiperf.packages.common import (
    BoundedArchive,
    PackageError,
    PackageLimits,
    publish,
    referenced_assets,
)
from aiperf.packages.task_validation import validate_task_package
from aiperf.persistence.run_store import RunStore, canonical
from aiperf.transport import TransportLimits
from aiperf.workflows.models import identifier

_FORMAT = "aiperf-package"
_SCHEMA_VERSION = "1.2"
_APP_VERSION = "0.1.0"
_ENGINE_VERSION = "0.1.0"
_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


def _required_capabilities(task):
    kind = task["test_kind"]
    capabilities = {"jsonl-dataset"}
    if kind == "effect":
        capabilities.add("effect-capture")
    else:
        capabilities.add("dataset-cycle")
        if task["execution"]["stop_condition"]["kind"] == "duration":
            capabilities.add("duration-stop")
        if task["policy"]["measurement_scope"] == "call_only":
            capabilities.add("call-only")
        if task["streaming_profiles"]:
            capabilities.add("sse-metrics")
        if task["cv_profiles"]:
            capabilities.add("cv-metrics")
        if task["tokenizer_profiles"]:
            capabilities.add("tokenizer-profile")
    if task["workflow"]["bindings"] or task["workflow"]["extractions"]:
        capabilities.add("request-bindings")
    if any(
        step["body"]["kind"] == "multipart"
        for step in task["workflow"]["request"]["steps"]
    ):
        capabilities.add("multipart")
    if task["assets"]:
        capabilities.add("external-assets")
    if task["target"].get("ca_asset_id"):
        capabilities.add("custom-ca")
    if task["lineage"]:
        capabilities.add("child-rerun")
    return sorted(capabilities)


def _policy_document(kind, settings):
    if kind == "effect":
        retry = settings["retry"]
        if retry.max_attempts == 1:
            retry_document = {"kind": "none", "max_attempts": 1}
        else:
            retry_document = {
                "kind": "bounded",
                "max_attempts": retry.max_attempts,
                "delay_seconds": retry.delay_seconds,
                "max_delay_seconds": retry.max_delay_seconds,
                "backoff": retry.backoff,
                "retryable_conditions": list(retry.retryable_conditions),
                "replay_from_start": retry.replay_from_start,
            }
        return {
            "schema_version": "1.2",
            "test_kind": "effect",
            "measurement_scope": "end_to_end",
            "retry": retry_document,
            "recovery": {
                "resume_enabled": True,
                "failed_rerun_enabled": True,
                "verify_snapshot": True,
                "single_owner_required": True,
                "preserve_attempt_history": True,
                "reset_attempt_budget_on_resume": False,
            },
            "capture_mode": "business_io",
            "evaluation_mode": "external",
        }
    return {
        "schema_version": "1.2",
        "test_kind": "performance",
        "measurement_scope": settings.measurement_scope,
        "retry": {"kind": "none", "max_attempts": 1},
        "recovery": {
            "resume_enabled": False,
            "failed_rerun_enabled": False,
            "verify_snapshot": True,
            "single_owner_required": True,
            "preserve_attempt_history": True,
            "reset_attempt_budget_on_resume": False,
        },
        "capture_mode": "metrics_only",
        "evaluation_mode": "none",
    }


def _execution_document(kind, settings, limits):
    execution = {
        "concurrency": settings.get("concurrency", 1)
        if isinstance(settings, Mapping)
        else settings.concurrency,
        "connect_timeout_seconds": limits.connect_timeout_seconds,
        "request_timeout_seconds": limits.total_timeout_seconds,
        "transaction_timeout_seconds": (
            settings["transaction_timeout_seconds"]
            if isinstance(settings, Mapping)
            else settings.transaction_timeout_seconds
        ),
        "dataset_mode": "sequential" if kind == "effect" else "cycle",
    }
    if kind == "effect":
        execution["stop_condition"] = {"kind": "dataset_once"}
        return execution
    if settings.request_count is not None:
        execution["stop_condition"] = {
            "kind": "request_count",
            "request_count": settings.request_count,
        }
    else:
        execution["stop_condition"] = {
            "kind": "duration",
            "duration_seconds": settings.duration_seconds,
        }
        execution["in_flight_grace_seconds"] = settings.drain_timeout_seconds
    if settings.measurement_scope == "call_only":
        execution.update(
            call_only_start_step=settings.call_only_start_step,
            remote_ids_reusable=settings.remote_ids_reusable,
            prepared_ttl_seconds=settings.prepared_ttl_seconds,
        )
    return execution


def _json_lines(cases, *, max_bytes: int):
    output = BytesIO()
    for case in cases:
        row = canonical(case_document(case)) + b"\n"
        if output.tell() + len(row) > max_bytes:
            raise PackageError("PACKAGE_LIMIT_EXCEEDED", "file_size_limit")
        output.write(row)
    return output.getvalue()


def _digest_file(path: Path, maximum: int):
    digest = hashlib.sha256()
    total = 0
    try:
        with path.open("rb") as source:
            while chunk := source.read(min(64 * 1024, maximum - total + 1)):
                total += len(chunk)
                if total > maximum:
                    raise PackageError("PACKAGE_LIMIT_EXCEEDED", "asset_size_limit")
                digest.update(chunk)
    except OSError:
        raise PackageError(
            "TASK_EXPORT_INVALID", "referenced_resource_unavailable"
        ) from None
    return digest.hexdigest(), total


class _TaskWriter:
    def __init__(self, archive, limits: PackageLimits):
        self.archive = archive
        self.limits = limits
        self.entries = {}
        self.expanded = 0

    def add(self, name: str, source, *, media_type: str):
        if name in self.entries:
            raise PackageError("TASK_EXPORT_INVALID", "duplicate_export_member")
        if len(self.entries) + 3 > self.limits.max_files:
            raise PackageError("PACKAGE_LIMIT_EXCEEDED", "file_count_limit")
        digest = hashlib.sha256()
        size = 0
        info = ZipInfo(name, date_time=_ZIP_TIMESTAMP)
        info.compress_type = ZIP_DEFLATED
        with self.archive.open(info, "w", force_zip64=True) as target:
            while chunk := source.read(64 * 1024):
                size += len(chunk)
                self.expanded += len(chunk)
                if size > self.limits.max_file_bytes:
                    raise PackageError("PACKAGE_LIMIT_EXCEEDED", "file_size_limit")
                if self.expanded > self.limits.max_total_bytes:
                    raise PackageError(
                        "PACKAGE_LIMIT_EXCEEDED", "total_expanded_size_limit"
                    )
                digest.update(chunk)
                target.write(chunk)
        entry = {
            "path": name,
            "size_bytes": size,
            "sha256": digest.hexdigest(),
            "media_type": media_type,
        }
        self.entries[name] = entry
        return entry


def _referenced_assets(cases, workflow, assets):
    snapshot = {
        "cases": [case_document(case) for case in cases],
        "workflow": workflow,
        "transport": {"assets": {key: asdict(value) for key, value in assets.items()}},
    }
    return referenced_assets(snapshot)


def _resolve_cases_and_lineage(config, workspace, workflow, transport_facts, cases):
    parent_run_id = config.get("parent_run_id")
    if parent_run_id is None:
        return tuple(cases), None
    identifier(parent_run_id)
    if config["test_kind"] != "effect" or config["run_id"] == parent_run_id:
        raise PackageError("TASK_EXPORT_INVALID", "invalid_child_run")
    parent_root = workspace / "runs" / parent_run_id
    if not (parent_root / "run.sqlite3").is_file():
        raise PackageError("TASK_EXPORT_INVALID", "parent_run_unavailable")
    with RunStore.open_history(parent_root) as parent:
        if parent.status() == "running":
            raise PackageError("TASK_EXPORT_INVALID", "parent_run_active")
        source, parent_digest = parent.snapshot()
        if source.get("format") != "aiperf-local-effect/1":
            raise PackageError("TASK_EXPORT_INVALID", "parent_run_not_effect")
        if canonical(source["workflow"]) != canonical(workflow_document(workflow)):
            raise PackageError("TASK_EXPORT_INVALID", "child_workflow_mismatch")
        if canonical(source["transport"]) != canonical(transport_facts):
            raise PackageError("TASK_EXPORT_INVALID", "child_target_or_asset_mismatch")
        parent_cases = [case_document(case) for case in cases]
        if canonical(source["cases"]) != canonical(parent_cases):
            raise PackageError("TASK_EXPORT_INVALID", "child_dataset_mismatch")
        known_ids = {case["case_id"] for case in parent_cases}
        explicit = config.get("case_ids")
        if explicit is not None:
            if not set(explicit).issubset(known_ids):
                raise PackageError("TASK_EXPORT_INVALID", "selected_case_mismatch")
            selected_ids = set(explicit)
            selection_mode = "explicit"
        else:
            selected_ids = {
                case_id
                for case_id in known_ids
                if not any(
                    attempt["status"] == "completed"
                    for attempt in parent.attempts(case_id)
                )
            }
            selection_mode = "failed_or_unfinished"
        if not selected_ids:
            raise PackageError("TASK_EXPORT_INVALID", "no_child_cases_to_export")
        selected_cases = tuple(case for case in cases if case.case_id in selected_ids)
        source_attempts = {
            case.case_id: [
                item["attempt_index"] for item in parent.attempts(case.case_id)
            ]
            for case in selected_cases
        }
        lineage = {
            "parent_run_id": parent_run_id,
            "root_run_id": (source.get("lineage") or {}).get(
                "root_run_id", parent_run_id
            ),
            "parent_snapshot_sha256": parent_digest,
            "selection_mode": selection_mode,
            "selected_case_ids": [case.case_id for case in selected_cases],
            "source_attempts": source_attempts,
        }
        return selected_cases, lineage


def _transport_facts(config, limits, assets, ca_sha256=None):
    target = config["target"]
    return {
        "allowed_origins": tuple(target["allowed_origins"]),
        "authorization_acknowledged": target["authorization_acknowledged"],
        "limits": asdict(limits),
        "base_url": target.get("base_url"),
        "credential_names": sorted(config.get("credential_env", {})),
        "assets": {key: asdict(value) for key, value in sorted(assets.items())},
        "custom_ca_sha256": ca_sha256,
    }


def export_task_package(
    config_path: Path,
    workspace: Path,
    destination: Path,
    limits: PackageLimits,
    *,
    minimum_worker_version: str,
    app_version: str = _APP_VERSION,
    engine_version: str = _ENGINE_VERSION,
    document: dict | None = None,
) -> dict:
    """Export one validated local job without resolving credentials or sending requests."""
    for path in (config_path, workspace, destination):
        if not isinstance(path, Path) or not path.is_absolute():
            raise ValueError("task export paths must be absolute")
    if not isinstance(limits, PackageLimits):
        raise TypeError("limits must be validated PackageLimits")
    if not minimum_worker_version or not isinstance(minimum_worker_version, str):
        raise ValueError("minimum worker version is required")
    if not app_version or not engine_version:
        raise ValueError("producer versions are required")
    if not destination.parent.is_dir():
        raise ValueError("task export destination directory must exist")

    prepared = prepare_export_job(config_path, workspace, document=document)
    config = prepared.config
    cases = prepared.cases
    workflow = prepared.workflow
    settings = prepared.settings
    stream_profiles = prepared.stream_profiles
    cv_profiles = prepared.cv_profiles
    managed_assets = dict(prepared.assets)
    workflow_doc = workflow_document(workflow)
    # Match the exact asset registry used by local Transport snapshots. Tokenizer
    # and CA files are package resources, not entries in that transport registry.
    transport_assets = dict(managed_assets)
    tokenizer_profiles = []
    required_asset_ids = _referenced_assets(cases, workflow_doc, managed_assets)
    for record in prepared.tokenizer_profiles:
        tokenizer_profiles.append(
            {
                "profile_id": record.model.profile_id,
                "aliases": list(record.model.aliases),
                "asset_id": record.asset.asset_id,
                "revision": record.model.revision,
                "tokenizer_format": record.model.tokenizer_format,
                "chat_template_scope": record.model.chat_template_scope,
            }
        )
        managed_assets[record.asset.asset_id] = record.asset
        required_asset_ids.add(record.asset.asset_id)

    target_doc = {
        "allowed_origins": list(config["target"]["allowed_origins"]),
        "authorization_acknowledged": config["target"]["authorization_acknowledged"],
    }
    if config["target"].get("base_url") is not None:
        target_doc["base_url"] = config["target"]["base_url"]
    resource_sources = {}
    ca_asset_id = None
    ca_fingerprints = None
    raw_target = config["target"]
    if raw_target.get("ca_file"):
        ca_path = prepared.ca_file
        if ca_path is None:
            raise ValueError("validated CA resource is unavailable")
        ca_sha, ca_size = _digest_file(ca_path, limits.max_file_bytes)
        ca_asset = AssetRecord(
            asset_id=ca_sha,
            sha256=ca_sha,
            size_bytes=ca_size,
            safe_name=ca_path.name,
            storage_ref=f"sha256/{ca_sha[:2]}/{ca_sha}",
        )
        managed_assets[ca_sha] = ca_asset
        resource_sources[ca_sha] = ca_path
        required_asset_ids.add(ca_sha)
        ca_asset_id = ca_sha
        target_doc["ca_asset_id"] = ca_sha
        import ssl

        context = ssl.create_default_context(cafile=str(ca_path))
        ca_fingerprints = sorted(
            hashlib.sha256(cert).hexdigest()
            for cert in context.get_ca_certs(binary_form=True)
        )
    transport_limits = TransportLimits(**config["limits"])
    transport_facts = _transport_facts(
        config, transport_limits, transport_assets, ca_fingerprints
    )
    cases, lineage = _resolve_cases_and_lineage(
        config, workspace, workflow, transport_facts, cases
    )
    selected_assets = {
        asset_id: managed_assets[asset_id] for asset_id in required_asset_ids
    }
    asset_docs = []
    for asset_id, asset in sorted(selected_assets.items()):
        kinds = []
        if asset_id in {item["asset_id"] for item in tokenizer_profiles}:
            kinds.append("tokenizer")
        if asset_id == ca_asset_id:
            kinds.append("ca_certificate")
        if not kinds:
            kinds.append("attachment")
        asset_docs.append(
            {
                "asset_id": asset.asset_id,
                "sha256": asset.sha256,
                "size_bytes": asset.size_bytes,
                "display_name": asset.safe_name,
                "kind": kinds[0],
            }
        )

    kind = config["test_kind"]
    runtime_limits = transport_limits
    execution = _execution_document(kind, settings, runtime_limits)
    if kind == "performance" and execution["stop_condition"]["kind"] == "duration":
        execution["in_flight_grace_seconds"] = settings.drain_timeout_seconds
    case_bytes = _json_lines(cases, max_bytes=limits.max_file_bytes)
    dataset_sha = hashlib.sha256(case_bytes).hexdigest()
    run_id = config["run_id"]
    dataset_path = f"datasets/{run_id}.jsonl"
    task = {
        "schema_version": _SCHEMA_VERSION,
        "task": {
            "task_id": run_id,
            "run_id": run_id,
            "name": config.get("name", run_id),
            "test_kind": kind,
            "target": target_doc,
            "execution": execution,
            "policy": _policy_document(kind, settings),
            "credential_refs": sorted(config.get("credential_env", {})),
            "workflow": workflow_doc,
            "dataset": {
                "path": dataset_path,
                "case_count": len(cases),
                "sha256": dataset_sha,
            },
            "assets": asset_docs,
            "streaming_profiles": {
                key: asdict(value) for key, value in stream_profiles.items()
            },
            "cv_profiles": {key: asdict(value) for key, value in cv_profiles.items()},
            "tokenizer_profiles": tokenizer_profiles,
            "limits": transport_facts["limits"],
            "lineage": lineage,
        },
    }
    task_bytes = canonical(task)
    task_sha = hashlib.sha256(task_bytes).hexdigest()
    payloads = {"task.json": BytesIO(task_bytes), dataset_path: BytesIO(case_bytes)}
    temporary = None
    try:
        destination_fd, temp_name = tempfile.mkstemp(
            prefix=".aiperf-task-", suffix=".tmp", dir=destination.parent
        )
        temporary = Path(temp_name)
        os.close(destination_fd)
        with temporary.open("w+b") as raw:
            bounded = BoundedArchive(raw, limits.max_archive_bytes)
            with ZipFile(bounded, "w", ZIP_DEFLATED) as archive:
                writer = _TaskWriter(archive, limits)
                for name in sorted(payloads):
                    media_type = (
                        "application/json"
                        if name == "task.json"
                        else "application/x-ndjson"
                    )
                    writer.add(name, payloads[name], media_type=media_type)
                for asset_id, asset in sorted(selected_assets.items()):
                    if asset_id in resource_sources:
                        source_context = resource_sources[asset_id].open("rb")
                    else:
                        source_context = AssetStore(workspace / "assets").open(asset)
                    with source_context as source:
                        writer.add(
                            f"assets/{asset_id}",
                            source,
                            media_type="application/octet-stream",
                        )
                files = [writer.entries[name] for name in sorted(writer.entries)]
                manifest = {
                    "format": _FORMAT,
                    "kind": "task",
                    "schema_version": _SCHEMA_VERSION,
                    "package_id": uuid4().hex,
                    "created_at_utc": datetime.now(UTC)
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "producer": {
                        "app_version": app_version,
                        "engine_version": engine_version,
                    },
                    "compatibility": {
                        "minimum_worker_version": minimum_worker_version,
                        "required_capabilities": _required_capabilities(task["task"]),
                    },
                    "task_id": run_id,
                    "task_snapshot_sha256": task_sha,
                    "test_kind": kind,
                    "files": files,
                }
                manifest_bytes = canonical(manifest)
                checksum_lines = [
                    f"{hashlib.sha256(manifest_bytes).hexdigest()}  manifest.json"
                ]
                checksum_lines.extend(
                    f"{entry['sha256']}  {entry['path']}" for entry in files
                )
                checksum_bytes = ("\n".join(checksum_lines) + "\n").encode()
                writer.expanded += len(manifest_bytes) + len(checksum_bytes)
                if writer.expanded > limits.max_total_bytes:
                    raise PackageError(
                        "PACKAGE_LIMIT_EXCEEDED", "total_expanded_size_limit"
                    )
                if (
                    max(len(manifest_bytes), len(checksum_bytes))
                    > limits.max_file_bytes
                ):
                    raise PackageError("PACKAGE_LIMIT_EXCEEDED", "file_size_limit")
                for name, data in (
                    ("manifest.json", manifest_bytes),
                    ("checksums.sha256", checksum_bytes),
                ):
                    info = ZipInfo(name, date_time=_ZIP_TIMESTAMP)
                    info.compress_type = ZIP_DEFLATED
                    archive.writestr(info, data)
            raw.flush()
            os.fsync(raw.fileno())
        validation = validate_task_package(temporary, limits)
        archive_size = temporary.stat().st_size
        publish(temporary, destination)
        return {**validation, "archive_bytes": archive_size}
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
