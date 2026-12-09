# Executable task package 1.2

This directory defines the first executable task-package contract. It is distinct from `schemas/1.3` effect-capture exports, which are read-only result data and are not executed.

## Current implementation boundary

- `manifest.schema.json`, `task.schema.json` and `run-policy.schema.json` describe the task package payload.
- `aiperf validate-task` performs bounded, read-only ZIP preflight and rejects unsafe paths, resource-limit violations, inconsistent manifests/checksums, invalid task semantics, unapproved origins and literal credentials.
- Windows CLI `export-task` creates v1.2 packages after no-secret local validation and validates the completed archive before atomic publication. Linux Worker execution is explicitly phase two; result-package import is also deferred. Passing validation is not evidence that a compatible Worker exists or that the package sender is authentic; SHA-256 only verifies the bytes against the included manifest/checksum list.

## Canonical task layout

```text
<package-id>.aiperf-task.zip
├── manifest.json
├── task.json
├── datasets/<dataset-id>.jsonl
├── assets/<sha256>
└── checksums.sha256
```

`manifest.files` lists `task.json`, the Dataset JSONL and referenced assets with exact uncompressed size, SHA-256 and media type. `checksums.sha256` lists `manifest.json` and every listed payload, but not itself. The task snapshot digest is the SHA-256 of the exact canonical UTF-8 bytes in `task.json`.

Task 1.2 carries the effect/performance `run-policy` object, preserves bounded effect retries (including explicit full-workflow replay permission) and optional parent/root lineage, parent snapshot digest, selection mode, frozen selected-case IDs and source attempt indexes, and restricts performance to one attempt with no answer evaluation. The application validator also enforces that `source_attempts` keys equal the frozen selected-case IDs exactly; JSON Schema alone cannot express that cross-property equality. Tokenizer profile metadata refers to separately hashed `assets/<sha256>` content. Credentials are logical names only and must be resolved locally by a future Worker; actual credential values are forbidden. A Worker must still perform its own local authorization/secret confirmation before execution.
