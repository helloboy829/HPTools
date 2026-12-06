from contextlib import redirect_stderr, redirect_stdout
import io
import json
from unittest.mock import patch
import unittest

from aiperf.cli import execute_job, main, read_json, relative_file
from aiperf.application.serialization import workflow_document
from aiperf.datasets import DatasetCatalog, DatasetFormat
from aiperf.persistence.run_store import RunStore
from aiperf.requests import BodyKind, NameValue, RequestBody, RequestSpec, RequestStep
from aiperf.workflows import StepBinding, WorkflowSpec
from tests.unit import test_effect_execution as fixtures


class LocalCliTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.EffectExecutionTests.asyncSetUp
    asyncTearDown = fixtures.EffectExecutionTests.asyncTearDown
    upload = fixtures.EffectExecutionTests.upload
    call = fixtures.EffectExecutionTests.call

    def write_config(self, kind="effect"):
        (self.root / "document.txt").write_bytes(b"synthetic-file")
        (self.root / "cases.jsonl").write_text(
            json.dumps(
                {
                    "case_id": "one",
                    "values": {"question": "hello", "asset": "document.txt"},
                }
            ),
            encoding="utf-8",
        )
        config = {
            "format": "aiperf-local/1",
            "test_kind": kind,
            "run_id": "local",
            "dataset": {"path": "cases.jsonl", "format": "jsonl", "max_cases": 100},
            "workflow": workflow_document(self.spec),
            "target": {
                "allowed_origins": [self.origin],
                "authorization_acknowledged": True,
                "base_url": self.origin,
            },
            "limits": {
                "connect_timeout_seconds": 0.5,
                "total_timeout_seconds": 2,
                "max_response_cache_bytes": 4096,
                "max_response_bytes": 8192,
                "max_connections": 2,
            },
            "credential_env": {"API_KEY": "AIPERF_TEST_KEY"},
            "asset_inputs": [{"field": "asset", "max_bytes": 1024}],
        }
        if kind == "effect":
            config["effect"] = {
                "retry": {"max_attempts": 1},
                "transaction_timeout_seconds": 2,
                "capture_limit_bytes": 8192,
                "concurrency": 1,
            }
        else:
            config["performance"] = {
                "concurrency": 1,
                "transaction_timeout_seconds": 2,
                "drain_timeout_seconds": 2,
                "request_count": 3,
            }
        path = self.root / "job.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        return path

    async def test_editable_catalog_run_keeps_its_original_snapshot(self):
        config = self.write_config()
        workspace = self.root / "workspace"
        catalog = DatasetCatalog(workspace / "datasets")
        dataset = catalog.create(
            "shared cases",
            DatasetFormat.JSONL,
            b'{"case_id":"catalog-case","values":{"question":"catalog value"}}\n',
        )
        document = read_json(config)
        document["dataset"] = {"dataset_id": dataset.dataset_id, "max_cases": 100}
        document.pop("asset_inputs", None)
        document["workflow"] = workflow_document(
            WorkflowSpec(
                RequestSpec(
                    (
                        RequestStep(
                            "call",
                            "business call",
                            "POST",
                            "/call",
                            headers=(
                                NameValue("Authorization", "{{secrets.API_KEY}}", True),
                            ),
                            body=RequestBody(BodyKind.JSON, {"question": ""}),
                        ),
                    )
                ),
                (StepBinding("call", "/values/question", "json_body", "/question"),),
            )
        )
        config.write_text(json.dumps(document), encoding="utf-8")

        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            result = await execute_job(config, workspace)
        self.assertEqual(result.completed_cases, 1)
        self.assertEqual(self.calls, [{"question": "catalog value"}])

        catalog.update(
            dataset.dataset_id,
            DatasetFormat.JSONL,
            b'{"case_id":"catalog-case","values":{"question":"edited later"}}\n',
        )
        with RunStore.open_history(workspace / "runs" / "local") as store:
            snapshot, _ = store.snapshot()

        self.assertEqual(snapshot["cases"][0]["values"], {"question": "catalog value"})

    async def test_configuration_runs_upload_effect_and_resume_without_scripts(self):
        config = self.write_config()
        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            result = await execute_job(config, self.root / "workspace")
            self.assertEqual(result.completed_cases, 1)
            await execute_job(config, self.root / "workspace", resume=True)
        self.assertEqual(len(self.calls), 2)
        for artifact in (
            self.root / "workspace" / "runs" / "local" / "responses"
        ).iterdir():
            self.assertNotIn(b"synthetic-secret", artifact.read_bytes())

    async def test_performance_config_cycles_and_rejects_resume(self):
        config = self.write_config("performance")
        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            result = await execute_job(config, self.root / "workspace")
            self.assertEqual(result.success_count, 3)
            with self.assertRaises(ValueError):
                await execute_job(config, self.root / "workspace", resume=True)
        self.assertEqual(len(self.calls), 6)

    async def test_failed_rerun_creates_child_with_parent_history_preserved(self):
        from aiperf.persistence.run_store import RunStore

        self.flaky = True
        config = self.write_config()
        workspace = self.root / "workspace"
        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            first = await execute_job(config, workspace)
            self.assertEqual(first.failed_cases, 1)
            document = read_json(config)
            document["run_id"] = "child"
            config.write_text(json.dumps(document), encoding="utf-8")
            result = await execute_job(config, workspace, parent_run_id="local")
            self.assertEqual(result.completed_cases, 1)
            await execute_job(config, workspace, resume=True)
        self.assertEqual(len(self.calls), 4)
        with RunStore(workspace / "runs" / "local") as parent:
            self.assertEqual(parent.attempts("one")[0]["status"], "failed")
        with RunStore(workspace / "runs" / "child") as child:
            snapshot, _ = child.snapshot()
            self.assertEqual(snapshot["lineage"]["parent_run_id"], "local")
            self.assertEqual(snapshot["lineage"]["source_attempts"], {"one": [1]})

    def test_strict_json_relative_paths_and_safe_cli_error(self):
        path = self.root / "duplicate.json"
        path.write_text('{"a": 1, "a": 2}')
        with self.assertRaises(ValueError):
            read_json(path)
        for reference in ("../outside", "C:\\outside", "\\\\server\\share", "/outside"):
            with self.assertRaises(ValueError):
                relative_file(self.root, reference)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main(
                [
                    "run",
                    "--workspace",
                    str(self.root),
                    "--config",
                    str(self.root / "synthetic-secret"),
                ]
            )
        self.assertEqual(code, 2)
        self.assertNotIn("synthetic-secret", stderr.getvalue())

    def test_inspect_uses_lightweight_journal_records(self):
        from aiperf.persistence.run_store import RunStore

        with RunStore(self.root / "runs" / "local") as store:
            store.initialize({"test": True}, resume=False)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(
                main(["inspect", "--workspace", str(self.root), "--run-id", "local"]), 0
            )
        self.assertEqual(json.loads(stdout.getvalue()), {"records": []})
