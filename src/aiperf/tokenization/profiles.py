"""Safe registry for local serialized Hugging Face tokenizer JSON assets."""

from dataclasses import dataclass
import hashlib
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import unicodedata

from aiperf.tokenization.estimators import estimate_text_tokens

_SHA256 = re.compile(r"^[a-f0-9]{64}$")


@dataclass(frozen=True, slots=True)
class ModelProfile:
    profile_id: str
    aliases: tuple[str, ...]
    tokenizer_path: str
    tokenizer_sha256: str
    revision: str | None = None
    chat_template_scope: str = "visible_text_only"
    tokenizer_format: str = "tokenizers_json"

    def __post_init__(self) -> None:
        if not isinstance(self.profile_id, str) or not self.profile_id.strip():
            raise ValueError("profile_id must be a nonempty string")
        if (
            not isinstance(self.aliases, tuple)
            or not self.aliases
            or any(
                not isinstance(alias, str) or not alias.strip()
                for alias in self.aliases
            )
        ):
            raise ValueError("aliases must be a nonempty tuple of model identifiers")
        if not isinstance(self.tokenizer_path, str) or not self.tokenizer_path:
            raise ValueError("tokenizer_path must be a relative path")
        posix = PurePosixPath(self.tokenizer_path.replace("\\", "/"))
        windows = PureWindowsPath(self.tokenizer_path)
        if (
            posix.is_absolute()
            or windows.is_absolute()
            or windows.drive
            or windows.root
            or ".." in posix.parts
            or ".." in windows.parts
        ):
            raise ValueError("tokenizer_path must remain beneath the resource root")
        if not _SHA256.fullmatch(self.tokenizer_sha256):
            raise ValueError("tokenizer_sha256 must be lowercase SHA-256")
        if self.tokenizer_format != "tokenizers_json":
            raise ValueError("unsupported tokenizer format")
        if self.chat_template_scope not in {"visible_text_only", "rendered_prompt"}:
            raise ValueError("unsupported chat template counting scope")


@dataclass(frozen=True, slots=True)
class TokenCount:
    token_count: int
    source: str
    profile_id: str | None
    resource_sha256: str | None
    revision: str | None
    exact: bool
    low_tokens: int | None = None
    high_tokens: int | None = None
    method: str = "tokenizer"


class TokenizerRegistry:
    def __init__(self, resource_root: Path, profiles: tuple[ModelProfile, ...] = ()):
        if not isinstance(resource_root, Path) or not resource_root.is_absolute():
            raise ValueError("tokenizer resource root must be an absolute Path")
        if not isinstance(profiles, tuple) or any(
            not isinstance(profile, ModelProfile) for profile in profiles
        ):
            raise TypeError("profiles must be a tuple of ModelProfile values")
        aliases = {}
        for profile in profiles:
            for alias in profile.aliases:
                normalized = self._normalize(alias)
                if normalized in aliases:
                    raise ValueError("model tokenizer aliases must be unique")
                aliases[normalized] = profile
        self.resource_root = resource_root
        self._profiles = aliases
        self._loaded = {}

    def verify_resources(self) -> tuple[str, ...]:
        """Verify every configured tokenizer asset before a run sends requests."""
        verified = []
        for profile in set(self._profiles.values()):
            self._resource_path(profile)
            verified.append(profile.profile_id)
        return tuple(sorted(verified))

    def count(self, model_id: str | None, text: str) -> TokenCount:
        if not isinstance(text, str):
            raise TypeError("text to tokenize must be a string")
        profile = self._profiles.get(self._normalize(model_id)) if model_id else None
        if profile is None:
            estimate = estimate_text_tokens(text)
            return TokenCount(
                estimate.estimated_tokens,
                estimate.source,
                None,
                None,
                None,
                False,
                estimate.low_tokens,
                estimate.high_tokens,
                estimate.method,
            )
        try:
            tokenizer = self._load(profile)
        except ImportError:
            estimate = estimate_text_tokens(text)
            return TokenCount(
                estimate.estimated_tokens,
                estimate.source,
                profile.profile_id,
                profile.tokenizer_sha256,
                profile.revision,
                False,
                estimate.low_tokens,
                estimate.high_tokens,
                "tokenizers_extra_unavailable; " + estimate.method,
            )
        encoded = tokenizer.encode(text, add_special_tokens=False)
        return TokenCount(
            token_count=len(encoded.ids),
            source="local_tokenizer",
            profile_id=profile.profile_id,
            resource_sha256=profile.tokenizer_sha256,
            revision=profile.revision,
            exact=True,
            method="tokenizers_json; no added special tokens; "
            + profile.chat_template_scope,
        )

    def _load(self, profile: ModelProfile):
        cached = self._loaded.get(profile.profile_id)
        if cached is not None:
            return cached
        path, actual_hash = self._resource_path(profile)
        if actual_hash != profile.tokenizer_sha256:
            raise ValueError("tokenizer resource integrity check failed")
        try:
            from tokenizers import Tokenizer
        except ImportError:
            raise
        tokenizer = Tokenizer.from_file(str(path))
        self._loaded[profile.profile_id] = tokenizer
        return tokenizer

    def _resource_path(self, profile: ModelProfile) -> tuple[Path, str]:
        root = self.resource_root.resolve(strict=True)
        path = root.joinpath(
            *PurePosixPath(profile.tokenizer_path.replace("\\", "/")).parts
        )
        if path.is_symlink() or path.resolve(strict=True) != path or not path.is_file():
            raise ValueError("tokenizer resource path is invalid")
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > 64 * 1024 * 1024:
                    raise ValueError("tokenizer resource exceeds 64 MiB")
                digest.update(chunk)
        if digest.hexdigest() != profile.tokenizer_sha256:
            raise ValueError("tokenizer resource integrity check failed")
        return path, digest.hexdigest()

    @staticmethod
    def _normalize(value: str | None) -> str:
        if value is None:
            return ""
        return "".join(
            char
            for char in unicodedata.normalize("NFKC", value).casefold()
            if char.isalnum() or char in "._-"
        )
