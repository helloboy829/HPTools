from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from aiperf.datasets import DatasetCatalog, DatasetFormat, DatasetImportError
from aiperf.persistence.run_store import RunStore


class DatasetCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="dataset-catalog-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "workspace" / "datasets"
        self.catalog = DatasetCatalog(self.root)

    def test_create_and_edit_working_dataset_with_stable_identity(self) -> None:
        created = self.catalog.create(
            "中文数据集", DatasetFormat.JSONL, b'{"case_id":"one","prompt":"hello"}\n'
        )
        updated = self.catalog.update(
            created.dataset_id,
            DatasetFormat.JSONL,
            b'{"case_id":"two","prompt":"updated"}\n',
        )

        self.assertEqual(updated.dataset_id, created.dataset_id)
        self.assertEqual(updated.name, "中文数据集")
        self.assertEqual(updated.case_count, 1)
        self.assertNotEqual(updated.source_sha256, created.source_sha256)
        self.assertEqual(
            self.catalog.read_source(updated.dataset_id),
            b'{"case_id":"two","prompt":"updated"}\n',
        )
        self.assertEqual(
            [item.dataset_id for item in self.catalog.list()], [created.dataset_id]
        )

    def test_saving_optional_revision_preserves_previous_source(self) -> None:
        created = self.catalog.create(
            "editable", DatasetFormat.JSONL, b'{"case_id":"old","prompt":"before"}\n'
        )
        updated = self.catalog.update(
            created.dataset_id,
            DatasetFormat.JSONL,
            b'{"case_id":"new","prompt":"after"}\n',
            save_revision=True,
        )

        self.assertEqual(len(updated.revisions), 1)
        revision = updated.revisions[0]
        self.assertEqual(
            self.catalog.read_source(
                created.dataset_id, revision_id=revision.revision_id
            ),
            b'{"case_id":"old","prompt":"before"}\n',
        )
        self.assertEqual(
            self.catalog.read_source(created.dataset_id),
            b'{"case_id":"new","prompt":"after"}\n',
        )

    def test_dataset_edit_does_not_mutate_an_existing_run_snapshot(self) -> None:
        created = self.catalog.create(
            "editable", DatasetFormat.JSONL, b'{"case_id":"one","prompt":"snapshot"}\n'
        )
        original_source = self.catalog.read_source(created.dataset_id)
        snapshot = {
            "format": "test-run-snapshot/1",
            "dataset_id": created.dataset_id,
            "dataset_sha256": created.source_sha256,
            "cases_jsonl": original_source.decode("utf-8"),
        }
        run_root = Path(self.temporary.name) / "runs" / "run-1"
        with RunStore(run_root) as store:
            store.initialize(snapshot, resume=False)

        self.catalog.update(
            created.dataset_id,
            DatasetFormat.JSONL,
            b'{"case_id":"one","prompt":"changed"}\n',
        )

        with RunStore.open_history(run_root) as store:
            saved, _ = store.snapshot()
        self.assertEqual(saved, snapshot)

    def test_rejects_invalid_dataset_and_path_escaping_attachment(self) -> None:
        with self.assertRaises(DatasetImportError):
            self.catalog.create("empty", DatasetFormat.JSONL, b" ")

        with self.assertRaises(DatasetImportError) as raised:
            self.catalog.create(
                "unsafe",
                DatasetFormat.JSONL,
                b'{"case_id":"one","input_paths":"../secret.txt"}\n',
            )
        self.assertEqual(
            getattr(raised.exception, "code", None), "DATASET_IMPORT_ERROR"
        )
        self.assertFalse(any(self.root.glob("*")) if self.root.exists() else False)

    def test_edit_without_revision_releases_old_catalog_source(self) -> None:
        created = self.catalog.create(
            "editable", DatasetFormat.JSONL, b'{"case_id":"old"}\n'
        )
        old_source = self.root / created.dataset_id / (created.source_sha256 + ".jsonl")
        self.assertTrue(old_source.is_file())

        self.catalog.update(
            created.dataset_id, DatasetFormat.JSONL, b'{"case_id":"new"}\n'
        )

        self.assertFalse(old_source.exists())

    def test_optional_revision_is_not_created_when_not_requested(self) -> None:
        created = self.catalog.create(
            "editable", DatasetFormat.JSON, b'[{"case_id":"one"}]'
        )
        updated = self.catalog.update(
            created.dataset_id, DatasetFormat.JSON, b'[{"case_id":"two"}]'
        )
        self.assertEqual(updated.revisions, ())


if __name__ == "__main__":
    unittest.main()
