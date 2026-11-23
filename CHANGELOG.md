# Changelog

## [Unreleased] - 2026-11-23

### Added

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

- 115 unit tests pass (2 symlink cases skipped on hosts without symlink support).
- JSON Schema files parse successfully.
- Markdown links validate successfully.
- Offline Python wheel build succeeds.
