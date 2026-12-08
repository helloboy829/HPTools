import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aiperf.assets import AssetStore
from aiperf.tokenization.catalog import TokenizerCatalogError, TokenizerProfileCatalog
from aiperf.tokenization.profiles import TokenizerRegistry

VALID_TOKENIZER_JSON = b'{"version":"1.0","model":{"type":"BPE"}}'


class TokenizerProfileCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="tokenizer-catalog-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.valid_tokenizer_json = VALID_TOKENIZER_JSON
        try:
            from tokenizers import Tokenizer
            from tokenizers.models import WordLevel
            from tokenizers.pre_tokenizers import Whitespace
        except ImportError:
            pass
        else:
            tokenizer = Tokenizer(
                WordLevel({"[UNK]": 0, "hello": 1, "world": 2}, unk_token="[UNK]")
            )
            tokenizer.pre_tokenizer = Whitespace()
            path = self.root / "fixture-tokenizer.json"
            tokenizer.save(str(path))
            self.valid_tokenizer_json = path.read_bytes()
        self.assets = AssetStore(self.root / "assets")
        self.catalog = TokenizerProfileCatalog(self.root / "tokenizers", self.assets)

    def upload_asset(self, content=None, filename="tokenizer.json"):
        return self.assets.store(
            BytesIO(content if content is not None else self.valid_tokenizer_json),
            filename=filename,
            max_bytes=64 * 1024 * 1024,
        )

    def register(
        self,
        *,
        profile_id="qwen-fixture",
        aliases=("Qwen2.5-7B-Instruct", "qwen-fixture"),
        asset=None,
    ):
        return self.catalog.upsert(
            profile_id=profile_id,
            aliases=aliases,
            asset=asset or self.upload_asset(),
            revision="fixture-r1",
            chat_template_scope="visible_text_only",
        )

    def test_profile_catalog_round_trips_and_registry_selects_normalized_alias(self):
        record = self.register()
        loaded = self.catalog.list()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].document(), record.document())

        registry = self.catalog.registry()
        self.assertEqual(registry.verify_resources(), ("qwen-fixture",))
        count = registry.count("QWEN2.5-7B-INSTRUCT", "hello world")
        self.assertEqual(count.profile_id, "qwen-fixture")
        self.assertEqual(count.resource_sha256, record.asset.sha256)
        self.assertEqual(registry.snapshot()[0]["revision"], "fixture-r1")

    def test_duplicate_alias_is_rejected_without_changing_existing_profile(self):
        first = self.register()
        second_asset = self.upload_asset()
        with self.assertRaises(TokenizerCatalogError) as raised:
            self.register(
                profile_id="glm-fixture",
                aliases=("qwen-fixture",),
                asset=second_asset,
            )
        self.assertEqual(raised.exception.code, "TOKENIZER_ALIAS_CONFLICT")
        self.assertEqual(
            [item.document() for item in self.catalog.list()], [first.document()]
        )

    def test_invalid_tokenizer_json_is_rejected_without_optional_runtime(self):
        invalid_asset = self.upload_asset(b"not json")
        with self.assertRaises(TokenizerCatalogError) as raised:
            self.register(asset=invalid_asset)
        self.assertEqual(raised.exception.code, "INVALID_TOKENIZER_ASSET")
        self.assertEqual(self.catalog.list(), ())

    def test_tokenizer_requires_a_model_section_even_without_optional_runtime(self):
        asset = self.upload_asset(b'{"version":"1.0"}')
        with self.assertRaises(TokenizerCatalogError) as raised:
            self.register(asset=asset)
        self.assertEqual(raised.exception.code, "INVALID_TOKENIZER_ASSET")

    def test_tokenizer_native_format_is_checked_when_optional_runtime_exists(self):
        if not TokenizerRegistry.runtime_available():
            self.skipTest("optional tokenizers runtime is not installed")
        invalid_asset = self.upload_asset(b'{"version":"1.0","model":{"type":"BPE"}}')
        with self.assertRaises(TokenizerCatalogError) as raised:
            self.register(asset=invalid_asset)
        self.assertEqual(raised.exception.code, "INVALID_TOKENIZER_ASSET")

    def test_registry_preflight_rejects_modified_content_before_execution(self):
        record = self.register()
        stored = self.assets.root / record.asset.storage_ref
        stored.write_bytes(b'{"version":"changed"}')
        with self.assertRaisesRegex(ValueError, "size|integrity"):
            self.catalog.registry().verify_resources()

    def test_optional_runtime_is_probed_once_and_resource_hash_is_cached(self):
        self.register()
        registry = self.catalog.registry()
        original_path = registry._resource_path
        original_load = registry._load
        with (
            patch.dict("sys.modules", {"tokenizers": None}),
            patch.object(registry, "_resource_path", wraps=original_path) as verify,
            patch.object(registry, "_load", wraps=original_load) as load,
        ):
            registry.verify_resources()
            first = registry.count("qwen-fixture", "first request")
            registry.count("qwen-fixture", "second request")
        self.assertEqual(first.source, "generic_estimate")
        self.assertFalse(first.exact)
        self.assertIn("tokenizers_extra_unavailable", first.method)
        self.assertEqual(verify.call_count, 1)
        self.assertEqual(load.call_count, 1)

    def test_registry_only_verifies_profiles_selected_by_streaming_model_id(self):
        first_asset = self.upload_asset()
        second_content = self.valid_tokenizer_json + b" "
        second_asset = self.upload_asset(second_content)
        first = self.register(asset=first_asset)
        second = self.register(
            profile_id="unrelated-model",
            aliases=("unused-model",),
            asset=second_asset,
        )
        self.assertNotEqual(first.asset.sha256, second.asset.sha256)
        (self.assets.root / second.asset.storage_ref).write_bytes(b"tampered")

        registry = self.catalog.registry(model_ids=("qwen-fixture",))
        self.assertEqual(registry.verify_resources(), ("qwen-fixture",))
        self.assertEqual(len(registry.snapshot()), 1)

        with self.assertRaisesRegex(ValueError, "size|integrity"):
            self.catalog.registry().verify_resources()

    def test_oversized_catalog_is_rejected_without_publishing_partial_metadata(self):
        from dataclasses import replace

        record = self.register()
        original = self.catalog.path.read_bytes()
        aliases = tuple(f"model-{index}-" + "x" * 247 for index in range(64))
        large_record = replace(record, model=replace(record.model, aliases=aliases))
        with self.assertRaises(TokenizerCatalogError) as raised:
            self.catalog._write([large_record] * 256)
        self.assertEqual(raised.exception.code, "CATALOG_TOO_LARGE")
        self.assertEqual(self.catalog.path.read_bytes(), original)

    def test_deleting_profile_keeps_shared_content_addressed_asset(self):
        record = self.register()
        self.catalog.delete("qwen-fixture")
        self.assertEqual(self.catalog.list(), ())
        with self.assets.open(record.asset) as source:
            self.assertEqual(source.read(), self.valid_tokenizer_json)


if __name__ == "__main__":
    unittest.main()
