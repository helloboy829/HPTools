import json
import unittest

from aiperf.protocols.generation import GenerationProfile, GenerationTracker
from aiperf.tokenization.profiles import TokenCount


class StreamingMetricTests(unittest.TestCase):
    def test_heartbeat_and_role_events_do_not_trigger_ttft(self):
        tracker = GenerationTracker(
            GenerationProfile(
                content_event_types=("token",),
                finish_event_types=("done",),
                text_pointer="/choices/0/delta/content",
            )
        )
        tracker.feed(
            b": ping\n\nevent: message\ndata: {" + b'"role":"assistant"}' + b"\n\n", 3
        )
        tracker.feed(
            b"event: token\ndata: "
            + json.dumps({"choices": [{"delta": {"content": "hello"}}]}).encode()
            + b"\n\n",
            27,
        )
        tracker.feed(b"event: done\ndata: [DONE]\n\n", 41)
        result = tracker.finish()
        self.assertEqual(result.ttft_ms, 27)
        self.assertEqual(result.output_text, "hello")
        self.assertTrue(result.protocol_complete)
        self.assertIsNone(result.measured_token_intervals_ms)

    def test_utf8_bom_does_not_hide_the_first_sse_field(self):
        tracker = GenerationTracker(
            GenerationProfile(
                content_event_types=("token",),
                finish_event_types=("done",),
                text_pointer="/text",
            )
        )
        stream = b'\xef\xbb\xbfevent: token\ndata: {"text":"hello"}\n\n'
        tracker.feed(stream[:1], 4)
        tracker.feed(stream[1:], 5)
        tracker.feed(b'event: done\ndata: [DONE]\n\n', 9)
        result = tracker.finish()
        self.assertEqual(result.ttft_ms, 5)
        self.assertEqual(result.output_text, "hello")
        self.assertTrue(result.protocol_complete)

    def test_server_usage_takes_precedence_over_local_tokenizer_count(self):
        tracker = GenerationTracker(
            GenerationProfile(
                content_event_types=("delta",),
                usage_event_types=("usage",),
                finish_event_types=("done",),
                text_pointer="/text",
                usage_pointer="/completion_tokens",
            )
        )
        tracker.feed(b'event: delta\ndata: {"text":"abc"}\n\n', 10)
        tracker.feed(b'event: usage\ndata: {"completion_tokens":77}\n\n', 11)
        tracker.feed(b"event: done\ndata: end\n\n", 14)
        result = tracker.finish(tokenizer=None)
        self.assertEqual(result.output_tokens.token_count, 77)
        self.assertEqual(result.output_tokens.source, "server_usage")
        self.assertTrue(result.output_tokens.exact)

    def test_local_tokenizer_and_fallback_estimate_are_distinguished(self):
        class FakeTokenizer:
            def count(self, model_id, text):
                return TokenCount(3, "local_tokenizer", "qwen", "a" * 64, "r1", True)

        profile = GenerationProfile(
            model_id="qwen-fixture",
            content_event_types=("token",),
            finish_event_types=("done",),
            text_pointer="/text",
        )
        tracker = GenerationTracker(profile)
        tracker.feed(b'event: token\ndata: {"text":"hello world"}\n\n', 8)
        tracker.feed(b"event: done\ndata: [DONE]\n\n", 16)
        local = tracker.finish(tokenizer=FakeTokenizer())
        self.assertEqual(local.output_tokens.source, "local_tokenizer")
        self.assertTrue(local.output_tokens.exact)

        fallback = GenerationTracker(profile)
        fallback.feed(b'event: token\ndata: {"text":"hello world"}\n\n', 8)
        fallback.feed(b"event: done\ndata: [DONE]\n\n", 16)
        estimated = fallback.finish()
        self.assertEqual(estimated.output_tokens.source, "generic_estimate")
        self.assertFalse(estimated.output_tokens.exact)
        self.assertIsNotNone(estimated.output_tokens.low_tokens)

    def test_missing_finish_and_protocol_error_are_explicit(self):
        tracker = GenerationTracker(
            GenerationProfile(
                content_event_types=("delta",),
                finish_event_types=("done",),
                text_pointer="/text",
            )
        )
        tracker.feed(b'event: delta\ndata: {"text":"hello"}\n\n', 2)
        result = tracker.finish()
        self.assertFalse(result.protocol_complete)
        self.assertEqual(result.protocol_error, "SSE_FINISH_EVENT_MISSING")
        self.assertEqual(result.ttft_ms, 2)

        errored = GenerationTracker(
            GenerationProfile(
                content_event_types=("delta",),
                finish_event_types=("done",),
                error_event_types=("error",),
                text_pointer="/text",
            )
        )
        errored.feed(b'event: error\ndata: {"message":"safe diagnostic"}\n\n', 5)
        outcome = errored.finish()
        self.assertEqual(outcome.protocol_error, "SSE_ERROR_EVENT")
        self.assertFalse(outcome.protocol_complete)

    def test_cv_throughput_uses_explicit_image_and_frame_counts(self):
        from aiperf.protocols.cv import CVObservation, summarize_cv

        summary = summarize_cv(
            (CVObservation(images=3, frames=6, pixels=1000, input_bytes=500),),
            elapsed_seconds=2,
        )
        self.assertEqual(summary.images_per_second, 1.5)
        self.assertEqual(summary.frames_per_second, 3)
        self.assertEqual(summary.total_pixels, 1000)
        self.assertNotIn("token", summary.__class__.__annotations__)
        with self.assertRaises(ValueError):
            CVObservation(images=-1)

    def test_profile_rejects_ambiguous_or_invalid_event_fields(self):
        with self.assertRaises(ValueError):
            GenerationProfile(content_event_types=("token", "token"))
        with self.assertRaises(ValueError):
            GenerationProfile(text_pointer="not-a-json-pointer")


if __name__ == "__main__":
    unittest.main()
