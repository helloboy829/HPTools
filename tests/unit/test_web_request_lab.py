"""Loopback request-lab integration tests with a synthetic HTTP service."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch

from aiohttp import web

from tests.unit.test_web_history import WEB_INSTALLED


@skipUnless(WEB_INSTALLED, "requires the web and web-test extras")
class RequestLabTests(IsolatedAsyncioTestCase):
    ui_origin = "http://127.0.0.1:8991"
    api = "/api/v1/"

    async def asyncSetUp(self):
        from fastapi.testclient import TestClient

        from aiperf.web.app import create_app

        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.client = self.enterContext(
            TestClient(create_app(self.root), base_url=self.ui_origin)
        )
        self.received = []
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        target = web.Application()
        target.router.add_route("*", "/{path:.*}", self.handle_request)
        fixture = web.AppRunner(target, access_log=None, shutdown_timeout=0.1)
        await fixture.setup()
        self.addAsyncCleanup(fixture.cleanup)
        server = await asyncio.get_running_loop().create_server(
            fixture.server, "127.0.0.1", 0
        )
        self.addCleanup(server.close)
        self.origin = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    async def handle_request(self, request):
        if request.path == "/hold":
            self.waiting.set()
            await self.release.wait()
        if request.path == "/redirect":
            self.received.append(request.path)
            return web.Response(status=302, headers={"Location": "/never-follow"})
        data = await request.read()
        self.received.append(
            {
                "path": request.path,
                "query": request.query.getall("a", []),
                "headers": request.headers.getall("X-Example", []),
                "auth": request.headers.get("Authorization"),
                "data": data,
            }
        )
        if request.path == "/large":
            return web.Response(body=b"x" * (65 * 1024))
        if request.path == "/binary":
            return web.Response(body=b"\x00\xff")
        if request.path == "/escaped":
            return web.Response(
                text=r'{"echo":"Bearer temp\u006frary-sample","api_token":"hide"}',
                content_type="application/json",
            )
        return web.json_response(
            {
                "echo": request.headers.get("Authorization"),
                "api_token": "omit-me",
                "note": "收到",
                "prompt_tokens": 2,
            },
            status=422 if request.path == "/error" else 200,
        )

    def post(self, route, document, **kwargs):
        return self.client.post(
            self.api + route,
            headers={"Origin": self.ui_origin},
            json=document,
            **kwargs,
        )

    def parse(self, command):
        result = self.post("requests/parse-curl", {"command": command})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def payload(self, path="/ok"):
        imported = self.parse(f"curl '{self.origin}{path}'")
        return {"draft": imported["draft"], "authorized": True, "origin": self.origin}

    async def test_parse_edit_trial_and_redact(self):
        imported = self.parse(
            f"curl '{self.origin}/error?a=first&a=second' -X POST "
            "-H 'X-Example: one' -H 'X-Example: two' "
            "-H 'Authorization: Bearer removed-at-import' "
            '-H \'Content-Type: application/json\' --data \'{"raw":"{\\"id\\":1}","id":9007199254740993}\''
        )
        self.assertEqual(self.received, [])
        self.assertEqual(imported["credential_refs"], ["AUTHORIZATION"])
        self.assertNotIn("removed-at-import", str(imported))
        self.assertIn("9007199254740993", imported["body_source"])
        draft = imported["draft"]
        draft["body"]["value"]["edited"] = "用户编辑"
        draft["query"][1]["value"] = "changed"
        result = await asyncio.to_thread(
            self.post,
            "requests/send-once",
            {
                "draft": draft,
                "authorized": True,
                "origin": self.origin,
                "credentials": {"AUTHORIZATION": "Bearer temporary-sample"},
            },
        )
        self.assertEqual(result.status_code, 200, result.text)
        outcome = result.json()
        self.assertEqual(outcome["http_status"], 422)
        self.assertTrue(outcome["response_complete"])
        self.assertIsNone(outcome["error_code"])
        self.assertEqual(
            json.loads(outcome["body_text"]),
            {
                "echo": "[REDACTED]",
                "api_token": "[REDACTED]",
                "note": "收到",
                "prompt_tokens": 2,
            },
        )
        self.assertEqual(len(self.received), 1)
        sent = self.received[0]
        self.assertEqual(sent["auth"], "Bearer temporary-sample")
        self.assertEqual(sent["query"], ["first", "changed"])
        self.assertEqual(sent["headers"], ["one", "two"])
        self.assertEqual(
            json.loads(sent["data"]),
            {"raw": '{"id":1}', "id": 9007199254740993, "edited": "用户编辑"},
        )
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_origin_authorization_validation_and_file_hint(self):
        payload = self.payload()
        route = "requests/send-once"
        self.assertEqual(
            self.client.post(self.api + route, json=payload).status_code, 403
        )
        result = self.post(route, {**payload, "authorized": False})
        self.assertEqual(result.json()["error"]["code"], "AUTHORIZATION_REQUIRED")
        result = self.post(route, {**payload, "origin": "http://127.0.0.1:1"})
        self.assertEqual(result.json()["error"]["code"], "TARGET_CHANGED")
        imported = self.parse(
            f"curl '{self.origin}/upload' -F 'document=@C:/synthetic.txt'"
        )
        self.assertTrue(imported["file_binding_required"])
        file_payload = {**payload, "draft": imported["draft"]}
        self.assertEqual(
            self.post(route, file_payload).json()["error"]["code"],
            "FILE_BINDING_REQUIRED",
        )
        invalid = self.post(
            "requests/parse-curl", {"command": f"curl --unknown '{self.origin}'"}
        )
        self.assertEqual(invalid.json()["error"]["code"], "CURL_IMPORT_REJECTED")
        self.assertNotIn(self.origin, invalid.text)
        payload["draft"]["headers"] = [{"name": "Authorization", "value": "raw-sample"}]
        self.assertEqual(
            self.post(route, payload).json()["error"]["code"], "INVALID_REQUEST_DRAFT"
        )
        payload["draft"]["headers"][0]["value"] = "{{secrets.AUTHORIZATION}}"
        self.assertEqual(
            self.post(route, payload).json()["error"]["code"], "CREDENTIALS_REQUIRED"
        )
        self.assertEqual(
            self.post(route, {**payload, "unexpected": "x" * (257 * 1024)}).status_code,
            413,
        )
        self.assertEqual(self.received, [])

    async def test_trial_no_redirect_or_parallel_requests_and_preview_limits(self):
        pending = asyncio.create_task(
            asyncio.to_thread(self.post, "requests/send-once", self.payload("/hold"))
        )
        try:
            await asyncio.wait_for(self.waiting.wait(), 3)
            self.assertEqual(
                self.post("requests/send-once", self.payload()).status_code, 409
            )
            saved = self.post(
                "local-jobs/from-request", {**self.payload(), "test_kind": "effect"}
            ).json()
            preview = self.client.get(
                self.api + "local-jobs/preview", params={"file": saved["file"]}
            ).json()
            self.assertEqual(
                self.post(
                    "local-runs",
                    {
                        "file": saved["file"],
                        "sha256": preview["sha256"],
                        "action": "start",
                        "authorized": True,
                    },
                ).status_code,
                409,
            )
        finally:
            self.release.set()
            await pending
        for path, expected in [
            ("/redirect", "empty"),
            ("/large", "over_preview_limit"),
            ("/binary", "unavailable"),
        ]:
            result = await asyncio.to_thread(
                self.post, "requests/send-once", self.payload(path)
            )
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["preview_state"], expected)
            self.assertTrue(result.json()["response_complete"])
        self.assertEqual(len(self.received), 4)

    async def test_trial_redacts_escaped_json_echo(self):
        payload = self.payload("/escaped")
        payload["draft"]["headers"] = [
            {"name": "Authorization", "value": "{{secrets.AUTHORIZATION}}"}
        ]
        payload["credentials"] = {"AUTHORIZATION": "Bearer temporary-sample"}
        result = await asyncio.to_thread(self.post, "requests/send-once", payload)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(
            json.loads(result.json()["body_text"]),
            {"echo": "[REDACTED]", "api_token": "[REDACTED]"},
        )

    async def test_save_both_job_types_and_run_using_existing_endpoints(self):
        draft = self.parse(
            f"curl '{self.origin}/ok' -H 'Authorization: source-secret'"
        )["draft"]
        payload = {"draft": draft, "origin": self.origin, "authorized": True}
        with patch.dict(
            "os.environ", {"AIPERF_SECRET_AUTHORIZATION": "runtime-secret"}
        ):
            for settings, expected in [
                ({"test_kind": "effect"}, 1),
                ({"test_kind": "performance", "request_count": 3, "concurrency": 2}, 3),
            ]:
                saved = self.post("local-jobs/from-request", {**payload, **settings})
                self.assertEqual(saved.status_code, 201, saved.text)
                job = saved.json()
                self.assertEqual(
                    job["credential_env"],
                    {"AUTHORIZATION": "AIPERF_SECRET_AUTHORIZATION"},
                )
                document = (self.root / "jobs" / job["file"]).read_text(
                    encoding="utf-8"
                )
                self.assertNotIn("source-secret", document)
                self.assertNotIn("runtime-secret", document)
                self.assertEqual(self.received, [])
                catalog = self.client.get(self.api + "local-jobs").json()["items"]
                self.assertIn(job["file"], catalog)
                preview = self.client.get(
                    self.api + "local-jobs/preview", params={"file": job["file"]}
                ).json()
                started = self.post(
                    "local-runs",
                    {
                        "file": job["file"],
                        "sha256": preview["sha256"],
                        "action": "start",
                        "authorized": True,
                    },
                )
                self.assertEqual(started.status_code, 202, started.text)
                async with asyncio.timeout(5):
                    while (
                        self.client.get(self.api + "local-execution").json()[
                            "execution"
                        ]["status"]
                        == "running"
                    ):
                        await asyncio.sleep(0.01)
                report = self.client.get(self.api + f"runs/{job['run_id']}/report")
                self.assertEqual(report.status_code, 200, report.text)
                self.assertEqual(len(self.received), expected, report.text)
                if settings["test_kind"] == "performance":
                    self.assertGreater(report.json()["latency_ms"]["p95"], 0)
                self.received.clear()

        result = self.post(
            "local-jobs/from-request",
            {**payload, "test_kind": "performance", "duration_seconds": 2},
        )
        self.assertEqual(result.status_code, 201, result.text)
        preview = self.client.get(
            self.api + "local-jobs/preview", params={"file": result.json()["file"]}
        ).json()
        self.assertEqual(preview["duration_seconds"], 2)
        self.assertIsNone(preview["request_count"])
        invalid = self.post(
            "local-jobs/from-request",
            {
                **payload,
                "test_kind": "performance",
                "duration_seconds": 2,
                "request_count": 1,
            },
        )
        self.assertEqual(invalid.json()["error"]["code"], "INVALID_JOB_SETTINGS")
