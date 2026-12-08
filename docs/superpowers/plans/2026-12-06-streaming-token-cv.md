# Streaming, Tokenizer and CV Metrics Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add bounded SSE measurement, transparent local token counts/estimates and task-appropriate CV throughput metrics without network-dependent runtime assets.

**Architecture:** Keep transport protocol-neutral while exposing timestamped response chunks; add configured SSE/ModelProfile adapters and persist only bounded protocol facts/metrics for performance. Tokenizer resources are local, hash-pinned and selected by explicit model profile; fallback estimates are separately labeled and CV metrics do not masquerade as text tokens.

**Tech Stack:** Python 3.11+, aiohttp asyncio streaming, pure Python SSE parser, optional/local tokenizer adapters, RunStore/reporting, Vue 3.

**Spec:** `docs/17_STREAMING_TOKEN_AND_CV_METRICS.md`

## Global Constraints

- No public Internet dependency, runtime downloads or unreviewed custom executable tokenizer code.
- Keep the core Engine independent from FastAPI and UI.
- Consume full bounded responses; distinguish TTFB, TTFT and incomplete protocol.
- Never report estimated characters as exact Tokens; preserve source, version, range and coverage.
- ITL requires token-level timing; chunk timing must remain labeled as an estimate.
- CV throughput is reported in images/frames/requests and latency unless an explicit multimodal processor provides visual-token facts.

---

### Task 1: SSE decoder and event model

**Files:** Create `src/aiperf/protocols/__init__.py`, `src/aiperf/protocols/sse.py`; test `tests/unit/test_sse_protocol.py`.

- [ ] Write failing tests for CR/LF, multi-line data, comment heartbeat, UTF-8 split across chunks, EOF, malformed event and size limits.
- [ ] Verify expected missing parser failures.
- [ ] Implement incremental parser with bounded per-event and total state, no blocking and no text assumption before UTF-8 completion.
- [ ] Run focused tests and cancellation/resource tests.

### Task 2: Stream-observation transport contract

**Files:** Modify `src/aiperf/transport/models.py`, `src/aiperf/transport/aiohttp_transport.py`, `src/aiperf/application/http_workflow.py`; test `tests/unit/test_http_transport.py`, `tests/unit/test_effect_execution.py`.

- [ ] Add tests for timestamped chunk observer, full response consumption, cancellation, overflow and observer errors.
- [ ] Verify failures before changing transport.
- [ ] Implement an optional observer API that preserves existing one-attempt semantics and response sink behavior.
- [ ] Run transport/workflow regression tests and ResourceWarning-as-error suite.

### Task 3: Model profiles, tokenizer and fallback estimation

**Files:** Create `src/aiperf/tokenization/models.py`, `profiles.py`, `estimators.py`; modify `pyproject.toml` only if an optional dependency is proven necessary; test `tests/unit/test_token_estimators.py`.

- [ ] Define typed immutable profiles for model IDs/aliases, tokenizer kind, local asset path/hash, revision, chat-template scope and special-token policy.
- [ ] Test exact local fixture tokenization and unknown model fallback with min/median/max, confidence/method labels, deterministic results and strict resource validation.
- [ ] Implement CPU-local adapters for supported serialized tokenizer formats; no download code.
- [ ] Implement a generic text estimate only as an explicitly named estimator with a reported range, not an exact count.
- [ ] Add synthetic-language fixture checks (Chinese, Latin, code, JSON) without presenting them as universal accuracy guarantees.

### Task 4: SSE generation facts and AI metrics

**Files:** Modify `src/aiperf/workflows/models.py`, `src/aiperf/application/performance.py`, `src/aiperf/reporting/summary.py`; create protocol metric adapters; test `tests/unit/test_performance_execution.py`, `tests/unit/test_reporting.py`.

- [ ] Test configurable content/finish/error event extraction, non-content events not triggering TTFT, usage count priority, local/fallback counts, request-count coverage, incomplete stream and unavailable ITL.
- [ ] Implement distinct TTFB/TTFT, output count/source/range, generation duration, estimated token/s, measured per-token ITL only when supported, and event-chunk timing facts.
- [ ] Persist only lightweight performance facts; effect streaming capture must honor artifact limits and completeness status.
- [ ] Run mock SSE HTTP integration tests and all coordinator tests.

### Task 5: CV and Web report integration

**Files:** Modify `src/aiperf/application/performance.py`, `src/aiperf/reporting/summary.py`, `src/aiperf/web/history.py`, `frontend/src/App.vue`, `frontend/src/EffectDetails.vue` or dedicated report component; test reporting and Web APIs.

- [ ] Define explicit request facts for images, frames, pixels and bytes; never infer image-frame counts from arbitrary binary without declaration.
- [ ] Test image/frame throughput and mixed VLM text/image labels.
- [ ] Render source, estimate range and not-measurable reasons in reports.
- [ ] Run the full test suite, static checks and frontend build.

### Task 6: Microsoft browser validation and docs

**Files:** Update `README.md`, `docs/README.md`, `docs/INDEX.md`, `docs/development/unified-execution-delivery.md`, `docs/09_ROADMAP_AND_ACCEPTANCE.md`, offline runtime requirements if optional packages are added.

- [ ] Validate with a local synthetic streaming API, including heartbeat, chunked text, final usage and incomplete stream.
- [ ] Confirm estimates are labeled and CV fixtures report frames/images rather than false Tokens.
- [ ] Confirm all runtime tokenizer resources can be bundled offline and match recorded hashes.
- [ ] Document unverified real-model adapters, licenses and absent native Tokenizer assets honestly.
