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
        if request.path == "/forecast":
            inputs = json.loads(data)["inputs"]
            status = "failed" if inputs["anchor_date"].endswith("02") else "succeeded"
            if inputs["anchor_date"].endswith("03"):
                return web.Response(text="upstream failure", status=503)
            if inputs["anchor_date"].endswith("04"):
                return web.Response(text="malformed JSON")
            data = {"status": status, "outputs": inputs}
            if inputs["anchor_date"].endswith("01"):
                data["padding"] = "x" * (80 * 1024)
            if inputs["anchor_date"].endswith("05"):
                del data["status"]
            return web.json_response({"data": data})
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

    async def test_parser_returns_safe_warnings_for_insecure_tls_option(self):
        imported = self.parse(
            "curl -k -X POST 'https\\://example.test/chat' "
            "-H 'Authorization: Bearer synthetic-token' "
            "-H 'Content-Type: application/json' --data-raw '{\"query\":\"hello\"}'"
        )
        self.assertEqual(imported["draft"]["url"], "https://example.test/chat")
        self.assertIn("AUTHORIZATION", imported["credential_refs"])
        self.assertTrue(
            any(
                "certificate verification enabled" in warning
                for warning in imported["warnings"]
            )
        )
        self.assertNotIn("synthetic-token", repr(imported))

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
                self.assertEqual(job["case_count"], 1)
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

    def json_payload(self, path, body):
        draft = self.parse(
            f"curl '{self.origin}{path}' -H 'Content-Type: application/json' "
            f"--data '{json.dumps(body)}'"
        )["draft"]
        return {"draft": draft, "origin": self.origin, "authorized": True}

    async def run_saved_batch(self, job):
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
                self.client.get(self.api + "local-execution").json()["execution"][
                    "status"
                ]
                == "running"
            ):
                await asyncio.sleep(0.01)
        return self.api + f"runs/{job['run_id']}"

    async def test_batch_csv_fans_out_one_field_and_cycles_in_performance(self):
        payload = self.json_payload(
            "/chat", {"query": "seed", "inputs": {"userinput.query": "seed"}}
        )
        batch = {
            "format": "csv",
            "text": '\ufeffcase_id,question\r\nchat-1,"hello, world"\r\nchat-2,second\r\n',
            "mappings": [
                {"source": "/question", "target": "/query"},
                {"source": "/question", "target": "/inputs/userinput.query"},
            ],
        }
        draft = {"draft": payload["draft"]}
        discover = self.post(
            "requests/preview-batch", {**draft, "batch": {**batch, "mappings": []}}
        )
        self.assertEqual(
            discover.json(), {"case_count": 2, "fields": ["/question"], "samples": []}
        )
        preview = self.post("requests/preview-batch", {**draft, "batch": batch})
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(
            [item["case_id"] for item in preview.json()["samples"]],
            ["chat-1", "chat-2"],
        )
        settings = {
            **payload,
            "batch": batch,
            "test_kind": "performance",
            "request_count": 5,
        }
        rejected = self.post(
            "local-jobs/from-request",
            {
                **settings,
                "response_check": {"pointer": "/data/status", "equals": "succeeded"},
            },
        )
        self.assertEqual(rejected.json()["error"]["code"], "INVALID_JOB_SETTINGS")
        saved = self.post("local-jobs/from-request", settings)
        self.assertEqual(saved.status_code, 201, saved.text)
        self.assertEqual(saved.json()["case_count"], 2)
        self.assertEqual(self.received, [])
        url = await self.run_saved_batch(saved.json())
        self.assertEqual(self.client.get(url + "/report").status_code, 200)
        actual = [json.loads(item["data"]) for item in self.received]
        first, second = [
            json.loads(item["body_source"]) for item in preview.json()["samples"]
        ]
        self.assertEqual(
            first,
            {"query": "hello, world", "inputs": {"userinput.query": "hello, world"}},
        )
        self.assertEqual(actual, [first, second, first, second, first])

    async def test_batch_json_preserves_strings_and_captures_business_failures(self):
        weather = '{"reading":{"tem":20.0}}'
        holidays = '[{"dateType":0}]'
        fields = {"weather": weather, "holidays": holidays, "number": 9007199254740993}
        payload = self.json_payload(
            "/forecast", {"inputs": {**fields, "anchor_date": "2030-01-01"}}
        )
        rows = [
            {
                "case_id": f"forecast-{day}",
                "values": {**fields, "anchor_date": f"2030-01-0{day}"},
            }
            for day in range(1, 6)
        ]
        batch = {
            "format": "json",
            "text": json.dumps(rows),
            "mappings": [
                {"source": f"/{key}", "target": f"/inputs/{key}"}
                for key in (*fields, "anchor_date")
            ],
        }
        preview = self.post(
            "requests/preview-batch", {"draft": payload["draft"], "batch": batch}
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["case_count"], 5)
        self.assertEqual(len(preview.json()["samples"]), 3)
        self.assertEqual(
            json.loads(preview.json()["samples"][0]["body_source"]),
            {"inputs": rows[0]["values"]},
        )
        saved = self.post(
            "local-jobs/from-request",
            {
                **payload,
                "batch": batch,
                "test_kind": "effect",
                "response_check": {"pointer": "/data/status", "equals": "succeeded"},
            },
        )
        self.assertEqual(saved.status_code, 201, saved.text)
        self.assertEqual(self.received, [])
        url = await self.run_saved_batch(saved.json())
        transmitted = [json.loads(item["data"])["inputs"] for item in self.received]
        self.assertCountEqual(transmitted, [item["values"] for item in rows])
        report = self.client.get(url + "/report").json()
        self.assertEqual(report["completed_cases"], 1)
        cases = {
            item["case_id"]: item
            for item in self.client.get(url + "/effect/cases").json()["items"]
        }
        self.assertEqual(cases["forecast-2"]["error_code"], "VALIDATION_FAILURE")
        self.assertEqual(cases["forecast-3"]["error_code"], "HTTP_STATUS_FAILURE")
        self.assertEqual(cases["forecast-4"]["error_code"], "RESPONSE_PARSE_ERROR")
        self.assertEqual(cases["forecast-5"]["error_code"], "VALIDATION_FAILURE")
        step = self.client.get(url + "/effect/cases/forecast-2").json()["step"]
        self.assertEqual(step["http_status"], 200)
        self.assertEqual(step["error_code"], "VALIDATION_FAILURE")
        self.assertEqual(json.loads(step["output"]["text"])["data"]["status"], "failed")
        export = self.client.get(url + "/effect/export", params={"format": "json"})
        self.assertEqual(export.status_code, 200, export.text)
        failed = next(
            item for item in export.json()["cases"] if item["case_id"] == "forecast-2"
        )
        exported_step = failed["attempts"][0]["steps"][0]
        self.assertEqual(exported_step["error_code"], "VALIDATION_FAILURE")
        self.assertEqual(
            json.loads(exported_step["output"]["text"])["data"]["outputs"],
            rows[1]["values"],
        )

    async def test_batch_rejects_invalid_late_rows_and_unsafe_mappings_before_save(
        self,
    ):
        payload = self.json_payload("/chat", {"query": "seed", "inputs": {"q": "seed"}})
        base = {
            "format": "jsonl",
            "mappings": [{"source": "/question", "target": "/query"}],
        }
        valid = [{"question": str(index)} for index in range(4)]
        for extra, override, code in [
            ({"other": "x"}, {}, "BATCH_SOURCE_MISSING"),
            ({"question": 42}, {}, "BATCH_TYPE_MISMATCH"),
            ({"question": "{{unresolved}}"}, {}, "BATCH_UNRESOLVED_TEMPLATE"),
            ({"question": "ok", "api_token": "synthetic"}, {}, "INVALID_BATCH_CASE"),
            ({"question": "{{secrets.SYNTHETIC}}"}, {}, "INVALID_BATCH_CASE"),
            (
                {"question": "ok", "input_paths": ["test.txt"]},
                {},
                "INVALID_BATCH_DATASET",
            ),
            (
                {"question": "ok"},
                {
                    "mappings": [
                        {"source": "/question", "target": "/inputs"},
                        {"source": "/question", "target": "/inputs/q"},
                    ]
                },
                "INVALID_BATCH_MAPPING",
            ),
        ]:
            with self.subTest(code=code):
                batch = {
                    **base,
                    "text": "\n".join(map(json.dumps, [*valid, extra])),
                    **override,
                }
                responses = [
                    self.post(
                        "requests/preview-batch",
                        {"draft": payload["draft"], "batch": batch},
                    ),
                    self.post(
                        "local-jobs/from-request",
                        {**payload, "test_kind": "effect", "batch": batch},
                    ),
                ]
                for result in responses:
                    self.assertEqual(result.status_code, 422, result.text)
                    self.assertEqual(result.json()["error"]["code"], code)
                    self.assertNotIn("synthetic", result.text)
                    if code in {"BATCH_SOURCE_MISSING", "BATCH_TYPE_MISMATCH"}:
                        self.assertIn("5", result.json()["error"]["message"])
        self.assertEqual(self.client.get(self.api + "local-jobs").json()["items"], [])
        self.assertEqual(self.received, [])

    async def test_large_batch_envelope_does_not_raise_draft_limit(self):
        payload = self.json_payload("/chat", {"query": "seed"})
        payload["draft"]["body"]["value"]["padding"] = "x" * (256 * 1024)
        batch = {
            "format": "jsonl",
            "text": '{"question":"sample"}',
            "mappings": [{"source": "/question", "target": "/query"}],
        }
        result = self.post(
            "local-jobs/from-request",
            {**payload, "test_kind": "effect", "batch": batch},
        )
        self.assertEqual(result.status_code, 413, result.text)
        self.assertEqual(result.json()["error"]["code"], "DRAFT_TOO_LARGE")
        self.assertEqual(list((self.root / "jobs").glob("*.json")), [])
        self.assertEqual(self.received, [])
