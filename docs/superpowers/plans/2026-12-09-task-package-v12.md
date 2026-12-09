# Executable Task Package 1.2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Define the 1.2 executable task ZIP contract and deliver a bounded, read-only preflight validator for future offline Worker handoff.

**Architecture:** Keep package code platform-neutral and below Web/CLI orchestration. Reuse the existing package size/path/checksum primitives, add a strict 1.2 task manifest/payload contract and validation that completes before any extraction or target request. Preserve effect retry/recovery and child-Run lineage; never include credential values. This batch validates/imports no package into a Run and does not execute it.

**Tech Stack:** Python 3.11+, standard-library `zipfile`/`hashlib`, JSON Schema Draft 2020-12, `unittest`.

**Spec:** `docs/05_PACKAGE_PROTOCOL.md`, `docs/09_ROADMAP_AND_ACCEPTANCE.md`, `docs/14_MODE_POLICIES_AND_RECOVERY.md`, and `schemas/1.2/run-policy.schema.json`.

## Global Constraints

- Windows is the sole Web manager; Linux Worker will be an independent Docker CLI and must reuse the shared Engine.
- Task and result ZIP are not database backups or remote execution/control protocols.
- Schema 1.0/1.1 meanings are immutable; 1.2 must reject unsupported capabilities and unknown execution semantics.
- Effect attempts/recovery preserve parent/root source and per-attempt history; performance remains one attempt per planned step with no answer evaluation.
- Credentials are references only; literal credential values must never enter package metadata, datasets, workflow, logs, or diagnostics.
- Validate all ZIP paths, file/total/archive sizes, compression ratios, checksums, cross-references, and task semantics before exposing payloads to a consumer.
- No new required runtime dependency; package validation must work offline.

## File Map

- Create `schemas/1.2/manifest.schema.json`, `task.schema.json`, and initial task-package layout README; retain the standalone `run-policy.schema.json` and make the complete package reference it consistently.
- Create `src/aiperf/packages/task_validation.py` for read-only bounded ZIP validation and `src/aiperf/packages/task.py` only when export is implemented in a later plan.
- Modify `src/aiperf/packages/common.py` only for genuinely shared primitives; do not weaken capture validation.
- Modify `src/aiperf/packages/__init__.py` and `src/aiperf/cli.py` only to expose a validated `validate-task` operation.
- Create `tests/unit/test_task_packages.py` with generated in-memory/local ZIP fixtures and adversarial cases.
- Update `docs/05_PACKAGE_PROTOCOL.md`, `docs/09_ROADMAP_AND_ACCEPTANCE.md`, and `docs/development/unified-execution-delivery.md` to identify 1.2 as implemented validation-only scope, not a usable Worker protocol yet.

## Phases

### Task 1: Freeze the 1.2 package contract and schemas

- [x] Specify manifest identity, producer/compatibility/capabilities, canonical payload paths, file hashes, task snapshot hash, and task kind.
- [x] Define task payload for workflow, dataset JSONL, attachment/tokenizer assets, credential names (never values), execution limits, stream/CV profiles, mode policy, and optional parent/root/parent-snapshot/selected-case lineage.
- [x] Add cross-field mode rules: effect uses dataset-once + business capture + bounded or disabled retry; performance uses count/duration + metrics-only + no retry/recovery/evaluation; child selection requires an effect parent snapshot.
- [x] Add schema parse checks and tests rejecting 1.1 masquerading as 1.2, unknown fields, performance retry, unapproved targets, and invalid mode combinations.

### Task 2: Implement read-only package preflight validator (TDD)

- [x] Test valid task ZIP, manifest/file-list disagreement, missing/extra members, duplicate/case-folded paths, traversal, symlink/directory/encrypted/unsupported entries, compression ratio and configured file/total/archive/count limits.
- [x] Test duplicate JSON keys, invalid UTF-8/non-finite numbers, malformed checksums, content/hash/size mismatch, unsupported schema, unsafe credential literals, missing file-asset references and unknown profile-step references. Capability compatibility negotiation is deferred until a Worker exists.
- [x] Verify the initial import-level contract test fails before validator implementation; continue red/green for each additional guard.
- [x] Validate from `ZipInfo` with bounded reads; do not extract files and do not make network requests.
- [x] Return only safe metadata (package/task IDs, mode, file count/bytes, capabilities, hashes); never echo task contents, credentials, arbitrary filenames, or library exceptions.

### Task 3: CLI and package tests

- [x] Add `validate-task --package <absolute-path> --limits <absolute-json-path>` and retain the existing `validate-capture` contract unchanged.
- [x] Test CLI success/failure exit codes and generic safe diagnostics.
- [x] Run focused package tests (35 cases), full unit suite (397 pass, 2 optional skips), Ruff baseline/touched-file checks, schema JSON parse check, and `git diff --check`.

### Task 4: Documentation and bounded delivery

- [x] Document that this milestone validates task packages only; task export, result package/import, Worker, idempotency, Docker image and cross-platform acceptance remain incomplete.
- [x] Record schema compatibility/capability rules and safe invocation examples using synthetic data only.
- [ ] Commit/push this bounded batch; do not merge until tests pass and `origin/main` ancestry is rechecked.

## Explicitly Deferred

- Task-package export from Web/CLI and inclusion of workspace Dataset/Asset/Tokenizer/CA resources.
- Worker secret-provider UX and environment mapping.
- Linux Docker image, target distro/architecture and offline wheelhouse.
- Result ZIP generation/import, duplicate-import identity policy, orphan Run policy and SQLite lineage projection.
- Cryptographic signatures or sender identity; SHA-256 detects accidental/malicious content changes only when the expected digest is trusted.
- Microsoft Edge visual acceptance until local-origin browser access is explicitly approved.
