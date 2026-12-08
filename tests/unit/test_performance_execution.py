import asyncio
import unittest
from dataclasses import replace
from time import perf_counter
from unittest.mock import patch

from aiperf.application.performance import PerformanceConfig, PerformanceCoordinator
from aiperf.persistence.run_store import RunStore, RunStoreError
from aiperf.workflows import JsonResponseCheck, StepPolicy
from tests.unit import test_effect_execution as fixtures


class PerformanceExecutionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.EffectExecutionTests.asyncSetUp
    asyncTearDown = fixtures.EffectExecutionTests.asyncTearDown
    upload = fixtures.EffectExecutionTests.upload
    call = fixtures.EffectExecutionTests.call
    transport = fixtures.EffectExecutionTests.transport
    cases = fixtures.EffectExecutionTests.cases

    def prepared_spec(self):
        # Managed file IDs are normally supplied by the CLI's explicit asset import.
        return self.spec

    async def test_count_cycles_cases_records_actual_steps_and_never_retries(self):
        self.flaky = True
        config = PerformanceConfig(2, 2, 2, request_count=5)
        with RunStore(self.root / "perf") as store:
            result = await PerformanceCoordinator(
                self.prepared_spec(), self.transport(), store, config
            ).run("perf", self.cases())
            self.assertEqual(result.scheduled_count, 5)
            self.assertEqual(result.completed_count, 5)
            self.assertEqual(result.failed_count, 2)
            self.assertEqual(result.success_count, 3)
            self.assertEqual(result.http_requests, 10)
            self.assertLessEqual(result.max_in_flight, 2)
            self.assertIsNone(result.ttft_ms)
            records = store.records()
            self.assertEqual(sorted(r["cycle_index"] for r in records), [0, 0, 1, 1, 2])
            self.assertEqual(
                sorted(r["source_case_id"] for r in records), ["0", "0", "0", "1", "1"]
            )
            self.assertFalse((store.root / "responses").exists())
            self.assertNotIn("synthetic-secret", str(records))
            self.assertNotIn("answer", str(records))
            with self.assertRaises(RunStoreError):
                await PerformanceCoordinator(
                    self.spec, self.transport(), store, config
                ).run("perf", self.cases())

    async def test_streaming_profiles_are_injected_and_bound_to_run_snapshot(self):
        from aiperf.protocols import GenerationProfile

        profile = GenerationProfile(
            model_id="qwen-local",
            text_pointer="/choices/0/delta/content",
            usage_pointer="/usage/completion_tokens",
        )
        config = PerformanceConfig(1, 2, 2, request_count=1)
        with RunStore(self.root / "perf") as store:
            coordinator = PerformanceCoordinator(
                self.spec,
                self.transport(),
                store,
                config,
                stream_profiles={"call": profile},
            )
            await coordinator.run("perf", self.cases(1))
            snapshot, _ = store.snapshot()
            self.assertEqual(
                snapshot["streaming_profiles"]["call"]["model_id"], "qwen-local"
            )
            self.assertEqual(
                snapshot["streaming_profiles"]["call"]["usage_pointer"],
                "/usage/completion_tokens",
            )

    async def test_profile_flows_through_real_sse_execution_into_report(self):
        from aiperf.protocols import GenerationProfile
        from aiperf.reporting import summarize

        self.stream_response = True
        profile = GenerationProfile(
            model_id="synthetic-qwen",
            content_event_types=("message",),
            finish_event_types=("message",),
            usage_event_types=("message",),
            text_pointer="/choices/0/delta/content",
            usage_pointer="/usage/completion_tokens",
            finish_pointer="/choices/0/finish_reason",
            finish_values=("stop",),
        )
        config = PerformanceConfig(1, 2, 2, request_count=1)
        with RunStore(self.root / "perf") as store:
            await PerformanceCoordinator(
                self.spec,
                self.transport(),
                store,
                config,
                stream_profiles={"call": profile},
            ).run("perf", self.cases(1))
            record = store.records()[0]
            generation = record["steps"][1]["generation"]
            self.assertTrue(generation["protocol_complete"])
            self.assertNotIn("output_text", generation)
            self.assertIsNotNone(generation["ttft_ms"])
            self.assertEqual(generation["output_tokens"]["token_count"], 2)
            self.assertEqual(generation["output_tokens"]["source"], "server_usage")
            report = summarize(store)
            self.assertEqual(report["generation_observation_count"], 1)
            self.assertEqual(
                report["output_tokens"]["source_counts"], {"server_usage": 1}
            )

    async def test_tokenizer_registry_is_used_and_snapshotted_for_streaming_run(self):
        from aiperf.protocols import GenerationProfile
        from aiperf.reporting import summarize
        from aiperf.tokenization.profiles import TokenCount

        class RecordingRegistry:
            def __init__(self):
                self.calls = []
                self.profiles = [
                    {
                        "profile_id": "qwen-fixture",
                        "aliases": ["synthetic-qwen"],
                        "sha256": "a" * 64,
                        "revision": "r1",
                    }
                ]

            def count(self, model_id, text):
                self.calls.append((model_id, text))
                return TokenCount(
                    3, "local_tokenizer", "qwen-fixture", "a" * 64, "r1", True
                )

            def snapshot(self):
                return self.profiles

        self.stream_response = True
        registry = RecordingRegistry()
        profile = GenerationProfile(
            model_id="synthetic-qwen",
            content_event_types=("message",),
            finish_event_types=("message",),
            text_pointer="/choices/0/delta/content",
            finish_pointer="/choices/0/finish_reason",
            finish_values=("stop",),
        )
        config = PerformanceConfig(1, 2, 2, request_count=1)
        with RunStore(self.root / "perf") as store:
            await PerformanceCoordinator(
                self.spec,
                self.transport(),
                store,
                config,
                stream_profiles={"call": profile},
                tokenizer_registry=registry,
            ).run("perf", self.cases(1))
            generation = store.records()[0]["steps"][1]["generation"]
            snapshot, _ = store.snapshot()
            report = summarize(store)
            self.assertEqual(registry.calls, [("synthetic-qwen", "hello")])
            self.assertEqual(generation["output_tokens"]["token_count"], 3)
            self.assertEqual(generation["output_tokens"]["source"], "local_tokenizer")
            self.assertEqual(snapshot["tokenizer_profiles"], registry.profiles)
            self.assertEqual(
                snapshot["token_estimator_version"], "unicode_script_heuristic_v1"
            )
            self.assertEqual(
                report["output_tokens"]["source_counts"], {"local_tokenizer": 1}
            )

    async def test_server_usage_remains_higher_priority_than_registered_tokenizer(self):
        from aiperf.protocols import GenerationProfile
        from aiperf.tokenization.profiles import TokenCount

        class RecordingRegistry:
            def __init__(self):
                self.calls = []

            def count(self, model_id, text):
                self.calls.append((model_id, text))
                return TokenCount(3, "local_tokenizer", "qwen", "a" * 64, "r1", True)

            def snapshot(self):
                return []

        self.stream_response = True
        self.stream_usage = True
        registry = RecordingRegistry()
        profile = GenerationProfile(
            model_id="synthetic-qwen",
            content_event_types=("message",),
            finish_event_types=("message",),
            usage_event_types=("message",),
            text_pointer="/choices/0/delta/content",
            usage_pointer="/usage/completion_tokens",
            finish_pointer="/choices/0/finish_reason",
            finish_values=("stop",),
        )
        config = PerformanceConfig(1, 2, 2, request_count=1)
        with RunStore(self.root / "perf") as store:
            await PerformanceCoordinator(
                self.spec,
                self.transport(),
                store,
                config,
                stream_profiles={"call": profile},
                tokenizer_registry=registry,
            ).run("perf", self.cases(1))
            generation = store.records()[0]["steps"][1]["generation"]
        self.assertEqual(generation["output_tokens"]["source"], "server_usage")
        self.assertEqual(generation["output_tokens"]["token_count"], 2)
        self.assertEqual(registry.calls, [])

    async def test_call_only_rejects_cv_profile_on_preparation_step(self):
        from aiperf.protocols import CVMetricProfile

        config = PerformanceConfig(
            1,
            2,
            2,
            request_count=1,
            measurement_scope="call_only",
            call_only_start_step="call",
            remote_ids_reusable=True,
            prepared_ttl_seconds=10,
        )
        profile = CVMetricProfile(images_pointer="/values/images")
        with RunStore(self.root / "perf") as store:
            with self.assertRaisesRegex(ValueError, "measured call_only scope"):
                PerformanceCoordinator(
                    self.spec,
                    self.transport(),
                    store,
                    config,
                    cv_profiles={"upload": profile},
                )
        self.assertEqual(self.calls, [])

    async def test_cv_metrics_persist_only_on_the_configured_step_next_to_sse_facts(
        self,
    ):
        from aiperf.application.http_workflow import HttpWorkflowAttempt
        from aiperf.protocols import CVMetricProfile, GenerationProfile
        from aiperf.protocols.cv import resolve_cv_observation
        from aiperf.workflows import TransactionIdentity

        self.stream_response = True
        self.stream_usage = True
        case = self.cases(1)[0]
        case.values["images"] = 2
        profile = GenerationProfile(
            model_id="synthetic-qwen",
            content_event_types=("message",),
            finish_event_types=("message",),
            usage_event_types=("message",),
            text_pointer="/choices/0/delta/content",
            usage_pointer="/usage/completion_tokens",
            finish_pointer="/choices/0/finish_reason",
            finish_values=("stop",),
        )
        cv_profile = CVMetricProfile(images_pointer="/values/images")
        identity = TransactionIdentity("cv-facts", 1, case.case_id)
        step = next(item for item in self.spec.request.steps if item.step_id == "call")
        attempt = HttpWorkflowAttempt(
            self.transport(),
            self.spec,
            identity=identity,
            stream_profiles={"call": profile},
            cv_profiles={"call": cv_profile},
            cv_observations={"call": resolve_cv_observation(case, cv_profile)},
        )
        response = await attempt(step)
        record = attempt.facts["call"]
        metrics = record["cv_metrics"]
        self.assertEqual(metrics["images"], 2)
        self.assertGreater(metrics["response_bytes"], 0)
        self.assertTrue(metrics["response_complete"])
        self.assertEqual(metrics["elapsed_ms"], record["elapsed_ms"])
        self.assertEqual(
            record["generation"]["output_tokens"]["source"], "server_usage"
        )
        self.assertNotIn("output_text", record["generation"])
        self.assertTrue(response.protocol_complete)

    async def test_coordinator_rejects_effect_business_rules_before_sending(self):
        spec = replace(
            self.spec,
            policies=(
                StepPolicy("call", response_check=JsonResponseCheck("/status", "ok")),
            ),
        )
        with RunStore(self.root / "perf") as store:
            config = PerformanceConfig(1, 2, 2, request_count=1)
            with self.assertRaisesRegex(ValueError, "business response check"):
                PerformanceCoordinator(spec, self.transport(), store, config)
            self.assertEqual(self.calls, [])

    async def test_duration_drains_and_cancels_inflight_without_retry(self):
        self.block = True
        from aiperf.protocols import CVMetricProfile
        from aiperf.reporting import summarize

        cases = self.cases()
        for item in cases:
            item.values["images"] = 1
        cv_profile = CVMetricProfile(images_pointer="/values/images")
        config = PerformanceConfig(2, 2, 0.02, duration_seconds=0.03)
        with RunStore(self.root / "perf") as store:
            result = await PerformanceCoordinator(
                self.spec,
                self.transport(),
                store,
                config,
                cv_profiles={"call": cv_profile},
            ).run("perf", cases)
            self.assertEqual(result.stop_reason, "duration")
            self.assertEqual(result.scheduled_count, 2)
            self.assertEqual(result.cancelled_count, 2)
            # The deadline can fall during upload or while awaiting the call.
            # Count actual client attempts rather than assume all steps started.
            observed = sum(
                bool(step.get("network_attempted"))
                for record in store.records()
                for step in record["steps"]
            )
            self.assertEqual(result.http_requests, observed)
            self.assertLessEqual(result.http_requests, 4)
            self.assertLess(result.elapsed_seconds, 1)
            self.assertEqual(len(store.records()), 2)
            report = summarize(store)
            self.assertEqual(
                report["cv_metrics"]["call"]["observation_count"]
                + report["cv_metrics"]["call"]["not_attempted_observations"],
                2,
                report["cv_metrics"],
            )
            self.assertEqual(
                report["cv_metrics"]["call"]["response_bytes"]["coverage"], 0.0
            )
            self.assertIsNone(
                report["cv_metrics"]["call"]["response_bytes"]["all_complete"]
            )

    async def test_cancelled_cv_step_keeps_step_identity_in_partial_report(self):
        from aiperf.protocols import CVMetricProfile
        from aiperf.reporting import summarize

        self.block = True
        cases = self.cases(1)
        cases[0].values["images"] = 1
        config = PerformanceConfig(1, 2, 2, request_count=2)
        cv_profile = CVMetricProfile(images_pointer="/values/images")
        with RunStore(self.root / "perf") as store:
            task = asyncio.create_task(
                PerformanceCoordinator(
                    self.spec,
                    self.transport(),
                    store,
                    config,
                    cv_profiles={"call": cv_profile},
                ).run("perf", cases)
            )
            await asyncio.wait_for(self.entered.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(store.status(), "interrupted")
            report = summarize(store)
            debug_records = store.records()
        cv = report["cv_metrics"]["call"]
        self.assertEqual(cv["observation_count"], 1)
        self.assertEqual(cv["images"]["total"], 1)
        self.assertEqual(cv["response_bytes"]["coverage"], 0.0)
        self.assertIsNone(cv["response_bytes"]["all_complete"])
        self.assertEqual(cv["failed_steps"], 0)
        self.assertEqual(
            cv["interrupted_steps"], 1, {"cv": cv, "records": debug_records}
        )

    async def test_call_only_prepares_each_case_once_then_reuses_only_in_memory(self):
        config = PerformanceConfig(
            2,
            2,
            2,
            request_count=6,
            measurement_scope="call_only",
            call_only_start_step="call",
            remote_ids_reusable=True,
            prepared_ttl_seconds=60,
        )
        with RunStore(self.root / "perf") as store:
            result = await PerformanceCoordinator(
                self.spec, self.transport(), store, config
            ).run("perf", self.cases())
            self.assertEqual(result.preparation_http_requests, 2)
            self.assertEqual(result.http_requests, 6)
            self.assertEqual(result.measurement_scope, "call_only")
            self.assertEqual(self.calls.count("upload"), 2)
            self.assertEqual(len(self.calls), 8)
            self.assertNotIn("remote-", str(store.records()))

    async def test_preparation_failure_prevents_formal_load_and_is_not_retried(self):
        from aiperf.workflows import ResponseExtraction

        spec = replace(
            self.spec,
            extractions=(ResponseExtraction("upload", "file_id", "/missing"),),
        )
        config = PerformanceConfig(
            1,
            2,
            2,
            request_count=5,
            measurement_scope="call_only",
            call_only_start_step="call",
            remote_ids_reusable=True,
            prepared_ttl_seconds=60,
        )
        with RunStore(self.root / "perf") as store:
            result = await PerformanceCoordinator(
                spec, self.transport(), store, config
            ).run("perf", self.cases())
            self.assertEqual(result.stop_reason, "preparation_failed")
            self.assertEqual(result.scheduled_count, 0)
            self.assertEqual(result.preparation_http_requests, 1)
            self.assertEqual(self.calls, ["upload"])

    async def test_performance_ignores_expected_answer_contents(self):
        data = (replace(self.cases(1)[0], expected={"answer": "deliberately-wrong"}),)
        with RunStore(self.root / "perf") as store:
            result = await PerformanceCoordinator(
                self.spec,
                self.transport(),
                store,
                PerformanceConfig(1, 2, 2, request_count=1),
            ).run("perf", data)
            self.assertEqual(result.success_count, 1)

    async def test_expired_preparation_stops_without_refreshing_uploads(self):
        config = PerformanceConfig(
            1,
            2,
            2,
            request_count=100,
            measurement_scope="call_only",
            call_only_start_step="call",
            remote_ids_reusable=True,
            prepared_ttl_seconds=60,
        )
        with RunStore(self.root / "perf") as store:

            def clock():
                history = store.attempts("prepare-1")
                return perf_counter() + (
                    3600 if history and history[-1]["status"] == "completed" else 0
                )

            # Advance the coordinator clock after preparation is committed.
            # Microsecond TTLs depend on Windows clock resolution and are flaky.
            with patch(
                "aiperf.application.performance.perf_counter", side_effect=clock
            ):
                result = await PerformanceCoordinator(
                    self.spec, self.transport(), store, config
                ).run("perf", self.cases(1))
            self.assertEqual(result.stop_reason, "prepared_context_expired")
            self.assertEqual(result.scheduled_count, 0)
            self.assertEqual(self.calls, ["upload"])

    def test_reject_invalid_scope_or_stop_policy(self):
        for kwargs in (
            {},
            {"request_count": 1, "duration_seconds": 1},
            {"request_count": True},
            {"duration_seconds": -1},
            {"request_count": 1, "measurement_scope": "call_only"},
            {"request_count": 1, "remote_ids_reusable": True},
        ):
            with self.assertRaises(ValueError):
                PerformanceConfig(1, 1, 1, **kwargs)
