import json
import tempfile
import unittest
from pathlib import Path

from aiperf.datasets import (
    DatasetFieldObservation,
    DatasetFormat,
    DatasetImportError,
    DatasetPreview,
    DatasetReaderOptions,
    preview_dataset,
)


class DatasetPreviewTests(unittest.TestCase):
    def test_preview_returns_bounded_samples_and_observed_top_level_types(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            source.write_text(
                '{"case_id":"one","values":{"count":1},"expected":null}\n'
                '{"case_id":"two","values":{"count":false},"expected":{"ok":true}}\n'
                '{"case_id":"three","values":{"count":"3"},"expected":[1]}\n',
                encoding="utf-8",
            )

            preview = preview_dataset(source, DatasetFormat.JSONL, sample_limit=2)

        self.assertEqual(len(preview.sampled_cases), 2)
        self.assertEqual([case.case_id for case in preview.sampled_cases], ["one", "two"])
        self.assertTrue(preview.has_more)
        self.assertEqual(preview.sample_limit, 2)
        self.assertEqual(preview.source_format, DatasetFormat.JSONL)
        self.assertEqual(preview.total_count, None)
        self.assertEqual(preview.source_sha256, None)
        observations = {field.path: field for field in preview.fields}
        self.assertEqual(observations["values"].observed_types, ("object",))
        self.assertEqual(observations["values"].present_count, 2)
        self.assertEqual(observations["expected"].observed_types, ("null", "object"))
        self.assertEqual(observations["expected"].null_count, 1)

    def test_preview_distinguishes_exact_sample_from_more_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.csv"
            source.write_text("id,score\na,1\nb,2\n", encoding="utf-8")

            preview = preview_dataset(source, DatasetFormat.CSV, sample_limit=2)

        self.assertFalse(preview.has_more)
        self.assertEqual(len(preview.sampled_cases), 2)
        observations = {field.path: field for field in preview.fields}
        self.assertEqual(observations["id"].observed_types, ("string",))
        self.assertEqual(observations["score"].observed_types, ("string",))

    def test_preview_reports_source_field_types_without_auto_decoding_csv(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.csv"
            source.write_text('case_id,payload,expected\na,"{""x"":1}",false\n', encoding="utf-8")

            preview = preview_dataset(source, DatasetFormat.CSV, sample_limit=1)

        observations = {field.path: field for field in preview.fields}
        self.assertEqual(observations["payload"].observed_types, ("string",))
        self.assertEqual(observations["expected"].observed_types, ("string",))

    def test_preview_records_json_source_null_type_even_when_case_id_is_generated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.json"
            source.write_text('[{"case_id":null,"expected":null}]', encoding="utf-8")

            preview = preview_dataset(source, DatasetFormat.JSON, sample_limit=1)

        observations = {field.path: field for field in preview.fields}
        self.assertEqual(observations["case_id"].observed_types, ("null",))
        self.assertEqual(observations["case_id"].null_count, 1)
        self.assertEqual(preview.sampled_cases[0].case_id, "row-000001")

    def test_preview_distinguishes_missing_fields_from_explicit_nulls(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            source.write_text('{"present":1,"nullable":null}\n{"present":null}\n', encoding="utf-8")

            preview = preview_dataset(source, DatasetFormat.JSONL, sample_limit=2)

        observations = {field.path: field for field in preview.fields}
        self.assertEqual(observations["present"].present_count, 2)
        self.assertEqual(observations["present"].observed_types, ("number", "null"))
        self.assertEqual(observations["present"].null_count, 1)
        self.assertEqual(observations["nullable"].present_count, 1)
        self.assertEqual(observations["nullable"].observed_types, ("null",))

    def test_preview_closes_source_file_after_lookahead(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            source.write_text('{"case_id":"one"}\n{"case_id":"two"}\n', encoding="utf-8")

            preview = preview_dataset(source, DatasetFormat.JSONL, sample_limit=1)
            renamed = source.with_name("renamed.jsonl")
            source.rename(renamed)
            self.assertTrue(renamed.exists())

        self.assertTrue(preview.has_more)

    def test_preview_propagates_safe_diagnostics_from_sample_and_lookahead(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            source.write_text('{"case_id":"ok"}\nmalformed-secret\n', encoding="utf-8")

            with self.assertRaises(DatasetImportError) as raised:
                preview_dataset(source, DatasetFormat.JSONL, sample_limit=1)

        self.assertEqual(raised.exception.details["row"], 2)
        self.assertNotIn("malformed-secret", str(raised.exception.to_dict()))

    def test_preview_requires_a_positive_explicit_sample_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.jsonl"
            source.write_text('{"values":{}}\n', encoding="utf-8")

            for limit in (0, -1, True, 1.5):
                with self.subTest(limit=limit):
                    with self.assertRaises((TypeError, ValueError)):
                        preview_dataset(source, DatasetFormat.JSONL, sample_limit=limit)

    def test_preview_empty_dataset_returns_header_fields_with_no_total_claim(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.csv"
            source.write_text("case_id,prompt,expected\n", encoding="utf-8")

            preview = preview_dataset(source, DatasetFormat.CSV, sample_limit=3)

        self.assertEqual(preview.sampled_cases, ())
        self.assertFalse(preview.has_more)
        self.assertIsNone(preview.total_count)
        self.assertEqual(tuple(field.path for field in preview.fields), ("case_id", "prompt", "expected"))
        self.assertTrue(all(field.present_count == 0 for field in preview.fields))

    def test_preview_honors_explicit_blank_row_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.csv"
            source.write_text("prompt\nhello\n\nworld\n", encoding="utf-8")

            preview = preview_dataset(
                source,
                DatasetFormat.CSV,
                sample_limit=2,
                options=DatasetReaderOptions(skip_blank_rows=True),
            )

        self.assertEqual([case.values["prompt"] for case in preview.sampled_cases], ["hello", "world"])
        self.assertFalse(preview.has_more)

    def test_preview_accepts_empty_json_property_names_as_literal_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "cases.json"
            source.write_text('[{"":"kept"}]', encoding="utf-8")

            preview = preview_dataset(source, DatasetFormat.JSON, sample_limit=1)

        self.assertEqual(preview.fields[0].path, "")
        self.assertEqual(preview.sampled_cases[0].values[""], "kept")

    def test_preview_model_rejects_invalid_member_types(self) -> None:
        with self.assertRaises((ValueError, TypeError)):
            DatasetPreview(DatasetFormat.JSON, 1, ("not-a-case",), False, ())
        with self.assertRaises((ValueError, TypeError)):
            DatasetPreview(DatasetFormat.JSON, 1, (), False, ("not-an-observation",))

    def test_preview_model_rejects_has_more_without_full_sample(self) -> None:
        with self.assertRaises(ValueError):
            DatasetPreview(DatasetFormat.JSON, 1, (), True, ())


if __name__ == "__main__":
    unittest.main()
