"""Local API service for user-supplied tokenizer profile assets."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from aiperf.assets import AssetRecord, AssetStore
from aiperf.errors import AIperfError
from aiperf.tokenization.catalog import TokenizerCatalogError, TokenizerProfileCatalog
from aiperf.tokenization.profiles import TokenizerRegistry

from .execution import LocalJobError


class StrictProfileModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TokenizerAssetInput(StrictProfileModel):
    asset_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    size_bytes: Annotated[int, Field(ge=1, le=64 * 1024 * 1024)]
    safe_name: Annotated[str, Field(min_length=1, max_length=255)]


class TokenizerProfileInput(StrictProfileModel):
    profile_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")]
    aliases: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=256)]],
        Field(min_length=1, max_length=64),
    ]
    asset: TokenizerAssetInput
    revision: Annotated[str | None, Field(max_length=256)] = None
    tokenizer_format: Literal["tokenizers_json"] = "tokenizers_json"
    chat_template_scope: Literal["visible_text_only"] = "visible_text_only"


class TokenizerProfileService:
    def __init__(self, workspace):
        self.asset_store = AssetStore(workspace / "assets")
        self.catalog = TokenizerProfileCatalog(
            workspace / "tokenizers", self.asset_store
        )

    def list(self) -> dict:
        try:
            return {
                "items": [record.document() for record in self.catalog.list()],
                "runtime_available": TokenizerRegistry.runtime_available(),
            }
        except TokenizerCatalogError as error:
            raise LocalJobError(503, error.code, str(error)) from None

    def upsert(self, payload: TokenizerProfileInput) -> dict:
        metadata = payload.asset
        storage_ref = f"sha256/{metadata.sha256[:2]}/{metadata.sha256}"
        try:
            asset = AssetRecord(
                asset_id=metadata.asset_id,
                sha256=metadata.sha256,
                size_bytes=metadata.size_bytes,
                safe_name=metadata.safe_name,
                storage_ref=storage_ref,
            )
            record = self.catalog.upsert(
                profile_id=payload.profile_id,
                aliases=tuple(payload.aliases),
                asset=asset,
                revision=payload.revision,
                tokenizer_format=payload.tokenizer_format,
                chat_template_scope=payload.chat_template_scope,
            )
        except TokenizerCatalogError as error:
            status = 409 if error.conflict else 422
            raise LocalJobError(status, error.code, str(error)) from None
        except ValueError:
            raise LocalJobError(
                422, "INVALID_TOKENIZER_PROFILE", "Tokenizer Profile 或资源引用无效。"
            ) from None
        except AIperfError as error:
            raise LocalJobError(
                422, error.code, "Tokenizer 资源不存在或完整性校验失败。"
            ) from None
        return record.document()

    def delete(self, profile_id: str) -> None:
        try:
            self.catalog.delete(profile_id)
        except KeyError:
            raise LocalJobError(
                404, "TOKENIZER_PROFILE_NOT_FOUND", "没有找到该 Tokenizer Profile。"
            ) from None
        except TokenizerCatalogError as error:
            raise LocalJobError(503, error.code, str(error)) from None
