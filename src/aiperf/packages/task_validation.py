"""Read-only, resource-bounded validation for executable task packages."""

import hashlib
import re
import stat
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from aiperf.application.policies import RetryPolicy
from aiperf.application.serialization import (
    assert_no_literal_credentials,
    decode_workflow,
    workflow_document,
)
from aiperf.assets import AssetRecord
from aiperf.errors import AIperfError
from aiperf.packages.common import (
    PackageError,
    PackageLimits,
    safe_name,
    strict_json,
)
from aiperf.protocols import CVMetricProfile, GenerationProfile
from aiperf.tokenization.profiles import ModelProfile
from aiperf.transport import TargetPolicy, TransportLimits
from aiperf.workflows.binding import select
from aiperf.workflows.models import identifier

_MANIFEST_FIELDS = {
    "format",
    "kind",
    "schema_version",
    "package_id",
    "created_at_utc",
    "producer",
    "compatibility",
    "task_id",
    "task_snapshot_sha256",
    "test_kind",
    "files",
}
_TASK_FIELDS = {"schema_version", "task"}
_TASK_BODY_FIELDS = {
    "task_id",
    "run_id",
    "name",
    "test_kind",
    "target",
    "execution",
    "policy",
    "credential_refs",
    "workflow",
    "dataset",
    "lineage",
    "streaming_profiles",
    "cv_profiles",
    "limits",
    "assets",
    "tokenizer_profiles",
}
_FILE_FIELDS = {"path", "size_bytes", "sha256", "media_type"}
_HASH = re.compile(r"[a-f0-9]{64}")
_PACKAGE_ID = re.compile(r"[a-f0-9]{32}")


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise PackageError("TASK_PACKAGE_INVALID", reason)


def _read_member(archive, name: str, *, maximum: int) -> bytes:
    chunks = []
    count = 0
    with archive.open(name) as source:
        while chunk := source.read(min(64 * 1024, maximum - count + 1)):
            count += len(chunk)
            if count > maximum:
                raise PackageError("PACKAGE_LIMIT_EXCEEDED", "file_size_limit")
            chunks.append(chunk)
    return b"".join(chunks)


def _hash_member(archive, name: str, *, expected_size: int, maximum: int):
    digest = hashlib.sha256()
    count = 0
    with archive.open(name) as source:
        while chunk := source.read(min(64 * 1024, maximum - count + 1)):
            count += len(chunk)
            if count > maximum:
                raise PackageError("PACKAGE_LIMIT_EXCEEDED", "file_size_limit")
            digest.update(chunk)
    _require(count == expected_size, "manifest_size_mismatch")
    return count, digest.hexdigest()


