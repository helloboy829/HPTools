"""Workspace-local registry for hash-pinned offline tokenizer profiles."""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import RLock

from aiperf.assets import AssetRecord, AssetStore, AssetStoreError
from aiperf.tokenization.profiles import ModelProfile, TokenizerRegistry

_CATALOG_FORMAT = "aiperf-tokenizer-profiles/1"
_PROFILE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_MAX_CATALOG_BYTES = 1024 * 1024
_MAX_PROFILES = 256
_MAX_ALIASES = 64
_MAX_ASSET_BYTES = 64 * 1024 * 1024


class TokenizerCatalogError(ValueError):
    """Safe, stable error raised by the local tokenizer profile catalog."""

    def __init__(self, code: str, message: str, *, conflict: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.conflict = conflict


@dataclass(frozen=True, slots=True)
class TokenizerProfileRecord:
    model: ModelProfile
    asset: AssetRecord

    def document(self) -> dict:
        return {
            "profile_id": self.model.profile_id,
            "aliases": list(self.model.aliases),
            "asset": {
                "asset_id": self.asset.asset_id,
                "sha256": self.asset.sha256,
                "size_bytes": self.asset.size_bytes,
                "safe_name": self.asset.safe_name,
            },
            "revision": self.model.revision,
            "tokenizer_format": self.model.tokenizer_format,
            "chat_template_scope": self.model.chat_template_scope,
        }


class TokenizerProfileCatalog:
    """Atomically persist profile metadata; assets remain in AssetStore."""

    def __init__(self, root: Path, asset_store: AssetStore) -> None:
        if not isinstance(root, Path) or not root.is_absolute():
            raise ValueError("tokenizer profile root must be an absolute Path")
        if not isinstance(asset_store, AssetStore):
            raise TypeError("asset_store must be an AssetStore")
        self.root = root
        self.asset_store = asset_store
        self.path = root / "profiles.json"
        self._lock = RLock()

    def list(self) -> tuple[TokenizerProfileRecord, ...]:
        with self._lock:
            return tuple(self._read())

    def upsert(
        self,
        *,
        profile_id: str,
        aliases: tuple[str, ...],
        asset: AssetRecord,
        revision: str | None,
        chat_template_scope: str,
        tokenizer_format: str = "tokenizers_json",
    ) -> TokenizerProfileRecord:
        if not isinstance(profile_id, str) or not _PROFILE_ID.fullmatch(profile_id):
            raise TokenizerCatalogError(
                "INVALID_PROFILE_ID", "模型 Profile ID 格式无效。"
            )
        if not isinstance(aliases, tuple) or not 1 <= len(aliases) <= _MAX_ALIASES:
            raise TokenizerCatalogError("INVALID_ALIASES", "模型别名数量须在 1..64。")
        if any(
            not isinstance(alias, str) or not alias.strip() or len(alias) > 256
            for alias in aliases
        ):
            raise TokenizerCatalogError(
                "INVALID_ALIASES", "模型别名不能为空且最多 256 字符。"
            )
        if len(aliases) != len(set(aliases)):
            raise TokenizerCatalogError(
                "INVALID_ALIASES", "同一 Profile 内不能有重复别名。"
            )
        if not isinstance(asset, AssetRecord):
            raise TypeError("asset must be an AssetRecord")
        if not 1 <= asset.size_bytes <= _MAX_ASSET_BYTES:
            raise TokenizerCatalogError(
                "INVALID_TOKENIZER_ASSET", "Tokenizer 文件须为 1..64 MiB。"
            )
        if Path(asset.safe_name).suffix.casefold() != ".json":
            raise TokenizerCatalogError(
                "INVALID_TOKENIZER_ASSET", "仅支持离线 tokenizers JSON 资源。"
            )
        try:
            with self.asset_store.open(asset, verify_integrity=False) as source:
                document = json.load(source, object_pairs_hook=_unique_object)
        except AssetStoreError:
            raise TokenizerCatalogError(
                "INVALID_TOKENIZER_ASSET", "Tokenizer 资源完整性校验失败。"
            ) from None
        except (
            OSError,
            UnicodeError,
            json.JSONDecodeError,
            ValueError,
            RecursionError,
        ):
            raise TokenizerCatalogError(
                "INVALID_TOKENIZER_ASSET", "Tokenizer 资源不是有效的 UTF-8 JSON。"
            ) from None
        if not isinstance(document, dict) or not isinstance(
            document.get("model"), dict
        ):
            raise TokenizerCatalogError(
                "INVALID_TOKENIZER_ASSET", "Tokenizer JSON 缺少 model 配置。"
            )
        if not isinstance(document, dict) or not isinstance(
            document.get("model"), dict
        ):
            raise TokenizerCatalogError(
                "INVALID_TOKENIZER_ASSET", "Tokenizer JSON 缺少 model 配置。"
            )
        try:
            self.asset_store.verify(asset)
        except AssetStoreError:
            raise TokenizerCatalogError(
                "INVALID_TOKENIZER_ASSET", "Tokenizer 资源完整性校验失败。"
            ) from None
        try:
            model = ModelProfile(
                profile_id=profile_id,
                aliases=aliases,
                tokenizer_path=asset.storage_ref,
                tokenizer_sha256=asset.sha256,
                tokenizer_size_bytes=asset.size_bytes,
                revision=revision,
                chat_template_scope=chat_template_scope,
                tokenizer_format=tokenizer_format,
            )
        except (TypeError, ValueError):
            raise TokenizerCatalogError(
                "INVALID_TOKENIZER_PROFILE", "Tokenizer Profile 配置无效。"
            ) from None
        try:
            TokenizerRegistry(
                self.asset_store.root.absolute(), (model,)
            ).verify_resources()
        except ImportError:
            # The optional tokenizer engine is unavailable; runtime use is estimated.
            pass
        except (TypeError, ValueError, OSError):
            raise TokenizerCatalogError(
                "INVALID_TOKENIZER_ASSET", "Tokenizer JSON is invalid or unsupported."
            ) from None
        record = TokenizerProfileRecord(model=model, asset=asset)
        with self._lock:
            records = [
                item for item in self._read() if item.model.profile_id != profile_id
            ]
            records.append(record)
            if len(records) > _MAX_PROFILES:
                raise TokenizerCatalogError(
                    "PROFILE_LIMIT", "工作区最多注册 256 个 Tokenizer Profile。"
                )
            try:
                TokenizerRegistry(
                    self.asset_store.root.absolute(),
                    tuple(item.model for item in records),
                )
            except (TypeError, ValueError):
                raise TokenizerCatalogError(
                    "TOKENIZER_ALIAS_CONFLICT",
                    "模型别名与已有 Profile 冲突。",
                    conflict=True,
                ) from None
            self._write(records)
        return record

    def delete(self, profile_id: str) -> None:
        with self._lock:
            records = self._read()
            remaining = [
                item for item in records if item.model.profile_id != profile_id
            ]
            if len(remaining) == len(records):
                raise KeyError(profile_id)
            self._write(remaining)
        # Content-addressed assets are shared and deliberately not deleted here.

    def registry(
        self, *, model_ids: tuple[str | None, ...] | None = None
    ) -> TokenizerRegistry:
        records = self.list()
        registry = TokenizerRegistry(
            self.asset_store.root.absolute(), tuple(item.model for item in records)
        )
        if model_ids is None:
            return registry
        selected = {
            profile_id
            for model_id in model_ids
            if (profile_id := registry.profile_id_for(model_id)) is not None
        }
        return TokenizerRegistry(
            self.asset_store.root.absolute(),
            tuple(item.model for item in records if item.model.profile_id in selected),
        )

    def _read(self) -> list[TokenizerProfileRecord]:
        root = self._ensure_root(create=False)
        if root is None:
            return []
        if self.path.is_symlink():
            raise TokenizerCatalogError(
                "CATALOG_PATH_INVALID", "Tokenizer 注册表路径无效。"
            )
        try:
            resolved = self.path.resolve(strict=True)
            if resolved != self.path or not resolved.is_file():
                raise TokenizerCatalogError(
                    "CATALOG_PATH_INVALID", "Tokenizer 注册表路径无效。"
                )
            if resolved.stat().st_size > _MAX_CATALOG_BYTES:
                raise TokenizerCatalogError(
                    "CATALOG_TOO_LARGE", "Tokenizer 注册表超出 1 MiB 上限。"
                )
            data = json.loads(
                resolved.read_text(encoding="utf-8"), object_pairs_hook=_unique_object
            )
        except FileNotFoundError:
            return []
        except TokenizerCatalogError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            raise TokenizerCatalogError(
                "CATALOG_INVALID", "Tokenizer 注册表无效或损坏。"
            ) from None
        if (
            not isinstance(data, dict)
            or set(data) != {"format", "profiles"}
            or data["format"] != _CATALOG_FORMAT
            or not isinstance(data["profiles"], list)
            or len(data["profiles"]) > _MAX_PROFILES
        ):
            raise TokenizerCatalogError(
                "CATALOG_INVALID", "Tokenizer 注册表格式不受支持。"
            )
        records = []
        for item in data["profiles"]:
            if not isinstance(item, dict) or set(item) != {
                "profile_id",
                "aliases",
                "asset",
                "revision",
                "tokenizer_format",
                "chat_template_scope",
            }:
                raise TokenizerCatalogError(
                    "CATALOG_INVALID", "Tokenizer Profile 项格式无效。"
                )
            if (
                not isinstance(item["aliases"], list)
                or not 1 <= len(item["aliases"]) <= _MAX_ALIASES
                or any(
                    not isinstance(alias, str) or not alias.strip() or len(alias) > 256
                    for alias in item["aliases"]
                )
            ):
                raise TokenizerCatalogError(
                    "CATALOG_INVALID", "Tokenizer Profile aliases are invalid."
                )
            asset_data = item["asset"]
            if not isinstance(asset_data, dict) or set(asset_data) != {
                "asset_id",
                "sha256",
                "size_bytes",
                "safe_name",
                "storage_ref",
            }:
                raise TokenizerCatalogError(
                    "CATALOG_INVALID", "Tokenizer 资源引用无效。"
                )
            try:
                asset = AssetRecord(**asset_data)
                model = ModelProfile(
                    profile_id=item["profile_id"],
                    aliases=tuple(item["aliases"]),
                    tokenizer_path=asset.storage_ref,
                    tokenizer_sha256=asset.sha256,
                    tokenizer_size_bytes=asset.size_bytes,
                    revision=item["revision"],
                    chat_template_scope=item["chat_template_scope"],
                    tokenizer_format=item["tokenizer_format"],
                )
            except (TypeError, ValueError):
                raise TokenizerCatalogError(
                    "CATALOG_INVALID", "Tokenizer Profile 项无效。"
                ) from None
            records.append(TokenizerProfileRecord(model=model, asset=asset))
        try:
            TokenizerRegistry(
                self.asset_store.root.absolute(),
                tuple(record.model for record in records),
            )
        except (TypeError, ValueError):
            raise TokenizerCatalogError(
                "TOKENIZER_ALIAS_CONFLICT", "Tokenizer 注册表别名冲突。"
            ) from None
        return records

    def _write(self, records: list[TokenizerProfileRecord]) -> None:
        root = self._ensure_root(create=True)
        payload = {
            "format": _CATALOG_FORMAT,
            "profiles": [
                {
                    "profile_id": record.model.profile_id,
                    "aliases": list(record.model.aliases),
                    "asset": asdict(record.asset),
                    "revision": record.model.revision,
                    "tokenizer_format": record.model.tokenizer_format,
                    "chat_template_scope": record.model.chat_template_scope,
                }
                for record in records
            ],
        }
        try:
            encoded = json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeError):
            raise TokenizerCatalogError(
                "CATALOG_INVALID", "Tokenizer 注册表无法编码。"
            ) from None
        if len(encoded) > _MAX_CATALOG_BYTES:
            raise TokenizerCatalogError(
                "CATALOG_TOO_LARGE", "Tokenizer 注册表超出 1 MiB 上限。"
            )
        descriptor, temp_name = tempfile.mkstemp(
            prefix="profiles-", suffix=".tmp", dir=root
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(descriptor, "wb") as target:
                target.write(encoded)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temp_path, self.path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise

    def _ensure_root(self, *, create: bool) -> Path | None:
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
        if not self.root.exists():
            return None
        resolved = self.root.resolve(strict=True)
        if self.root.is_symlink() or resolved != self.root or not resolved.is_dir():
            raise TokenizerCatalogError(
                "CATALOG_PATH_INVALID", "Tokenizer 注册表目录无效。"
            )
        return resolved


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result
