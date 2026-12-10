# Changelog

## [Unreleased] - 2026-12-10

### Fixed

- Improved cURL import for rich-text copies containing HTML-encoded spaces, an escaped HTTP(S) scheme separator, and backslash-wrapped JSON lines. `-k` / `--insecure` now imports with a visible warning while TLS certificate verification stays enabled.
- Returned cURL import warnings through the request-lab API and displayed them beside the imported draft.

### Offline trial package

- Prepared a Windows x64 / Python 3.11 package with the optional `tokenizers==0.23.3` runtime and revision-pinned Qwen2.5-7B-Instruct, Qwen3-8B, DeepSeek-V3, and DeepSeek-R1 tokenizer JSON files plus their repository license files. The generated wheelhouse/model assets remain in the local ignored `dist/` package rather than Git.

### Validation

- cURL parser tests: 25 passed; request-lab API tests: 10 passed; Vue production build and isolated `--no-index` installation passed. All four tokenizer assets parsed and produced exact local counts through `TokenizerRegistry`.

### Local execution delivery

- Codex took over all remaining development after the user ended Claude Code collaboration; the earlier ownership table is historical.
- Added a read-only WebSocket run event stream at `/api/v1/runs/{run_id}/events`. Events are rebuilt from the SQLite journal, expose only safe progress projections, use monotonic sequence numbers and close after terminal status.
- Added validated workflow bindings/extractions, isolated serial transactions, HTTP adaptation and durable effect inputs/outputs with per-attempt/step history.
- Added bounded effect retries, exclusive local run ownership, snapshot/artifact verification on resume and linked failed-case child runs. No semantic answer evaluation or automatic remote ID reuse across attempts.
- Added performance count/duration cycling, bounded draining, exact step-attempt counts and configurable end-to-end/call-only scope with explicit preparation/reuse/expiry settings; no retries or body capture.
- Added versioned local JSON configuration, Python CLI and runnable synthetic upload-then-call examples. Standard ZIP/capture export, SSE/token metrics, UI and Worker remain pending; see the unified delivery note for validation and limitations.
- Validation: 202 tests pass on Windows/Python 3.11.11 with ResourceWarning treated as errors; src/tests Ruff checks and formatting for the 19 delivery Python files pass. Linux has not been validated.

### Requirement alignment

- Clarified the offline Python/Conda deployment: build Vue outside the isolated network and ship all static resources; no Node.js, CDN or online tokenizer download at runtime.
- Added the effect capture workflow: cURL draft, explicit request bindings, relative datasets/assets, per-case business input/output artifacts and a local export package for later external evaluation.
- Added performance requirements for reusing the same dataset with count/duration stopping, cyclic selection, bounded draining and protocol-aware TTFT/ITL/token metrics. These runtime features are still pending.
- Synchronized specifications, API/UI scope, security, roadmap and historical-plan notices. Added synthetic chat/workflow datasets and binding examples.
- Added version 1.1 task/result/capture JSON Schema drafts; retained 1.0 unchanged. No package runtime supports the drafts yet.
- Added the general request import and upload-then-call workflow specification, synthetic file/response examples, per-transaction extraction/binding isolation, and explicit end-to-end versus call-only performance scope. Workflow execution and protocol extensions remain pending.
- Confirmed bounded effect retries, checkpoints/resume and failed-case reruns with preserved attempt history; performance prohibits retries and answer evaluation. End-to-end is the default scope and call-only remains selectable. Added the standalone 1.2 mode-policy draft and examples; runtime recovery and the full next package protocol remain unimplemented.
- Updated cURL import to support POSIX LF/CRLF continuations and -L/--location intent diagnostics without enabling redirects. Redacted additional credential names and structured --data-binary payloads, preserved known LLM token budget/count fields, and rejected header line breaks.

### Added

- Added independent single-attempt aiohttp transport for JSON/form/text/binary/multipart, task-allowlisted assets, explicit target/secret policies, bounded caching with full response consumption, timeout/cancellation and safe error facts. Redirects, environment proxies, cookie accumulation and automatic connection retries are disabled.
- Added optional streaming response artifacts with known-secret literal redaction across chunk boundaries, hashes, atomic publication and explicit partial state on failure. Run journals, checkpoints, full effect capture/export and workflow integration remain pending.
- Pinned aiohttp to 3.13.5 and recorded the Windows Python 3.11 runtime dependency versions; Linux/offline delivery validation remains pending.
- Added the AI-PERF product, architecture, execution, data, package, API/UI, deployment, security, roadmap, and source-workbook specifications.
- Added versioned task/result package JSON Schema drafts.
- Added the Python foundation package with explicit runtime paths, validated fixed-concurrency settings, structured errors, and sensitive-field redaction.
- Added the transport-agnostic fixed-concurrency Engine with cancellation and result aggregation.
- Split request outcome from success: completed HTTP/business failures now carry a stable error code and optional HTTP status, and unimplemented warmup is rejected instead of silently ignored.
- Added immutable request models and a safe cURL importer that never executes commands.
- Added streaming CSV, JSON-array, and JSONL dataset readers with source-located diagnostics.
- Added bounded dataset preview and explicit JSON Pointer field mapping.
- Added a streaming, content-addressed asset store with integrity verification.
- Added the official project logo to the repository README.

### Validation

- The requirements baseline passed 125 unit tests on Windows with Python 3.11.11; the transport delivery adds local HTTP and artifact integration coverage (see its delivery note for the latest count). Linux was not run for this revision.
- Ruff static checks for src/tests and formatting checks for the two edited cURL files pass; three pre-existing unused imports were removed.
- All ten JSON Schema drafts pass meta-validation; count/duration/effect and artifact examples pass positive/negative validation vectors. The standalone 1.2 mode policy passes 27 positive/negative vectors, including rejection of performance retries/recovery/answer evaluation and preservation of effect attempt history.
- Local Markdown links validate. The source material's credential literals were checked to be absent from repository text files.
- The transport delivery wheel builds locally with --no-deps --no-build-isolation and includes transport/persistence plus the pinned aiohttp dependency metadata. Dependency wheelhouses and installation on a clean offline machine remain unverified.
