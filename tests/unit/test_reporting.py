from pathlib import Path
import tempfile
import unittest

from aiperf.persistence.run_store import RunStore
from aiperf.reporting import summarize
from tests.unit import test_effect_execution as fixtures


class ReportingTests(unittest.TestCase):
    def test_exact_percentiles_counts_and_persisted_throughput(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            RunStore(Path(temporary)) as store,
        ):
            store.initialize(
                {
                    "format": "aiperf-local-performance/1",
                    "run_id": "perf",
                    "config": {"measurement_scope": "end_to_end"},
                },
                resume=False,
            )
            for index, duration in enumerate((10, 20, 30, 40), 1):
                key = f"request-{index}"
                store.start_attempt(key, 1)
                success = index != 2
                store.write_step(
                    key,
                    1,
                    "transaction",
                    {
                        "source_case_id": "case",
                        "duration_ms": duration,
                        "success": success,
                        "error_code": None if success else "HTTP_STATUS_FAILURE",
                        "steps": [
                            {
                                "http_status": 200 if success else 503,
                                "network_attempted": True,
                                "received_bytes": 100,
                            }
                        ],
                    },
                )
                store.finish_attempt(
                    key,
                    1,
                    status="completed" if success else "failed",
                    error_code=None if success else "HTTP_STATUS_FAILURE",
                )
            store.save_summary({"elapsed_seconds": 2, "scheduled_count": 4})
            store.set_status("completed")
            report = summarize(store)
            self.assertEqual(report["scheduled_count"], 4)
            self.assertEqual(report["success_count"], 3)
            self.assertEqual(report["failed_count"], 1)
            self.assertEqual(report["http_requests"], 4)
            self.assertEqual(report["received_bytes"], 400)
            self.assertEqual(report["http_status_counts"], {"200": 3, "503": 1})
            self.assertEqual(report["latency_ms"]["p50"], 20)
            self.assertEqual(report["latency_ms"]["p99"], 40)
            self.assertEqual(report["latency_ms"]["mean"], 25)
            self.assertEqual(report["transactions_per_second"], 2)
            self.assertEqual(report["success_transactions_per_second"], 1.5)
            self.assertIsNone(report["ttft_ms"])

    def test_unfinished_intent_empty_samples_and_missing_timing_are_not_fabricated(
        self,
    ):
        with (
            tempfile.TemporaryDirectory() as temporary,
            RunStore(Path(temporary)) as store,
        ):
            store.initialize(
                {
                    "format": "aiperf-local-performance/1",
                    "run_id": "perf",
                    "config": {"measurement_scope": "end_to_end"},
                },
                resume=False,
            )
            store.start_attempt("request-1", 1)
            report = summarize(store)
            self.assertEqual(report["status"], "interrupted")
            self.assertEqual(report["scheduled_count"], 1)
            self.assertEqual(report["recorded_count"], 0)
            self.assertEqual(report["uncertain_attempts"], 1)
            self.assertEqual(report["latency_ms"]["sample_count"], 0)
            self.assertIsNone(report["latency_ms"]["p50"])
            self.assertIsNone(report["transactions_per_second"])
            self.assertEqual(
                report["throughput_unavailable_reason"],
                "continuous_timing_not_persisted",
            )


class PerformanceReportingTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.EffectExecutionTests.asyncSetUp
    asyncTearDown = fixtures.EffectExecutionTests.asyncTearDown
    upload = fixtures.EffectExecutionTests.upload
    call = fixtures.EffectExecutionTests.call
    transport = fixtures.EffectExecutionTests.transport
    cases = fixtures.EffectExecutionTests.cases

    async def test_report_rebuilds_real_call_only_run_and_preparation_failure(self):
        from aiperf.application.performance import (
            PerformanceConfig,
            PerformanceCoordinator,
        )

        config = PerformanceConfig(
            2,
            2,
            2,
            request_count=3,
            measurement_scope="call_only",
            call_only_start_step="call",
            remote_ids_reusable=True,
            prepared_ttl_seconds=60,
        )
        for failed_preparation in (False, True):
            self.fail_upload = failed_preparation
            name = "failed-preparation" if failed_preparation else "success"
            with RunStore(self.root / name) as store:
                execution = await PerformanceCoordinator(
                    self.spec, self.transport(), store, config
                ).run(name, self.cases())
            # The report is rebuilt after releasing and reopening the Run.
            with RunStore(self.root / name) as store:
                report = summarize(store)
                self.assertEqual(report["scheduled_count"], execution.scheduled_count)
                self.assertEqual(report["http_requests"], execution.http_requests)
                self.assertEqual(report["received_bytes"], execution.received_bytes)
                self.assertEqual(
                    report["preparation_http_requests"],
                    execution.preparation_http_requests,
                )
                self.assertEqual(
                    report["preparation_seconds"], execution.preparation_seconds
                )
                self.assertEqual(report["stop_reason"], execution.stop_reason)
                if failed_preparation:
                    self.assertEqual(
                        report["preparation_error_counts"], {"HTTP_STATUS_FAILURE": 1}
                    )
                    self.assertIsNone(report["transactions_per_second"])
                    self.assertIsNone(report["latency_ms"]["p50"])
                else:
                    self.assertEqual(report["latency_ms"]["sample_count"], 3)
                    self.assertEqual(
                        report["transactions_per_second"],
                        execution.transactions_per_second,
                    )
                self.assertNotIn("synthetic-secret", str(report))
                self.assertFalse((store.root / "responses").exists())
