import asyncio
import json
import unittest
from dataclasses import asdict
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

WEB_API_INSTALLED = all(find_spec(name) for name in ("fastapi", "uvicorn", "httpx"))


@unittest.skipUnless(WEB_API_INSTALLED, "requires FastAPI and httpx")
class WorkflowJobApiTests(unittest.TestCase):
    origin = "http://127.0.0.1:8994"
    target = "https://api.example.test"

    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="workflow-job-api-")
        self.addCleanup(self.temporary.cleanup)
        from fastapi.testclient import TestClient

        from aiperf.web.app import create_app

        self.client = self.enterContext(
            TestClient(
                create_app(
                    Path(self.temporary.name), dist=Path(self.temporary.name) / "dist"
                ),
                base_url=self.origin,
            )
        )
        self.patch_env = patch.dict(
            "os.environ",
            {
                "AIPERF_TEST_KEY": "synthetic-secret",
                "AIPERF_SECRET_API_KEY": "synthetic-secret",
            },
        )
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)
        from aiperf.datasets import DatasetCatalog, DatasetFormat

        self.dataset = DatasetCatalog(Path(self.temporary.name) / "datasets").create(
            "workflow cases",
            DatasetFormat.JSONL,
            b'{"case_id":"case-1","values":{"question":"hello","asset":"asset"}}\n',
        )
        uploaded = self.client.post(
            "/api/v1/assets",
            params={"filename": "source.txt"},
            content=b"workflow attachment",
            headers={"Origin": self.origin},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        self.asset = uploaded.json()
        self.dataset = DatasetCatalog(Path(self.temporary.name) / "datasets").update(
            self.dataset.dataset_id,
            DatasetFormat.JSONL,
            json.dumps(
                {
                    "case_id": "case-1",
                    "values": {
                        "question": "hello",
                        "asset": self.asset["asset_id"],
                    },
                }
            ).encode("utf-8")
            + b"\n",
        )

    def workflow(self, *, response_check=False):
        document = {
            "request": {
                "steps": [
                    {
                        "step_id": "upload",
                        "name": "Upload document",
                        "method": "POST",
                        "url": f"{self.target}/files",
                        "query": [],
                        "headers": [],
                        "body": {
                            "kind": "multipart",
                            "value": None,
                            "parts": [
                                {
                                    "name": "file",
                                    "value": self.asset["asset_id"],
                                    "is_file": True,
                                    "filename": self.asset["safe_name"],
                                }
                            ],
                        },
                        "timeout_seconds": None,
                    },
                    {
                        "step_id": "run",
                        "name": "Business request",
                        "method": "POST",
                        "url": f"{self.target}/run",
                        "query": [],
                        "headers": [
                            {
                                "name": "Authorization",
                                "value": "{{secrets.API_KEY}}",
                                "sensitive": True,
                            }
                        ],
                        "body": {
                            "kind": "json",
                            "value": {"file_id": "", "question": ""},
                            "parts": [],
                        },
                        "timeout_seconds": None,
                    },
                ]
            },
            "bindings": [
                {
                    "step_id": "upload",
                    "source_pointer": "/values/asset",
                    "target_kind": "multipart",
                    "target_index": 0,
                },
                {
                    "step_id": "run",
                    "source_pointer": "",
                    "source_step": "upload",
                    "source_name": "file_id",
                    "target_kind": "json_body",
                    "target_pointer": "/file_id",
                },
                {
                    "step_id": "run",
                    "source_pointer": "/values/question",
                    "target_kind": "json_body",
                    "target_pointer": "/question",
                },
            ],
            "extractions": [
                {
                    "step_id": "upload",
                    "name": "file_id",
                    "pointer": "/data/id",
                    "source": "json",
                    "value_type": "string",
                }
            ],
            "policies": [],
        }
        if response_check:
            document["policies"] = [
                {
                    "step_id": "run",
                    "allowed_statuses": [200],
                    "response_check": {"pointer": "/status", "equals": "ok"},
                }
            ]
        return document

    def payload(self, *, test_kind="effect", authorized=True, response_check=False):
        return {
            "name": "upload workflow",
            "test_kind": test_kind,
            "dataset_id": self.dataset.dataset_id,
            "workflow": self.workflow(response_check=response_check),
            "allowed_origins": [self.target],
            "authorized": authorized,
            "timeout_seconds": 30,
            "concurrency": 1,
            "request_count": 2 if test_kind == "performance" else None,
            "duration_seconds": None,
            "retry": {
                "max_attempts": 1,
                "delay_seconds": 0,
                "max_delay_seconds": 0,
                "backoff": "fixed",
                "retryable_conditions": [],
                "replay_from_start": False,
            },
            "managed_assets": [self.asset],
        }

    def create_parent_effect_run(self, *, failed_case_ids=()):
        from aiperf.application.policies import RetryPolicy
        from aiperf.application.serialization import case_document, workflow_document
        from aiperf.assets import AssetRecord, AssetStore
        from aiperf.datasets import DatasetFormat, iter_dataset_cases
        from aiperf.persistence.run_store import RunStore
        from aiperf.requests import BodyKind, RequestBody, RequestSpec, RequestStep
        from aiperf.transport import AiohttpTransport, TargetPolicy, TransportLimits
        from aiperf.workflows import StepBinding, WorkflowSpec

        workspace = Path(self.temporary.name)
        spec = WorkflowSpec(
            RequestSpec(
                (
                    RequestStep(
                        "run",
                        "Run",
                        "POST",
                        f"{self.target}/run",
                        body=RequestBody(BodyKind.JSON, {"question": ""}),
                    ),
                )
            ),
            (StepBinding("run", "/values/question", "json_body", "/question"),),
        )
        dataset_dir = Path(self.temporary.name) / "dataset-temp"
        dataset_dir.mkdir(exist_ok=True)
        data_file = dataset_dir / "cases.jsonl"
        data_file.write_bytes(
            b'{"case_id":"case-1","values":{"question":"one"}}\n'
            b'{"case_id":"case-2","values":{"question":"two"}}\n'
        )
        cases = tuple(
            iter_dataset_cases(data_file, DatasetFormat.JSONL, dataset_root=dataset_dir)
        )
        asset = AssetRecord(**self.asset)
        transport = AiohttpTransport(
            target_policy=TargetPolicy((self.target,), True),
            limits=TransportLimits(5, 30, 65536, 4 * 1024 * 1024, 1),
            secrets={"API_KEY": "synthetic-secret"},
            asset_store=AssetStore(workspace / "assets"),
            assets={asset.asset_id: asset},
        )
        run_id = "parent-effect-run"
        snapshot = {
            "format": "aiperf-local-effect/1",
            "run_id": run_id,
            "workflow": workflow_document(spec),
            "cases": [case_document(case) for case in cases],
            "retry": asdict(RetryPolicy()),
            "transaction_timeout_seconds": 30,
            "capture_limit_bytes": 4 * 1024 * 1024,
            "concurrency": 1,
            "max_capture_bytes": 8 * 1024 * 1024,
            "transport": transport.configuration_facts(),
            "lineage": None,
        }
        with RunStore(workspace / "runs" / run_id) as store:
            store.initialize(snapshot, resume=False)
            for case in cases:
                store.start_attempt(case.case_id, 1)
                failed = case.case_id in failed_case_ids
                store.finish_attempt(
                    case.case_id,
                    1,
                    status="failed" if failed else "completed",
                    error_code="CONNECT_ERROR" if failed else None,
                )
            store.set_status("completed")
        asyncio.run(transport.close())
        return run_id

    def test_create_rerun_job_from_parent_snapshot_with_explicit_case_selection(self):
        parent_id = self.create_parent_effect_run(failed_case_ids={"case-1"})
        response = self.client.post(
            f"/api/v1/runs/{parent_id}/rerun",
            json={"authorized": True, "case_ids": ["case-2"]},
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 201, response.text)
        result = response.json()
        self.assertEqual(result["parent_run_id"], parent_id)
        self.assertEqual(result["case_count"], 1)
        child_path = Path(self.temporary.name) / "jobs" / result["file"]
        child = json.loads(child_path.read_text(encoding="utf-8"))
        self.assertEqual(child["parent_run_id"], parent_id)
        self.assertEqual(child["case_ids"], ["case-2"])
        self.assertEqual(child["dataset"]["snapshot_run_id"], parent_id)
        self.assertEqual(
            child["workflow"]["request"]["steps"][0]["url"], f"{self.target}/run"
        )

    def test_workflow_step_preview_renders_bindings_without_network_requests(self):
        response = self.client.post(
            "/api/v1/workflows/preview",
            json={
                "dataset_id": self.dataset.dataset_id,
                "step_id": "run",
                "case_id": "case-1",
                "workflow": self.workflow(),
            },
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertFalse(result["network_sent"])
        self.assertEqual(result["request"]["body"]["value"]["question"], "hello")
        self.assertEqual(
            result["unresolved_response_bindings"][0]["source_name"], "file_id"
        )

    def test_workflow_preview_recommends_type_safe_unambiguous_bindings(self):
        workflow = self.workflow()
        workflow["bindings"] = [
            binding
            for binding in workflow["bindings"]
            if binding["step_id"] == "upload"
        ]
        response = self.client.post(
            "/api/v1/workflows/preview",
            json={
                "dataset_id": self.dataset.dataset_id,
                "step_id": "run",
                "case_id": "case-1",
                "workflow": workflow,
            },
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 200, response.text)
        recommendations = response.json().get("recommendations")
        self.assertEqual(
            [
                (item["target_pointer"], item["source"])
                for item in (recommendations or [])
            ],
            [
                ("/file_id", "response:upload:file_id"),
                ("/question", "dataset:/values/question"),
            ],
        )
        self.assertTrue(all(item["confidence"] == "high" for item in recommendations))
        self.assertTrue(all(item["reason"] for item in recommendations))
        self.assertEqual(response.json()["unresolved_response_bindings"], [])

    def test_workflow_preview_normalizes_names_and_allows_one_source_to_multiple_targets(
        self,
    ):
        from aiperf.datasets import DatasetCatalog, DatasetFormat

        DatasetCatalog(Path(self.temporary.name) / "datasets").update(
            self.dataset.dataset_id,
            DatasetFormat.JSONL,
            b'{"case_id":"case-1","values":{"user_question":"hello"}}\n',
        )
        workflow = self.workflow()
        workflow["bindings"] = [
            binding
            for binding in workflow["bindings"]
            if binding["step_id"] == "upload"
        ]
        run_step = next(
            item for item in workflow["request"]["steps"] if item["step_id"] == "run"
        )
        run_step["body"]["value"] = {"userQuestion": "", "question": ""}
        response = self.client.post(
            "/api/v1/workflows/preview",
            json={
                "dataset_id": self.dataset.dataset_id,
                "step_id": "run",
                "case_id": "case-1",
                "workflow": workflow,
            },
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 200, response.text)
        recommendations = response.json()["recommendations"]
        self.assertEqual(
            [
                (item["target_pointer"], item["source"], item["match"])
                for item in recommendations
            ],
            [
                ("/userQuestion", "dataset:/values/user_question", "exact_name"),
                ("/question", "dataset:/values/user_question", "name_segment"),
            ],
        )
        self.assertEqual(
            [item["confidence"] for item in recommendations], ["high", "review"]
        )

    def test_workflow_preview_omits_ambiguous_and_type_incompatible_suggestions(self):
        from aiperf.datasets import DatasetCatalog, DatasetFormat

        DatasetCatalog(Path(self.temporary.name) / "datasets").update(
            self.dataset.dataset_id,
            DatasetFormat.JSONL,
            b'{"case_id":"case-1","values":{"user-question":"a","user_question":"b","count":"5"}}\n',
        )
        workflow = self.workflow()
        workflow["bindings"] = [
            binding
            for binding in workflow["bindings"]
            if binding["step_id"] == "upload"
        ]
        run_step = next(
            item for item in workflow["request"]["steps"] if item["step_id"] == "run"
        )
        run_step["body"]["value"] = {"userQuestion": "", "count": 0}
        response = self.client.post(
            "/api/v1/workflows/preview",
            json={
                "dataset_id": self.dataset.dataset_id,
                "step_id": "run",
                "case_id": "case-1",
                "workflow": workflow,
            },
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json().get("recommendations"), [])

    def test_workflow_preview_requires_consistent_types_across_dataset_samples(self):
        from aiperf.datasets import DatasetCatalog, DatasetFormat

        DatasetCatalog(Path(self.temporary.name) / "datasets").update(
            self.dataset.dataset_id,
            DatasetFormat.JSONL,
            b'{"case_id":"case-1","values":{"count":1}}\n'
            b'{"case_id":"case-2","values":{"count":"2"}}\n',
        )
        workflow = self.workflow()
        workflow["bindings"] = [
            binding
            for binding in workflow["bindings"]
            if binding["step_id"] == "upload"
        ]
        run_step = next(
            item for item in workflow["request"]["steps"] if item["step_id"] == "run"
        )
        run_step["body"]["value"] = {"count": 0}
        response = self.client.post(
            "/api/v1/workflows/preview",
            json={
                "dataset_id": self.dataset.dataset_id,
                "step_id": "run",
                "workflow": workflow,
            },
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["recommendations"], [])

    def test_workflow_preview_preserves_target_indices_and_skips_sensitive_file_parts(
        self,
    ):
        from aiperf.datasets import DatasetCatalog, DatasetFormat

        catalog = DatasetCatalog(Path(self.temporary.name) / "datasets")
        catalog.update(
            self.dataset.dataset_id,
            DatasetFormat.JSONL,
            b'{"case_id":"case-1","values":{"question":"hello","file":"unmanaged"}}\n',
        )
        workflow = self.workflow()
        workflow["bindings"] = [
            binding for binding in workflow["bindings"] if binding["step_id"] != "run"
        ]
        run_step = next(
            item for item in workflow["request"]["steps"] if item["step_id"] == "run"
        )
        run_step["query"] = [
            {"name": "token", "value": "", "sensitive": True},
            {"name": "question", "value": ""},
        ]
        run_step["body"] = {"kind": "none", "value": None, "parts": []}
        response = self.client.post(
            "/api/v1/workflows/preview",
            json={
                "dataset_id": self.dataset.dataset_id,
                "step_id": "run",
                "workflow": workflow,
            },
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 200, response.text)
        recommendations = response.json()["recommendations"]
        self.assertEqual(
            [(item["target_kind"], item["target_index"]) for item in recommendations],
            [("query", 1)],
        )

        workflow["bindings"] = [
            binding
            for binding in workflow["bindings"]
            if binding["step_id"] != "upload"
        ]
        response = self.client.post(
            "/api/v1/workflows/preview",
            json={
                "dataset_id": self.dataset.dataset_id,
                "step_id": "upload",
                "workflow": workflow,
            },
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["recommendations"], [])

    def test_workflow_preview_does_not_recommend_sensitive_response_sources(self):
        workflow = self.workflow()
        workflow["bindings"] = [
            binding
            for binding in workflow["bindings"]
            if binding["step_id"] == "upload"
        ]
        run_step = next(
            item for item in workflow["request"]["steps"] if item["step_id"] == "run"
        )
        run_step["body"]["value"] = {"file_id": ""}

        for source in (
            {"source": "json", "pointer": "/data/access_token", "header_name": None},
            {"source": "header", "pointer": "", "header_name": "Set-Cookie"},
        ):
            sensitive_workflow = json.loads(json.dumps(workflow))
            sensitive_workflow["extractions"][0].update(source)
            response = self.client.post(
                "/api/v1/workflows/preview",
                json={
                    "dataset_id": self.dataset.dataset_id,
                    "step_id": "run",
                    "case_id": "case-1",
                    "workflow": sensitive_workflow,
                },
                headers={"Origin": self.origin},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["recommendations"], [])

    def test_saves_validated_multistep_job_with_asset_and_secret_references(self):
        response = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=self.payload(),
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 201, response.text)
        saved = response.json()
        self.assertEqual(saved["case_count"], 1)
        self.assertEqual(saved["credential_env"], {"API_KEY": "AIPERF_SECRET_API_KEY"})
        job_path = Path(self.temporary.name) / "jobs" / saved["file"]
        job = json.loads(job_path.read_text(encoding="utf-8"))
        self.assertEqual(job["dataset"]["dataset_id"], self.dataset.dataset_id)
        self.assertEqual(
            job["workflow"]["request"]["steps"][0]["body"]["parts"][0]["value"],
            self.asset["asset_id"],
        )
        self.assertEqual(job["managed_assets"][0]["sha256"], self.asset["sha256"])
        self.assertEqual(job["name"], "upload workflow")
        self.assertNotIn("synthetic-secret", job_path.read_text(encoding="utf-8"))
        from aiperf.application.local_job import load_job

        (
            _config,
            cases,
            _workflow,
            transport,
            _settings,
            _profiles,
            _cv_profiles,
            _tokenizers,
            _verified_assets,
        ) = load_job(job_path, Path(self.temporary.name))
        self.assertEqual(cases[0].case_id, "case-1")
        self.assertIn(self.asset["asset_id"], transport._assets)
        asyncio.run(transport.close())

    def test_failed_only_rerun_selects_only_failed_and_unfinished_cases(self):
        parent_id = self.create_parent_effect_run(failed_case_ids={"case-1"})
        response = self.client.post(
            f"/api/v1/runs/{parent_id}/rerun",
            json={"authorized": True},
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 201, response.text)
        result = response.json()
        self.assertEqual(result["case_count"], 1)
        child = json.loads(
            (Path(self.temporary.name) / "jobs" / result["file"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertIsNone(child["case_ids"])
        self.assertEqual(child["dataset"]["snapshot_run_id"], parent_id)

    def test_rerun_rejects_unknown_case_without_creating_child_job(self):
        parent_id = self.create_parent_effect_run(failed_case_ids={"case-1"})
        response = self.client.post(
            f"/api/v1/runs/{parent_id}/rerun",
            json={"authorized": True, "case_ids": ["not-in-parent"]},
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 422)
        jobs = self.client.get("/api/v1/local-jobs").json()["items"]
        self.assertEqual(jobs, [])

    def test_dataset_file_binding_must_reference_a_managed_asset(self):
        payload = self.payload()
        payload["managed_assets"] = []
        response = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=payload,
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/api/v1/local-jobs").json()["items"], [])

    def test_effect_retry_policy_is_persisted_with_explicit_replay_rules(self):
        payload = self.payload()
        payload["retry"] = {
            "max_attempts": 2,
            "delay_seconds": 0.1,
            "max_delay_seconds": 1.0,
            "backoff": "exponential",
            "retryable_conditions": ["CONNECT_ERROR", "HTTP_503"],
            "replay_from_start": True,
        }
        response = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=payload,
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 201, response.text)
        job = json.loads(
            (Path(self.temporary.name) / "jobs" / response.json()["file"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(job["effect"]["retry"]["max_attempts"], 2)
        self.assertEqual(
            set(job["effect"]["retry"]["retryable_conditions"]),
            {"CONNECT_ERROR", "HTTP_503"},
        )
        self.assertTrue(job["effect"]["retry"]["replay_from_start"])

    def test_secret_header_cannot_be_replaced_from_dataset_binding(self):
        payload = self.payload()
        payload["workflow"]["bindings"].append(
            {
                "step_id": "run",
                "source_pointer": "/values/question",
                "target_kind": "header",
                "target_index": 0,
            }
        )
        response = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=payload,
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/api/v1/local-jobs").json()["items"], [])

    def test_effect_only_business_rules_are_rejected_for_performance_workflow(self):
        response = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=self.payload(test_kind="performance", response_check=True),
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/api/v1/local-jobs").json()["items"], [])

    def test_saves_and_validates_per_step_cv_metric_profiles(self):
        from aiperf.datasets import DatasetCatalog, DatasetFormat

        DatasetCatalog(Path(self.temporary.name) / "datasets").update(
            self.dataset.dataset_id,
            DatasetFormat.JSONL,
            b'{"case_id":"case-1","values":{"question":"hello","asset":"'
            + self.asset["asset_id"].encode("ascii")
            + b'","images":2,"frames":0,"width":10,"height":20,"input_bytes":100}}\n',
        )
        payload = self.payload(test_kind="performance")
        payload["cv_profiles"] = {
            "run": {
                "images_pointer": "/values/images",
                "frames_pointer": "/values/frames",
                "width_pointer": "/values/width",
                "height_pointer": "/values/height",
                "input_bytes_pointer": "/values/input_bytes",
            }
        }
        response = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=payload,
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 201, response.text)
        job_path = Path(self.temporary.name) / "jobs" / response.json()["file"]
        job = json.loads(job_path.read_text(encoding="utf-8"))
        self.assertEqual(job["cv_profiles"]["run"]["width_pointer"], "/values/width")

        for invalid_profiles in (
            {"unknown": {"images_pointer": "/values/images"}},
            {"run": {"width_pointer": "/values/width"}},
            {"run": {"images_pointer": "/secret/images"}},
            {"run": {"images_pointer": "/values/refresh_token_value"}},
            {"run": {"images_pointer": "/values/tokenizer_api_key"}},
        ):
            invalid = self.client.post(
                "/api/v1/local-jobs/from-workflow",
                json={**payload, "cv_profiles": invalid_profiles},
                headers={"Origin": self.origin},
            )
            self.assertEqual(invalid.status_code, 422, invalid.text)

        effect = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json={
                **self.payload(test_kind="effect"),
                "cv_profiles": payload["cv_profiles"],
            },
            headers={"Origin": self.origin},
        )
        self.assertEqual(effect.status_code, 422, effect.text)

        call_only = self.payload(test_kind="performance")
        call_only["measurement_scope"] = "call_only"
        call_only["call_only_start_step"] = "run"
        call_only["remote_ids_reusable"] = True
        call_only["prepared_ttl_seconds"] = 60
        call_only["cv_profiles"] = {"upload": {"images_pointer": "/values/images"}}
        rejected_preparation_profile = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=call_only,
            headers={"Origin": self.origin},
        )
        self.assertEqual(rejected_preparation_profile.status_code, 422)

        DatasetCatalog(Path(self.temporary.name) / "datasets").update(
            self.dataset.dataset_id,
            DatasetFormat.JSONL,
            b'{"case_id":"case-1","values":{"question":"hello","asset":"'
            + self.asset["asset_id"].encode("ascii")
            + b'","images":2}}\n'
            b'{"case_id":"case-2","values":{"question":"bad","asset":"'
            + self.asset["asset_id"].encode("ascii")
            + b'","images":"unknown"}}\n',
        )
        invalid_dataset = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=payload,
            headers={"Origin": self.origin},
        )
        self.assertEqual(invalid_dataset.status_code, 422, invalid_dataset.text)
        self.assertEqual(len(self.client.get("/api/v1/local-jobs").json()["items"]), 1)

    def test_saves_and_validates_step_streaming_profile(self):
        payload = self.payload(test_kind="performance")
        payload["streaming_profiles"] = {
            "run": {
                "model_id": "qwen-local",
                "content_event_types": ["message"],
                "finish_event_types": ["message"],
                "error_event_types": ["error"],
                "usage_event_types": ["message"],
                "text_pointer": "/choices/0/delta/content",
                "usage_pointer": "/usage/completion_tokens",
                "finish_pointer": "/choices/0/finish_reason",
                "finish_values": ["stop"],
                "one_token_per_content_event": False,
            }
        }
        response = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=payload,
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 201, response.text)
        job = json.loads(
            (Path(self.temporary.name) / "jobs" / response.json()["file"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(job["streaming_profiles"]["run"]["model_id"], "qwen-local")

    def test_rejects_streaming_profile_for_unknown_step(self):
        payload = self.payload(test_kind="performance")
        payload["streaming_profiles"] = {"missing": {"model_id": "unknown"}}
        response = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=payload,
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 422)

    def test_job_creation_requires_explicit_target_authorization(self):
        response = self.client.post(
            "/api/v1/local-jobs/from-workflow",
            json=self.payload(authorized=False),
            headers={"Origin": self.origin},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/api/v1/local-jobs").json()["items"], [])


if __name__ == "__main__":
    unittest.main()
