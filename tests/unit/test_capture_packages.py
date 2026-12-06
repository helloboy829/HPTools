from dataclasses import replace
import hashlib
import json
import stat
import unittest
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from aiperf.packages import PackageError, PackageLimits, export_capture
from aiperf.packages.validation import validate_capture
from aiperf.persistence.run_store import RunStore, canonical
from tests.unit import test_effect_execution as fixtures


class CapturePackageTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.EffectExecutionTests.asyncSetUp
    asyncTearDown = fixtures.EffectExecutionTests.asyncTearDown
    upload = fixtures.EffectExecutionTests.upload
    call = fixtures.EffectExecutionTests.call
    transport = fixtures.EffectExecutionTests.transport
    cases = fixtures.EffectExecutionTests.cases
    coordinator = fixtures.EffectExecutionTests.coordinator

    @property
    def limits(self):
        return PackageLimits(100, 1024 * 1024, 8 * 1024 * 1024, 10 * 1024 * 1024, 100)

    async def make_package(self, *, include_assets=False):
        path = self.root / "capture.zip"
        with RunStore(self.root / "run") as store:
            await self.coordinator(store, self.transport()).run(
                "run", self.cases(), resume=store.status() != "unknown"
            )
            result = export_capture(
                store,
                path,
                self.limits,
                include_assets=include_assets,
                asset_store=self.assets,
            )
        return path, result

    def rewrite(self, path, edit, *, repair=False):
        with ZipFile(path) as archive:
            data = {name: archive.read(name) for name in archive.namelist()}
        edit(data)
        if repair:
            manifest = json.loads(data["manifest.json"])
            for entry in manifest["files"]:
                if entry["path"] in data:
                    content = data[entry["path"]]
                    entry.update(
                        size_bytes=len(content),
                        sha256=hashlib.sha256(content).hexdigest(),
                    )
            manifest["source_snapshot_sha256"] = hashlib.sha256(
                data["snapshot.json"]
            ).hexdigest()
            data["manifest.json"] = canonical(manifest)
            data["checksums.sha256"] = "".join(
                f"{hashlib.sha256(content).hexdigest()}  {name}\n"
                for name, content in data.items()
                if name != "checksums.sha256"
            ).encode()
        with ZipFile(path, "w") as archive:
            for name, content in data.items():
                archive.writestr(name, content)

    async def test_roundtrip_all_inputs_outputs_and_optional_assets(self):
        path, result = await self.make_package(include_assets=True)
        self.assertTrue(result["capture_complete"])
        self.assertEqual(result["record_count"], 2)
        checked = validate_capture(path, self.limits)
        self.assertEqual(checked["step_count"], 4)
        self.assertEqual(checked["attempt_count"], 2)
        with ZipFile(path) as archive:
            self.assertIn("assets/" + self.asset.asset_id, archive.namelist())
            self.assertEqual(
                archive.read("assets/" + self.asset.asset_id), b"synthetic-file"
            )
            self.assertFalse(
                any(
                    name.endswith((".sqlite3", ".lock")) or ".staging" in name
                    for name in archive.namelist()
                )
            )
            for name in archive.namelist():
                self.assertNotIn(b"synthetic-secret", archive.read(name))
            records = [
                json.loads(line) for line in archive.read("records.jsonl").splitlines()
            ]
            self.assertTrue(all(record["collection_complete"] for record in records))
            self.assertTrue(
                all(
                    record["evaluation_status"] == "NOT_EVALUATED" for record in records
                )
            )
        self.assertEqual(len(self.calls), 4)

    async def test_failure_and_retry_history_survive_export(self):
        from aiperf.application import RetryPolicy

        self.flaky = True
        policy = RetryPolicy(
            2, 0.01, 0.01, retryable_conditions=("HTTP_503",), replay_from_start=True
        )
        with RunStore(self.root / "run") as store:
            await self.coordinator(store, self.transport(), retry=policy).run(
                "run", self.cases(1)
            )
            path = self.root / "capture.zip"
            export_capture(store, path, self.limits)
        with ZipFile(path) as archive:
            attempts = [
                json.loads(line) for line in archive.read("attempts.jsonl").splitlines()
            ]
            self.assertEqual(
                [row["status"] for row in attempts], ["failed", "completed"]
            )
            record = json.loads(archive.read("records.jsonl"))
            self.assertEqual(record["selected_attempt_index"], 2)
            self.assertEqual(record["attempt_count"], 2)
        self.assertTrue(validate_capture(path, self.limits)["all_cases_collected"])

    async def test_missing_artifact_default_rejects_and_explicit_partial_is_valid(self):
        with RunStore(self.root / "run") as store:
            await self.coordinator(store, self.transport()).run("run", self.cases(1))
            artifact = store.records()[-1]["output"]
            (store.root / artifact["storage_ref"]).unlink()
            path = self.root / "capture.zip"
            with self.assertRaises(PackageError):
                export_capture(store, path, self.limits)
            self.assertFalse(path.exists())
            result = export_capture(store, path, self.limits, allow_missing=True)
            self.assertFalse(result["capture_complete"])
            self.assertFalse(result["all_cases_collected"])
            self.assertEqual(result["missing_artifacts"], 1)
            self.assertEqual(
                validate_capture(path, self.limits)["missing_artifacts"], 1
            )
        self.assertEqual(len(self.calls), 2)

    async def test_export_is_no_clobber_and_package_limits_leave_no_partial_output(
        self,
    ):
        with RunStore(self.root / "run") as store:
            await self.coordinator(store, self.transport()).run("run", self.cases(1))
            for limits in (
                replace(self.limits, max_files=2),
                replace(self.limits, max_file_bytes=16),
                replace(self.limits, max_total_bytes=128),
                replace(self.limits, max_archive_bytes=64),
            ):
                with self.assertRaises(PackageError):
                    export_capture(store, self.root / "capture.zip", limits)
                self.assertFalse((self.root / "capture.zip").exists())
                self.assertEqual(list(self.root.glob("capture-export-*")), [])
            path = self.root / "capture.zip"
            path.write_bytes(b"existing")
            with self.assertRaises(PackageError) as raised:
                export_capture(store, path, self.limits)
            self.assertEqual(raised.exception.code, "EXPORT_EXISTS")
            self.assertEqual(path.read_bytes(), b"existing")

    async def test_unknown_files_in_run_are_not_exported(self):
        with RunStore(self.root / "run") as store:
            await self.coordinator(store, self.transport()).run("run", self.cases(1))
            (store.root / "unrelated-secret.txt").write_text("synthetic-secret")
            (store.root / "responses" / "unrelated.bin").write_bytes(
                b"synthetic-secret"
            )
            export_capture(store, self.root / "capture.zip", self.limits)
        with ZipFile(self.root / "capture.zip") as archive:
            self.assertFalse(any("unrelated" in name for name in archive.namelist()))

    async def test_checksum_corruption_and_semantic_mismatch_are_rejected(self):
        for repair in (False, True):
            path, _ = await self.make_package()

            def edit(data):
                rows = [json.loads(line) for line in data["steps.jsonl"].splitlines()]
                rows[0]["attempt_index"] = 77
                data["steps.jsonl"] = b"".join(canonical(row) + b"\n" for row in rows)

            self.rewrite(path, edit, repair=repair)
            with self.assertRaises(PackageError):
                validate_capture(path, self.limits)
            path.unlink()
            # Reuse the completed Run without another HTTP request.
        self.assertEqual(len(self.calls), 4)

    async def test_unknown_version_and_duplicate_json_keys_are_rejected(self):
        path, _ = await self.make_package()
        original = path.read_bytes()

        def version(data):
            manifest = json.loads(data["manifest.json"])
            manifest["schema_version"] = "999"
            data["manifest.json"] = canonical(manifest)

        self.rewrite(path, version, repair=True)
        with self.assertRaises(PackageError):
            validate_capture(path, self.limits)
        path.write_bytes(original)
        self.rewrite(
            path,
            lambda data: data.update(
                {"manifest.json": b'{"format":"aiperf-capture","format":"x"}'}
            ),
        )
        with self.assertRaises(PackageError):
            validate_capture(path, self.limits)

    def test_path_traversal_symlink_and_case_collisions_are_rejected(self):
        for name in (
            "../outside",
            "/outside",
            "C:/outside",
            "..\\outside",
            "CON",
            "folder/../file",
            "folder//file",
        ):
            path = self.root / "bad.zip"
            with ZipFile(path, "w") as archive:
                archive.writestr(name, b"x")
            with self.assertRaises(PackageError):
                validate_capture(path, self.limits)
        path = self.root / "bad.zip"
        info = ZipInfo("manifest.json")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        with ZipFile(path, "w") as archive:
            archive.writestr(info, b"outside")
        with self.assertRaises(PackageError):
            validate_capture(path, self.limits)
        with ZipFile(path, "w") as archive:
            archive.writestr("manifest.json", b"{}")
            archive.writestr("MANIFEST.JSON", b"{}")
        with self.assertRaises(PackageError):
            validate_capture(path, self.limits)

    def test_compression_bomb_guard_and_invalid_limits(self):
        path = self.root / "bomb.zip"
        with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("snapshot.json", b"x" * 100000)
        with self.assertRaises(PackageError) as raised:
            validate_capture(path, self.limits)
        self.assertEqual(raised.exception.code, "PACKAGE_LIMIT_EXCEEDED")
        for invalid in (0, -1, True):
            with self.assertRaises(ValueError):
                replace(self.limits, max_files=invalid)

    async def test_rehashed_summary_and_logical_error_tampering_are_rejected(self):
        self.flaky = True
        path, _ = await self.make_package()
        original = path.read_bytes()
        for field, value in (
            ("http_requests", 999),
            ("failed_cases", True),
            ("unexpected_body", "synthetic"),
        ):

            def edit(data):
                summary = json.loads(data["summary.json"])
                summary[field] = value
                data["summary.json"] = canonical(summary)

            self.rewrite(path, edit, repair=True)
            with self.assertRaises(PackageError) as raised:
                validate_capture(path, self.limits)
            self.assertEqual(
                raised.exception.details["reason"], "summary_record_mismatch"
            )
            path.write_bytes(original)

        def edit_error(data):
            records = [json.loads(line) for line in data["records.jsonl"].splitlines()]
            records[0]["error_code"] = "DNS_ERROR"
            data["records.jsonl"] = b"".join(canonical(row) + b"\n" for row in records)

        self.rewrite(path, edit_error, repair=True)
        with self.assertRaises(PackageError) as raised:
            validate_capture(path, self.limits)
        self.assertEqual(raised.exception.details["reason"], "logical_error_mismatch")

    async def test_crashed_attempt_export_is_interrupted_without_mutating_journal(self):
        with RunStore(self.root / "run") as store:
            await self.coordinator(store, self.transport()).run("run", self.cases())
            snapshot, _ = store.snapshot()
        snapshot["run_id"] = "crashed"
        with RunStore(self.root / "crashed") as store:
            store.initialize(snapshot, resume=False)
            store.start_attempt("0", 1)
            store.write_step(
                "0", 1, "upload", {"status": "running", "input": None, "output": None}
            )
            path = self.root / "crashed.zip"
            export_capture(store, path, self.limits)
            self.assertEqual(store.attempts("0")[0]["status"], "running")
            self.assertEqual(store.records()[0]["status"], "running")
        checked = validate_capture(path, self.limits)
        self.assertFalse(checked["capture_complete"])
        with ZipFile(path) as archive:
            record = json.loads(archive.read("records.jsonl").splitlines()[0])
            self.assertEqual(record["error_code"], "INTERRUPTED")
            summary = json.loads(archive.read("summary.json"))
            self.assertEqual(summary["step_counts"], {"interrupted": 1})

    async def test_nul_terminated_zip_filename_is_rejected(self):
        path, _ = await self.make_package()
        self.rewrite(
            path,
            lambda data: data.update({"manifest.jsonX": data.pop("manifest.json")}),
        )
        path.write_bytes(
            path.read_bytes().replace(b"manifest.jsonX", b"manifest.json\0")
        )
        with self.assertRaises(PackageError) as raised:
            validate_capture(path, self.limits)
        self.assertEqual(raised.exception.details["reason"], "invalid_member_path")

    def test_corrupt_deflate_stream_is_a_structured_package_error(self):
        import struct
        from zipfile import ZIP_STORED

        path = self.root / "corrupt-deflate.zip"
        required = (
            "manifest.json",
            "snapshot.json",
            "dataset.jsonl",
            "records.jsonl",
            "attempts.jsonl",
            "steps.jsonl",
            "summary.json",
            "checksums.sha256",
        )
        with ZipFile(path, "w", compression=ZIP_STORED) as archive:
            for name in required:
                archive.writestr(name, b"{}")
        # Change only the manifest compression headers and compressed payload.
        # 0b111 declares a final DEFLATE block with reserved block type 3.
        data = bytearray(path.read_bytes())
        struct.pack_into("<H", data, 8, ZIP_DEFLATED)
        offset = 30 + len(b"manifest.json")
        data[offset : offset + 2] = b"\x07\x00"
        central = data.index(b"PK\x01\x02")
        struct.pack_into("<H", data, central + 10, ZIP_DEFLATED)
        path.write_bytes(data)
        with self.assertRaises(PackageError) as raised:
            validate_capture(path, self.limits)
        self.assertEqual(raised.exception.code, "CAPTURE_INVALID")
