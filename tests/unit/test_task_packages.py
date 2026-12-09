import hashlib
import io
import json
import stat
import struct
import tempfile
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZipFile, ZipInfo

from aiperf.cli import main
from aiperf.packages.common import PackageError, PackageLimits
from aiperf.packages.task_validation import validate_task_package

TASK_ID = "task-01"
RUN_ID = "run-01"
PACKAGE_ID = "00000000000000000000000000000001"


def _canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _task(test_kind="effect"):
    return {
        "schema_version": "1.2",
        "task": {
            "task_id": TASK_ID,
            "run_id": RUN_ID,
            "name": "Synthetic task",
            "test_kind": test_kind,
            "target": {
                "allowed_origins": ["https://api.example.invalid"],
                "authorization_acknowledged": True,
            },
            "execution": {
                "concurrency": 2,
                "connect_timeout_seconds": 2,
                "request_timeout_seconds": 10,
                "transaction_timeout_seconds": 20,
                "dataset_mode": "sequential" if test_kind == "effect" else "cycle",
                "stop_condition": {"kind": "dataset_once"}
                if test_kind == "effect"
                else {"kind": "request_count", "request_count": 4},
            },
            "policy": {
                "schema_version": "1.2",
                "test_kind": test_kind,
                "measurement_scope": "end_to_end",
                "retry": {
                    "kind": "bounded",
                    "max_attempts": 3,
                    "delay_seconds": 1,
                    "max_delay_seconds": 5,
                    "backoff": "exponential",
                    "replay_from_start": True,
                    "retryable_conditions": ["CONNECT_ERROR"],
                }
                if test_kind == "effect"
                else {"kind": "none", "max_attempts": 1},
                "recovery": {
                    "resume_enabled": test_kind == "effect",
                    "failed_rerun_enabled": test_kind == "effect",
                    "verify_snapshot": True,
                    "single_owner_required": True,
                    "preserve_attempt_history": True,
                    "reset_attempt_budget_on_resume": False,
                },
                "capture_mode": "business_io"
                if test_kind == "effect"
                else "metrics_only",
                "evaluation_mode": "external" if test_kind == "effect" else "none",
            },
            "credential_refs": ["api_token"],
            "streaming_profiles": {},
            "cv_profiles": {},
            "assets": [],
            "tokenizer_profiles": [],
            "limits": {
                "connect_timeout_seconds": 2,
                "total_timeout_seconds": 10,
                "max_response_cache_bytes": 1024,
                "max_response_bytes": 1048576,
                "max_connections": 2,
            },
            "workflow": {
                "request": {
                    "steps": [
                        {
                            "step_id": "call",
                            "name": "Call API",
                            "method": "POST",
                            "url": "https://api.example.invalid/run",
                            "body": {"kind": "none", "parts": []},
                        }
                    ]
                },
                "bindings": [],
                "extractions": [],
                "policies": [],
            },
            "dataset": {
                "path": "datasets/cases.jsonl",
                "case_count": 1,
                "sha256": "pending",
            },
            "lineage": None,
        },
    }


def _archive(
    path,
    *,
    task=None,
    raw_task_bytes=None,
    dataset_bytes=None,
    entries=None,
    manifest_updates=None,
    checksum_mutator=None,
):
    dataset = (
        dataset_bytes
        if dataset_bytes is not None
        else b'{"case_id":"case-1","values":{"prompt":"hello"}}\n'
    )
    task_document = task or _task()
    task_document["task"]["dataset"]["sha256"] = _sha(dataset)
    task_document["task"]["dataset"]["case_count"] = len(dataset.splitlines())
    task_bytes = (
        raw_task_bytes if raw_task_bytes is not None else _canonical(task_document)
    )
    files = {"task.json": task_bytes, "datasets/cases.jsonl": dataset}
    manifest_files = [
        {
            "path": name,
            "size_bytes": len(data),
            "sha256": _sha(data),
            "media_type": "application/json"
            if name.endswith(".json")
            else "application/x-ndjson",
        }
        for name, data in files.items()
    ]
    task = task_document["task"]
    capabilities = {"jsonl-dataset"}
    if task["test_kind"] == "effect":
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
    manifest = {
        "format": "aiperf-package",
        "kind": "task",
        "schema_version": "1.2",
        "package_id": PACKAGE_ID,
        "created_at_utc": "2026-12-09T00:00:00Z",
        "producer": {"app_version": "0.1.0", "engine_version": "0.1.0"},
        "compatibility": {
            "minimum_worker_version": "0.1.0",
            "required_capabilities": sorted(capabilities),
        },
        "task_id": TASK_ID,
        "task_snapshot_sha256": _sha(task_bytes),
        "test_kind": task_document["task"]["test_kind"],
        "files": manifest_files,
    }
    manifest.update(manifest_updates or {})
    manifest_bytes = _canonical(manifest)
    checksum_lines = [f"{_sha(manifest_bytes)}  manifest.json"]
    checksum_lines.extend(f"{_sha(data)}  {name}" for name, data in files.items())
    checksums = ("\n".join(checksum_lines) + "\n").encode()
    if checksum_mutator:
        checksums = checksum_mutator(checksums)
    files = {**files, **(entries or {})}
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", manifest_bytes)
        for name, data in files.items():
            archive.writestr(name, data)
        archive.writestr("checksums.sha256", checksums)


class TaskPackageValidationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "task.zip"
        self.limits = PackageLimits(
            max_files=16,
            max_file_bytes=1024 * 1024,
            max_total_bytes=2 * 1024 * 1024,
            max_archive_bytes=2 * 1024 * 1024,
            max_compression_ratio=20,
        )

    def test_versioned_schema_documents_are_valid_json(self):
        for schema in (
            Path("schemas/1.2/manifest.schema.json"),
            Path("schemas/1.2/task.schema.json"),
            Path("schemas/1.2/run-policy.schema.json"),
        ):
            with self.subTest(schema=schema.name):
                document = json.loads(schema.read_text(encoding="utf-8-sig"))
                self.assertEqual(
                    document["$schema"], "https://json-schema.org/draft/2020-12/schema"
                )

    def test_rejects_compression_ratio_above_configured_limit(self):
        _archive(self.path, entries={"notes.txt": b"x" * 10000})
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_archive_above_configured_limit(self):
        _archive(self.path)
        limits = PackageLimits(16, 1024 * 1024, 2 * 1024 * 1024, 64, 20)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, limits)

    def test_rejects_file_and_total_expansion_limits(self):
        _archive(self.path)
        file_limits = PackageLimits(16, 128, 2 * 1024 * 1024, 2 * 1024 * 1024, 20)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, file_limits)
        total_limits = PackageLimits(16, 1024 * 1024, 128, 2 * 1024 * 1024, 20)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, total_limits)

    def test_rejects_missing_required_effect_capability(self):
        _archive(
            self.path,
            manifest_updates={
                "compatibility": {
                    "minimum_worker_version": "0.1.0",
                    "required_capabilities": ["jsonl-dataset"],
                }
            },
        )
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_lineage_attempts_not_matching_selected_cases(self):
        document = _task()
        document["task"]["lineage"] = {
            "parent_run_id": "parent-01",
            "root_run_id": "root-01",
            "parent_snapshot_sha256": "a" * 64,
            "selection_mode": "explicit",
            "selected_case_ids": ["case-1"],
            "source_attempts": {"other-case": [1]},
        }
        _archive(self.path, task=document)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_validates_task_package_and_returns_only_safe_metadata(self):
        _archive(self.path)
        result = validate_task_package(self.path, self.limits)
        self.assertEqual(result["task_id"], TASK_ID)
        self.assertEqual(result["test_kind"], "effect")
        self.assertEqual(result["file_count"], 2)
        self.assertNotIn("hello", json.dumps(result))

    def test_rejects_changed_payload_even_when_zip_is_readable(self):
        original = b'{"case_id":"case-1","values":{"prompt":"hello"}}\n'
        changed = original.replace(b"hello", b"jello")
        _archive(self.path, entries={"datasets/cases.jsonl": changed})
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_unsupported_schema_before_payload_use(self):
        _archive(self.path, manifest_updates={"schema_version": "1.1"})
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_malformed_checksum_line(self):
        def malformed(data):
            lines = data.splitlines()
            lines[0] = b"g" + lines[0][1:]
            return b"\n".join(lines) + b"\n"

        _archive(self.path, checksum_mutator=malformed)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_checksum_mismatch(self):
        _archive(
            self.path,
            checksum_mutator=lambda value: value.replace(
                b"  task.json", b"  taskx.json"
            ),
        )
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_missing_manifest_payload_member(self):
        _archive(self.path)
        with ZipFile(self.path) as source:
            retained = {
                name: source.read(name)
                for name in ("manifest.json", "task.json", "checksums.sha256")
            }
        with ZipFile(self.path, "w", ZIP_DEFLATED) as target:
            for name, data in retained.items():
                target.writestr(name, data)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_unsupported_compression_method(self):
        _archive(self.path)
        info = ZipInfo("notes.txt")
        info.compress_type = ZIP_BZIP2
        with ZipFile(self.path, "a") as archive:
            archive.writestr(info, b"unsupported")
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_zip_file_count_limit(self):
        _archive(self.path)
        limits = PackageLimits(3, 1024 * 1024, 2 * 1024 * 1024, 2 * 1024 * 1024, 20)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, limits)

    def test_rejects_casefolded_zip_member_collision(self):
        _archive(self.path)
        with ZipFile(self.path, "a") as archive:
            archive.writestr("DATASETS/cases.jsonl", b"x\n")
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_encrypted_member_flag_before_reading_payload(self):
        _archive(self.path)
        payload = bytearray(self.path.read_bytes())
        signature = b"PK\x01\x02"
        offset = 0
        while True:
            offset = payload.find(signature, offset)
            if offset < 0:
                self.fail("task.json central directory entry not found")
            name_length, extra_length, comment_length = struct.unpack_from(
                "<HHH", payload, offset + 28
            )
            name = bytes(payload[offset + 46 : offset + 46 + name_length])
            if name == b"task.json":
                flags = struct.unpack_from("<H", payload, offset + 8)[0]
                struct.pack_into("<H", payload, offset + 8, flags | 1)
                local_offset = struct.unpack_from("<I", payload, offset + 42)[0]
                local_flags = struct.unpack_from("<H", payload, local_offset + 6)[0]
                struct.pack_into("<H", payload, local_offset + 6, local_flags | 1)
                break
            offset += 46 + name_length + extra_length + comment_length
        self.path.write_bytes(payload)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_symlink_members(self):
        _archive(self.path)
        info = __import__("zipfile").ZipInfo("notes.txt")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        with ZipFile(self.path, "a") as archive:
            archive.writestr(info, b"target")
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_directory_members(self):
        _archive(self.path)
        with ZipFile(self.path, "a") as archive:
            archive.writestr("datasets/", b"")
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_duplicate_json_keys_invalid_utf8_and_nonfinite_numbers(self):
        for content in (
            b'{"schema_version":"1.2","schema_version":"1.2","task":{}}',
            b"\xff",
            b'{"schema_version":"1.2","task":{"value":NaN}}',
        ):
            with self.subTest(content=content[:10]):
                _archive(self.path, raw_task_bytes=content)
                with self.assertRaises(PackageError):
                    validate_task_package(self.path, self.limits)

    def test_rejects_duplicate_zip_member_names(self):
        _archive(self.path)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with ZipFile(self.path, "a") as archive:
                archive.writestr(
                    "datasets/cases.jsonl", b'{"case_id":"shadow","values":{}}\n'
                )
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_unlisted_extra_payload(self):
        _archive(self.path, entries={"notes.txt": b"not part of the task"})
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_traversal_member(self):
        _archive(self.path, entries={"../outside": b"x"})
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_cli_validate_task_emits_safe_metadata(self):
        _archive(self.path)
        limits_path = Path(self.temporary.name) / "limits.json"
        limits_path.write_text(
            json.dumps(
                {
                    "max_files": self.limits.max_files,
                    "max_file_bytes": self.limits.max_file_bytes,
                    "max_total_bytes": self.limits.max_total_bytes,
                    "max_archive_bytes": self.limits.max_archive_bytes,
                    "max_compression_ratio": self.limits.max_compression_ratio,
                }
            ),
            encoding="utf-8",
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(
                main(
                    [
                        "validate-task",
                        "--package",
                        str(self.path),
                        "--limits",
                        str(limits_path),
                    ]
                ),
                0,
            )
        self.assertEqual(stderr.getvalue(), "")
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["task_id"], TASK_ID)
        self.assertNotIn("hello", stdout.getvalue())

    def test_cli_validation_failure_has_generic_safe_diagnostic(self):
        _archive(self.path, manifest_updates={"schema_version": "1.1"})
        limits_path = Path(self.temporary.name) / "limits.json"
        limits_path.write_text(
            json.dumps(
                {
                    "max_files": self.limits.max_files,
                    "max_file_bytes": self.limits.max_file_bytes,
                    "max_total_bytes": self.limits.max_total_bytes,
                    "max_archive_bytes": self.limits.max_archive_bytes,
                    "max_compression_ratio": self.limits.max_compression_ratio,
                }
            ),
            encoding="utf-8",
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(
                main(
                    [
                        "validate-task",
                        "--package",
                        str(self.path),
                        "--limits",
                        str(limits_path),
                    ]
                ),
                2,
            )
        self.assertNotIn("hello", stderr.getvalue())
        self.assertIn("TASK_PACKAGE_INVALID", stderr.getvalue())

    def test_performance_call_only_requires_explicit_reusable_ids_and_ttl(self):
        document = _task("performance")
        document["task"]["policy"]["measurement_scope"] = "call_only"
        _archive(self.path, task=document)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_performance_call_only_package_preserves_preparation_policy(self):
        document = _task("performance")
        document["task"]["policy"]["measurement_scope"] = "call_only"
        document["task"]["execution"].update(
            {
                "call_only_start_step": "call",
                "remote_ids_reusable": True,
                "prepared_ttl_seconds": 60,
            }
        )
        _archive(self.path, task=document)
        result = validate_task_package(self.path, self.limits)
        self.assertEqual(result["test_kind"], "performance")

    def test_performance_duration_requires_bounded_in_flight_grace(self):
        document = _task("performance")
        document["task"]["execution"]["stop_condition"] = {
            "kind": "duration",
            "duration_seconds": 12,
        }
        _archive(self.path, task=document)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_performance_package_cannot_enable_effect_retry(self):
        document = _task("performance")
        document["task"]["policy"]["retry"] = {
            "kind": "bounded",
            "max_attempts": 2,
            "delay_seconds": 1,
            "max_delay_seconds": 2,
            "backoff": "fixed",
            "retryable_conditions": ["CONNECT_ERROR"],
        }
        _archive(self.path, task=document)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_profile_bound_to_unknown_workflow_step(self):
        document = _task("performance")
        document["task"]["streaming_profiles"] = {
            "missing-step": {"model_id": "synthetic"}
        }
        _archive(self.path, task=document)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_unknown_task_fields(self):
        document = _task()
        document["task"]["unexpected_mode"] = "silent-fallback"
        _archive(self.path, task=document)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_task_dataset_asset_reference_without_payload(self):
        document = _task()
        missing_hash = "f" * 64
        document["task"]["workflow"]["request"]["steps"][0]["body"] = {
            "kind": "multipart",
            "parts": [
                {"name": "image", "value": "", "is_file": True, "filename": "image.png"}
            ],
        }
        document["task"]["workflow"]["bindings"] = [
            {
                "step_id": "call",
                "source_pointer": "/values/image",
                "target_kind": "multipart",
                "target_pointer": "",
                "target_index": 0,
                "source_step": None,
                "source_name": None,
                "encoding": "identity",
            }
        ]
        dataset_bytes = (
            json.dumps({"case_id": "case-1", "values": {"image": missing_hash}}) + "\n"
        ).encode()
        _archive(self.path, task=document, dataset_bytes=dataset_bytes)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_target_that_was_not_explicitly_authorized(self):
        document = _task()
        document["task"]["target"]["authorization_acknowledged"] = False
        _archive(self.path, task=document)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_target_origin_mismatch_with_workflow_url(self):
        document = _task()
        document["task"]["workflow"]["request"]["steps"][0]["url"] = (
            "https://unapproved.example.invalid/run"
        )
        _archive(self.path, task=document)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_selected_case_lineage_accepts_exact_dataset_cases(self):
        document = _task()
        document["task"]["lineage"] = {
            "parent_run_id": "parent-01",
            "root_run_id": "root-01",
            "parent_snapshot_sha256": "a" * 64,
            "selection_mode": "explicit",
            "selected_case_ids": ["case-1"],
            "source_attempts": {"case-1": [1]},
        }
        _archive(self.path, task=document)
        result = validate_task_package(self.path, self.limits)
        self.assertEqual(result["case_count"], 1)

    def test_selected_case_lineage_rejects_extra_dataset_cases(self):
        document = _task()
        document["task"]["lineage"] = {
            "parent_run_id": "parent-01",
            "root_run_id": "root-01",
            "parent_snapshot_sha256": "a" * 64,
            "selection_mode": "explicit",
            "selected_case_ids": ["case-1"],
            "source_attempts": {"case-1": [1]},
        }
        dataset = (
            b'{"case_id":"case-1","values":{"prompt":"one"}}\n'
            b'{"case_id":"case-2","values":{"prompt":"two"}}\n'
        )
        _archive(self.path, task=document, dataset_bytes=dataset)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_child_rerun_must_freeze_selected_cases_and_parent_snapshot(self):
        document = _task()
        document["task"]["lineage"] = {
            "parent_run_id": "parent-01",
            "root_run_id": "root-01",
            "parent_snapshot_sha256": "a" * 64,
            "selected_case_ids": None,
        }
        _archive(self.path, task=document)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)

    def test_rejects_literal_credentials_in_task_payload(self):
        document = _task()
        document["task"]["workflow"]["request"]["steps"][0]["headers"] = [
            {"name": "Authorization", "value": "Bearer super-secret"}
        ]
        _archive(self.path, task=document)
        with self.assertRaises(PackageError):
            validate_task_package(self.path, self.limits)


if __name__ == "__main__":
    unittest.main()
