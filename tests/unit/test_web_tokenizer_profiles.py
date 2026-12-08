import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

WEB_API_INSTALLED = all(find_spec(name) for name in ("fastapi", "uvicorn", "httpx"))


@unittest.skipUnless(WEB_API_INSTALLED, "requires FastAPI and httpx")
class TokenizerProfileWebApiTests(unittest.TestCase):
    origin = "http://127.0.0.1:8996"

    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="tokenizer-profile-web-")
        self.addCleanup(self.temporary.cleanup)
        from fastapi.testclient import TestClient

        from aiperf.web.app import create_app

        self.workspace = Path(self.temporary.name)
        self.client = self.enterContext(
            TestClient(
                create_app(self.workspace, dist=self.workspace / "dist"),
                base_url=self.origin,
            )
        )

    def upload_tokenizer_asset(self, content=None, filename="tokenizer.json"):
        if content is None:
            try:
                from tokenizers import Tokenizer
                from tokenizers.models import WordLevel
                from tokenizers.pre_tokenizers import Whitespace
            except ImportError:
                content = b'{"version":"1.0","model":{"type":"BPE"}}'
            else:
                tokenizer = Tokenizer(
                    WordLevel({"[UNK]": 0, "hello": 1, "world": 2}, unk_token="[UNK]")
                )
                tokenizer.pre_tokenizer = Whitespace()
                content = tokenizer.to_str().encode("utf-8")
        self.last_uploaded_content = content
        return self.client.post(
            "/api/v1/assets",
            params={"filename": filename},
            content=content,
            headers={"Origin": self.origin},
        )

    def test_register_list_delete_and_keep_content_addressed_asset(self):
        uploaded = self.upload_tokenizer_asset()
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        uploaded_asset = uploaded.json()
        asset = {
            key: uploaded_asset[key]
            for key in ("asset_id", "sha256", "size_bytes", "safe_name")
        }
        profile = {
            "profile_id": "qwen-fixture",
            "aliases": ["Qwen2.5-7B-Instruct", "qwen-fixture"],
            "asset": asset,
            "revision": "fixture-r1",
            "chat_template_scope": "visible_text_only",
        }
        created = self.client.post(
            "/api/v1/tokenizer-profiles",
            json=profile,
            headers={"Origin": self.origin},
        )
        self.assertEqual(created.status_code, 201, created.text)
        result = created.json()
        self.assertEqual(result["profile_id"], "qwen-fixture")
        self.assertEqual(result["aliases"], profile["aliases"])
        self.assertEqual(result["asset"]["sha256"], asset["sha256"])
        self.assertEqual(result["revision"], "fixture-r1")
        self.assertNotIn("tokenizer_path", result)
        self.assertNotIn("storage_ref", result["asset"])
        self.assertEqual(
            self.client.get("/api/v1/tokenizer-profiles").json()["items"], [result]
        )

        conflict = self.client.post(
            "/api/v1/tokenizer-profiles",
            json={**profile, "profile_id": "other-profile"},
            headers={"Origin": self.origin},
        )
        self.assertEqual(conflict.status_code, 409)
        removed = self.client.delete(
            "/api/v1/tokenizer-profiles/qwen-fixture",
            headers={"Origin": self.origin},
        )
        self.assertEqual(removed.status_code, 204)
        self.assertEqual(
            self.client.get("/api/v1/tokenizer-profiles").json()["items"], []
        )
        asset_path = self.workspace / "assets" / uploaded_asset["storage_ref"]
        self.assertTrue(asset_path.is_file())
        self.assertEqual(asset_path.read_bytes(), self.last_uploaded_content)

    def test_rejects_tokenizer_path_override_and_non_json_asset(self):
        uploaded = self.upload_tokenizer_asset(b"not json", filename="tokenizer.txt")
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        uploaded_asset = uploaded.json()
        asset = {
            key: uploaded_asset[key]
            for key in ("asset_id", "sha256", "size_bytes", "safe_name")
        }
        profile = {
            "profile_id": "invalid-tokenizer",
            "aliases": ["invalid-tokenizer"],
            "asset": asset,
            "revision": None,
            "chat_template_scope": "visible_text_only",
        }
        invalid = self.client.post(
            "/api/v1/tokenizer-profiles",
            json=profile,
            headers={"Origin": self.origin},
        )
        self.assertEqual(invalid.status_code, 422)
        valid_upload = self.upload_tokenizer_asset()
        valid_metadata = valid_upload.json()
        valid_asset = {
            key: valid_metadata[key]
            for key in ("asset_id", "sha256", "size_bytes", "safe_name")
        }
        unknown_field = self.client.post(
            "/api/v1/tokenizer-profiles",
            json={
                **profile,
                "asset": valid_asset,
                "tokenizer_path": "../../outside.json",
            },
            headers={"Origin": self.origin},
        )
        self.assertEqual(unknown_field.status_code, 422)


if __name__ == "__main__":
    unittest.main()
