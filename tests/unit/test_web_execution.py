"""Windows-manager execution tests using only a loopback fixture server."""

import asyncio
import json
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch

from aiperf.packages.common import PackageLimits
from aiperf.packages.task_validation import validate_task_package
from tests.unit import test_effect_execution, test_local_cli
from tests.unit.test_web_history import WEB_INSTALLED


@skipUnless(WEB_INSTALLED, "requires the web and web-test extras")
class LocalWebExecutionTests(IsolatedAsyncioTestCase):
    asyncSetUp = test_effect_execution.EffectExecutionTests.asyncSetUp
    asyncTearDown = test_effect_execution.EffectExecutionTests.asyncTearDown
    upload = test_effect_execution.EffectExecutionTests.upload
    call = test_effect_execution.EffectExecutionTests.call
    write_config = test_local_cli.LocalCliTests.write_config
    ui_origin = "http://127.0.0.1:8991"

    def setUp(self):
        self.enterContext(
            patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"})
        )

    def connect(self):
        from fastapi.testclient import TestClient

        from aiperf.web.app import create_app

        return self.enterContext(
            TestClient(create_app(self.root), base_url=self.ui_origin)
        )

    def config(self, kind="effect", run_id="local", *, duration=None, resumable=False):
        path = self.write_config(kind)
        config = json.loads(path.read_text(encoding="utf-8"))
        config["run_id"] = run_id
        if duration is not None:
            del config["performance"]["request_count"]
            config["performance"]["duration_seconds"] = duration
        if resumable:
            config["effect"]["retry"] = {
                "max_attempts": 2,
                "replay_from_start": True,
                "retryable_conditions": ["REQUEST_TIMEOUT"],
                "delay_seconds": 0.01,
                "max_delay_seconds": 0.01,
            }
        jobs = self.root / "jobs"
        jobs.mkdir(exist_ok=True)
        for name in ("cases.jsonl", "document.txt"):
            (jobs / name).write_bytes((self.root / name).read_bytes())
        output = jobs / f"任务 {run_id}.json"
        output.write_text(json.dumps(config), encoding="utf-8")
        return output

    def preview(self, client, file):
        response = client.get("/api/v1/local-jobs/preview", params={"file": file.name})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("AIPERF_TEST_KEY", response.text)
        self.assertNotIn("synthetic-secret", response.text)
        return response.json()

    def payload(self, client, file):
        preview = self.preview(client, file)
        return {
            "file": file.name,
            "sha256": preview["sha256"],
            "action": preview["action"],
            "authorized": True,
        }

    def start(self, client, payload):
        return client.post(
            "/api/v1/local-runs", json=payload, headers={"Origin": self.ui_origin}
        )

    async def test_task_package_export_downloads_without_running_job(self):
        config = self.config()
        client = self.connect()
        payload = self.payload(client, config)
        response = client.post(
            "/api/v1/local-jobs/export",
            json={
                "file": payload["file"],
                "sha256": payload["sha256"],
                "authorized": True,
            },
            headers={"Origin": self.ui_origin},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["content-type"], "application/zip")
        self.assertIn("attachment;", response.headers["content-disposition"])
        self.assertEqual(response.content[:2], b"PK")
        with zipfile.ZipFile(BytesIO(response.content)) as package:
            self.assertIn("manifest.json", package.namelist())
            self.assertIn("task.json", package.namelist())
        with tempfile.TemporaryDirectory() as directory:
            package_path = Path(directory) / "download.aiperf-task.zip"
            package_path.write_bytes(response.content)
            validate_task_package(
                package_path, PackageLimits(20_000, 64 << 20, 512 << 20, 520 << 20, 100)
            )
        self.assertEqual(self.calls, [])
        self.assertFalse((self.root / "runs").exists())

    async def test_task_package_export_requires_same_origin_authorization_and_fresh_hash(
        self,
    ):
        config = self.config()
        client = self.connect()
        payload = self.payload(client, config)
        endpoint = "/api/v1/local-jobs/export"
        body = {"file": config.name, "sha256": payload["sha256"], "authorized": True}
        for headers in ({}, {"Origin": "https://other.example"}):
            self.assertEqual(
                client.post(endpoint, json=body, headers=headers).status_code, 403
            )
        authorized = {"Origin": self.ui_origin}
        for value in (False, "true"):
            result = client.post(
                endpoint, json={**body, "authorized": value}, headers=authorized
            )
            self.assertEqual(result.status_code, 422)
        config.write_text(
            config.read_text(encoding="utf-8").replace('"local"', '"changed"'),
            encoding="utf-8",
        )
        result = client.post(endpoint, json=body, headers=authorized)
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["error"]["code"], "JOB_CHANGED")
        self.assertEqual(self.calls, [])

    async def wait_terminal(self, client):
        async with asyncio.timeout(5):
            while True:
                result = client.get("/api/v1/local-execution").json()["execution"]
                if result["status"] not in {"running", "stopping"}:
                    return result
                await asyncio.sleep(0.02)

    async def test_effect_execution_through_report(self):
        config = self.config()
        client = self.connect()
        self.assertEqual(
            client.get("/api/v1/local-jobs").json()["items"], [config.name]
        )
        payload = self.payload(client, config)
        self.assertFalse((self.root / "runs").exists())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.start(client, payload).status_code, 202)
        terminal = await self.wait_terminal(client)
        self.assertEqual(terminal["status"], "completed", terminal)
        report = client.get("/api/v1/runs/local/report").json()
        self.assertEqual((report["completed_cases"], report["http_requests"]), (1, 2))
        self.assertEqual(self.start(client, payload).status_code, 409)
        self.assertEqual(len(self.calls), 2)

    async def test_performance_count_and_duration_are_separate_modes(self):
        count = self.config("performance", "count")
        duration = self.config("performance", "duration", duration=0.5)
        client = self.connect()
        for config in (count, duration):
            payload = self.payload(client, config)
            self.assertEqual(self.start(client, payload).status_code, 202)
            result = await self.wait_terminal(client)
            self.assertEqual(result["status"], "completed", result)
            report = client.get(f"/api/v1/runs/{result['run_id']}/report").json()
            self.assertEqual(report["test_kind"], "performance")
            self.assertIsNone(self.preview(client, config)["action"])
            self.assertGreater(report["completed_count"], 0)
            if config == count:
                self.assertEqual(
                    (report["completed_count"], report["http_requests"]), (3, 6)
                )

    async def test_stop_and_resume_effect_using_original_snapshot(self):
        self.block = True
        config = self.config(resumable=True)
        client = self.connect()
        payload = self.payload(client, config)
        result = self.start(client, payload).json()
        await asyncio.wait_for(self.entered.wait(), 3)
        self.assertEqual(
            self.start(client, payload).json()["error"]["code"], "LOCAL_RUN_BUSY"
        )
        endpoint = f"/api/v1/local-runs/{result['execution_id']}/stop"
        self.assertEqual(client.post(endpoint).status_code, 403)
        self.assertEqual(
            client.post(endpoint, headers={"Origin": self.ui_origin}).status_code, 202
        )
        self.assertEqual((await self.wait_terminal(client))["status"], "interrupted")
        report = client.get("/api/v1/runs/local/report").json()
        self.assertEqual(report["interrupted_cases"], 1)
        self.block = False
        self.hang.set()
        resume = self.payload(client, config)
        self.assertEqual(resume["action"], "resume")
        self.assertEqual(self.start(client, resume).status_code, 202)
        self.assertEqual(
            client.post(endpoint, headers={"Origin": self.ui_origin}).status_code, 409
        )
        terminal = await self.wait_terminal(client)
        self.assertEqual(terminal["status"], "completed", terminal)
        self.assertEqual(
            client.get("/api/v1/runs/local/report").json()["total_attempts"], 2
        )

    async def test_rejects_foreign_origin_stale_config_and_path_traversal(self):
        config = self.config()
        client = self.connect()
        payload = self.payload(client, config)
        invalid = client.get(
            "/api/v1/local-jobs/preview", params={"file": "../job.json"}
        )
        self.assertEqual(invalid.status_code, 404)
        for origin in (None, "http://127.0.0.1:8992", "https://other.example"):
            headers = {} if origin is None else {"Origin": origin}
            self.assertEqual(
                client.post(
                    "/api/v1/local-runs", json=payload, headers=headers
                ).status_code,
                403,
            )
        self.assertEqual(
            self.start(client, {**payload, "authorized": False}).status_code, 422
        )
        self.assertEqual(
            self.start(client, {**payload, "authorized": "true"}).status_code, 422
        )
        document = json.loads(config.read_text(encoding="utf-8"))
        document["effect"]["concurrency"] = 2
        config.write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(
            self.start(client, payload).json()["error"]["code"], "JOB_CHANGED"
        )
        document["effect"]["concurrency"] = 101
        config.write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(
            client.get(
                "/api/v1/local-jobs/preview", params={"file": config.name}
            ).status_code,
            422,
        )
        self.assertEqual(self.calls, [])
