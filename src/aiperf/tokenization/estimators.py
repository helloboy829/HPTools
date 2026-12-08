"""Transparent generic text-token estimates for models without local vocabularies."""

import math
import unicodedata
from dataclasses import dataclass

GENERIC_ESTIMATOR_VERSION = "unicode_script_heuristic_v1"


@dataclass(frozen=True, slots=True)
class TokenEstimate:
    estimated_tokens: int
    low_tokens: int
    high_tokens: int
    source: str
    method: str
    exact: bool = False


def estimate_text_tokens(text: str) -> TokenEstimate:
    """Return a coarse script-aware estimate, never labeled as an exact count.

    CJK code points, Latin/digit runs, and punctuation are counted separately;
    the interval communicates tokenizer variance, not a guaranteed error bound.
    """
    if not isinstance(text, str):
        raise TypeError("text to estimate must be a string")
    cjk = 0
    latin = 0
    punctuation = 0
    in_latin_run = False
    for char in text:
        category = unicodedata.category(char)
        codepoint = ord(char)
        is_cjk = (
            0x3400 <= codepoint <= 0x4DBF
            or 0x4E00 <= codepoint <= 0x9FFF
            or 0xF900 <= codepoint <= 0xFAFF
            or 0x20000 <= codepoint <= 0x3134F
        )
        if is_cjk:
            cjk += 1
            in_latin_run = False
        elif char.isascii() and (char.isalpha() or char.isdigit()):
            latin += 1
            in_latin_run = True
        elif category.startswith("M") and in_latin_run:
            latin += 1
        else:
            in_latin_run = False
            if category.startswith(("P", "S")):
                punctuation += 1
    estimated = cjk + math.ceil(latin / 4) + punctuation
    low = 0 if estimated == 0 else max(1, math.floor(estimated * 0.7))
    high = math.ceil(estimated * 1.35) if estimated else 0
    return TokenEstimate(
        estimated_tokens=estimated,
        low_tokens=low,
        high_tokens=high,
        source="generic_estimate",
        method=f"{GENERIC_ESTIMATOR_VERSION}_tokenizer_estimate; range is not a guarantee",
        exact=False,
    )
