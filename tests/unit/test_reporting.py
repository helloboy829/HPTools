import tempfile
import unittest
from pathlib import Path

from aiperf.persistence.run_store import RunStore, RunStoreError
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
                                "step_id": "infer",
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

    def test_cv_report_rejects_malformed_response_completeness_fact(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            RunStore(Path(temporary)) as store,
        ):
            store.initialize(
                {
                    "format": "aiperf-local-performance/1",
                    "run_id": "cv-invalid",
                    "config": {"measurement_scope": "end_to_end"},
                    "cv_profiles": {"infer": {"images_pointer": "/values/images"}},
                },
                resume=False,
            )
            store.start_attempt("request-1", 1)
            store.write_step(
                "request-1",
                1,
                "transaction",
                {
                    "success": False,
                    "error_code": "BROKEN",
                    "steps": [
                        {
                            "step_id": "infer",
                            "network_attempted": True,
                            "cv_metrics": {"images": 1, "response_complete": "unknown"},
                        }
                    ],
                },
            )
            store.finish_attempt("request-1", 1, status="failed", error_code="BROKEN")
            store.save_summary({"elapsed_seconds": 1, "scheduled_count": 1})
            with self.assertRaises(RunStoreError) as raised:
                summarize(store)
            self.assertEqual(raised.exception.code, "CHECKPOINT_INVALID")

    def test_cv_report_aggregates_by_step_with_coverage_and_separate_token_facts(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            RunStore(Path(temporary)) as store,
        ):
            store.initialize(
                {
                    "format": "aiperf-local-performance/1",
                    "run_id": "perf-cv",
                    "config": {"measurement_scope": "end_to_end"},
                    "cv_profiles": {
                        "infer": {
                            "images_pointer": "/values/images",
                            "frames_pointer": "/values/frames",
                        }
                    },
                },
                resume=False,
            )
            records = (
                {
                    "case_id": "cv-one",
                    "images": 2,
                    "frames": 0,
                    "pixels": 1000,
                    "input_bytes": 500,
                    "response_bytes": 300,
                    "response_complete": True,
                    "elapsed_ms": 100.0,
                },
                {
                    "case_id": "cv-two",
                    "images": 0,
                    "frames": 3,
                    "pixels": 2000,
                    "input_bytes": 700,
                    "response_bytes": None,
                    "response_complete": False,
                    "elapsed_ms": 200.0,
                },
            )
            for index, cv in enumerate(records, 1):
                key = f"request-{index}"
                store.start_attempt(key, 1)
                store.write_step(
                    key,
                    1,
                    "transaction",
                    {
                        "source_case_id": cv["case_id"],
                        "duration_ms": 300.0,
                        "success": True,
                        "error_code": None,
                        "steps": [
                            {
                                "network_attempted": True,
                                "http_status": 200,
                                "received_bytes": cv["response_bytes"] or 0,
                                "elapsed_ms": cv["elapsed_ms"],
                                "step_id": "infer",
                                "cv_metrics": cv,
                                "generation": {
                                    "output_tokens": {
                                        "token_count": 4,
                                        "source": "server_usage",
                                        "exact": True,
                                    }
                                }
                                if index == 1
                                else None,
                            }
                        ],
                    },
                )
                store.finish_attempt(key, 1, status="completed", error_code=None)
            store.start_attempt("request-3", 1)
            store.write_step(
                "request-3",
                1,
                "transaction",
                {
                    "source_case_id": "cv-three",
                    "duration_ms": 50.0,
                    "success": False,
                    "error_code": "DEPENDENCY_FAILED",
                    "steps": [{"step_id": "infer", "status": "skipped"}],
                },
            )
            store.finish_attempt(
                "request-3", 1, status="failed", error_code="DEPENDENCY_FAILED"
            )
            store.save_summary({"elapsed_seconds": 2.0, "scheduled_count": 3})
            store.set_status("completed")

            report = summarize(store)

        cv = report["cv_metrics"]["infer"]
        self.assertEqual(cv["images"]["total"], 2)
        self.assertAlmostEqual(cv["images"]["coverage"], 2 / 3)
        self.assertEqual(cv["observation_count"], 2)
        self.assertEqual(cv["not_attempted_observations"], 1)
        self.assertAlmostEqual(cv["response_bytes"]["completeness_coverage"], 2 / 3)
        self.assertEqual(cv["requests_per_second"], 1.0)
        self.assertEqual(cv["frames"]["total"], 3)
        self.assertEqual(cv["pixels"]["total"], 3000)
        self.assertEqual(cv["dimensions"]["width_min"], None)
        self.assertEqual(cv["dimensions"]["width_coverage"], 0.0)
        self.assertEqual(cv["input_bytes"]["total"], 1200)
        self.assertEqual(cv["response_bytes"]["total"], 300)
        self.assertEqual(cv["response_bytes"]["coverage"], 1 / 3)
        self.assertEqual(cv["response_bytes"]["complete_observations"], 1)
        self.assertEqual(cv["response_bytes"]["incomplete_observations"], 1)
        self.assertFalse(cv["response_bytes"]["all_complete"])
        self.assertEqual(cv["images_per_second"], 1.0)
        self.assertEqual(cv["frames_per_second"], 1.5)
        self.assertAlmostEqual(cv["observed_step_latency_ms"], 150.0)
        self.assertEqual(cv["amortized_ms_per_image"], 50.0)
        self.assertAlmostEqual(cv["amortized_ms_per_frame"], 200.0 / 3.0)
        self.assertEqual(cv["visual_tokens"]["count"], None)
        self.assertEqual(
            cv["visual_tokens"]["reason"], "visual_preprocessor_not_configured"
        )
        self.assertEqual(report["output_tokens"]["source_counts"], {"server_usage": 1})

    def test_generation_report_aggregates_ttft_and_preserves_token_sources(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            RunStore(Path(temporary)) as store,
        ):
            store.initialize(
                {
                    "format": "aiperf-local-performance/1",
                    "run_id": "perf-generation",
                    "config": {"measurement_scope": "end_to_end"},
                },
                resume=False,
            )
            generations = (
                {
                    "protocol_complete": True,
                    "ttft_ms": 20.0,
                    "generation_duration_ms": 100.0,
                    "estimated_tpot_ms": 20.0,
                    "output_tokens": {
                        "token_count": 40,
                        "source": "server_usage",
                        "exact": True,
                        "low_tokens": None,
                        "high_tokens": None,
                    },
                    "measured_token_intervals_ms": None,
                },
                {
                    "protocol_complete": True,
                    "ttft_ms": 40.0,
                    "generation_duration_ms": 200.0,
                    "estimated_tpot_ms": 50.0,
                    "measured_token_intervals_ms": [7.0, 8.0],
                    "output_tokens": {
                        "token_count": 60,
                        "source": "generic_estimate",
                        "exact": False,
                        "low_tokens": 45,
                        "high_tokens": 80,
                    },
                },
            )
            for index, generation in enumerate(generations, 1):
                key = f"request-{index}"
                store.start_attempt(key, 1)
                store.write_step(
                    key,
                    1,
                    "transaction",
                    {
                        "source_case_id": "case",
                        "duration_ms": 250,
                        "success": True,
                        "steps": [{"generation": generation}],
                    },
                )
                store.finish_attempt(key, 1, status="completed", error_code=None)
            store.save_summary({"elapsed_seconds": 2, "scheduled_count": 2})
            store.set_status("completed")

            report = summarize(store)

        self.assertEqual(report["ttft_ms"], 30.0)
        self.assertEqual(report["ttft_sample_count"], 2)
        self.assertEqual(report["ttft_coverage"], 1.0)
        self.assertIsNone(report["ttft_unavailable_reason"])
        self.assertEqual(
            report["output_tokens"]["source_counts"],
            {"generic_estimate": 1, "server_usage": 1},
        )
        self.assertEqual(report["output_tokens"]["reported_count_sum"], 100)
        self.assertAlmostEqual(
            report["output_tokens"]["generation_token_per_second"], 100 / 0.3
        )
        self.assertEqual(
            report["output_tokens"]["estimate_range_sum"],
            {"samples": 2, "low": 85, "high": 120},
        )
        self.assertEqual(
            report["token_timing"],
            {
                "estimated_tpot_sample_count": 2,
                "estimated_tpot_mean_ms": 35.0,
                "measured_itl_sample_count": 2,
                "measured_itl_mean_ms": 7.5,
            },
        )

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
