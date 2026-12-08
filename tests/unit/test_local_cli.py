import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from unittest.mock import patch

from aiperf.application.serialization import workflow_document
from aiperf.assets import AssetStore
from aiperf.cli import execute_job, main, read_json, relative_file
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

    async def test_unused_workspace_tokenizer_asset_does_not_block_other_profile_run(
        self,
    ):
        from aiperf.persistence.run_store import RunStore
        from aiperf.tokenization.catalog import TokenizerProfileCatalog

        self.stream_response = True
        self.stream_usage = False
        config_path = self.write_config("performance")
        document = read_json(config_path)
        document["streaming_profiles"] = {
            "call": {
                "model_id": "Qwen2.5-7B-Instruct",
                "content_event_types": ["message"],
                "finish_event_types": ["message"],
                "text_pointer": "/choices/0/delta/content",
                "finish_pointer": "/choices/0/finish_reason",
                "finish_values": ["stop"],
            }
        }
        config_path.write_text(json.dumps(document), encoding="utf-8")
        workspace = self.root / "workspace"
        assets = AssetStore(workspace / "assets")
        try:
            from tokenizers import Tokenizer
            from tokenizers.models import WordLevel
            from tokenizers.pre_tokenizers import Whitespace
        except ImportError:
            valid_content = b'{"version":"1.0","model":{"type":"BPE"}}'
        else:
            tokenizer = Tokenizer(
                WordLevel({"[UNK]": 0, "hello": 1}, unk_token="[UNK]")
            )
            tokenizer.pre_tokenizer = Whitespace()
            tokenizer_path = self.root / "valid-tokenizer.json"
            tokenizer.save(str(tokenizer_path))
            valid_content = tokenizer_path.read_bytes()
        valid_asset = assets.store(
            io.BytesIO(valid_content),
            filename="tokenizer.json",
            max_bytes=64 * 1024 * 1024,
        )
        try:
            from tokenizers import Tokenizer
            from tokenizers.models import WordLevel
            from tokenizers.pre_tokenizers import Whitespace
        except ImportError:
            unused_content = (
                b'{"version":"1.0","model":{"type":"BPE"},"fixture":"unused"}'
            )
        else:
            unused_tokenizer = Tokenizer(
                WordLevel({"[UNK]": 0, "unused": 1}, unk_token="[UNK]")
            )
            unused_tokenizer.pre_tokenizer = Whitespace()
            unused_path = self.root / "unused-tokenizer.json"
            unused_tokenizer.save(str(unused_path))
            unused_content = unused_path.read_bytes()
        invalid_asset = assets.store(
            io.BytesIO(unused_content),
            filename="unused-tokenizer.json",
            max_bytes=64 * 1024 * 1024,
        )
        catalog = TokenizerProfileCatalog(workspace / "tokenizers", assets)
        catalog.upsert(
            profile_id="qwen-fixture",
            aliases=("Qwen2.5-7B-Instruct",),
            asset=valid_asset,
            revision="r1",
            chat_template_scope="visible_text_only",
        )
        catalog.upsert(
            profile_id="unused-fixture",
            aliases=("unused-model",),
            asset=invalid_asset,
            revision="r1",
            chat_template_scope="visible_text_only",
        )
        (assets.root / invalid_asset.storage_ref).write_bytes(b"tampered")

        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            summary = await execute_job(config_path, workspace)
        self.assertEqual(summary.completed_count, 3)
        with RunStore(workspace / "runs" / "local") as store:
            snapshot, _ = store.snapshot()
        self.assertEqual(
            [item["profile_id"] for item in snapshot["tokenizer_profiles"]],
            ["qwen-fixture"],
        )

    async def test_performance_run_uses_workspace_tokenizer_profile_and_snapshots_it(
        self,
    ):
        from aiperf.persistence.run_store import RunStore
        from aiperf.tokenization.catalog import TokenizerProfileCatalog
        from aiperf.tokenization.profiles import TokenizerRegistry

        self.stream_response = True
        self.stream_usage = False
        config_path = self.write_config("performance")
        document = read_json(config_path)
        document["streaming_profiles"] = {
            "call": {
                "model_id": "Qwen2.5-7B-Instruct",
                "content_event_types": ["message"],
                "finish_event_types": ["message"],
                "text_pointer": "/choices/0/delta/content",
                "finish_pointer": "/choices/0/finish_reason",
                "finish_values": ["stop"],
            }
        }
        config_path.write_text(json.dumps(document), encoding="utf-8")
        workspace = self.root / "workspace"
        assets = AssetStore(workspace / "assets")
        try:
            from tokenizers import Tokenizer
            from tokenizers.models import WordLevel
            from tokenizers.pre_tokenizers import Whitespace
        except ImportError:
            tokenizer_content = b'{"version":"1.0","model":{"type":"BPE"}}'
        else:
            tokenizer = Tokenizer(
                WordLevel({"[UNK]": 0, "hello": 1}, unk_token="[UNK]")
            )
            tokenizer.pre_tokenizer = Whitespace()
            tokenizer_path = self.root / "tokenizer.json"
            tokenizer.save(str(tokenizer_path))
            tokenizer_content = tokenizer_path.read_bytes()
        asset = assets.store(
            io.BytesIO(tokenizer_content),
            filename="tokenizer.json",
            max_bytes=64 * 1024 * 1024,
        )
        TokenizerProfileCatalog(workspace / "tokenizers", assets).upsert(
            profile_id="qwen-fixture",
            aliases=("Qwen2.5-7B-Instruct", "qwen-fixture"),
            asset=asset,
            revision="r1",
            chat_template_scope="visible_text_only",
        )

        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            summary = await execute_job(config_path, workspace)
        self.assertEqual(summary.completed_count, 3)
        self.assertEqual(len(self.calls), 6)
        with RunStore(workspace / "runs" / "local") as store:
            snapshot, _ = store.snapshot()
            records = store.records()
        self.assertEqual(
            snapshot["tokenizer_profiles"][0]["profile_id"], "qwen-fixture"
        )
        self.assertEqual(
            snapshot["tokenizer_profiles"][0]["resource_sha256"], asset.sha256
        )
        generation = records[0]["steps"][1]["generation"]
        output_tokens = generation["output_tokens"]
        expected_source = (
            "local_tokenizer"
            if TokenizerRegistry.runtime_available()
            else "generic_estimate"
        )
        self.assertEqual(output_tokens["source"], expected_source)
        if expected_source == "local_tokenizer":
            self.assertEqual(output_tokens["token_count"], 1)
        self.assertIn("output_text_only", output_tokens["method"])
        self.assertEqual(output_tokens["profile_id"], "qwen-fixture")
        self.assertEqual(output_tokens["resource_sha256"], asset.sha256)
        self.assertEqual(output_tokens["revision"], "r1")

    async def test_cv_response_limit_failure_persists_received_partial_bytes_and_incomplete_flag(
        self,
    ):
        self.large_response = True
        config = self.write_config("performance")
        document = read_json(config)
        document["limits"]["max_response_bytes"] = 64
        document["limits"]["max_response_cache_bytes"] = 32
        document["performance"]["request_count"] = 1
        document["cv_profiles"] = {"call": {"images_pointer": "/values/image_count"}}
        config.write_text(json.dumps(document), encoding="utf-8")
        (self.root / "cases.jsonl").write_text(
            json.dumps(
                {
                    "case_id": "cv-large-response",
                    "values": {
                        "question": "hello",
                        "asset": "document.txt",
                        "image_count": 2,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            await execute_job(config, self.root / "workspace")
        with RunStore(self.root / "workspace" / "runs" / "local") as store:
            report = __import__("aiperf.reporting", fromlist=["summarize"]).summarize(
                store
            )
            record = store.records()
        cv = report["cv_metrics"]["call"]
        self.assertEqual(cv["images"]["total"], 2)
        self.assertGreater(cv["response_bytes"]["total"], 64)
        self.assertEqual(cv["response_bytes"]["complete_observations"], 0)
        self.assertEqual(cv["response_bytes"]["incomplete_observations"], 1)
        self.assertFalse(cv["response_bytes"]["all_complete"])
        step = record[0]["steps"][1]
        self.assertEqual(step["error_code"], "RESPONSE_TOO_LARGE")
        self.assertFalse(step["cv_metrics"]["response_complete"])

    async def test_cv_profile_preflights_every_case_before_any_network_call(self):
        config = self.write_config("performance")
        document = read_json(config)
        document["cv_profiles"] = {"call": {"images_pointer": "/values/image_count"}}
        config.write_text(json.dumps(document), encoding="utf-8")
        (self.root / "cases.jsonl").write_text(
            '{"case_id":"first","values":{"question":"hello","asset":"document.txt","image_count":1}}\n'
            '{"case_id":"second","values":{"question":"bad","asset":"document.txt","image_count":"many"}}\n',
            encoding="utf-8",
        )

        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            with self.assertRaisesRegex(ValueError, "image_count|images"):
                await execute_job(config, self.root / "workspace")
        self.assertEqual(self.calls, [])

    async def test_cv_profile_is_saved_on_steps_and_aggregated_in_run_summary(self):
        self.stream_response = True
        config = self.write_config("performance")
        document = read_json(config)
        document["streaming_profiles"] = {
            "call": {
                "model_id": "synthetic-qwen",
                "content_event_types": ["message"],
                "finish_event_types": ["message"],
                "usage_event_types": ["message"],
                "text_pointer": "/choices/0/delta/content",
                "usage_pointer": "/usage/completion_tokens",
                "finish_pointer": "/choices/0/finish_reason",
                "finish_values": ["stop"],
            }
        }
        document["cv_profiles"] = {
            "call": {
                "images_pointer": "/values/image_count",
                "frames_pointer": "/values/frame_count",
                "width_pointer": "/values/width",
                "height_pointer": "/values/height",
                "input_bytes_pointer": "/values/input_size",
            }
        }
        config.write_text(json.dumps(document), encoding="utf-8")
        (self.root / "cases.jsonl").write_text(
            '{"case_id":"first","values":{"question":"hello","asset":"document.txt","image_count":2,"frame_count":0,"width":640,"height":480,"input_size":4096}}\n'
            '{"case_id":"second","values":{"question":"world","asset":"document.txt","image_count":0,"frame_count":3,"width":320,"height":240,"input_size":2048}}\n',
            encoding="utf-8",
        )
        document["performance"]["request_count"] = 3
        config.write_text(json.dumps(document), encoding="utf-8")

        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            summary = await execute_job(config, self.root / "workspace")
        self.assertEqual(summary.completed_count, 3)
        with RunStore(self.root / "workspace" / "runs" / "local") as store:
            snapshot, _ = store.snapshot()
            records = store.records()
            report = __import__("aiperf.reporting", fromlist=["summarize"]).summarize(
                store
            )
        self.assertEqual(
            snapshot["cv_profiles"]["call"]["images_pointer"], "/values/image_count"
        )
        self.assertEqual(records[0]["steps"][1]["cv_metrics"]["pixels"], 2 * 640 * 480)
        self.assertIn("generation", records[0]["steps"][1])
        self.assertEqual(
            records[0]["steps"][1]["generation"]["output_tokens"]["source"],
            "server_usage",
        )
        self.assertNotIn("output_text", records[0]["steps"][1]["generation"])
        cv = report["cv_metrics"]["call"]
        self.assertEqual(cv["images"]["total"], 4)
        self.assertEqual(cv["frames"]["total"], 3)
        self.assertEqual(cv["pixels"]["total"], (4 * 640 * 480) + (3 * 320 * 240))
        self.assertEqual(cv["input_bytes"]["total"], (2 * 4096) + 2048)
        self.assertEqual(cv["dimensions"]["width_min"], 320)
        self.assertEqual(cv["dimensions"]["width_max"], 640)
        self.assertEqual(cv["dimensions"]["height_min"], 240)
        self.assertEqual(cv["dimensions"]["height_max"], 480)
        self.assertEqual(cv["dimensions"]["width_coverage"], 1.0)
        self.assertEqual(cv["response_bytes"]["complete_observations"], 3)
        self.assertIsNotNone(cv["images_per_second"])
        self.assertIsNotNone(cv["frames_per_second"])
        self.assertIsNotNone(cv["amortized_ms_per_image"])
        self.assertEqual(
            cv["visual_tokens"]["reason"], "visual_preprocessor_not_configured"
        )
        self.assertEqual(report["output_tokens"]["source_counts"], {"server_usage": 3})
        self.assertNotIn("token", cv)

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

    async def test_managed_workflow_job_executes_catalog_asset_through_upload_and_call(
        self,
    ):
        workspace = self.root / "workflow-workspace"
        asset_store = AssetStore(workspace / "assets")
        asset = asset_store.store(
            io.BytesIO(b"synthetic-file"), filename="source.txt", max_bytes=1024
        )
        catalog = DatasetCatalog(workspace / "datasets")
        dataset = catalog.create(
            "workflow-input",
            DatasetFormat.JSONL,
            json.dumps(
                {
                    "case_id": "one",
                    "values": {"question": "from-catalog", "asset": asset.asset_id},
                }
            ).encode("utf-8")
            + b"\n",
        )
        config = self.write_config()
        document = read_json(config)
        document["run_id"] = "managed-workflow"
        document["dataset"] = {
            "dataset_id": dataset.dataset_id,
            "format": dataset.source_format.value,
            "max_cases": dataset.case_count,
        }
        document.pop("asset_inputs", None)
        document["managed_assets"] = [asdict(asset)]
        document["workflow"]["request"]["steps"][0]["body"]["parts"][0]["value"] = (
            asset.asset_id
        )
        config.write_text(json.dumps(document), encoding="utf-8")

        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            result = await execute_job(config, workspace)

        self.assertEqual(result.completed_cases, 1)
        self.assertEqual(self.calls[0], "upload")
        self.assertEqual(self.calls[1]["question"], "from-catalog")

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

    async def test_child_rerun_can_select_parent_snapshot_case_even_after_dataset_edit(
        self,
    ):
        from aiperf.persistence.run_store import RunStore

        self.flaky = True
        self.failed_once.add("question-2")
        config = self.write_config()
        (self.root / "cases.jsonl").write_text(
            json.dumps(
                {
                    "case_id": "failed",
                    "values": {"question": "question-1", "asset": "document.txt"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "case_id": "selected",
                    "values": {"question": "question-2", "asset": "document.txt"},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        workspace = self.root / "workspace"
        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            parent_result = await execute_job(config, workspace)
            self.assertEqual(parent_result.failed_cases, 1)
            self.assertEqual(parent_result.completed_cases, 1)

            with RunStore(workspace / "runs" / "local") as parent:
                parent_snapshot, _ = parent.snapshot()

            child = read_json(config)
            child["run_id"] = "selected-child"
            child["parent_run_id"] = "local"
            child["case_ids"] = ["selected"]
            child["dataset"] = {"snapshot_run_id": "local", "max_cases": 2}
            child["managed_assets"] = list(
                parent_snapshot["transport"]["assets"].values()
            )
            child.pop("asset_inputs", None)
            child_path = self.root / "child.json"
            child_path.write_text(json.dumps(child), encoding="utf-8")

            # Editing the original source after the parent run must not change the child input.
            (self.root / "cases.jsonl").write_text(
                json.dumps(
                    {
                        "case_id": "selected",
                        "values": {"question": "mutated", "asset": "missing"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            result = await execute_job(
                child_path,
                workspace,
                parent_run_id="local",
                case_ids=("selected",),
            )

        self.assertEqual(result.completed_cases, 1)
        self.assertEqual(self.calls[-1]["question"], "question-2")
        with RunStore(workspace / "runs" / "local") as parent:
            self.assertEqual(parent.attempts("selected")[0]["status"], "completed")
        with RunStore(workspace / "runs" / "selected-child") as child_store:
            snapshot, _ = child_store.snapshot()
            self.assertEqual(
                [case["case_id"] for case in snapshot["cases"]], ["selected"]
            )
            self.assertEqual(snapshot["lineage"]["parent_run_id"], "local")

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
