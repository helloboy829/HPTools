from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

WEB_API_INSTALLED = all(find_spec(name) for name in ("fastapi", "uvicorn", "httpx"))


@unittest.skipUnless(WEB_API_INSTALLED, "requires FastAPI and httpx")
class DatasetWebApiTests(unittest.TestCase):
    origin = "http://127.0.0.1:8992"

    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="dataset-web-")
        self.addCleanup(self.temporary.cleanup)
        from fastapi.testclient import TestClient

        from aiperf.web.app import create_app

        self.client = self.enterContext(
            TestClient(
                create_app(
                    Path(self.temporary.name), dist=Path(self.temporary.name) / "dist"
                ),
                base_url=self.origin,
            )
        )

    def post_dataset(self, name, source, *, source_format="jsonl", extra_headers=None):
        return self.client.post(
            "/api/v1/datasets",
            params={"name": name, "source_format": source_format},
            content=source,
            headers={"Origin": self.origin, **(extra_headers or {})},
        )

    def test_create_list_and_read_editable_dataset_metadata(self):
        created = self.post_dataset(
            "中文问题集", b'{"case_id":"one","question":"hello"}\n'
        )

        self.assertEqual(created.status_code, 201, created.text)
        dataset = created.json()
        self.assertEqual(dataset["name"], "中文问题集")
        self.assertEqual(dataset["case_count"], 1)
        self.assertEqual(len(dataset["source_sha256"]), 64)
        self.assertEqual(self.client.get("/api/v1/datasets").json()["items"], [dataset])
        self.assertEqual(
            self.client.get(f"/api/v1/datasets/{dataset['dataset_id']}").json(), dataset
        )

    def test_preview_is_bounded_and_does_not_create_a_catalog_entry(self):
        source = b"".join(
            (
                f'{{"case_id":"case-{index}","question":"hello",'
                f'"private_token":"hidden-{index}"}}\n'
            ).encode()
            for index in range(6)
        )
        response = self.client.post(
            "/api/v1/datasets/preview",
            params={"source_format": "jsonl"},
            content=source,
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 200, response.text)
        preview = response.json()
        self.assertEqual(preview["sample_count"], 5)
        self.assertEqual(
            preview["value_fields"][0],
            {"pointer": "/values/question", "label": "question"},
        )
        self.assertTrue(preview["has_more"])
        self.assertEqual(
            [field["path"] for field in preview["fields"]],
            ["case_id", "question", "private_token"],
        )
        self.assertEqual(preview["samples"][0]["values"]["private_token"], "[REDACTED]")
        self.assertEqual(self.client.get("/api/v1/datasets").json()["items"], [])

    def test_saved_dataset_preview_returns_bounded_field_observations(self):
        created = self.post_dataset(
            "preview", b'{"case_id":"one","question":"first"}\n'
        ).json()

        response = self.client.get(f"/api/v1/datasets/{created['dataset_id']}/preview")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["sample_count"], 1)
        self.assertEqual(response.json()["samples"][0]["values"]["question"], "first")

    def test_update_can_rename_dataset_while_preserving_identity(self):
        created = self.post_dataset("before", b'{"case_id":"old"}\n').json()
        response = self.client.put(
            f"/api/v1/datasets/{created['dataset_id']}",
            params={"source_format": "jsonl", "name": "after"},
            content=b'{"case_id":"new"}\n',
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["dataset_id"], created["dataset_id"])
        self.assertEqual(response.json()["name"], "after")

    def test_update_can_preserve_an_optional_revision(self):
        created = self.post_dataset(
            "editable", b'{"case_id":"old","question":"before"}\n'
        ).json()
        updated = self.client.put(
            f"/api/v1/datasets/{created['dataset_id']}",
            params={"source_format": "jsonl", "save_revision": "true"},
            content=b'{"case_id":"new","question":"after"}\n',
            headers={"Origin": self.origin},
        )

        self.assertEqual(updated.status_code, 200, updated.text)
        record = updated.json()
        self.assertEqual(record["dataset_id"], created["dataset_id"])
        self.assertNotEqual(record["source_sha256"], created["source_sha256"])
        self.assertEqual(len(record["revisions"]), 1)
        revision_id = record["revisions"][0]["revision_id"]
        old_source = self.client.get(
            f"/api/v1/datasets/{record['dataset_id']}/source",
            params={"revision_id": revision_id},
        )
        self.assertEqual(old_source.content, b'{"case_id":"old","question":"before"}\n')
        current = self.client.get(f"/api/v1/datasets/{record['dataset_id']}/source")
        self.assertEqual(current.content, b'{"case_id":"new","question":"after"}\n')

    def test_mutations_require_same_origin_and_invalid_inputs_are_rejected(self):
        foreign = self.client.post(
            "/api/v1/datasets",
            params={"name": "unsafe", "source_format": "jsonl"},
            content=b'{"case_id":"one"}\n',
            headers={"Origin": "http://example.invalid"},
        )
        invalid = self.post_dataset(
            "unsafe", b'{"case_id":"one","input_paths":"../outside.txt"}\n'
        )
        unknown = self.client.get("/api/v1/datasets/not-a-valid-id")

        self.assertEqual(foreign.status_code, 403)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(unknown.status_code, 422)
        self.assertEqual(self.client.get("/api/v1/datasets").json()["items"], [])

    def test_managed_asset_upload_is_content_addressed_and_sanitizes_name(self):
        response = self.client.post(
            "/api/v1/assets",
            params={"filename": "../../secret.txt"},
            content=b"synthetic-asset",
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 201, response.text)
        record = response.json()
        self.assertEqual(record["safe_name"], "secret.txt")
        self.assertEqual(record["size_bytes"], len(b"synthetic-asset"))
        self.assertEqual(record["asset_id"], record["sha256"])
        self.assertEqual(len(record["asset_id"]), 64)

    def test_asset_upload_limit_is_enforced_before_storage(self):
        from unittest.mock import patch

        with patch("aiperf.web.app.MAX_ASSET_UPLOAD_BYTES", 4):
            response = self.client.post(
                "/api/v1/assets",
                params={"filename": "too-large.bin"},
                content=b"12345",
                headers={"Origin": self.origin},
            )

        self.assertEqual(response.status_code, 413)
        assets = Path(self.temporary.name) / "assets"
        self.assertFalse(assets.exists())

    def test_dataset_catalog_paginates_in_stable_id_order(self):
        ids = []
        for index in range(3):
            response = self.post_dataset(
                f"dataset-{index}",
                f'{{"case_id":"case-{index}"}}\n'.encode(),
            )
            self.assertEqual(response.status_code, 201, response.text)
            ids.append(response.json()["dataset_id"])

        first = self.client.get("/api/v1/datasets", params={"limit": 2}).json()
        second = self.client.get(
            "/api/v1/datasets",
            params={"limit": 2, "cursor": first["next_cursor"]},
        ).json()

        self.assertEqual(
            [item["dataset_id"] for item in first["items"] + second["items"]],
            sorted(ids),
        )
        self.assertIsNone(second["next_cursor"])

    def test_streamed_upload_enforces_the_byte_limit_and_cleans_staging(self):
        from aiperf.web.app import MAX_DATASET_UPLOAD_BYTES

        def chunks():
            yield b"x" * MAX_DATASET_UPLOAD_BYTES
            yield b"y"

        response = self.client.post(
            "/api/v1/datasets/preview?source_format=jsonl",
            content=chunks(),
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.client.get("/api/v1/datasets").json()["items"], [])
        temporary_root = Path(self.temporary.name) / "temp"
        self.assertEqual(list(temporary_root.iterdir()), [])

    def test_invalid_file_format_is_rejected_without_creating_dataset(self):
        response = self.post_dataset("bad", b"x", source_format="xlsx")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/api/v1/datasets").json()["items"], [])


if __name__ == "__main__":
    unittest.main()
