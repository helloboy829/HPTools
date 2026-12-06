"""Effect detail and download contracts for journals written by the shared engine."""

from base64 import b64decode
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from aiperf.application import RetryPolicy
from aiperf.persistence import ResponseCapture
from aiperf.persistence.capture import CaptureError
from aiperf.persistence.run_store import RunStore
from tests.unit import test_effect_execution as fixtures
from tests.unit.test_web_history import WEB_INSTALLED, performance_run


@skipUnless(WEB_INSTALLED, "requires the web and web-test extras")
class WebEffectDetailsTests(IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.EffectExecutionTests.asyncSetUp
    asyncTearDown = fixtures.EffectExecutionTests.asyncTearDown
    upload = fixtures.EffectExecutionTests.upload
    call = fixtures.EffectExecutionTests.call
    transport = fixtures.EffectExecutionTests.transport
    cases = fixtures.EffectExecutionTests.cases
    coordinator = fixtures.EffectExecutionTests.coordinator

    def client(self):
        from fastapi.testclient import TestClient

        from aiperf.web.app import create_app

        return TestClient(create_app(self.root), base_url="http://127.0.0.1")

    async def make_run(self, *, retry=False):
        self.flaky = retry
        root = self.root / "runs" / "effect"
        with RunStore(root) as store:
            policy = (
                RetryPolicy(
                    2,
                    0.01,
                    0.01,
                    retryable_conditions=("HTTP_503",),
                    replay_from_start=True,
                )
                if retry
                else None
            )
            await self.coordinator(store, self.transport(), retry=policy).run(
                "effect", self.cases()
            )
        return root

    @staticmethod
    def url(suffix):
        return f"/api/v1/runs/effect/effect/{suffix}"

    async def test_pages_attempts_steps_and_sanitized_bodies(self):
        await self.make_run(retry=True)
        with self.client() as client:
            page = client.get(self.url("cases?limit=1")).json()
            self.assertEqual(page["total"], 2)
            case = page["items"][0]
            self.assertEqual(case["attempt_count"], 2)
            self.assertEqual(case["selected_attempt_index"], 2)
            self.assertNotEqual(
                case["case_id"],
                client.get(self.url("cases?limit=1&offset=1")).json()["items"][0][
                    "case_id"
                ],
            )
            path = self.url(f"cases/{case['case_id']}")
            first = client.get(path).json()
            self.assertEqual(first["attempt_index"], 2)
            self.assertEqual(first["step"]["step_id"], "upload")
            self.assertTrue(first["has_more_steps"])
            call = client.get(f"{path}?step_offset=1")
            self.assertEqual(call.json()["step"]["http_status"], 200)
            self.assertIn("question-0", call.json()["step"]["output"]["text"])
            self.assertNotIn("synthetic-secret", call.text)
            self.assertNotIn("storage_ref", call.text)
            self.assertIn("REDACTED", call.text)
            failed = client.get(f"{path}?attempt=1&step_offset=1").json()
            self.assertEqual(failed["step"]["http_status"], 503)
            self.assertEqual(failed["attempts"][0]["status"], "failed")
            self.assertEqual(client.get(f"{path}?attempt=3").status_code, 404)
            self.assertEqual(client.get(self.url("cases/absent")).status_code, 404)
            self.assertEqual(client.get(self.url("cases?limit=1000")).status_code, 422)

    async def test_exports_keep_relationships_and_zip_is_verifiable(self):
        from aiperf.packages.validation import validate_capture
        from aiperf.web.effect_exports import ARCHIVE_LIMITS

        await self.make_run()
        with self.client() as client:
            for kind in ("json", "xlsx", "zip"):
                with self.subTest(kind=kind), TemporaryDirectory(dir=self.root) as temp:
                    with patch(
                        "aiperf.web.app.TemporaryDirectory",
                        side_effect=lambda **kwargs: TemporaryDirectory(
                            dir=temp, **kwargs
                        ),
                    ):
                        response = client.get(self.url(f"export?format={kind}"))
                    self.assertEqual(
                        response.status_code,
                        200,
                        response.text if response.status_code != 200 else "",
                    )
                    self.assertEqual(list(Path(temp).iterdir()), [])
                    self.assertIn(
                        f'filename="effect-effect.{kind}"',
                        response.headers["Content-Disposition"],
                    )
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    if kind == "json":
                        first = response.json()["cases"][0]
                        self.assertEqual(
                            first["attempts"][0]["steps"][1]["step_id"], "call"
                        )
                        self.assertNotIn("synthetic-secret", response.text)
                    if kind == "zip":
                        path = self.root / "export.zip"
                        path.write_bytes(response.content)
                        manifest = validate_capture(path, ARCHIVE_LIMITS)
                        self.assertTrue(manifest["all_cases_collected"])
                        with ZipFile(path) as archive:
                            self.assertFalse(
                                any(
                                    name.startswith("assets/")
                                    for name in archive.namelist()
                                )
                            )

    async def test_text_binary_truncation_and_corruption(self):
        root = await self.make_run()
        dangerous = '=HYPERLINK("https://example.invalid")\n<script>test</script>'
        # The preview boundary must not split the final multibyte character.
        long = (dangerous + "a" * (8191 - len(dangerous)) + "测试").encode()
        binary = b"\x00\xffexample"
        with RunStore(root) as store:
            case_id = store.snapshot()[0]["cases"][0]["case_id"]
            first, second = list(store.iter_records(attempt=(case_id, 1)))
            corrupt = root / first["input"]["storage_ref"]
            corrupt.write_bytes(b"?" * first["input"]["size_bytes"])
            (root / second["input"]["storage_ref"]).unlink()
            for record, data, max_size in (
                (first, long, len(long)),
                (second, binary, len(binary) - 1),
            ):
                capture = ResponseCapture(root, max_bytes=max_size, secret_literals=())
                if max_size < len(data):
                    with self.assertRaises(CaptureError):
                        async with capture:
                            await capture.write(data[:max_size])
                            await capture.write(data[max_size:])
                else:
                    async with capture:
                        await capture.write(data)
                for key in ("case_id", "attempt_index"):
                    record.pop(key)
                step_id = record.pop("step_id")
                record["output"] = asdict(capture.artifact)
                store.write_step(case_id, 1, step_id, record)
        with self.client() as client:
            response = client.get(self.url(f"cases/{case_id}")).json()["step"]
            self.assertEqual(response["input"]["state"], "unavailable")
            self.assertEqual(response["output"]["text"], long[:8191].decode())
            self.assertTrue(response["output"]["preview_truncated"])
            response = client.get(self.url("export?format=json")).json()
            first, second = response["cases"][0]["attempts"][0]["steps"]
            self.assertEqual(first["output"]["text"], long.decode())
            self.assertEqual(second["input"]["state"], "unavailable")
            self.assertEqual(second["output"]["state"], "incomplete")
            self.assertEqual(b64decode(second["output"]["base64"]), binary[:-1])
            xlsx = client.get(self.url("export?format=xlsx"))
            self.assertEqual(xlsx.status_code, 200)
            with ZipFile(BytesIO(xlsx.content)) as archive:
                doc = ElementTree.fromstring(archive.read("xl/worksheets/sheet4.xml"))
                ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                self.assertEqual(doc.findall(".//x:f", ns), [])
                self.assertEqual(
                    doc.find('.//x:c[@r="Q2"]/x:is/x:t', ns).text, long[:8191].decode()
                )
                self.assertTrue(
                    any(cell.text == "binary" for cell in doc.findall(".//x:t", ns))
                )
            self.assertEqual(
                client.get(self.url("export?format=zip")).json()["error"]["code"],
                "ARTIFACT_UNAVAILABLE",
            )

    async def test_mode_and_limits(self):
        await self.make_run()
        performance_run(self.root, "perf")
        with RunStore(self.root / "runs" / "running") as run:
            run.initialize({"run_id": "running"}, resume=False)
            with self.client() as client:
                for run_id, code, status in (
                    ("perf", "EFFECT_RUN_REQUIRED", 409),
                    ("running", "RUN_NOT_FINALIZED", 409),
                    ("unknown", "RUN_NOT_FOUND", 404),
                ):
                    for suffix in ("cases", "export?format=json"):
                        response = client.get(f"/api/v1/runs/{run_id}/effect/{suffix}")
                        self.assertEqual(response.status_code, status)
                        self.assertEqual(response.json()["error"]["code"], code)
                with patch("aiperf.web.effect_exports.BODY_LIMIT", 1):
                    response = client.get(self.url("export?format=json"))
                    self.assertEqual(response.status_code, 413)
                self.assertEqual(
                    client.get(self.url("export?format=json")).status_code, 200
                )
