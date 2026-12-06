import asyncio
from pathlib import Path
import tempfile
import unittest

from aiperf.persistence import ResponseCapture
from aiperf.persistence.budget import CaptureBudget, CaptureBudgetError
from aiperf.persistence.run_store import RunStore
from tests.unit import test_effect_execution as fixtures


class CaptureBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_writers_share_strict_allowance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            budget = CaptureBudget(root, 10)

            async def write():
                capture = ResponseCapture(
                    root, max_bytes=100, secret_literals=(), budget=budget
                )
                async with capture:
                    await capture.write(b"1234567")

            results = await asyncio.gather(write(), write(), return_exceptions=True)
            self.assertEqual(
                sum(isinstance(result, CaptureBudgetError) for result in results), 1
            )
            self.assertEqual(budget.used_bytes, 7)
            self.assertEqual(
                sum(path.stat().st_size for path in (root / "responses").iterdir()), 7
            )
            self.assertEqual(CaptureBudget(root, 10).used_bytes, 7)

    async def test_existing_orphan_and_staging_bytes_are_charged_on_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "responses").mkdir()
            (root / ".staging").mkdir()
            (root / "responses" / "orphan.bin").write_bytes(b"123")
            (root / ".staging" / "partial").write_bytes(b"4567")
            self.assertEqual(CaptureBudget(root, 7).used_bytes, 7)
            with self.assertRaises(CaptureBudgetError):
                CaptureBudget(root, 6)

    async def test_redaction_expansion_is_charged_before_final_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            budget = CaptureBudget(root, 3)
            capture = ResponseCapture(
                root, max_bytes=100, secret_literals=(b"a", b"longer"), budget=budget
            )
            from aiperf.persistence import CaptureError

            with self.assertRaises(CaptureError) as raised:
                async with capture:
                    await capture.write(b"a")
            self.assertEqual(raised.exception.code, "CAPTURE_QUOTA_EXCEEDED")
            self.assertFalse(capture.artifact.complete)
            self.assertEqual(budget.used_bytes, 0)


class EffectQuotaTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.EffectExecutionTests.asyncSetUp
    asyncTearDown = fixtures.EffectExecutionTests.asyncTearDown
    upload = fixtures.EffectExecutionTests.upload
    call = fixtures.EffectExecutionTests.call
    transport = fixtures.EffectExecutionTests.transport
    cases = fixtures.EffectExecutionTests.cases
    coordinator = fixtures.EffectExecutionTests.coordinator

    async def test_quota_failure_stops_new_cases_and_never_retries(self):
        with RunStore(self.root / "run") as store:
            summary = await self.coordinator(
                store, self.transport(), max_capture_bytes=1
            ).run("run", self.cases(3))
            self.assertEqual(summary.failed_cases, 1)
            self.assertEqual(summary.blocked_cases, 2)
            self.assertEqual(summary.total_attempts, 1)
            self.assertEqual(
                store.attempts("0")[0]["error_code"], "CAPTURE_QUOTA_EXCEEDED"
            )
            self.assertEqual(self.calls, [])
            partial = store.records()[0]["input"]
            self.assertIsNotNone(partial)
            self.assertFalse(partial["complete"])
            self.assertEqual((store.root / partial["storage_ref"]).stat().st_size, 0)
            from aiperf.packages import PackageLimits, export_capture

            exported = export_capture(
                store,
                self.root / "quota.zip",
                PackageLimits(100, 100000, 1000000, 1000000, 100),
            )
            self.assertFalse(exported["capture_complete"])

    async def test_successful_resume_counts_existing_artifacts_and_rejects_quota_change(
        self,
    ):
        from aiperf.persistence.run_store import RunStoreError

        with RunStore(self.root / "run") as store:
            coordinator = self.coordinator(
                store, self.transport(), max_capture_bytes=10000
            )
            await coordinator.run("run", self.cases(1))
            before = coordinator.capture_budget.used_bytes
            await coordinator.run("run", self.cases(1), resume=True)
            self.assertEqual(coordinator.capture_budget.used_bytes, before)
            with self.assertRaises(RunStoreError) as raised:
                await self.coordinator(
                    store, self.transport(), max_capture_bytes=10001
                ).run("run", self.cases(1), resume=True)
            self.assertEqual(raised.exception.code, "SNAPSHOT_MISMATCH")
            self.assertEqual(len(self.calls), 2)

    async def test_exhaustion_wakes_another_cases_pending_retry(self):
        from aiperf.application import RetryPolicy
        from unittest.mock import patch

        self.flaky = True
        retry_waiting = asyncio.Event()
        cases = self.cases(2)
        cases[1].values["question"] = "x" * 3000
        with RunStore(self.root / "run") as store:
            coordinator = self.coordinator(
                store,
                self.transport(),
                concurrency=2,
                max_capture_bytes=1800,
                retry=RetryPolicy(
                    2,
                    60,
                    60,
                    retryable_conditions=("HTTP_503",),
                    replay_from_start=True,
                ),
            )
            original_case = coordinator._case
            original_wait = coordinator._wait_for_retry

            async def gated_case(run_id, index, case, history):
                if case.case_id == "1":
                    await retry_waiting.wait()
                return await original_case(run_id, index, case, history)

            async def waiting(delay):
                retry_waiting.set()
                await original_wait(delay)

            with (
                patch.object(coordinator, "_case", gated_case),
                patch.object(coordinator, "_wait_for_retry", waiting),
            ):
                summary = await asyncio.wait_for(
                    coordinator.run("run", cases), timeout=5
                )
            self.assertEqual(summary.total_attempts, 2)
            self.assertEqual(summary.failed_cases, 1)
            self.assertEqual(summary.blocked_cases, 1)
            self.assertEqual(len(self.calls), 3)
            self.assertEqual(
                store.attempts("0")[0]["error_code"], "HTTP_STATUS_FAILURE"
            )
            self.assertEqual(
                store.attempts("1")[0]["error_code"], "CAPTURE_QUOTA_EXCEEDED"
            )
