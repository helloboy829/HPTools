"""The optional Web layer reads CLI journals without exposing execution data."""

from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from aiperf.cli import main
from aiperf.persistence.run_store import RunStore, RunStoreError
from aiperf.web.history import History

WEB_INSTALLED = all(find_spec(name) for name in ("fastapi", "uvicorn", "httpx2"))


def effect_run(root, run_id, *, case_count=2, completed=1, failed=0):
    with RunStore(root / "runs" / run_id) as store:
        store.initialize(
            {
                "run_id": run_id,
                "format": "aiperf-local-effect/1",
                "cases": [
                    {
                        "case_id": f"case-{i}",
                        "ordinal": i,
                        "values": {"token": "dummy-sensitive-marker"},
                    }
                    for i in range(case_count)
                ],
            },
            resume=False,
        )
        for i in range(completed + failed):
            case = f"case-{i}"
            success = i < completed
            store.start_attempt(case, 1)
            store.write_step(
                case,
                1,
                "call",
                {
                    "status": "completed" if success else "failed",
                    "network_attempted": True,
                    "input": {
                        "size_bytes": 321,
                        "storage_ref": f"responses/dummy-sensitive-marker-{i}",
                    },
                },
            )
            store.finish_attempt(
                case,
                1,
                status="completed" if success else "failed",
                error_code=None if success else "HTTP_STATUS_FAILURE",
            )
        store.set_status("completed")


def performance_run(root, run_id, durations=(10, 20, 35), *, scope="end_to_end"):
    with RunStore(root / "runs" / run_id) as store:
        store.initialize(
            {
                "run_id": run_id,
                "format": "aiperf-local-performance/1",
                "config": {"measurement_scope": scope},
            },
            resume=False,
        )
        for i, duration in enumerate(durations):
            case = f"request-{i}"
            store.start_attempt(case, 1)
            store.write_step(
                case,
                1,
                "transaction",
                {
                    "duration_ms": duration,
                    "success": True,
                    "steps": [{"http_status": 200}],
                },
            )
            store.finish_attempt(case, 1, status="completed", error_code=None)
        store.save_summary({"scheduled_count": len(durations), "elapsed_seconds": 2})
        store.set_status("completed")


class HistoryConnectionTests(TestCase):
    def test_read_only_journal_cannot_create_missing_files_or_set_status(self):
        with TemporaryDirectory(prefix="中文 # ") as temporary:
            root = Path(temporary)
            with self.assertRaises(RunStoreError), RunStore.open_history(root):
                self.fail("the read-only connection must reject a missing journal")
            self.assertEqual(list(root.iterdir()), [])
            with RunStore(root) as writer:
                writer.initialize({"run_id": "active"}, resume=False)
                with RunStore.open_history(root) as reader:
                    self.assertEqual(reader.status(), "running")
                    with self.assertRaises(RunStoreError):
                        reader.set_status("completed")
                self.assertEqual(writer.status(), "running")

    def test_event_snapshot_is_safe_and_rebuilds_from_the_journal(self):
        with TemporaryDirectory(prefix="event-snapshot-") as temporary:
            root = Path(temporary) / "runs" / "run-1"
            with RunStore(root) as writer:
                writer.initialize(
                    {
                        "run_id": "run-1",
                        "format": "aiperf-local-effect/1",
                        "cases": [{"case_id": "case-1", "ordinal": 1}],
                    },
                    resume=False,
                )
                writer.set_status("completed")

            snapshot = History(Path(temporary)).event_snapshot("run-1")
            self.assertEqual(snapshot["status"], "completed")
            self.assertEqual(snapshot["data"]["case_count"], 1)
            self.assertNotIn("cases", snapshot)


