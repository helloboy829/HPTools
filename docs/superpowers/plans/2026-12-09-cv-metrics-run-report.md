# CV Metrics Run-to-Report Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax. Execute tasks in order; the data contract must be established before execution/report wiring.

**Goal:** Connect explicitly declared image/frame workload facts from performance-job configuration through each HTTP step into durable Run records, aggregated reports, and the Windows UI.

**Architecture:** Add a strict immutable CV profile with DatasetCase JSON Pointers. Job loading validates every selected case before network I/O. `HttpWorkflowAttempt` records only scalar facts (counts, bytes, elapsed time, response completeness) per configured step. Reporting aggregates per-step totals, metric coverage, run-window throughput, and explicitly labeled amortized latency. CV remains separate from text Tokenizer facts.

**Tech Stack:** Python 3.11+, existing FastAPI/Pydantic/Vue/Vite, SQLite RunStore, local mock HTTP tests.

**Spec:** `docs/17_STREAMING_TOKEN_AND_CV_METRICS.md`, section 4 and synthetic acceptance in section 5.

## Global Constraints

- Image/frame/pixel/input-byte counts come only from explicit, validated, nonnegative integer DatasetCase fields.
- Never infer image/frame counts by inspecting arbitrary attachments or request/response bodies.
- Keep CV counts/throughput independent of text Tokens; no visual Tokens without a separate preprocessor.
- Performance mode sends each planned step at most once; no retry is added.
- Persist lightweight facts only; performance Run bodies remain uncaptured.
- Profiles are per workflow step, included in Run snapshots, and validated before target requests.
- Tests use local synthetic HTTP only; no production/internal model calls.

---

### Task 1: CV profile contract and preflight

**Files:** `src/aiperf/protocols/cv.py`, `src/aiperf/protocols/__init__.py`, `src/aiperf/application/local_job.py`; tests `tests/unit/test_cv_metrics.py`, `tests/unit/test_local_cli.py`.

- [x] Write failing tests for explicit JSON Pointer values, width×height, pointer escaping, missing/wrong/bool/negative data, and invalid profile combinations.
- [x] Implement immutable `CVMetricProfile`, safe pointer resolution, and partial `CVObservation` facts without examining file assets.
- [x] Add strict local-job `cv_profiles` parsing (performance-only, existing step IDs only).
- [x] Validate all configured metric pointers/types across the selected dataset before transport can send; expose profiles from the validated job.
- [x] Add tests proving invalid later cases prevent all HTTP calls.

### Task 2: Per-step execution facts

**Files:** `src/aiperf/application/http_workflow.py`, `src/aiperf/application/performance.py`, `src/aiperf/application/local_job.py`; tests `tests/unit/test_effect_execution.py`, `tests/unit/test_performance_execution.py`, `tests/unit/test_local_cli.py`.

- [x] Add failing synthetic HTTP integration tests for mixed CV/text steps, repeat cycles, response bytes and completeness, and error/incomplete cases.
- [x] Pass each scheduled case/profile to `HttpWorkflowAttempt` and persist only CV scalars on the matching step.
- [x] Preserve `None` for unobserved response bytes/latency and explicit completeness; don't fabricate zero-complete output.
- [x] Snapshot profiles and maintain one-attempt execution semantics.
- [x] Run focused coordinator/transport tests.

### Task 3: Report aggregation and API projection

**Files:** `src/aiperf/protocols/cv.py`, `src/aiperf/reporting/summary.py`, `src/aiperf/web/history.py`; tests `tests/unit/test_cv_metrics.py`, `tests/unit/test_reporting.py`, `tests/unit/test_web_history.py`.

- [x] Add failing aggregation tests for per-step image/frame/pixel/input-byte/response-byte totals, field coverage, response completeness, rates, and latency labels.
- [x] Aggregate scalar step facts with bounded memory and use the saved Performance Run elapsed window for image/s and frame/s.
- [x] Label mean step latency separately from amortized milliseconds/image or /frame; expose response-byte coverage and incomplete response counts.
- [x] Report visual Token count as unavailable with an explicit missing-preprocessor reason.
- [x] Project the CV section through history APIs and keep older Runs compatible.

### Task 4: Workflow form and Run report UI

**Files:** `src/aiperf/web/request_lab.py`, `frontend/src/WorkflowEditor.vue`, `frontend/src/App.vue`, `frontend/src/style.css`; tests `tests/unit/test_web_workflow_jobs.py`.

- [x] Add failing API tests for profile save, unknown step, effect mode rejection, malformed Pointer, bad/missing later-case values, and no send on rejection.
- [x] Add explicit CV profile fields to performance steps: image/frame count, pixel count OR width+height, and optional input-byte count.
- [x] Explain values must be explicit dataset integer fields; preview/config never decodes arbitrary attachment bytes.
- [x] Render per-step totals/coverage, image/frame rates, pixels/bytes, response completeness, step latency and amortized per-image/frame latency separately from text Token metrics.
- [x] Show visual Tokens as unavailable unless a matching visual processor is configured.
- [x] Run API tests and Vite production build.

### Task 5: Docs and delivery

**Files:** `README.md`, `docs/17_STREAMING_TOKEN_AND_CV_METRICS.md`, `docs/development/unified-execution-delivery.md`.

- [x] Document exact pointers, validation, denominator/time window, response-byte semantics and no-inference boundary.
- [x] Run full suite in standard and tokenizer-enabled Python environments, baseline static checks plus touched-file Ruff/format checks, Vite build, and `git diff --check`.
- [ ] Commit/push the bounded branch; verify `origin/main` has not moved; fast-forward merge; rerun validation on merged main and push.

### Scope limits

- No real CV/VLM endpoint, image decoder, patch/crop preprocessor or visual Token estimator is included.
- No Microsoft browser acceptance is claimed absent approved Edge access; do not use Google Chrome.
- A request whose counts are not present in dataset facts must be prepared with those fields or run without a CV profile; binary inspection will not be used to guess.