"""Small valid tokenizer JSON samples for optional-runtime test matrices."""

import json

INVALID_BPE_TOKENIZER_JSON = b'{"version":"1.0","model":{"type":"BPE"}}'


def wordlevel_tokenizer_json(token: str = "hello") -> bytes:
    """Return a loadable WordLevel tokenizer, even without the optional package."""
    try:
        from tokenizers import Tokenizer
        from tokenizers.models import WordLevel
        from tokenizers.pre_tokenizers import Whitespace
    except ImportError:
        document = {
            "version": "1.0",
            "truncation": None,
            "padding": None,
            "added_tokens": [],
            "normalizer": None,
            "pre_tokenizer": {"type": "Whitespace"},
            "post_processor": None,
            "decoder": None,
            "model": {
                "type": "WordLevel",
                "vocab": {"[UNK]": 0, token: 1},
                "unk_token": "[UNK]",
            },
        }
        return json.dumps(document, separators=(",", ":")).encode("utf-8")

    tokenizer = Tokenizer(WordLevel({"[UNK]": 0, token: 1}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    return tokenizer.to_str().encode("utf-8")
