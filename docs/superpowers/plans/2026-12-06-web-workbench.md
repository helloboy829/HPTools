# Windows Web Workbench Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver editable datasets with run snapshots, multi-cURL workflow/attachment configuration, and effect retry/selected-case recovery in the Windows UI.

**Architecture:** Add a workspace-local catalog/API over existing DatasetReader and AssetStore; keep editable work data separate from immutable Run snapshots. Extend existing WorkflowSpec/EffectCoordinator APIs and keep all user configuration validated server-side; Vue presents confirmation-first editing and recovery flows.

**Tech Stack:** Python 3.11+, FastAPI/Pydantic, SQLite/file-backed RunStore and AssetStore, Vue 3/Vite, unittest and local mock HTTP.

**Spec:** `docs/16_WEB_WORKBENCH_AND_DATASETS.md`

## Global Constraints

- Windows is the only Web manager; bind to loopback and keep Vue runtime fully offline.
- Python 3.11+; core Engine does not import FastAPI.
- Concurrency is validated server-side in 1..100.
- User target authorization is explicit; secrets never enter snapshots, logs, exports or reports.
- cURL is parsed statically; never invoke a shell or open an imported local path.
- Effect retries are bounded; performance never retries; all Run inputs are snapshot-bound.

---

### Task 1: Workspace Dataset Catalog and snapshot contract

**Files:** Create `src/aiperf/datasets/catalog.py`; modify `src/aiperf/datasets/__init__.py`, `src/aiperf/application/local_job.py`; test `tests/unit/test_dataset_catalog.py`, `tests/unit/test_local_cli.py`.

- [x] Write tests for creating/editing a dataset, optional revision, stable ID, source hash and safe asset references.
- [x] Verify tests fail because catalog API is absent.
- [x] Implement staged/atomic catalog persistence and bounded JSONL/CSV/JSON validation using existing reader.
- [x] Add tests proving edit does not change a prior Run snapshot and explicit revision preserves old working contents.
- [x] Run focused tests and full current suite.

### Task 2: Dataset Web API and frontend manager

**Files:** Modify `src/aiperf/web/app.py`; create `src/aiperf/web/datasets.py`, `frontend/src/DatasetManager.vue`; modify `frontend/src/App.vue`, `frontend/src/style.css`; test `tests/unit/test_web_datasets.py`.

- [x] Add API tests for upload/preview/create/edit/optional revision, authorization boundary, size bounds and path safety.
- [x] Verify failure before implementation.
- [x] Implement APIs using workspace catalog and streamed temporary upload; keep business IO out of frontend.
- [x] Build editor for import, sample preview, update-current/save-revision and revision inspection. Request-target mappings are handled in Task 3 because they require a concrete workflow target.
- [x] Run API integration tests and Vue production build.

### Task 3: Multi-cURL import and workflow editor with managed assets

**Files:** Modify `src/aiperf/requests/curl_import.py`, `src/aiperf/web/request_lab.py`, `src/aiperf/web/app.py`; create `frontend/src/WorkflowEditor.vue`; modify `frontend/src/RequestLab.vue`, `frontend/src/App.vue`; test `tests/unit/test_curl_import.py`, `tests/unit/test_web_request_lab.py`.

- [ ] Write tests for multiple commands with continuations, source ranges, mixed response JSON rejection/diagnosis, duplicate/unsupported options and no shell execution.
- [ ] Write tests for editing ordered steps, JSON extraction/bindings, multipart managed asset upload, multiple same-name parts and failed upload.
- [ ] Verify tests fail for missing capabilities.
- [ ] Implement safe candidate segmentation atop existing single-command parser; require user confirmation for each candidate and every mapping.
- [ ] Add managed asset upload API with streaming byte cap, SHA-256 and safe display name; request drafts may reference asset IDs only.
- [ ] Build visual ordered step editor, extraction/binding controls and request preview; disable preview side effects.
- [ ] Run focused API tests and UI build.

### Task 4: Retry configuration and child Run selection from Web

**Files:** Modify `src/aiperf/web/execution.py`, `src/aiperf/web/app.py`, `src/aiperf/application/local_job.py`, `frontend/src/EffectDetails.vue`, `frontend/src/LocalExecution.vue`; test `tests/unit/test_web_execution.py`, `tests/unit/test_effect_execution.py`.

- [ ] Write failing API tests for bounded retry validation, performance retry rejection, failed-only selection, explicit selected IDs, parent snapshot match and success preservation.
- [ ] Add server validation limits and child Run identity/lineage to run start contract; reuse `execute_job(parent_run_id=...)`.
- [ ] Add EffectDetails selection affordances and retry policy inputs; clearly state attempts include the first send.
- [ ] Verify selection, retry, lineage and old Run immutability with local mock HTTP.
- [ ] Run all tests with Web extras and build UI.

### Task 5: End-to-end browser verification and docs

**Files:** Update `README.md`, `docs/README.md`, `docs/INDEX.md`, `docs/development/web-history-delivery.md`, `docs/09_ROADMAP_AND_ACCEPTANCE.md`.

- [ ] Launch local server on loopback with synthetic authorized mock API.
- [ ] In Microsoft browser verify dataset edit/revision, multiple cURL import, two-step workflow, attachment binding, effect retry/selected child Run and progress events.
- [ ] Verify no Google browser tabs are used and no real service credentials/URLs are loaded.
- [ ] Record actual tested environments, dependencies and remaining gaps.
