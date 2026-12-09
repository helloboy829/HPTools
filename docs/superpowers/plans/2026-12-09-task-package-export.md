# Executable Task Package Export Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Export validated local jobs into portable, reproducible 1.2 task ZIPs without transmitting credential values or silently omitting required assets.

**Architecture:** Reuse local job parsing and immutable domain models without resolving secrets; normalize the task, cases and explicit resource metadata into canonical package bytes; stream assets into a bounded temporary ZIP, derive manifest/checksums, validate the completed temporary package with the existing preflight validator, then atomically publish without clobbering. The CLI is the first caller; Web integration and Worker execution are separate follow-up work.

**Tech Stack:** Python 3.11+, existing `load_job`, AssetStore, TokenizerProfileCatalog, standard-library `zipfile`/`hashlib`, `unittest`.

**Spec:** `schemas/1.2`, `docs/05_PACKAGE_PROTOCOL.md`, `docs/14_MODE_POLICIES_AND_RECOVERY.md`, `docs/09_ROADMAP_AND_ACCEPTANCE.md`.

## Global Constraints

- Do not resolve, read, serialize, log or include credential values during export.
- Refuse unacknowledged targets, invalid source runs, missing/changed assets, incompatible resources, unsupported config, and resource-limit violations.
- Parent child-run exports must preserve parent digest and exact selected-case set; the packaged Dataset contains only those cases.
- Effect includes bounded retry/full-workflow replay policy; performance has one attempt, no evaluation, and exact count/duration/scope semantics.
- Do not extract/import packages, perform network requests, or mutate run outcomes.
- Publish atomically and never overwrite an existing destination.

## File Map

- Create `src/aiperf/packages/task_export.py` to normalize local task inputs and construct v1.2 package manifest/checksums/archive.
- Modify `src/aiperf/application/local_job.py` only to expose a no-secret-resolution validation/load path for export; preserve existing execute behavior.
- Modify `src/aiperf/cli.py` and `src/aiperf/packages/__init__.py` for `export-task`.
- Extend `schemas/1.2/task.schema.json` and task validator only if faithful export reveals required execution fields absent from the contract (e.g. transaction timeout vs transport timeout).
- Extend `tests/unit/test_task_packages.py` with export round-trip, secret absent from output, dataset/catalog/snapshot sources, child selection, workflow attachments, tokenizer profile, custom CA, limits/no-clobber/failure atomicity.
- Update plan, protocol and delivery docs with exact implemented export scope and explicit Web/Worker gaps.

## Tasks

### Task 1: No-secret local task preparation

- [x] Add tests proving export validation succeeds when credential environment variables are missing and does not alter ordinary execution credential requirements.
- [x] Add a dedicated preparation function or explicit mode that resolves all inputs and verifies resources but never reads environment credential values or creates a usable network execution path.
- [x] Return a frozen prepared-job wrapper with a recursively frozen config, ordered validated DatasetCase values, workflow/settings, verified assets, matched tokenizer profile records and a resolved optional CA source; existing DatasetCase domain values retain their documented nested-JSON model semantics.

### Task 2: Canonical task document mapping

- [x] Add failing tests for effect/performance execution mapping, disabled/bounded retry, duration drain, `call_only`, declared secret references, and child lineage.
- [x] Map DatasetCase rows to bounded canonical NDJSON and hash exact bytes.
- [x] Map managed/imported assets to `assets/<sha256>`; include only referenced assets and exact metadata.
- [x] Map tokenizer profile metadata plus its local content-addressed asset, only for aliases required by configured SSE model IDs.
- [x] Include optional custom CA as a content-addressed resource reference; never embed certificates as trust material in text fields.
- [x] Remove credential values from every export code path; required `credential_refs` are logical config names only.

### Task 3: Bounded ZIP writer and pre-publish verification

- [x] Test exact manifest/checksum/task snapshot hashes, canonical media types, file manifests, streaming limits, compression-ratio limits, no-clobber and temp cleanup.
- [x] Implement deterministic ZIP member naming/timestamps where possible; preserve stable task bytes and digest even if compressed ZIP bytes are not fixed.
- [x] Build under a temporary file in the destination directory, validate the temporary ZIP using `validate_task_package`, fsync and atomically publish.
- [x] Ensure any failure removes only this export's temporary files and leaves existing destinations unchanged.

### Task 4: CLI, complete verification and delivery

- [x] Add `export-task --config <absolute-path> --workspace <absolute-path> --output <absolute-path> --limits <absolute-json-path> --minimum-worker-version <version>`.
- [x] Add generated real local-job fixtures for external JSONL, DatasetCatalog, parent Run selected-case rerun, assets, tokenizer and CA resources; never use network fixtures.
- [x] Run focused tests, full suite, touched-file Ruff/format checks, schema parsing, `git diff --check`; review exact staged diff.
- [ ] Commit/push the bounded export feature and only fast-forward merge after `origin/main` revalidation and post-merge verification.

## Deferred

- (Delivered 2026-12-09) UI package export/download integration; see `docs/development/unified-execution-delivery.md`.
- Linux Worker, local secret-provider interface, result package/export/import/idempotency.
- Actual Windows/Linux cross-platform round-trip and offline wheelhouse/container acceptance.
- Signatures/authenticity; SHA-256 detects digest mismatch but does not prove sender identity.