def _timestamp(value):
    _require(isinstance(value, str), "invalid_timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise PackageError("TASK_PACKAGE_INVALID", "invalid_timestamp") from None
    _require(parsed.utcoffset() == timedelta(0), "timestamp_must_be_utc")


def _validate_policy(task, kind):
    policy = task["policy"]
    _require(isinstance(policy, dict), "invalid_run_policy")
    expected = {
        "schema_version",
        "test_kind",
        "measurement_scope",
        "retry",
        "recovery",
        "capture_mode",
        "evaluation_mode",
    }
    _require(
        set(policy) == expected and policy["schema_version"] == "1.2",
        "invalid_run_policy",
    )
    _require(policy["test_kind"] == kind, "run_policy_mode_mismatch")
    _require(
        policy["measurement_scope"] in {"end_to_end", "call_only"},
        "invalid_measurement_scope",
    )
    retry = policy["retry"]
    recovery = policy["recovery"]
    _require(
        isinstance(retry, dict) and isinstance(recovery, dict), "invalid_run_policy"
    )
    _require(
        set(recovery)
        == {
            "resume_enabled",
            "failed_rerun_enabled",
            "verify_snapshot",
            "single_owner_required",
            "preserve_attempt_history",
            "reset_attempt_budget_on_resume",
        },
        "invalid_recovery_policy",
    )
    for key in (
        "resume_enabled",
        "failed_rerun_enabled",
        "verify_snapshot",
        "single_owner_required",
        "preserve_attempt_history",
        "reset_attempt_budget_on_resume",
    ):
        _require(type(recovery[key]) is bool, "invalid_recovery_policy")
    if kind == "performance":
        _require(
            retry == {"kind": "none", "max_attempts": 1}, "performance_retry_forbidden"
        )
        _require(
            not recovery["resume_enabled"] and not recovery["failed_rerun_enabled"],
            "performance_recovery_forbidden",
        )
        _require(
            recovery["verify_snapshot"]
            and recovery["single_owner_required"]
            and recovery["preserve_attempt_history"]
            and not recovery["reset_attempt_budget_on_resume"],
            "invalid_recovery_policy",
        )
        _require(
            policy["capture_mode"] == "metrics_only"
            and policy["evaluation_mode"] == "none",
            "invalid_performance_policy",
        )
        _require(
            policy["measurement_scope"] in {"end_to_end", "call_only"},
            "invalid_performance_policy",
        )
    else:
        _require(retry.get("kind") in {"none", "bounded"}, "invalid_effect_retry")
        if retry["kind"] == "none":
            _require(
                retry == {"kind": "none", "max_attempts": 1}, "invalid_effect_retry"
            )
        else:
            _require(
                set(retry)
                == {
                    "kind",
                    "max_attempts",
                    "delay_seconds",
                    "max_delay_seconds",
                    "backoff",
                    "retryable_conditions",
                    "replay_from_start",
                },
                "invalid_effect_retry",
            )
            _require(
                type(retry["max_attempts"]) is int
                and 2 <= retry["max_attempts"] <= 100,
                "invalid_effect_retry",
            )
            _require(
                type(retry["delay_seconds"]) in (int, float)
                and 0 < retry["delay_seconds"] <= 86400,
                "invalid_effect_retry",
            )
            _require(
                type(retry["max_delay_seconds"]) in (int, float)
                and retry["max_delay_seconds"] >= retry["delay_seconds"]
                and retry["max_delay_seconds"] <= 86400,
                "invalid_effect_retry",
            )
            _require(
                retry["backoff"] in {"fixed", "exponential"}
                and retry["replay_from_start"] is True,
                "invalid_effect_retry",
            )
            conditions = retry["retryable_conditions"]
            _require(
                isinstance(conditions, list)
                and bool(conditions)
                and len(set(conditions)) == len(conditions)
                and all(
                    isinstance(item, str)
                    and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", item)
                    for item in conditions
                ),
                "invalid_effect_retry",
            )
            try:
                RetryPolicy(
                    max_attempts=retry["max_attempts"],
                    delay_seconds=retry["delay_seconds"],
                    max_delay_seconds=retry["max_delay_seconds"],
                    backoff=retry["backoff"],
                    retryable_conditions=tuple(conditions),
                    replay_from_start=retry["replay_from_start"],
                )
            except ValueError:
                raise PackageError(
                    "TASK_PACKAGE_INVALID", "invalid_effect_retry"
                ) from None
        _require(
            recovery["resume_enabled"] and recovery["failed_rerun_enabled"],
            "invalid_effect_recovery",
        )
        _require(
            recovery["verify_snapshot"]
            and recovery["single_owner_required"]
            and recovery["preserve_attempt_history"]
            and not recovery["reset_attempt_budget_on_resume"],
            "invalid_effect_recovery",
        )
        _require(
            policy["capture_mode"] == "business_io"
            and policy["evaluation_mode"] == "external",
            "invalid_effect_policy",
        )


def _required_capabilities(task):
    kind = task["test_kind"]
    required = {"jsonl-dataset"}
    if kind == "effect":
        required.add("effect-capture")
    else:
        required.add("dataset-cycle")
        if task["execution"]["stop_condition"]["kind"] == "duration":
            required.add("duration-stop")
        if task["policy"]["measurement_scope"] == "call_only":
            required.add("call-only")
        if task["streaming_profiles"]:
            required.add("sse-metrics")
        if task["cv_profiles"]:
            required.add("cv-metrics")
        if task["tokenizer_profiles"]:
            required.add("tokenizer-profile")
    workflow = task["workflow"]
    if workflow["bindings"] or workflow["extractions"]:
        required.add("request-bindings")
    if any(
        step["body"]["kind"] == "multipart" for step in workflow["request"]["steps"]
    ):
        required.add("multipart")
    if task["assets"]:
        required.add("external-assets")
    if task["target"].get("ca_asset_id"):
        required.add("custom-ca")
    if task["lineage"]:
        required.add("child-rerun")
    return required


def _validate_task(document, manifest, archive, file_entries, limits):
    _require(
        isinstance(document, dict) and set(document) == _TASK_FIELDS,
        "invalid_task_fields",
    )
    _require(document["schema_version"] == "1.2", "unsupported_task_schema")
    task = document["task"]
    _require(
        isinstance(task, dict) and set(task) == _TASK_BODY_FIELDS, "invalid_task_fields"
    )
    for name in ("task_id", "run_id"):
        identifier(task[name])
    _require(
        isinstance(task["name"], str) and 1 <= len(task["name"].strip()) <= 200,
        "invalid_task_name",
    )
    kind = task["test_kind"]
    _require(
        kind in {"effect", "performance"} and kind == manifest["test_kind"],
        "task_mode_mismatch",
    )
    _require(task["task_id"] == manifest["task_id"], "task_identity_mismatch")
    _validate_policy(task, kind)
    target = task["target"]
    _require(
        isinstance(target, dict)
        and set(target).issubset(
            {"allowed_origins", "authorization_acknowledged", "base_url", "ca_asset_id"}
        )
        and {"allowed_origins", "authorization_acknowledged"}.issubset(target)
        and target["authorization_acknowledged"] is True,
        "invalid_task_target",
    )
    origins = target["allowed_origins"]
    _require(isinstance(origins, list) and bool(origins), "invalid_task_target")
    try:
        target_policy = TargetPolicy(tuple(origins), True)
        if target.get("base_url") is not None:
            target_policy.check(target["base_url"])
    except (AIperfError, ValueError, TypeError):
        raise PackageError("TASK_PACKAGE_INVALID", "invalid_task_target") from None
    execution = task["execution"]
    _require(isinstance(execution, dict), "invalid_task_execution")
    required_execution = {
        "concurrency",
        "connect_timeout_seconds",
        "request_timeout_seconds",
        "transaction_timeout_seconds",
        "dataset_mode",
        "stop_condition",
    }
    optional_execution = {
        "in_flight_grace_seconds",
        "call_only_start_step",
        "remote_ids_reusable",
        "prepared_ttl_seconds",
    }
    _require(
        required_execution.issubset(execution)
        and not (set(execution) - required_execution - optional_execution),
        "invalid_task_execution",
    )
    _require(
        type(execution["concurrency"]) is int and 1 <= execution["concurrency"] <= 100,
        "invalid_task_execution",
    )
    for name in (
        "connect_timeout_seconds",
        "request_timeout_seconds",
        "transaction_timeout_seconds",
    ):
        _require(
            type(execution[name]) in (int, float) and 0 < execution[name] <= 86400,
            "invalid_task_execution",
        )
    stop = execution["stop_condition"]
    _require(isinstance(stop, dict), "invalid_stop_condition")
    if kind == "effect":
        _require(
            execution["dataset_mode"] == "sequential"
            and stop == {"kind": "dataset_once"}
            and task["policy"]["measurement_scope"] == "end_to_end"
            and not (set(execution) & optional_execution),
            "invalid_effect_execution",
        )
    else:
        _require(execution["dataset_mode"] == "cycle", "invalid_performance_execution")
        if stop.get("kind") == "request_count":
            _require(
                set(stop) == {"kind", "request_count"}
                and type(stop["request_count"]) is int
                and stop["request_count"] >= 1,
                "invalid_stop_condition",
            )
        elif stop.get("kind") == "duration":
            _require(
                set(stop) == {"kind", "duration_seconds"}
                and type(stop["duration_seconds"]) in (int, float)
                and 0 < stop["duration_seconds"] <= 86400,
                "invalid_stop_condition",
            )
            _require(
                "in_flight_grace_seconds" in execution
                and type(execution["in_flight_grace_seconds"]) in (int, float)
                and 0 < execution["in_flight_grace_seconds"] <= 86400,
                "invalid_stop_condition",
            )
        else:
            raise PackageError("TASK_PACKAGE_INVALID", "invalid_stop_condition")
        if stop.get("kind") != "duration":
            _require(
                "in_flight_grace_seconds" not in execution, "unexpected_in_flight_grace"
            )
        if task["policy"]["measurement_scope"] == "call_only":
            _require(
                (set(execution) - required_execution - {"in_flight_grace_seconds"})
                == {
                    "call_only_start_step",
                    "remote_ids_reusable",
                    "prepared_ttl_seconds",
                }
                and isinstance(execution["call_only_start_step"], str)
                and type(execution["remote_ids_reusable"]) is bool
                and execution["remote_ids_reusable"] is True
                and type(execution["prepared_ttl_seconds"]) in (int, float)
                and 0 < execution["prepared_ttl_seconds"] <= 86400,
                "invalid_call_only_execution",
            )
        else:
            _require(
                not (
                    set(execution)
                    & {
                        "call_only_start_step",
                        "remote_ids_reusable",
                        "prepared_ttl_seconds",
                    }
                ),
                "unexpected_call_only_execution",
            )
    credentials = task["credential_refs"]
    _require(
        isinstance(credentials, list)
        and len(credentials) <= 128
        and len(set(credentials)) == len(credentials)
        and all(
            isinstance(item, str)
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", item)
            for item in credentials
        ),
        "invalid_credential_refs",
    )
    secret_names = set()

    def collect_secret_refs(value):
        if isinstance(value, str):
            secret_names.update(
                re.findall(r"\{\{secrets\.([A-Za-z_][A-Za-z0-9_]*)\}\}", value)
            )
        elif isinstance(value, dict):
            for item in value.values():
                collect_secret_refs(item)
        elif isinstance(value, list):
            for item in value:
                collect_secret_refs(item)

    collect_secret_refs(task["workflow"])
    _require(secret_names.issubset(set(credentials)), "secret_reference_not_declared")
    try:
        assert_no_literal_credentials(task["workflow"])
        workflow_spec = decode_workflow(task["workflow"])
        workflow_document(workflow_spec)
        for step in workflow_spec.request.steps:
            if step.url.startswith(("http://", "https://")):
                target_policy.check(step.url)
    except (
        AIperfError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
    ):
        raise PackageError(
            "TASK_PACKAGE_INVALID", "invalid_or_sensitive_workflow"
        ) from None
    dataset = task["dataset"]
    _require(
        isinstance(dataset, dict) and set(dataset) == {"path", "case_count", "sha256"},
        "invalid_task_dataset",
    )
    path = dataset["path"]
    _require(
        path in file_entries
        and path.startswith("datasets/")
        and path.endswith(".jsonl"),
        "dataset_file_missing",
    )
    _require(
        type(dataset["case_count"]) is int and 1 <= dataset["case_count"] <= 100000,
        "invalid_dataset_case_count",
    )
    _require(
        isinstance(dataset["sha256"], str)
        and _HASH.fullmatch(dataset["sha256"])
        and dataset["sha256"] == file_entries[path]["sha256"],
        "dataset_hash_mismatch",
    )
    case_ids = set()
    dataset_asset_refs = set()
    file_binding_sources = []
    workflow_steps = {step.step_id: step for step in workflow_spec.request.steps}
    for binding in workflow_spec.bindings:
        if binding.target_kind != "multipart":
            continue
        step = workflow_steps[binding.step_id]
        _require(
            binding.target_index < len(step.body.parts), "invalid_multipart_binding"
        )
        part = step.body.parts[binding.target_index]
        if part.is_file and binding.source_step is None:
            file_binding_sources.append(binding.source_pointer)
    row_count = 0
    with archive.open(path) as dataset_stream:
        while row := dataset_stream.readline(
            min(limits.max_file_bytes, 16 * 1024 * 1024) + 1
        ):
            _require(
                len(row) <= min(limits.max_file_bytes, 16 * 1024 * 1024)
                and row.endswith(b"\n"),
                "invalid_or_oversized_jsonl_record",
            )
            case = strict_json(row)
            _require(
                isinstance(case, dict)
                and isinstance(case.get("case_id"), str)
                and 1 <= len(case["case_id"]) <= 256
                and isinstance(case.get("values"), dict),
                "invalid_dataset_case",
            )
            _require(case["case_id"] not in case_ids, "duplicate_dataset_case_id")
            case_ids.add(case["case_id"])
            row_count += 1
            try:
                assert_no_literal_credentials(case)
            except (ValueError, TypeError, KeyError):
                raise PackageError(
                    "TASK_PACKAGE_INVALID", "sensitive_dataset_field"
                ) from None

            for pointer in file_binding_sources:
                try:
                    asset_id = select(case, pointer)
                except AIperfError:
                    raise PackageError(
                        "TASK_PACKAGE_INVALID", "dataset_asset_reference_missing"
                    ) from None
                _require(
                    isinstance(asset_id, str) and _HASH.fullmatch(asset_id),
                    "invalid_dataset_asset_reference",
                )
                dataset_asset_refs.add(asset_id)
    _require(
        row_count == dataset["case_count"] and row_count > 0,
        "dataset_case_count_mismatch",
    )
    lineage = task["lineage"]
    if lineage is not None:
        _require(
            kind == "effect"
            and isinstance(lineage, dict)
            and set(lineage)
            == {
                "parent_run_id",
                "root_run_id",
                "parent_snapshot_sha256",
                "selection_mode",
                "selected_case_ids",
                "source_attempts",
            },
            "invalid_task_lineage",
        )
        identifier(lineage["parent_run_id"])
        identifier(lineage["root_run_id"])
        _require(
            isinstance(lineage["parent_snapshot_sha256"], str)
            and _HASH.fullmatch(lineage["parent_snapshot_sha256"]),
            "invalid_task_lineage",
        )
        _require(
            lineage["selection_mode"] in {"explicit", "failed_or_unfinished"},
            "invalid_task_lineage",
        )
        selected = lineage["selected_case_ids"]
        _require(
            isinstance(selected, list)
            and bool(selected)
            and all(
                isinstance(case_id, str) and 1 <= len(case_id) <= 256
                for case_id in selected
            )
            and len(set(selected)) == len(selected)
            and set(selected) == case_ids,
            "invalid_task_lineage",
        )
        source_attempts = lineage["source_attempts"]
        _require(
            isinstance(source_attempts, dict)
            and set(source_attempts) == set(selected)
            and all(
                isinstance(attempts, list)
                and all(type(index) is int and index >= 1 for index in attempts)
                and len(set(attempts)) == len(attempts)
                for attempts in source_attempts.values()
            ),
            "invalid_task_lineage",
        )
    assets = task["assets"]
    _require(isinstance(assets, list) and len(assets) <= 100000, "invalid_task_assets")
    known_assets = set()
    asset_kinds = {}
    for asset in assets:
        _require(
            isinstance(asset, dict)
            and set(asset)
            == {"asset_id", "sha256", "size_bytes", "display_name", "kind"},
            "invalid_task_asset",
        )
        asset_id = asset["asset_id"]
        _require(
            isinstance(asset_id, str)
            and _HASH.fullmatch(asset_id)
            and asset_id == asset["sha256"],
            "invalid_task_asset",
        )
        _require(
            type(asset["size_bytes"]) is int
            and 0 <= asset["size_bytes"] <= limits.max_file_bytes,
            "invalid_task_asset",
        )
        _require(
            isinstance(asset["display_name"], str)
            and asset["kind"] in {"attachment", "tokenizer", "ca_certificate"},
            "invalid_task_asset",
        )
        try:
            AssetRecord(
                asset_id=asset_id,
                sha256=asset["sha256"],
                size_bytes=asset["size_bytes"],
                safe_name=asset["display_name"],
                storage_ref=f"sha256/{asset_id[:2]}/{asset_id}",
            )
        except (ValueError, TypeError):
            raise PackageError("TASK_PACKAGE_INVALID", "invalid_task_asset") from None
        asset_path = f"assets/{asset_id}"
        _require(
            asset_path in file_entries
            and file_entries[asset_path]["size_bytes"] == asset["size_bytes"]
            and file_entries[asset_path]["sha256"] == asset["sha256"],
            "task_asset_file_mismatch",
        )
        _require(asset_id not in asset_kinds, "duplicate_task_asset")
        known_assets.add(asset_id)
        asset_kinds[asset_id] = asset["kind"]
    ca_asset_id = target.get("ca_asset_id")
    _require(
        ca_asset_id is None
        or ca_asset_id in known_assets
        and asset_kinds[ca_asset_id] == "ca_certificate",
        "invalid_ca_asset_reference",
    )
    _require(
        ("custom-ca" in manifest["compatibility"]["required_capabilities"])
        == (ca_asset_id is not None),
        "ca_capability_mismatch",
    )
    _require(
        {name for name in file_entries if name.startswith("assets/")}
        == {f"assets/{asset_id}" for asset_id in known_assets},
        "unreferenced_task_asset_file",
    )
    _require(
        dataset_asset_refs.issubset(known_assets), "dataset_asset_reference_missing"
    )
    workflow_asset_refs = {
        part.value
        for step in workflow_spec.request.steps
        for part in step.body.parts
        if part.is_file and _HASH.fullmatch(part.value)
    }
    _require(
        workflow_asset_refs.issubset(known_assets), "workflow_asset_reference_missing"
    )
    tokenizer_profiles = task["tokenizer_profiles"]
    _require(
        isinstance(tokenizer_profiles, list) and len(tokenizer_profiles) <= 256,
        "invalid_tokenizer_profiles",
    )
    seen_profile_ids = set()
    seen_aliases = set()
    for profile in tokenizer_profiles:
        _require(
            isinstance(profile, dict)
            and set(profile)
            == {
                "profile_id",
                "aliases",
                "asset_id",
                "revision",
                "tokenizer_format",
                "chat_template_scope",
            },
            "invalid_tokenizer_profile",
        )
        _require(
            isinstance(profile["profile_id"], str)
            and 1 <= len(profile["profile_id"]) <= 128,
            "invalid_tokenizer_profile",
        )
        _require(
            profile["profile_id"] not in seen_profile_ids, "duplicate_tokenizer_profile"
        )
        seen_profile_ids.add(profile["profile_id"])
        _require(
            isinstance(profile["aliases"], list)
            and bool(profile["aliases"])
            and len(profile["aliases"]) <= 64
            and all(
                isinstance(alias, str) and 1 <= len(alias) <= 256
                for alias in profile["aliases"]
            ),
            "invalid_tokenizer_profile",
        )
        _require(
            profile["asset_id"] in known_assets
            and any(
                asset["asset_id"] == profile["asset_id"]
                and asset["kind"] == "tokenizer"
                for asset in assets
            ),
            "tokenizer_asset_missing",
        )
        _require(
            profile["revision"] is None
            or isinstance(profile["revision"], str)
            and len(profile["revision"]) <= 256,
            "invalid_tokenizer_profile",
        )
        _require(
            profile["tokenizer_format"] == "tokenizers_json"
            and profile["chat_template_scope"] == "visible_text_only",
            "unsupported_tokenizer_profile",
        )
        asset = next(item for item in assets if item["asset_id"] == profile["asset_id"])
        try:
            model_profile = ModelProfile(
                profile_id=profile["profile_id"],
                aliases=tuple(profile["aliases"]),
                tokenizer_path=f"assets/{profile['asset_id']}",
                tokenizer_sha256=profile["asset_id"],
                revision=profile["revision"],
                tokenizer_format=profile["tokenizer_format"],
                chat_template_scope=profile["chat_template_scope"],
                tokenizer_size_bytes=asset["size_bytes"],
            )
        except (ValueError, TypeError):
            raise PackageError(
                "TASK_PACKAGE_INVALID", "invalid_tokenizer_profile"
            ) from None
        for alias in model_profile.aliases:
            normalized = "".join(
                char
                for char in unicodedata.normalize("NFKC", alias).casefold()
                if char.isalnum() or char in "._-"
            )
            _require(
                bool(normalized) and normalized not in seen_aliases,
                "duplicate_tokenizer_alias",
            )
            seen_aliases.add(normalized)
    profile_steps = {step.step_id for step in workflow_spec.request.steps}
    streaming = task["streaming_profiles"]
    cv_profiles = task["cv_profiles"]
    _require(
        isinstance(streaming, dict)
        and isinstance(cv_profiles, dict)
        and len(streaming) <= 128
        and len(cv_profiles) <= 128,
        "invalid_task_profiles",
    )
    _require(
        set(streaming).issubset(profile_steps)
        and set(cv_profiles).issubset(profile_steps),
        "unknown_task_profile_step",
    )
    if (
        task["test_kind"] == "performance"
        and task["policy"]["measurement_scope"] == "call_only"
    ):
        start_step = task["execution"]["call_only_start_step"]
        positions = {
            step.step_id: index
            for index, step in enumerate(workflow_spec.request.steps)
        }
        _require(start_step in positions, "unknown_call_only_start_step")
        measured_profiles = set(streaming) | set(cv_profiles)
        _require(
            all(
                positions[step_id] >= positions[start_step]
                for step_id in measured_profiles
            ),
            "profile_outside_call_only_scope",
        )
    try:
        for profile_document in streaming.values():
            _require(isinstance(profile_document, dict), "invalid_streaming_profile")
            values = dict(profile_document)
            for key in (
                "content_event_types",
                "finish_event_types",
                "error_event_types",
                "usage_event_types",
                "finish_values",
            ):
                if key in values:
                    _require(isinstance(values[key], list), "invalid_streaming_profile")
                    values[key] = tuple(values[key])
            GenerationProfile(**values)
        for profile_document in cv_profiles.values():
            CVMetricProfile.from_document(profile_document)
        limits_doc = task["limits"]
        transport_limits = TransportLimits(**limits_doc)
        _require(
            execution["connect_timeout_seconds"]
            == transport_limits.connect_timeout_seconds
            and execution["request_timeout_seconds"]
            == transport_limits.total_timeout_seconds
            and execution["concurrency"] <= transport_limits.max_connections
            and execution["transaction_timeout_seconds"]
            >= execution["request_timeout_seconds"],
            "execution_transport_limit_mismatch",
        )
    except (ValueError, TypeError, KeyError):
        raise PackageError(
            "TASK_PACKAGE_INVALID", "invalid_task_profiles_or_limits"
        ) from None
    _require(
        kind == "performance" or not streaming and not cv_profiles,
        "performance_profiles_require_performance_mode",
    )
    return row_count


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def validate_task_package(path: Path, limits: PackageLimits) -> dict:
    """Validate a task ZIP without extracting files or initiating network activity."""
    if (
        not isinstance(path, Path)
        or not path.is_absolute()
        or not isinstance(limits, PackageLimits)
    ):
        raise ValueError(
            "validation requires an absolute package path and validated limits"
        )
    try:
        _require(not path.is_symlink() and path.is_file(), "invalid_archive_path")
        if path.stat().st_size > limits.max_archive_bytes:
            raise PackageError("PACKAGE_LIMIT_EXCEEDED", "archive_size_limit")
        with ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > limits.max_files:
                raise PackageError("PACKAGE_LIMIT_EXCEEDED", "file_count_limit")
            members = {}
            normalized = set()
            total = 0
            for info in infos:
                _require(info.orig_filename == info.filename, "invalid_member_path")
                normalized_name = safe_name(info.filename)
                _require(
                    normalized_name not in normalized, "duplicate_or_casefolded_member"
                )
                normalized.add(normalized_name)
                _require(
                    not info.is_dir()
                    and stat.S_IFMT(info.external_attr >> 16) in {0, stat.S_IFREG}
                    and not info.flag_bits & 1,
                    "links_directories_or_encryption_not_supported",
                )
                _require(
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
                _require(
                    info.filename in {"manifest.json", "checksums.sha256", "task.json"}
                    or bool(
                        re.fullmatch(
                            r"datasets/[A-Za-z0-9_-]{1,128}\.jsonl", info.filename
                        )
                    )
                    or bool(re.fullmatch(r"assets/[a-f0-9]{64}", info.filename)),
                    "unknown_payload_path",
                )
                members[info.filename] = info
            _require(
                {"manifest.json", "checksums.sha256", "task.json"}.issubset(members),
                "required_file_missing",
            )
            manifest_bytes = _read_member(
                archive, "manifest.json", maximum=limits.max_file_bytes
            )
            manifest = strict_json(manifest_bytes)
            _require(
                isinstance(manifest, dict) and set(manifest) == _MANIFEST_FIELDS,
                "invalid_manifest_fields",
            )
            _require(
                manifest["format"] == "aiperf-package"
                and manifest["kind"] == "task"
                and manifest["schema_version"] == "1.2",
                "unsupported_task_package_version",
            )
            _require(
                isinstance(manifest["package_id"], str)
                and _PACKAGE_ID.fullmatch(manifest["package_id"]),
                "invalid_package_id",
            )
            _timestamp(manifest["created_at_utc"])
            _require(isinstance(manifest["task_id"], str), "invalid_task_id")
            identifier(manifest["task_id"])
            _require(
                isinstance(manifest["task_snapshot_sha256"], str)
                and _HASH.fullmatch(manifest["task_snapshot_sha256"]),
                "invalid_task_snapshot_hash",
            )
            producer = manifest["producer"]
            _require(
                isinstance(producer, dict)
                and set(producer) == {"app_version", "engine_version"}
                and all(isinstance(v, str) and v for v in producer.values()),
                "invalid_producer",
            )
            compatibility = manifest["compatibility"]
            _require(
                isinstance(compatibility, dict)
                and set(compatibility)
                == {"minimum_worker_version", "required_capabilities"},
                "invalid_compatibility",
            )
            _require(
                isinstance(compatibility["minimum_worker_version"], str)
                and bool(compatibility["minimum_worker_version"]),
                "invalid_compatibility",
            )
            caps = compatibility["required_capabilities"]
            _require(
                isinstance(caps, list)
                and len(set(caps)) == len(caps)
                and all(
                    isinstance(v, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", v)
                    for v in caps
                ),
                "invalid_compatibility",
            )
            entries = manifest["files"]
            _require(
                isinstance(entries, list) and bool(entries), "invalid_manifest_files"
            )
            file_entries = {}
            for entry in entries:
                _require(
                    isinstance(entry, dict) and set(entry) == _FILE_FIELDS,
                    "invalid_manifest_file",
                )
                name = entry["path"]
                safe_name(name)
                _require(
                    name not in {"manifest.json", "checksums.sha256"}
                    and name not in file_entries,
                    "invalid_manifest_file",
                )
                _require(
                    type(entry["size_bytes"]) is int
                    and entry["size_bytes"] >= 0
                    and isinstance(entry["sha256"], str)
                    and _HASH.fullmatch(entry["sha256"])
                    and isinstance(entry["media_type"], str)
                    and bool(entry["media_type"]),
                    "invalid_manifest_file",
                )
                file_entries[name] = entry
            _require(
                set(file_entries) | {"manifest.json", "checksums.sha256"}
                == set(members),
                "manifest_member_mismatch",
            )
            _require("task.json" in file_entries, "task_file_missing")
            for name, entry in file_entries.items():
                count, digest = _hash_member(
                    archive,
                    name,
                    expected_size=entry["size_bytes"],
                    maximum=limits.max_file_bytes,
                )
                _require(
                    count == entry["size_bytes"] and digest == entry["sha256"],
                    "manifest_digest_mismatch",
                )
            checksum_bytes = _read_member(
                archive, "checksums.sha256", maximum=limits.max_file_bytes
            )
            checksums = {}
            for line in checksum_bytes.splitlines():
                _require(
                    bool(re.fullmatch(rb"[a-f0-9]{64}  [^\r\n]+", line)),
                    "invalid_checksum_line",
                )
                digest, name = line[:64].decode("ascii"), line[66:].decode("utf-8")
                safe_name(name)
                _require(name not in checksums, "duplicate_checksum_path")
                checksums[name] = digest
            expected_checksums = {
                "manifest.json": _sha256(manifest_bytes),
                **{name: item["sha256"] for name, item in file_entries.items()},
            }
            _require(checksums == expected_checksums, "checksum_manifest_mismatch")
            task_bytes = _read_member(
                archive, "task.json", maximum=limits.max_file_bytes
            )
            _require(
                _sha256(task_bytes) == manifest["task_snapshot_sha256"],
                "task_snapshot_hash_mismatch",
            )
            task_document = strict_json(task_bytes)
            case_count = _validate_task(
                task_document, manifest, archive, file_entries, limits
            )
            required_for_task = _required_capabilities(task_document["task"])
            _require(
                required_for_task.issubset(set(caps)),
                "required_capability_missing",
            )
            return {
                "package_id": manifest["package_id"],
                "task_id": manifest["task_id"],
                "test_kind": manifest["test_kind"],
                "task_snapshot_sha256": manifest["task_snapshot_sha256"],
                "file_count": len(file_entries),
                "expanded_bytes": total,
                "case_count": case_count,
                "required_capabilities": list(caps),
            }
    except PackageError:
        raise
    except (
        BadZipFile,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
        EOFError,
        ZlibError,
    ):
        raise PackageError("TASK_PACKAGE_INVALID", "invalid_task_package") from None
