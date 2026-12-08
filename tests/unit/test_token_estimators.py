import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiperf.tokenization.estimators import estimate_text_tokens
from aiperf.tokenization.profiles import ModelProfile, TokenizerRegistry


class TokenizerProfileTests(unittest.TestCase):
    def test_exact_local_tokenizer_profile_is_selected_by_model_alias(self):
        try:
            from tokenizers import Tokenizer
            from tokenizers.models import WordLevel
            from tokenizers.pre_tokenizers import Whitespace
        except ImportError:
            self.skipTest("optional tokenizers extra is not installed")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tokenizer = Tokenizer(
                WordLevel({"[UNK]": 0, "hello": 1, "world": 2}, unk_token="[UNK]")
            )
            tokenizer.pre_tokenizer = Whitespace()
            resource = root / "model-tokenizer.json"
            tokenizer.save(str(resource))
            profile = ModelProfile(
                profile_id="qwen-fixture",
                aliases=("Qwen2.5-7B-Instruct", "qwen-fixture"),
                tokenizer_path="model-tokenizer.json",
                tokenizer_sha256=hashlib.sha256(resource.read_bytes()).hexdigest(),
                revision="fixture-rev",
            )
            registry = TokenizerRegistry(root, (profile,))

            count = registry.count("QWEN2.5-7B-INSTRUCT", "hello world")

        self.assertEqual(count.token_count, 2)
        self.assertEqual(count.source, "local_tokenizer")
        self.assertEqual(count.profile_id, "qwen-fixture")
        self.assertTrue(count.exact)

    def test_unknown_model_uses_labeled_estimate_with_range(self):
        result = estimate_text_tokens("中文测试 hello 123!")
        self.assertEqual(result.source, "generic_estimate")
        self.assertFalse(result.exact)
        self.assertGreaterEqual(result.low_tokens, 1)
        self.assertLessEqual(result.low_tokens, result.estimated_tokens)
        self.assertLessEqual(result.estimated_tokens, result.high_tokens)
        self.assertIn("tokenizer", result.method)

    def test_profile_rejects_resource_path_escape_and_hash_mismatch(self):
        with self.assertRaises(ValueError):
            ModelProfile(
                profile_id="unsafe",
                aliases=("unsafe",),
                tokenizer_path="../outside.json",
                tokenizer_sha256="0" * 64,
            )
        profile = ModelProfile(
            profile_id="mismatch",
            aliases=("mismatch",),
            tokenizer_path="tokenizer.json",
            tokenizer_sha256="0" * 64,
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tokenizer.json").write_text("{}", encoding="utf-8")
            registry = TokenizerRegistry(root, (profile,))
            with self.assertRaises(ValueError):
                registry.count("mismatch", "hello")

    def test_prompt_template_scope_is_rejected_until_prompt_rendering_exists(self):
        with self.assertRaisesRegex(ValueError, "visible output text"):
            ModelProfile(
                "prompt-scope",
                ("prompt-scope",),
                "tokenizer.json",
                "c" * 64,
                chat_template_scope="rendered_prompt",
            )

    def test_profile_metadata_rejects_invalid_revision_and_size(self):
        with self.assertRaisesRegex(ValueError, "revision"):
            ModelProfile(
                "bad-revision",
                ("bad-revision",),
                "bad.json",
                "a" * 64,
                revision=" ",
            )
        with self.assertRaisesRegex(ValueError, "tokenizer_size_bytes"):
            ModelProfile(
                "bad-size",
                ("bad-size",),
                "bad.json",
                "b" * 64,
                tokenizer_size_bytes=True,
            )

    def test_unknown_and_ambiguous_aliases_do_not_silently_choose(self):
        first = ModelProfile("one", ("model-one",), "one.json", "1" * 64)
        second = ModelProfile("two", ("model-two",), "two.json", "2" * 64)
        with tempfile.TemporaryDirectory() as temporary:
            registry = TokenizerRegistry(Path(temporary), (first, second))
            unknown = registry.count("self-trained-42", "hello")
            self.assertEqual(unknown.source, "generic_estimate")
            with self.assertRaises(ValueError):
                TokenizerRegistry(
                    Path(temporary),
                    (first, ModelProfile("dup", ("MODEL-ONE",), "dup.json", "3" * 64)),
                )

    def test_duplicate_profile_ids_are_rejected_even_with_distinct_aliases(self):
        first = ModelProfile("duplicate", ("model-one",), "one.json", "1" * 64)
        second = ModelProfile("duplicate", ("model-two",), "two.json", "2" * 64)
        with (
            tempfile.TemporaryDirectory() as temporary,
            self.assertRaisesRegex(ValueError, "profile IDs must be unique"),
        ):
            TokenizerRegistry(Path(temporary), (first, second))

    def test_tokenizer_library_import_is_optional_for_estimator(self):
        with patch.dict("sys.modules", {"tokenizers": None}):
            result = estimate_text_tokens("simple fallback")
        self.assertEqual(result.source, "generic_estimate")


if __name__ == "__main__":
    unittest.main()