@skipUnless(WEB_INSTALLED, "requires the web and web-test extras")
class WebHistoryTests(TestCase):
    def setUp(self):
        workspace = TemporaryDirectory(prefix="AI 测试 # ")
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        from fastapi.testclient import TestClient

        from aiperf.web.app import create_app

        self.dist = self.root / "ui"
        self.client = self.enterContext(
            TestClient(
                create_app(self.root, dist=self.dist), base_url="http://127.0.0.1"
            )
        )

    def get(self, path):
        return self.client.get(f"/api/v1{path}")

    def test_empty_history_is_read_only_and_health_does_not_publish_workspace(self):
        self.assertEqual(self.get("/health").json(), {"status": "ok"})
        self.assertEqual(self.get("/runs").json(), {"items": [], "next_cursor": None})
        self.assertEqual(self.get("/runs/missing/report").status_code, 404)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(self.client.get("/").json()["error"]["code"], "UI_NOT_BUILT")

    def test_stable_id_pagination_and_invalid_inputs(self):
        for name in ("z-run", "a-run", "m-run"):
            effect_run(self.root, name)
        (self.root / "runs" / "no-journal").mkdir()
        first = self.get("/runs?limit=2").json()
        self.assertEqual(
            [item["run_id"] for item in first["items"]], ["a-run", "m-run"]
        )
        second = self.get(f"/runs?limit=2&cursor={first['next_cursor']}").json()
        self.assertEqual(
            second,
            {
                "items": [{"run_id": "z-run", "status": "completed"}],
                "next_cursor": None,
            },
        )
        for path in (
            "/runs?limit=0",
            "/runs?limit=101",
            "/runs?cursor=secret.marker",
            "/runs/secret.marker/report",
        ):
            response = self.get(path)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("secret.marker", response.text)

    def test_effect_and_performance_reports_are_safe_projections(self):
        effect_run(self.root, "effect")
        performance_run(self.root, "perf", scope="call_only")
        journal = self.root / "runs" / "effect" / "run.sqlite3"
        original = journal.read_bytes()
        response = self.get("/runs/effect/report")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("dummy-sensitive-marker", response.text)
        report = response.json()
        self.assertEqual(report["completed_cases"], 1)
        self.assertEqual(report["not_started_cases"], 1)
        self.assertEqual(report["recorded_artifact_bytes"], 321)
        self.assertEqual(report["evaluation_status"], "NOT_EVALUATED")
        self.assertEqual(report["artifact_integrity"], "not_checked")
        self.assertEqual(journal.read_bytes(), original)
        performance = self.get("/runs/perf/report").json()
        self.assertEqual(performance["latency_ms"]["p95"], 35)
        self.assertEqual(performance["transactions_per_second"], 1.5)
        self.assertEqual(performance["measurement_scope"], "call_only")
        self.assertIsNone(performance["ttft_ms"])
        self.assertEqual(performance["ttft_sample_count"], 0)
        self.assertEqual(performance["ttft_coverage"], 0.0)
        self.assertEqual(performance["generation_observation_count"], 0)
        self.assertEqual(performance["token_timing"]["measured_itl_sample_count"], 0)
        self.assertEqual(performance["output_tokens"]["counted_observations"], 0)

    def test_cv_metrics_are_projected_without_request_or_attachment_data(self):
        run_id = "cv-run"
        with RunStore(self.root / "runs" / run_id) as store:
            store.initialize(
                {
                    "run_id": run_id,
                    "format": "aiperf-local-performance/1",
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
                    "duration_ms": 50,
                    "success": True,
                    "steps": [
                        {
                            "step_id": "infer",
                            "http_status": 200,
                            "network_attempted": True,
                            "cv_metrics": {
                                "images": 1,
                                "frames": 0,
                                "pixels": 100,
                                "input_bytes": 20,
                                "response_bytes": 40,
                                "response_complete": True,
                                "elapsed_ms": 50,
                            },
                        }
                    ],
                },
            )
            store.finish_attempt("request-1", 1, status="completed", error_code=None)
            store.save_summary({"scheduled_count": 1, "elapsed_seconds": 1})
            store.set_status("completed")

        response = self.get(f"/runs/{run_id}/report")
        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["cv_metrics"]["infer"]["images_per_second"], 1.0)
        self.assertEqual(report["cv_metrics"]["infer"]["response_bytes"]["total"], 40)
        self.assertEqual(report["cv_metrics"]["infer"]["visual_tokens"]["count"], None)
        self.assertNotIn("request_body", report)

    def test_live_and_broken_journals_have_distinct_errors(self):
        broken = self.root / "runs" / "broken"
        broken.mkdir(parents=True)
        (broken / "run.sqlite3").write_text(
            "sensitive internal value", encoding="utf-8"
        )
        with RunStore(self.root / "runs" / "active") as writer:
            writer.initialize({"run_id": "active"}, resume=False)
            self.assertEqual(
                self.get("/runs").json()["items"],
                [
                    {"run_id": "active", "status": "running"},
                    {"run_id": "broken", "status": "unavailable"},
                ],
            )
            self.assertEqual(self.get("/runs/active/report").status_code, 409)
            invalid = self.get("/runs/broken/report")
            self.assertEqual(invalid.status_code, 503)
            self.assertNotIn("sensitive internal value", invalid.text)
            self.assertEqual(writer.status(), "running")

    def test_same_origin_static_assets_and_read_only_history(self):
        from fastapi.testclient import TestClient

        from aiperf.web.app import create_app

        (self.dist / "assets").mkdir(parents=True)
        (self.dist / "index.html").write_text("<!doctype html>", encoding="utf-8")
        (self.dist / "assets" / "app.js").write_text("'test';", encoding="utf-8")
        with TestClient(
            create_app(self.root, dist=self.dist), base_url="http://127.0.0.1"
        ) as client:
            index = client.get("/")
            self.assertEqual(index.status_code, 200)
            self.assertIn(
                "frame-ancestors 'none'", index.headers["Content-Security-Policy"]
            )
            assets = client.get("/assets/app.js")
            self.assertEqual(assets.status_code, 200)
            self.assertEqual(assets.headers["Cache-Control"], "no-store")
            self.assertEqual(
                client.get("/", headers={"Host": "example.test"}).status_code, 400
            )
            forbidden = client.post("/api/v1/runs")
            self.assertEqual(forbidden.status_code, 405)
            self.assertIn("GET", forbidden.headers["allow"])

    def test_management_cli_forces_loopback_and_disables_proxy_headers(self):
        with patch("uvicorn.run") as run:
            self.assertEqual(
                main(["serve", "--workspace", str(self.root), "--port", "8765"]), 0
            )
            self.assertEqual(run.call_args.kwargs["host"], "127.0.0.1")
            self.assertEqual(run.call_args.kwargs["port"], 8765)
            self.assertEqual(run.call_args.kwargs["workers"], 1)
            self.assertFalse(run.call_args.kwargs["proxy_headers"])
