"""Safe metadata and bounded previews for editable workspace datasets."""

from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from aiperf.datasets import DatasetCatalog, DatasetFormat, preview_dataset
from aiperf.security.redaction import redact_fields


class DatasetService:
    def __init__(self, workspace: Path) -> None:
        self.catalog = DatasetCatalog(workspace.resolve() / "datasets")

    @staticmethod
    def document(record) -> dict:
        data = asdict(record)
        data["source_format"] = record.source_format.value
        data["revisions"] = [
            {**asdict(item), "source_format": item.source_format.value}
            for item in record.revisions
        ]
        return data

    def list(self) -> list[dict]:
        return [self.document(record) for record in self.catalog.list()]

    def get(self, dataset_id: str) -> dict:
        return self.document(self.catalog.get(dataset_id))

    def create_from_path(
        self, name: str, source_format: str, source_path: Path
    ) -> dict:
        return self.document(
            self.catalog.create_from_path(
                name, DatasetFormat(source_format), source_path
            )
        )

    def update_from_path(
        self,
        dataset_id: str,
        source_format: str,
        source_path: Path,
        *,
        save_revision: bool,
        name: str | None = None,
    ) -> dict:
        return self.document(
            self.catalog.update_from_path(
                dataset_id,
                DatasetFormat(source_format),
                source_path,
                save_revision=save_revision,
                name=name,
            )
        )

    def preview_saved(self, dataset_id: str, revision_id: str | None = None) -> dict:
        record = self.catalog.get(dataset_id)
        source_format = record.source_format
        if revision_id is not None:
            revision = next(
                (item for item in record.revisions if item.revision_id == revision_id),
                None,
            )
            if revision is None:
                raise KeyError("dataset revision is unavailable")
            source_format = revision.source_format
        source = self.catalog.read_source(dataset_id, revision_id=revision_id)
        with TemporaryDirectory(prefix="aiperf-dataset-preview-") as temporary:
            path = Path(temporary).resolve() / ("source." + source_format.value)
            path.write_bytes(source)
            return self.preview_path(source_format.value, path)

    def source(self, dataset_id: str, revision_id: str | None = None) -> bytes:
        return self.catalog.read_source(dataset_id, revision_id=revision_id)

    def preview_path(self, source_format: str, path: Path) -> dict:
        format_value = DatasetFormat(source_format)
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise ValueError("dataset preview source is invalid")
        root = path.parent.resolve(strict=True)
        if path.resolve(strict=True) != path:
            raise ValueError("dataset preview source is invalid")
        preview = preview_dataset(path, format_value, sample_limit=5, dataset_root=root)
        value_fields = []
        seen_pointers = set()

        def visit(value, pointer, depth=0):
            if depth > 16 or len(value_fields) >= 256:
                return
            if isinstance(value, dict):
                for key, item in value.items():
                    escaped = str(key).replace("~", "~0").replace("/", "~1")
                    visit(item, pointer + "/" + escaped, depth + 1)
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    visit(item, pointer + "/" + str(index), depth + 1)
            elif pointer and pointer not in seen_pointers:
                seen_pointers.add(pointer)
                value_fields.append(
                    {"pointer": pointer, "label": pointer.rsplit("/", 1)[-1]}
                )

        for case in preview.sampled_cases:
            visit(case.values, "/values")
        return {
            "source_format": preview.source_format.value,
            "sample_count": len(preview.sampled_cases),
            "has_more": preview.has_more,
            "fields": [asdict(item) for item in preview.fields],
            "value_fields": value_fields,
            "samples": [
                {
                    "case_id": case.case_id,
                    "ordinal": case.ordinal,
                    "values": redact_fields(case.values),
                }
                for case in preview.sampled_cases
            ],
        }
