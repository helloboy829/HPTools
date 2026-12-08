"""Safe registry for local serialized Hugging Face tokenizer JSON assets."""

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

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
    tokenizer_size_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.revision is not None and (
            not isinstance(self.revision, str)
            or not self.revision.strip()
            or len(self.revision) > 256
        ):
            raise ValueError("revision must be a nonempty string up to 256 characters")
        if self.tokenizer_size_bytes is not None and (
            type(self.tokenizer_size_bytes) is not int
            or not 1 <= self.tokenizer_size_bytes <= 64 * 1024 * 1024
        ):
            raise ValueError("tokenizer_size_bytes must be between 1 and 64 MiB")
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
        if len(self.aliases) > 64 or any(len(alias) > 256 for alias in self.aliases):
            raise ValueError("aliases must not exceed the profile limits")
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
        if self.chat_template_scope != "visible_text_only":
            raise ValueError("only visible output text counting is currently supported")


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
        profile_ids = [profile.profile_id for profile in profiles]
        if len(profile_ids) != len(set(profile_ids)):
            raise ValueError("tokenizer profile IDs must be unique")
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
        self._verified_paths: dict[str, Path] = {}
        self._runtime_unavailable_profiles: set[str] = set()

    def verify_resources(self) -> tuple[str, ...]:
        """Verify hashes and, when installed, parse assets before requests."""
        verified = []
        profiles = sorted(
            set(self._profiles.values()), key=lambda item: item.profile_id
        )
        for profile in profiles:
            try:
                self._load(profile)
            except ImportError:
                self._runtime_unavailable_profiles.add(profile.profile_id)
            # Resource hash/size already passed; count() will use a labeled estimate.
            verified.append(profile.profile_id)
        return tuple(verified)

    def snapshot(self) -> list[dict]:
        """Return stable, non-path metadata suitable for Run snapshots."""
        profiles = sorted(
            set(self._profiles.values()), key=lambda item: item.profile_id
        )
        return [
            {
                "profile_id": profile.profile_id,
                "aliases": list(profile.aliases),
                "resource_sha256": profile.tokenizer_sha256,
                "resource_size_bytes": profile.tokenizer_size_bytes,
                "revision": profile.revision,
                "tokenizer_format": profile.tokenizer_format,
                "chat_template_scope": profile.chat_template_scope,
                "method": "tokenizers_json; output_text_only; no added special tokens",
            }
            for profile in profiles
        ]

    @staticmethod
    def runtime_available() -> bool:
        try:
            from tokenizers import Tokenizer  # noqa: F401
        except ImportError:
            return False
        return True

    def profile_id_for(self, model_id: str | None) -> str | None:
        """Return the selected local profile ID without loading its asset."""
        profile = self._profiles.get(self._normalize(model_id)) if model_id else None
        return profile.profile_id if profile is not None else None

    def count(self, model_id: str | None, text: str) -> TokenCount:
        if not isinstance(text, str):
            raise TypeError("text to tokenize must be a string")
        profile = self._profiles.get(self._normalize(model_id)) if model_id else None
        if profile is None:
            return self._estimate(text, profile=None)
        if profile.profile_id in self._runtime_unavailable_profiles:
            return self._estimate(text, profile=profile, runtime_missing=True)
        try:
            tokenizer = self._load(profile)
        except ImportError:
            self._runtime_unavailable_profiles.add(profile.profile_id)
            return self._estimate(text, profile=profile, runtime_missing=True)
        encoded = tokenizer.encode(text, add_special_tokens=False)
        return TokenCount(
            token_count=len(encoded.ids),
            source="local_tokenizer",
            profile_id=profile.profile_id,
            resource_sha256=profile.tokenizer_sha256,
            revision=profile.revision,
            exact=True,
            method="tokenizers_json; output_text_only; no added special tokens",
        )

    @staticmethod
    def _estimate(
        text: str, *, profile: ModelProfile | None, runtime_missing: bool = False
    ) -> TokenCount:
        estimate = estimate_text_tokens(text)
        return TokenCount(
            estimate.estimated_tokens,
            estimate.source,
            profile.profile_id if profile else None,
            profile.tokenizer_sha256 if profile else None,
            profile.revision if profile else None,
            False,
            estimate.low_tokens,
            estimate.high_tokens,
            ("tokenizers_extra_unavailable; " if runtime_missing else "")
            + "output_text_only; "
            + estimate.method,
        )

    def _verified_path(self, profile: ModelProfile) -> Path:
        cached = self._verified_paths.get(profile.profile_id)
        if cached is not None:
            return cached
        path, actual_hash = self._resource_path(profile)
        if actual_hash != profile.tokenizer_sha256:
            raise ValueError("tokenizer resource integrity check failed")
        self._verified_paths[profile.profile_id] = path
        return path

    def _load(self, profile: ModelProfile):
        cached = self._loaded.get(profile.profile_id)
        if cached is not None:
            return cached
        path = self._verified_path(profile)
        from tokenizers import Tokenizer

        try:
            tokenizer = Tokenizer.from_file(str(path))
        except Exception:  # noqa: BLE001 - native parser exception types vary
            raise ValueError("tokenizer resource is invalid or unsupported") from None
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
        if (
            profile.tokenizer_size_bytes is not None
            and size != profile.tokenizer_size_bytes
        ):
            raise ValueError("tokenizer resource size does not match its profile")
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
