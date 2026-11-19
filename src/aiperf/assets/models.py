"""Asset metadata value models."""

from dataclasses import dataclass
import re
import unicodedata


_SHA256_PATTERN = re.compile(r"^[a-f0-9]{64}$")


@dataclass(frozen=True, slots=True)
class AssetRecord:
    """Metadata for one immutable content-addressed object."""

    asset_id: str
    sha256: str
    size_bytes: int
    safe_name: str
    storage_ref: str

    def __post_init__(self) -> None:
        if not isinstance(self.asset_id, str) or not _SHA256_PATTERN.fullmatch(self.asset_id):
            raise ValueError("asset_id must be a lowercase SHA-256 digest")
        if not isinstance(self.sha256, str) or not _SHA256_PATTERN.fullmatch(self.sha256):
            raise ValueError("sha256 must be a lowercase SHA-256 digest")
        if self.asset_id != self.sha256:
            raise ValueError("asset_id must match sha256")
        if isinstance(self.size_bytes, bool) or not isinstance(self.size_bytes, int) or self.size_bytes < 0:
            raise ValueError("size_bytes must be a nonnegative integer")
        if not isinstance(self.safe_name, str) or not self.safe_name or self.safe_name in {".", ".."}:
            raise ValueError("safe_name must be a nonempty file name")
        if any(char in self.safe_name for char in '<>:"/\\|?*') or any(
            unicodedata.category(char)[0] == "C" for char in self.safe_name
        ):
            raise ValueError("safe_name must not contain path separators or line breaks")
        expected_ref = f"sha256/{self.sha256[:2]}/{self.sha256}"
        if self.storage_ref != expected_ref:
            raise ValueError("storage_ref does not match the content hash")
