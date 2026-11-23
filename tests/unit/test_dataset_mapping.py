import tempfile
import unittest
from pathlib import Path

from aiperf.datasets import (
    DatasetFieldMapping,
    DatasetFormat,
    DatasetMapping,
    DatasetMappingError,
    UnmappedFieldPolicy,
    iter_dataset_cases,
    preview_dataset,
)


class DatasetMappingTests(unittest.TestCase):
    def test_json_mapping_uses_explicit_pointers_and_drops_unmapped_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            source.write_text(
                '{"case_id":"case-1","values":{"request":{"text":"hello"}},"ignored":"secret"}\n',
                encoding="utf-8",
            )
            mapping = DatasetMapping(
                source_format=DatasetFormat.JSONL,
                fields=(
                    DatasetFieldMapping("/case_id", "/case_id", required=True),
                    DatasetFieldMapping("/values/request/text", "/values/prompt", required=True),
                ),
                unmapped_policy=UnmappedFieldPolicy.IGNORE,
            )

            case = next(iter_dataset_cases(source, DatasetFormat.JSONL, mapping=mapping))

        self.assertEqual(case.case_id, "case-1")
        self.assertEqual(case.values, {"prompt": "hello"})
        self.assertIsNone(case.expected)

    def test_csv_mapping_uses_literal_header_names_and_preserves_cell_strings(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.csv"
            source.write_text("request/id,flag\n001,false\n", encoding="utf-8")
            mapping = DatasetMapping(
                source_format=DatasetFormat.CSV,
                fields=(
                    DatasetFieldMapping("/request~1id", "/case_id", required=True),
                    DatasetFieldMapping("/flag", "/values/flag", required=True),
                ),
            )

            case = next(iter_dataset_cases(source, DatasetFormat.CSV, mapping=mapping))

        self.assertEqual(case.case_id, "001")
        self.assertEqual(case.values, {"flag": "false"})

    def test_required_mapping_distinguishes_missing_from_explicit_null(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            source.write_text('{"value":null}\n{}\n', encoding="utf-8")
            mapping = DatasetMapping(
                source_format=DatasetFormat.JSONL,
                fields=(DatasetFieldMapping("/value", "/values/value", required=True),),
            )
            cases = iter_dataset_cases(source, DatasetFormat.JSONL, mapping=mapping)

            first = next(cases)
            self.assertIsNone(first.values["value"])
            with self.assertRaises(DatasetMappingError) as raised:
                next(cases)
            cases.close()

        self.assertEqual(raised.exception.details["row"], 2)
        self.assertEqual(raised.exception.details["field"], "/value")

    def test_mapping_rejects_duplicate_targets_and_invalid_json_pointers(self) -> None:
        with self.assertRaises(ValueError):
            DatasetMapping(
                source_format=DatasetFormat.JSONL,
                fields=(
                    DatasetFieldMapping("/one", "/values/value"),
                    DatasetFieldMapping("/two", "/values/value"),
                )
            )
        with self.assertRaises(ValueError):
            DatasetFieldMapping("/bad~2escape", "/values/value")

    def test_csv_mapping_rejects_nested_pointers_instead_of_parsing_cell_text(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.csv"
            source.write_text('payload\n"{""nested"":1}"\n', encoding="utf-8")
            mapping = DatasetMapping(
                source_format=DatasetFormat.CSV,
                fields=(DatasetFieldMapping("/payload/nested", "/values/value"),),
            )

            with self.assertRaises(ValueError):
                next(iter_dataset_cases(source, DatasetFormat.CSV, mapping=mapping))

    def test_mapping_rejects_unmapped_fields_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            source.write_text('{"wanted":"ok","unmapped":"secret"}\n', encoding="utf-8")
            mapping = DatasetMapping(
                source_format=DatasetFormat.JSONL,
                fields=(DatasetFieldMapping("/wanted", "/values/wanted"),),
            )

            with self.assertRaises(DatasetMappingError) as raised:
                next(iter_dataset_cases(source, DatasetFormat.JSONL, mapping=mapping))

        self.assertEqual(raised.exception.details["field"], "/unmapped")
        self.assertNotIn("secret", str(raised.exception.to_dict()))

    def test_optional_mapping_omits_missing_and_preserves_null(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            source.write_text('{}\n{"value":null}\n', encoding="utf-8")
            mapping = DatasetMapping(
                source_format=DatasetFormat.JSONL,
                fields=(DatasetFieldMapping("/value", "/values/value", required=False),),
            )

            cases = tuple(iter_dataset_cases(source, DatasetFormat.JSONL, mapping=mapping))

        self.assertNotIn("value", cases[0].values)
        self.assertIsNone(cases[1].values["value"])

    def test_array_pointers_require_ascii_canonical_indices(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.json"
            source.write_text('[{"items":["zero","one"]}]', encoding="utf-8")
            for index in ("01", "-1", "-", "١", "9" * 5000):
                with self.subTest(index=index[:10]):
                    mapping = DatasetMapping(
                        source_format=DatasetFormat.JSON,
                        fields=(DatasetFieldMapping(f"/items/{index}", "/values/item"),),
                        unmapped_policy=UnmappedFieldPolicy.IGNORE,
                    )
                    with self.assertRaises(DatasetMappingError):
                        tuple(iter_dataset_cases(source, DatasetFormat.JSON, mapping=mapping))

    def test_json_pointer_escapes_arrays_and_numeric_object_keys_preserve_types(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.json"
            source.write_text('[{"a/b":{"~key":[false,3]},"01":null}]', encoding="utf-8")
            mapping = DatasetMapping(
                source_format=DatasetFormat.JSON,
                fields=(
                    DatasetFieldMapping("/a~1b/~0key/0", "/values/flag"),
                    DatasetFieldMapping("/a~1b/~0key/1", "/expected"),
                    DatasetFieldMapping("/01", "/values/number.key"),
                ),
            )

            cases = tuple(iter_dataset_cases(source, DatasetFormat.JSON, mapping=mapping))

        self.assertIs(cases[0].values["flag"], False)
        self.assertIsNone(cases[0].values["number.key"])
        self.assertEqual(cases[0].expected, 3)

    def test_preview_reports_unmapped_leaf_paths_only_within_sample(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            source.write_text(
                '{"row":{"text":"hi","extra":1}}\n{"row":{"text":"bye"},"later":true}\n',
                encoding="utf-8",
            )
            mapping = DatasetMapping(
                source_format=DatasetFormat.JSONL,
                fields=(DatasetFieldMapping("/row/text", "/values/prompt"),),
                unmapped_policy=UnmappedFieldPolicy.IGNORE,
            )

            preview = preview_dataset(source, DatasetFormat.JSONL, sample_limit=1, mapping=mapping)

        self.assertEqual(preview.unmapped_fields, ("/row/extra",))
        self.assertEqual(preview.fields[0].path, "row")
        self.assertEqual(preview.sampled_cases[0].values, {"prompt": "hi"})
        self.assertTrue(preview.has_more)

    def test_mapped_case_id_rejects_null_blank_and_non_string_instead_of_generating(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            mapping = DatasetMapping(
                source_format=DatasetFormat.JSONL,
                fields=(DatasetFieldMapping("/identifier", "/case_id"),),
            )
            for value in ("null", '""', '"  "', "123", "true"):
                with self.subTest(value=value):
                    source.write_text('{"identifier":' + value + '}\n', encoding="utf-8")
                    with self.assertRaises(DatasetMappingError):
                        tuple(iter_dataset_cases(source, DatasetFormat.JSONL, mapping=mapping))

    def test_mapping_format_must_match_even_with_empty_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.json"
            source.write_text("[]", encoding="utf-8")
            mapping = DatasetMapping(
                source_format=DatasetFormat.JSONL,
                fields=(DatasetFieldMapping("/text", "/values/text"),),
            )

            with self.assertRaises(ValueError):
                tuple(iter_dataset_cases(source, DatasetFormat.JSON, mapping=mapping))


if __name__ == "__main__":
    unittest.main()
