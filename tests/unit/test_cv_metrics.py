import unittest

from aiperf.datasets.models import DatasetCase
from aiperf.protocols.cv import (
    CVExecutionObservation,
    CVMetricProfile,
    resolve_cv_observation,
)


def make_case(values):
    return DatasetCase(
        case_id="cv-1",
        ordinal=1,
        values=values,
        component_id=None,
        scenario_id=None,
        payload=None,
        expected=None,
        source=None,
        metadata=None,
        asset_refs=None,
        input_paths=None,
        provenance={},
    )


class CVMetricProfileTests(unittest.TestCase):
    def test_explicit_image_frame_pixel_and_byte_fields_resolve_without_inspecting_files(
        self,
    ):
        profile = CVMetricProfile(
            images_pointer="/values/images",
            frames_pointer="/values/frames",
            pixels_pointer="/values/pixels",
            input_bytes_pointer="/values/input_bytes",
        )
        observation = resolve_cv_observation(
            make_case(
                {
                    "images": 2,
                    "frames": 0,
                    "pixels": 1_000_000,
                    "input_bytes": 4096,
                    "attachment": "sha256-looking-id",
                }
            ),
            profile,
        )
        self.assertEqual(observation.images, 2)
        self.assertEqual(observation.frames, 0)
        self.assertEqual(observation.pixels, 1_000_000)
        self.assertEqual(observation.input_bytes, 4096)
        execution = CVExecutionObservation()
        self.assertIsNone(execution.response_bytes)

    def test_dimensions_derive_pixels_and_preserve_dimensions(self):
        profile = CVMetricProfile(
            images_pointer="/values/image_count",
            width_pointer="/values/width",
            height_pointer="/values/height",
        )
        observation = resolve_cv_observation(
            make_case({"image_count": 1, "width": 640, "height": 480}), profile
        )
        self.assertEqual(observation.pixels, 640 * 480)
        self.assertEqual(observation.width, 640)
        self.assertEqual(observation.height, 480)

    def test_summary_separates_run_rate_from_matched_step_amortized_latency(self):
        from aiperf.protocols.cv import (
            CVExecutionObservation,
            CVObservation,
            summarize_cv,
        )

        summary = summarize_cv(
            (
                CVObservation(images=2, frames=0, pixels=100),
                CVObservation(images=0, frames=3, pixels=300),
            ),
            executions=(
                CVExecutionObservation(
                    response_bytes=10, elapsed_ms=100, response_complete=True
                ),
                CVExecutionObservation(
                    response_bytes=None, elapsed_ms=200, response_complete=False
                ),
            ),
            elapsed_seconds=2,
        )
        self.assertEqual(summary.images_per_second, 1.0)
        self.assertEqual(summary.frames_per_second, 1.5)
        self.assertEqual(summary.output_bytes, 10)
        self.assertEqual(summary.response_byte_coverage, 0.5)
        self.assertFalse(summary.response_bytes_complete)
        self.assertEqual(summary.complete_response_observations, 1)
        self.assertEqual(summary.incomplete_response_observations, 1)
        self.assertEqual(summary.observed_step_latency_ms, 150)
        self.assertEqual(summary.amortized_ms_per_image, 50)
        self.assertAlmostEqual(summary.amortized_ms_per_frame, 200 / 3)
        self.assertIsNone(summary.visual_tokens["count"])

    def test_profile_requires_image_or_frame_count_pointer(self):
        with self.assertRaisesRegex(ValueError, "image or frame"):
            CVMetricProfile(pixels_pointer="/values/pixels")

    def test_profile_requires_width_and_height_as_a_pair(self):
        with self.assertRaisesRegex(ValueError, "both width and height"):
            CVMetricProfile(
                images_pointer="/values/images", width_pointer="/values/width"
            )

    def test_profile_rejects_pixel_count_and_dimensions_together(self):
        with self.assertRaisesRegex(ValueError, "pixel count or dimensions"):
            CVMetricProfile(
                frames_pointer="/values/frames",
                pixels_pointer="/values/pixels",
                width_pointer="/values/width",
                height_pointer="/values/height",
            )

    def test_missing_pointer_wrong_type_boolean_and_negative_values_reject_preflight(
        self,
    ):
        profile = CVMetricProfile(images_pointer="/values/images")
        for values in ({}, {"images": "two"}, {"images": True}, {"images": -1}):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    resolve_cv_observation(make_case(values), profile)

    def test_dimensions_scale_by_the_declared_single_workload_kind(self):
        image_profile = CVMetricProfile(
            images_pointer="/values/images",
            width_pointer="/values/width",
            height_pointer="/values/height",
        )
        image = resolve_cv_observation(
            make_case({"images": 3, "width": 10, "height": 20}), image_profile
        )
        self.assertEqual(image.pixels, 600)

        frame_profile = CVMetricProfile(
            frames_pointer="/values/frames",
            width_pointer="/values/width",
            height_pointer="/values/height",
        )
        frames = resolve_cv_observation(
            make_case({"frames": 4, "width": 10, "height": 20}), frame_profile
        )
        self.assertEqual(frames.pixels, 800)

    def test_dimensions_with_mixed_images_and_frames_require_explicit_total_pixels(
        self,
    ):
        profile = CVMetricProfile(
            images_pointer="/values/images",
            frames_pointer="/values/frames",
            width_pointer="/values/width",
            height_pointer="/values/height",
        )
        with self.assertRaisesRegex(ValueError, "explicit total_pixels"):
            resolve_cv_observation(
                make_case({"images": 1, "frames": 2, "width": 10, "height": 20}),
                profile,
            )

    def test_zero_dimensions_are_rejected_for_declared_images(self):
        profile = CVMetricProfile(
            images_pointer="/values/image_count",
            width_pointer="/values/width",
            height_pointer="/values/height",
        )
        with self.assertRaisesRegex(ValueError, "width.*positive"):
            resolve_cv_observation(
                make_case({"image_count": 1, "width": 0, "height": 480}),
                profile,
            )

    def test_profile_rejects_credential_like_dataset_field_names(self):
        for pointer in (
            "/values/access_token",
            "/values/apiKey",
            "/values/client_secret",
            "/values/refresh_token_value",
            "/values/request_api_key_hint",
            "/values/access_key",
            "/values/aws_access_key_id",
            "/values/tokenizer_api_key",
        ):
            with self.subTest(pointer=pointer):
                with self.assertRaisesRegex(ValueError, "credential-like"):
                    CVMetricProfile(images_pointer=pointer)

    def test_noncredential_tokenizer_metadata_field_is_not_overblocked(self):
        profile = CVMetricProfile(images_pointer="/values/tokenizer_name")
        observation = resolve_cv_observation(make_case({"tokenizer_name": 2}), profile)
        self.assertEqual(observation.images, 2)

    def test_json_pointer_escaping_is_used_for_field_names(self):
        profile = CVMetricProfile(images_pointer="/values/nested/image~1count")
        observation = resolve_cv_observation(
            make_case({"nested": {"image/count": 3}}), profile
        )
        self.assertEqual(observation.images, 3)


if __name__ == "__main__":
    unittest.main()
