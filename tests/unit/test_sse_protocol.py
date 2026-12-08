import unittest

from aiperf.protocols.sse import SSEDecoder, SSEEvent


class SSEDecoderTests(unittest.TestCase):
    def test_decodes_crlf_multiline_data_comment_and_id(self):
        decoder = SSEDecoder()
        events = decoder.feed(
            b": keepalive\r\nevent: token\r\nid: 7\r\ndata: first\r\ndata: second\r\n\r\n"
        )
        self.assertEqual(
            events,
            (
                SSEEvent(
                    event="token", data="first\nsecond", event_id="7", retry_ms=None
                ),
            ),
        )
        self.assertEqual(decoder.finish(), ())

    def test_preserves_utf8_character_split_across_chunks(self):
        encoded = "data: 雪\n\n".encode("utf-8")
        cut = encoded.index("雪".encode("utf-8")) + 1
        decoder = SSEDecoder()
        first = decoder.feed(encoded[:cut])
        second = decoder.feed(encoded[cut:])
        self.assertEqual(first, ())
        self.assertEqual(second, (SSEEvent(data="雪"),))

    def test_lf_cr_and_final_event_at_eof_are_supported(self):
        decoder = SSEDecoder()
        events = decoder.feed(b"data: one\r\ndata: two\n\n")
        events += decoder.feed(b"event: done\ndata: [DONE]")
        events += decoder.finish()
        self.assertEqual(
            events, (SSEEvent(data="one\ntwo"), SSEEvent(event="done", data="[DONE]"))
        )

    def test_empty_data_event_is_not_lost_but_comment_does_not_create_an_event(self):
        decoder = SSEDecoder()
        events = decoder.feed(b": heartbeat\n\ndata:\n\n")
        self.assertEqual(events, (SSEEvent(data=""),))

    def test_event_size_is_bounded_and_failure_resets_pending_state(self):
        decoder = SSEDecoder(max_event_bytes=8)
        with self.assertRaises(ValueError):
            decoder.feed(b"data: " + b"x" * 32)
        self.assertEqual(decoder.finish(), ())

    def test_retry_field_is_ignored_when_it_is_not_an_integer(self):
        decoder = SSEDecoder()
        self.assertEqual(
            decoder.feed(b"retry: nope\ndata: ok\n\n"), (SSEEvent(data="ok"),)
        )


if __name__ == "__main__":
    unittest.main()
