import asyncio
import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from aiohttp import web

from aiperf.application import EffectCoordinator, RetryPolicy
from aiperf.assets import AssetStore
from aiperf.persistence.run_store import RunStore, RunStoreError
from aiperf.requests import (
    BodyKind,
    MultipartPart,
    NameValue,
    RequestBody,
    RequestSpec,
    RequestStep,
)
from aiperf.transport import (
    AiohttpTransport,
    TargetPolicy,
    TransportError,
    TransportLimits,
)
from aiperf.workflows import ResponseExtraction, StepBinding, WorkflowSpec
from tests.unit.test_workflow_runner import case


class EffectExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.calls = []
        self.failed_once = set()
        self.hang = asyncio.Event()
        self.entered = asyncio.Event()
        self.block = False
        self.flaky = False
        self.fail_upload = False
        self.stream_response = False
        self.large_response = False
        self.stream_usage = True
        app = web.Application()
        app.router.add_post("/upload", self.upload)
        app.router.add_post("/call", self.call)
        self.server = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await self.server.setup()
        site = web.TCPSite(self.server, "127.0.0.1", 0)
        await site.start()
        self.origin = "http://127.0.0.1:" + str(
            site._server.sockets[0].getsockname()[1]
        )
        self.assets = AssetStore(self.root / "assets")
        self.asset = self.assets.store(
            io.BytesIO(b"synthetic-file"), filename="a.txt", max_bytes=1024
        )
        self.spec = WorkflowSpec(
            RequestSpec(
                (
                    RequestStep(
                        "upload",
                        "upload",
                        "POST",
                        "/upload",
                        body=RequestBody(
                            BodyKind.MULTIPART,
                            parts=(MultipartPart("file", "path-hint", True, "a.txt"),),
                        ),
                    ),
                    RequestStep(
                        "call",
                        "call",
                        "POST",
                        "/call",
                        headers=(
                            NameValue("Authorization", "{{secrets.API_KEY}}", True),
                        ),
                        body=RequestBody(
                            BodyKind.JSON, {"id": "", "question": "", "max_tokens": 12}
                        ),
                    ),
                )
            ),
            (
                StepBinding("upload", "/values/asset", "multipart", target_index=0),
                StepBinding(
                    "call",
                    "",
                    "json_body",
                    "/id",
                    source_step="upload",
                    source_name="file_id",
                ),
                StepBinding("call", "/values/question", "json_body", "/question"),
            ),
            (ResponseExtraction("upload", "file_id", "/data/id"),),
        )
        self.transports = []

    async def asyncTearDown(self):
        self.hang.set()
        for transport in self.transports:
            await transport.close()
        await self.server.cleanup()
        self.temp.cleanup()

    async def upload(self, request):
        reader = await request.multipart()
        part = await reader.next()
        try:
            contents = bytes(await part.read())
        except ConnectionResetError:
            # Expected when the duration test cancels an in-progress upload.
            return web.Response(status=499)
        self.assertEqual(contents, b"synthetic-file")
        self.calls.append("upload")
        if self.fail_upload and "upload" not in self.failed_once:
            self.failed_once.add("upload")
            return web.Response(status=503, text="temporary upload failure")
        return web.json_response({"data": {"id": "remote-" + str(len(self.calls))}})

    async def call(self, request):
        if self.large_response:
            await request.read()
            self.calls.append("large-response")
            return web.Response(body=b"x" * 128)
        body = await request.json()
        self.calls.append(body)
        self.entered.set()
        if self.block:
            await self.hang.wait()
        question = body["question"]
        if self.flaky and question not in self.failed_once:
            self.failed_once.add(question)
            return web.Response(status=503, text="temporary failure")
        if self.stream_response:
            response = web.StreamResponse(
                status=200, headers={"Content-Type": "text/event-stream"}
            )
            await response.prepare(request)
            chunks = [
                b": keepalive\n\n",
                b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
            ]
            if self.stream_usage:
                chunks.append(
                    b'data: {"choices":[{"finish_reason":"stop"}],"usage":{"completion_tokens":2}}\n\n'
                )
            else:
                chunks.append(b'data: {"choices":[{"finish_reason":"stop"}]}\n\n')
            for chunk in chunks:
                await response.write(chunk)
            await response.write_eof()
            return response
        return web.json_response(
            {"answer": question, "echo": request.headers["Authorization"]}
        )

    def transport(self, **kwargs):
        transport_limits = kwargs.pop("limits", TransportLimits(0.5, 2, 4096, 8192, 4))
        transport = AiohttpTransport(
            target_policy=TargetPolicy((self.origin,), True),
            limits=transport_limits,
            base_url=self.origin,
            secrets=kwargs.pop("secrets", {"API_KEY": "synthetic-secret"}),
            asset_store=self.assets,
            assets={self.asset.asset_id: self.asset},
            **kwargs,
        )
        self.transports.append(transport)
        return transport

    def cases(self, count=2):
        return tuple(
            case(str(i), question=f"question-{i}", asset=self.asset.asset_id)
            for i in range(count)
        )

    def coordinator(self, store, transport, *, retry=None, **kwargs):
        return EffectCoordinator(
            self.spec,
            transport,
            store,
            retry=retry or RetryPolicy(),
            transaction_timeout_seconds=2,
            capture_limit_bytes=8192,
            secret_literals=(b"synthetic-secret",),
            **kwargs,
        )

    async def test_real_upload_call_artifacts_and_resume_skip_successes(self):
        transport = self.transport()
        with RunStore(self.root / "run") as store:
            summary = await self.coordinator(store, transport, concurrency=2).run(
                "run", self.cases()
            )
            self.assertEqual(summary.completed_cases, 2)
            self.assertEqual(summary.evaluation_status, "NOT_EVALUATED")
            records = store.records()
            self.assertEqual(len(records), 4)
            for record in records:
                for field in ("input", "output"):
                    self.assertTrue(record[field]["complete"])
                    contents = (store.root / record[field]["storage_ref"]).read_bytes()
                    self.assertNotIn(b"synthetic-secret", contents)
            await self.coordinator(store, transport, concurrency=2).run(
                "run", self.cases(), resume=True
            )
            self.assertEqual(len(self.calls), 4)
        # Reopen simulates a separate application session.
        with RunStore(self.root / "run") as store:
            await self.coordinator(store, self.transport(), concurrency=2).run(
                "run", self.cases(), resume=True
            )
        self.assertEqual(len(self.calls), 4)

    async def test_retry_keeps_failed_outputs_and_uses_new_attempt(self):
        self.flaky = True
        policy = RetryPolicy(
            2, 0.01, 0.01, retryable_conditions=("HTTP_503",), replay_from_start=True
        )
        with RunStore(self.root / "run") as store:
            summary = await self.coordinator(store, self.transport(), retry=policy).run(
                "run", self.cases(1)
            )
            self.assertEqual(summary.completed_cases, 1)
            self.assertEqual(summary.total_attempts, 2)
            self.assertEqual(
                [a["status"] for a in store.attempts("0")], ["failed", "completed"]
            )
            self.assertEqual(len(store.records()), 4)
            ids = [item["id"] for item in self.calls if isinstance(item, dict)]
            self.assertEqual(len(set(ids)), 2)

    async def test_non_json_upload_http_failure_keeps_status_and_can_retry(self):
        self.fail_upload = True
        policy = RetryPolicy(
            2, 0.01, 0.01, retryable_conditions=("HTTP_503",), replay_from_start=True
        )
        with RunStore(self.root / "run") as store:
            summary = await self.coordinator(store, self.transport(), retry=policy).run(
                "run", self.cases(1)
            )
            self.assertEqual(summary.completed_cases, 1)
            self.assertEqual(
                store.attempts("0")[0]["error_code"], "HTTP_STATUS_FAILURE"
            )
            self.assertEqual(self.calls.count("upload"), 2)
            self.assertEqual(len(self.calls), 3)

    async def test_resume_rejects_modified_snapshot_before_sending(self):
        with RunStore(self.root / "run") as store:
            coordinator = self.coordinator(store, self.transport())
            await coordinator.run("run", self.cases(1))
            changed = (
                replace(
                    self.cases(1)[0],
                    values={"question": "changed", "asset": self.asset.asset_id},
                ),
            )
            with self.assertRaises(RunStoreError) as raised:
                await coordinator.run("run", changed, resume=True)
            self.assertEqual(raised.exception.code, "SNAPSHOT_MISMATCH")
        self.assertEqual(len(self.calls), 2)

    async def test_completed_missing_output_blocks_resume_without_reexecution(self):
        with RunStore(self.root / "run") as store:
            coordinator = self.coordinator(store, self.transport())
            await coordinator.run("run", self.cases(1))
            artifact = store.records()[0]["output"]
            (store.root / artifact["storage_ref"]).write_bytes(b"tampered")
            with self.assertRaises(RunStoreError) as raised:
                await coordinator.run("run", self.cases(1), resume=True)
            self.assertEqual(raised.exception.code, "CHECKPOINT_INVALID")
        self.assertEqual(len(self.calls), 2)

    async def test_cancelled_attempt_is_uncertain_and_resume_keeps_budget(self):
        self.block = True
        policy = RetryPolicy(
            2,
            0.01,
            0.01,
            retryable_conditions=("CONNECT_ERROR",),
            replay_from_start=True,
        )
        transport = self.transport()
        with RunStore(self.root / "run") as store:
            coordinator = self.coordinator(store, transport, retry=policy)
            task = asyncio.create_task(coordinator.run("run", self.cases(1)))
            await asyncio.wait_for(self.entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(store.attempts("0")[0]["status"], "interrupted")
            self.block = False
            self.hang.set()
            summary = await coordinator.run("run", self.cases(1), resume=True)
            self.assertEqual(summary.total_attempts, 2)
            self.assertEqual(summary.completed_cases, 1)

    async def test_exhausted_attempts_not_reset_on_resume(self):
        self.flaky = True
        with RunStore(self.root / "run") as store:
            coordinator = self.coordinator(store, self.transport())
            first = await coordinator.run("run", self.cases(1))
            second = await coordinator.run("run", self.cases(1), resume=True)
            self.assertEqual(first.failed_cases, 1)
            self.assertEqual(second.total_attempts, 1)
        self.assertEqual(len(self.calls), 2)

    async def test_cancel_retry_wait_and_resume_preserve_next_wait_and_budget(self):
        self.flaky = True
        policy = RetryPolicy(
            2, 5, 5, retryable_conditions=("HTTP_503",), replay_from_start=True
        )
        with RunStore(self.root / "run") as store:
            coordinator = self.coordinator(store, self.transport(), retry=policy)
            task = asyncio.create_task(coordinator.run("run", self.cases(1)))

            async def wait_for_failed_attempt():
                while (
                    not store.attempts("0")
                    or store.attempts("0")[-1]["status"] != "failed"
                ):
                    await asyncio.sleep(0.005)

            await asyncio.wait_for(wait_for_failed_attempt(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertIsNotNone(store.attempts("0")[0]["next_retry_utc"])
            resumed = asyncio.create_task(
                coordinator.run("run", self.cases(1), resume=True)
            )
            await asyncio.sleep(0.02)
            resumed.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await resumed
            self.assertEqual(len(store.attempts("0")), 1)
            self.assertEqual(len(self.calls), 2)

    async def test_input_capture_limit_fails_without_sending_network_request(self):
        with RunStore(self.root / "run") as store:
            coordinator = EffectCoordinator(
                self.spec,
                self.transport(),
                store,
                retry=RetryPolicy(),
                transaction_timeout_seconds=2,
                capture_limit_bytes=16,
            )
            summary = await coordinator.run("run", self.cases(1))
            self.assertEqual(summary.failed_cases, 1)
            self.assertEqual(store.attempts("0")[0]["error_code"], "CAPTURE_TOO_LARGE")
            self.assertEqual(self.calls, [])

    async def test_missing_secret_preflight_sends_no_upload(self):
        with RunStore(self.root / "run") as store:
            with self.assertRaises(TransportError):
                await self.coordinator(store, self.transport(secrets={})).run(
                    "run", self.cases(1)
                )
        self.assertEqual(self.calls, [])

    async def test_single_owner_and_lock_released_on_close(self):
        with RunStore(self.root / "run"):
            with self.assertRaises(RunStoreError) as raised:
                with RunStore(self.root / "run"):
                    pass
            self.assertEqual(raised.exception.code, "RUN_BUSY")
        with RunStore(self.root / "run"):
            pass

    def test_invalid_retry_settings(self):
        for factory in (
            lambda: RetryPolicy(0),
            lambda: RetryPolicy(101),
            lambda: RetryPolicy(2),
            lambda: RetryPolicy(2, 1, 0),
            lambda: RetryPolicy(1, 1, 1),
        ):
            with self.assertRaises(ValueError):
                factory()
