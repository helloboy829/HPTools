import hashlib
import json
import tempfile
import unittest
import zipfile
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from aiperf.application.local_job import load_job, prepare_export_job
from aiperf.application.serialization import case_document, workflow_document
from aiperf.assets import AssetStore
from aiperf.cli import main
from aiperf.datasets import DatasetCatalog, DatasetFormat
from aiperf.packages.common import PackageError, PackageLimits
from aiperf.packages.task_export import _json_lines, export_task_package
from aiperf.packages.task_validation import validate_task_package
from aiperf.persistence.run_store import RunStore
from aiperf.tokenization.catalog import TokenizerProfileCatalog
from tests.unit.tokenizer_fixtures import wordlevel_tokenizer_json


class TaskPackageExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.output = self.root / "out.aiperf-task.zip"
        self.limits = PackageLimits(
            max_files=32,
            max_file_bytes=4 * 1024 * 1024,
            max_total_bytes=16 * 1024 * 1024,
            max_archive_bytes=16 * 1024 * 1024,
            max_compression_ratio=100,
        )
        self.config_path = self.root / "job.json"
        self._write_job()

    def _write_job(self, *, kind="effect"):
        (self.root / "cases.jsonl").write_text(
            json.dumps({"case_id": "case-1", "values": {"prompt": "hello"}}) + "\n",
            encoding="utf-8",
        )
        config = {
            "format": "aiperf-local/1",
            "name": "Synthetic task",
            "test_kind": kind,
            "run_id": "export-run",
            "dataset": {"path": "cases.jsonl", "format": "jsonl", "max_cases": 10},
            "workflow": {
                "request": {
                    "steps": [
                        {
                            "step_id": "call",
                            "name": "Call",
                            "method": "POST",
                            "url": "https://api.example.invalid/run",
                            "body": {
                                "kind": "json",
                                "value": {"prompt": "{{values./prompt}}"},
                            },
                        }
                    ]
                },
                "bindings": [],
                "extractions": [],
                "policies": [],
            },
            "target": {
                "allowed_origins": ["https://api.example.invalid"],
                "authorization_acknowledged": True,
                "base_url": "https://api.example.invalid",
            },
            "limits": {
                "connect_timeout_seconds": 2,
                "total_timeout_seconds": 10,
                "max_response_cache_bytes": 1024,
                "max_response_bytes": 1048576,
                "max_connections": 2,
            },
            "credential_env": {"API_KEY": "HPTOOLS_EXPORT_TEST_SECRET"},
        }
        if kind == "effect":
            config["effect"] = {
                "retry": {"max_attempts": 1},
                "transaction_timeout_seconds": 20,
                "capture_limit_bytes": 1024,
                "concurrency": 2,
            }
        else:
            config["performance"] = {
                "concurrency": 2,
                "transaction_timeout_seconds": 20,
                "drain_timeout_seconds": 3,
                "duration_seconds": 60,
            }
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def test_export_preparation_does_not_construct_transport_or_read_secret(self):
        from aiperf.application import local_job

        with patch(
            "aiperf.application.local_job.AiohttpTransport",
            side_effect=AssertionError("transport must not be created"),
        ):
            loaded = local_job.load_job(
                self.config_path,
                self.workspace,
                resolve_credentials=False,
                create_transport=False,
            )
        self.assertIsNone(loaded[3])
        self.assertEqual(len(loaded), 9)

    def test_export_preparation_is_immutable_and_never_creates_transport(self):
        from aiperf.application import local_job

        with (
            patch.dict("os.environ", {}, clear=True),
            patch(
                "aiperf.application.local_job.AiohttpTransport",
                side_effect=AssertionError(
                    "export preparation must not create transport"
                ),
            ),
        ):
            prepared = prepare_export_job(self.config_path, self.workspace)
        self.assertIsInstance(prepared.cases, tuple)
        self.assertEqual(prepared.cases[0].case_id, "case-1")
        self.assertIsNone(prepared.ca_file)
        with self.assertRaises(TypeError):
            prepared.config["target"]["authorization_acknowledged"] = False
        with self.assertRaises(TypeError):
            prepared.assets["new"] = None
        self.assertIs(local_job.prepare_export_job, prepare_export_job)

    def test_normal_execution_still_requires_credentials(self):
        from aiperf.application.local_job import load_job

        with (
            patch.dict("os.environ", {}, clear=True),
            self.assertRaisesRegex(ValueError, "credential environment"),
        ):
            load_job(self.config_path, self.workspace)

    def test_export_without_secret_environment_and_validate_package(self):
        with patch.dict("os.environ", {}, clear=True):
            result = export_task_package(
                self.config_path,
                self.workspace,
                self.output,
                self.limits,
                minimum_worker_version="0.1.0",
                app_version="0.1.0",
                engine_version="0.1.0",
            )
        self.assertEqual(result["task_id"], "export-run")
        validated = validate_task_package(self.output, self.limits)
        self.assertEqual(validated["case_count"], 1)
        with zipfile.ZipFile(self.output) as archive:
            task = json.loads(archive.read("task.json"))
        self.assertEqual(task["task"]["credential_refs"], ["API_KEY"])
        self.assertNotIn(b"HPTOOLS_EXPORT_TEST_SECRET", self.output.read_bytes())

    def test_dataset_serialization_stops_at_file_limit(self):
        calls = []

        def document(case):
            calls.append(case)
            return {"case_id": str(case), "values": {"prompt": "x" * 100}}

        with (
            patch("aiperf.packages.task_export.case_document", side_effect=document),
            self.assertRaises(PackageError),
        ):
            _json_lines(range(100), max_bytes=256)
        self.assertLess(len(calls), 100)

    def test_export_uses_fixed_zip_member_timestamps(self):
        export_task_package(
            self.config_path,
            self.workspace,
            self.output,
            self.limits,
            minimum_worker_version="0.1.0",
        )
        with zipfile.ZipFile(self.output) as archive:
            self.assertTrue(archive.infolist())
            self.assertTrue(
                all(
                    info.date_time == (1980, 1, 1, 0, 0, 0)
                    for info in archive.infolist()
                )
            )

    def test_export_snapshots_dataset_catalog_content(self):
        catalog = DatasetCatalog(self.workspace / "datasets")
        dataset = catalog.create(
            "catalog fixture",
            DatasetFormat.JSONL,
            b'{"case_id":"catalog-1","values":{"prompt":"from catalog"}}\n',
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["dataset"] = {"dataset_id": dataset.dataset_id, "max_cases": 10}
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        export_task_package(
            self.config_path,
            self.workspace,
            self.output,
            self.limits,
            minimum_worker_version="0.1.0",
        )
        with zipfile.ZipFile(self.output) as archive:
            task = json.loads(archive.read("task.json"))["task"]
            cases = [
                json.loads(line)
                for line in archive.read(task["dataset"]["path"]).splitlines()
            ]
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["case_id"], "catalog-1")
        self.assertEqual(cases[0]["values"], {"prompt": "from catalog"})
        validate_task_package(self.output, self.limits)

    def test_export_preserves_performance_stop_and_attempt_semantics(self):
        self._write_job(kind="performance")
        export_task_package(
            self.config_path,
            self.workspace,
            self.output,
            self.limits,
            minimum_worker_version="0.1.0",
        )
        with zipfile.ZipFile(self.output) as archive:
            task = json.loads(archive.read("task.json"))["task"]
        self.assertEqual(
            task["execution"]["stop_condition"],
            {
                "kind": "duration",
                "duration_seconds": 60,
            },
        )
        self.assertEqual(task["execution"]["in_flight_grace_seconds"], 3)
        self.assertEqual(task["policy"]["retry"], {"kind": "none", "max_attempts": 1})
        self.assertEqual(task["policy"]["evaluation_mode"], "none")
        self.assertEqual(task["policy"]["measurement_scope"], "end_to_end")
        validate_task_package(self.output, self.limits)

    def test_export_preserves_call_only_preparation_contract(self):
        self._write_job(kind="performance")
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["performance"].update(
            {
                "measurement_scope": "call_only",
                "call_only_start_step": "call",
                "remote_ids_reusable": True,
                "prepared_ttl_seconds": 300,
                "request_count": 4,
            }
        )
        config["performance"].pop("duration_seconds")
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        export_task_package(
            self.config_path,
            self.workspace,
            self.output,
            self.limits,
            minimum_worker_version="0.1.0",
        )
        with zipfile.ZipFile(self.output) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            task = json.loads(archive.read("task.json"))["task"]
        self.assertEqual(task["policy"]["measurement_scope"], "call_only")
        self.assertEqual(
            task["execution"]["stop_condition"],
            {
                "kind": "request_count",
                "request_count": 4,
            },
        )
        self.assertEqual(task["execution"]["call_only_start_step"], "call")
        self.assertTrue(task["execution"]["remote_ids_reusable"])
        self.assertEqual(task["execution"]["prepared_ttl_seconds"], 300)
        self.assertIn("call-only", manifest["compatibility"]["required_capabilities"])
        validate_task_package(self.output, self.limits)

    def test_export_hashes_match_exact_payload_bytes(self):
        export_task_package(
            self.config_path,
            self.workspace,
            self.output,
            self.limits,
            minimum_worker_version="0.1.0",
        )
        with zipfile.ZipFile(self.output) as archive:
            manifest_bytes = archive.read("manifest.json")
            manifest = json.loads(manifest_bytes)
            task_bytes = archive.read("task.json")
            self.assertEqual(
                hashlib.sha256(task_bytes).hexdigest(),
                manifest["task_snapshot_sha256"],
            )
            checksums = {
                name: digest
                for digest, name in (
                    line.decode("utf-8").split("  ", 1)
                    for line in archive.read("checksums.sha256").splitlines()
                )
            }
            self.assertEqual(
                checksums["manifest.json"], hashlib.sha256(manifest_bytes).hexdigest()
            )
            for entry in manifest["files"]:
                payload = archive.read(entry["path"])
                self.assertEqual(len(payload), entry["size_bytes"])
                self.assertEqual(hashlib.sha256(payload).hexdigest(), entry["sha256"])
                self.assertEqual(checksums[entry["path"]], entry["sha256"])

    def test_export_interruption_cleans_temporary_archive(self):
        with (
            patch(
                "aiperf.packages.task_export.validate_task_package",
                side_effect=KeyboardInterrupt,
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            export_task_package(
                self.config_path,
                self.workspace,
                self.output,
                self.limits,
                minimum_worker_version="0.1.0",
            )
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.root.glob(".aiperf-task-*.tmp")), [])

    def test_export_limit_failure_cleans_temporary_archive(self):
        constrained = PackageLimits(
            max_files=8,
            max_file_bytes=64,
            max_total_bytes=128,
            max_archive_bytes=256,
            max_compression_ratio=100,
        )
        with self.assertRaises(PackageError):
            export_task_package(
                self.config_path,
                self.workspace,
                self.output,
                constrained,
                minimum_worker_version="0.1.0",
            )
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.root.glob(".aiperf-task-*.tmp")), [])

    def test_export_includes_managed_attachment_by_hash(self):
        store = AssetStore(self.workspace / "assets")
        asset = store.store(
            __import__("io").BytesIO(b"synthetic image"),
            filename="image.png",
            max_bytes=1024,
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["managed_assets"] = [
            {
                "asset_id": asset.asset_id,
                "sha256": asset.sha256,
                "size_bytes": asset.size_bytes,
                "safe_name": asset.safe_name,
                "storage_ref": asset.storage_ref,
            }
        ]
        config["workflow"]["request"]["steps"][0]["body"] = {
            "kind": "multipart",
            "parts": [
                {
                    "name": "image",
                    "value": asset.asset_id,
                    "is_file": True,
                    "filename": "image.png",
                }
            ],
        }
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        export_task_package(
            self.config_path,
            self.workspace,
            self.output,
            self.limits,
            minimum_worker_version="0.1.0",
            app_version="0.1.0",
            engine_version="0.1.0",
        )
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(archive.read(f"assets/{asset.sha256}"), b"synthetic image")
        validate_task_package(self.output, self.limits)

    def test_export_preserves_bounded_effect_retry_policy(self):
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["effect"]["retry"] = {
            "max_attempts": 2,
            "delay_seconds": 1,
            "max_delay_seconds": 2,
            "backoff": "fixed",
            "retryable_conditions": ["CONNECT_ERROR"],
            "replay_from_start": True,
        }
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        export_task_package(
            self.config_path,
            self.workspace,
            self.output,
            self.limits,
            minimum_worker_version="0.1.0",
        )
        with zipfile.ZipFile(self.output) as archive:
            task = json.loads(archive.read("task.json"))["task"]
        self.assertEqual(task["policy"]["retry"]["max_attempts"], 2)
        self.assertTrue(task["policy"]["retry"]["replay_from_start"])

    def test_export_includes_only_matched_tokenizer_resource(self):
        asset_store = AssetStore(self.workspace / "assets")
        tokenizer_json = wordlevel_tokenizer_json("hello")
        model = json.loads(tokenizer_json)["model"]
        self.assertEqual(model["type"], "WordLevel")
        self.assertIn("vocab", model)
        tokenizer_asset = asset_store.store(
            BytesIO(tokenizer_json), filename="tokenizer.json", max_bytes=1024
        )
        catalog = TokenizerProfileCatalog(self.workspace / "tokenizers", asset_store)
        catalog.upsert(
            profile_id="qwen-fixture",
            aliases=("Qwen2.5-7B-Instruct",),
            asset=tokenizer_asset,
            revision="fixture-r1",
            chat_template_scope="visible_text_only",
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["test_kind"] = "performance"
        config.pop("effect")
        config["performance"] = {
            "concurrency": 2,
            "transaction_timeout_seconds": 20,
            "drain_timeout_seconds": 3,
            "request_count": 2,
        }
        config["streaming_profiles"] = {"call": {"model_id": "Qwen2.5-7B-Instruct"}}
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        export_task_package(
            self.config_path,
            self.workspace,
            self.output,
            self.limits,
            minimum_worker_version="0.1.0",
        )
        with zipfile.ZipFile(self.output) as archive:
            task = json.loads(archive.read("task.json"))["task"]
            self.assertEqual(
                archive.read(f"assets/{tokenizer_asset.sha256}"),
                tokenizer_json,
            )
        self.assertEqual(task["tokenizer_profiles"][0]["profile_id"], "qwen-fixture")
        self.assertIn(
            "tokenizer-profile",
            validate_task_package(self.output, self.limits)["required_capabilities"],
        )

    def test_child_export_contains_only_unfinished_parent_cases(self):
        parent_id = "parent-run"
        parent_config = json.loads(self.config_path.read_text(encoding="utf-8"))
        dataset_bytes = (
            json.dumps({"case_id": "failed", "values": {"prompt": "one"}})
            + "\n"
            + json.dumps({"case_id": "completed", "values": {"prompt": "two"}})
            + "\n"
        ).encode()
        (self.root / "cases.jsonl").write_bytes(dataset_bytes)
        parent_config["run_id"] = parent_id
        parent_config["dataset"]["max_cases"] = 10
        parent_config["target"]["ca_file"] = "test-ca.pem"
        (self.root / "test-ca.pem").write_bytes(b"synthetic CA bundle")
        parent_config_path = self.root / "parent.json"
        parent_config_path.write_text(json.dumps(parent_config), encoding="utf-8")
        prepared = load_job(
            parent_config_path,
            self.workspace,
            resolve_credentials=False,
            create_transport=False,
        )
        (
            config,
            cases,
            workflow,
            _transport,
            settings,
            _stream,
            _cv,
            _tokenizers,
            assets,
        ) = prepared
        transport_facts = {
            "allowed_origins": tuple(config["target"]["allowed_origins"]),
            "authorization_acknowledged": True,
            "limits": config["limits"],
            "base_url": config["target"].get("base_url"),
            "credential_names": ["API_KEY"],
            "assets": {key: asdict(value) for key, value in assets.items()},
            "custom_ca_sha256": [hashlib.sha256(b"test-cert-der").hexdigest()],
        }
        snapshot = {
            "format": "aiperf-local-effect/1",
            "run_id": parent_id,
            "workflow": workflow_document(workflow),
            "cases": [case_document(case) for case in cases],
            "retry": asdict(settings["retry"]),
            "transaction_timeout_seconds": settings["transaction_timeout_seconds"],
            "capture_limit_bytes": settings["capture_limit_bytes"],
            "concurrency": settings["concurrency"],
            "transport": transport_facts,
            "lineage": None,
        }
        with RunStore(self.workspace / "runs" / parent_id) as store:
            store.initialize(snapshot, resume=False)
            for case in cases:
                store.start_attempt(case.case_id, 1)
                store.finish_attempt(
                    case.case_id,
                    1,
                    status="completed" if case.case_id == "completed" else "failed",
                    error_code=None if case.case_id == "completed" else "CONNECT_ERROR",
                )
            store.set_status("completed")
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["run_id"] = "child-run"
        config["target"]["ca_file"] = "test-ca.pem"
        config["parent_run_id"] = parent_id
        config["case_ids"] = None
        config["dataset"] = {"snapshot_run_id": parent_id, "max_cases": 10}
        config.pop("asset_inputs", None)
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

        with patch(
            "ssl.create_default_context",
            return_value=type(
                "FakeSSLContext",
                (),
                {"get_ca_certs": lambda self, binary_form: [b"test-cert-der"]},
            )(),
        ):
            export_task_package(
                self.config_path,
                self.workspace,
                self.output,
                self.limits,
                minimum_worker_version="0.1.0",
            )
        with zipfile.ZipFile(self.output) as archive:
            task = json.loads(archive.read("task.json"))["task"]
            rows = [
                json.loads(row)
                for row in archive.read(task["dataset"]["path"]).splitlines()
            ]
        self.assertEqual([row["case_id"] for row in rows], ["failed"])
        self.assertEqual(task["lineage"]["selected_case_ids"], ["failed"])
        self.assertEqual(task["lineage"]["selection_mode"], "failed_or_unfinished")
        self.assertEqual(task["lineage"]["source_attempts"], {"failed": [1]})
        self.assertEqual(
            task["target"]["ca_asset_id"],
            hashlib.sha256(b"synthetic CA bundle").hexdigest(),
        )
        validate_task_package(self.output, self.limits)

    def test_export_rejects_existing_destination_without_overwrite(self):
        self.output.write_bytes(b"existing")
        with self.assertRaises(PackageError):
            export_task_package(
                self.config_path,
                self.workspace,
                self.output,
                self.limits,
                minimum_worker_version="0.1.0",
            )
        self.assertEqual(self.output.read_bytes(), b"existing")

    def test_cli_export_task_emits_safe_result(self):
        limits_path = self.root / "limits.json"
        limits_path.write_text(
            json.dumps(
                {
                    "max_files": 32,
                    "max_file_bytes": 4194304,
                    "max_total_bytes": 16777216,
                    "max_archive_bytes": 16777216,
                    "max_compression_ratio": 100,
                }
            ),
            encoding="utf-8",
        )
        import io
        from contextlib import redirect_stdout

        stdout = io.StringIO()
        with patch.dict("os.environ", {}, clear=True), redirect_stdout(stdout):
            code = main(
                [
                    "export-task",
                    "--config",
                    str(self.config_path),
                    "--workspace",
                    str(self.workspace),
                    "--output",
                    str(self.output),
                    "--limits",
                    str(limits_path),
                    "--minimum-worker-version",
                    "0.1.0",
                ]
            )
        self.assertEqual(code, 0)
        self.assertNotIn("HPTOOLS_EXPORT_TEST_SECRET", stdout.getvalue())
        self.assertTrue(self.output.is_file())


if __name__ == "__main__":
    unittest.main()
