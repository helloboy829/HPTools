import json
import unittest

from aiperf.requests import BodyKind, MultipartPart, NameValue, RequestBody, RequestStep
from aiperf.transport import (
    HttpResponseFacts,
    TargetPolicy,
    TransportError,
    TransportLimits,
)
from aiperf.transport.render import prepare_request


def policy() -> TargetPolicy:
    return TargetPolicy(("https://example.invalid",), True)


def step(**kwargs: object) -> RequestStep:
    return RequestStep("one", "synthetic", "POST", "/api", **kwargs)


class TransportModelTests(unittest.TestCase):
    def test_target_requires_confirmation_and_exact_origin(self) -> None:
        with self.assertRaises(ValueError):
            TargetPolicy(("https://example.invalid",), False)
        allowed = policy()
        allowed.check("https://EXAMPLE.invalid:443/path?q=synthetic")
        for url in (
            "http://example.invalid",
            "https://example.invalid:444",
            "https://other.invalid",
        ):
            with self.subTest(url=url), self.assertRaises(TransportError) as raised:
                allowed.check(url)
            self.assertEqual(raised.exception.code, "TARGET_NOT_AUTHORIZED")

    def test_rejects_unsafe_urls_and_origin_paths_without_echo(self) -> None:
        for url in (
            "file:///synthetic",
            "//example.invalid/path",
            "https://user:synthetic-secret@example.invalid",
            "https://example.invalid/path#fragment",
            "https://example.invalid/\r\npath",
            "https://example.invalid:0",
            "https://example.invalid:bad",
            "https://example.invalid\\other",
        ):
            with self.subTest(url=url), self.assertRaises(TransportError) as raised:
                policy().check(url)
            self.assertNotIn("synthetic-secret", repr(raised.exception.to_dict()))
        with self.assertRaises(ValueError):
            TargetPolicy(("https://example.invalid/path",), True)
        with self.assertRaises(ValueError):
            TargetPolicy(
                ("https://example.invalid", "https://example.invalid:443"), True
            )

    def test_limits_reject_invalid_values(self) -> None:
        baseline = dict(
            connect_timeout_seconds=1,
            total_timeout_seconds=2,
            max_response_cache_bytes=32,
            max_response_bytes=128,
            max_connections=2,
        )
        for field, value in (
            ("max_connections", 101),
            ("max_connections", True),
            ("max_response_bytes", 0),
            ("max_response_cache_bytes", 129),
            ("total_timeout_seconds", float("nan")),
            ("connect_timeout_seconds", 3),
            ("total_timeout_seconds", True),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                TransportLimits(**(baseline | {field: value}))

    def test_json_secret_resolution_preserves_types_and_original_template(self) -> None:
        original = {
            "question": "example",
            "weather": "[]",
            "api_key": "{{secrets.KEY}}",
            "limit": 3,
            "flag": True,
        }
        prepared = prepare_request(
            step(body=RequestBody(BodyKind.JSON, original)),
            target_policy=policy(),
            base_url="https://example.invalid",
            secrets={"KEY": "synthetic-value"},
        )
        decoded = json.loads(prepared.data)
        self.assertEqual(decoded, original | {"api_key": "synthetic-value"})
        self.assertEqual(original["api_key"], "{{secrets.KEY}}")
        self.assertNotIn("synthetic-value", repr(prepared))

    def test_missing_and_unknown_templates_are_rejected(self) -> None:
        for value in (
            "{{secrets.MISSING}}",
            "{{dataset.question}}",
            "{{steps.upload.id}}",
        ):
            with self.subTest(value=value), self.assertRaises(TransportError):
                prepare_request(
                    step(body=RequestBody(BodyKind.TEXT, value)),
                    target_policy=policy(),
                    base_url="https://example.invalid",
                )

    def test_ordered_query_headers_and_form_are_preserved(self) -> None:
        request = RequestStep(
            "one",
            "example",
            "POST",
            "https://example.invalid/api?x=original%20value",
            query=(NameValue("x", "second"), NameValue("empty", "")),
            headers=(NameValue("X-Tag", "one"), NameValue("X-Tag", "two")),
            body=RequestBody(BodyKind.FORM, (("tag", "one"), ("tag", "two"))),
        )
        prepared = prepare_request(request, target_policy=policy())
        self.assertEqual(
            prepared.url,
            "https://example.invalid/api?x=original%20value&x=second&empty=",
        )
        self.assertEqual(prepared.data, b"tag=one&tag=two")
        self.assertEqual(prepared.headers[:2], (("X-Tag", "one"), ("X-Tag", "two")))

    def test_rejects_header_injection_managed_headers_and_boundary_override(
        self,
    ) -> None:
        for name, value in (
            ("Host", "other.invalid"),
            ("Content-Length", "1"),
            ("Proxy-Test", "test"),
            ("X-Test", "a\r\nb"),
            ("X Bad", "test"),
        ):
            with self.subTest(name=name), self.assertRaises(TransportError):
                prepare_request(
                    step(headers=(NameValue(name, value),)),
                    target_policy=policy(),
                    base_url="https://example.invalid",
                )
        with self.assertRaises(TransportError):
            prepare_request(
                step(
                    headers=(
                        NameValue(
                            "Content-Type", "multipart/form-data; boundary=manual"
                        ),
                    ),
                    body=RequestBody(
                        BodyKind.MULTIPART, parts=(MultipartPart("one", "value"),)
                    ),
                ),
                target_policy=policy(),
                base_url="https://example.invalid",
            )

    def test_body_types_are_validated_before_send(self) -> None:
        for body in (
            RequestBody(BodyKind.JSON, float("nan")),
            RequestBody(BodyKind.JSON, object()),
            RequestBody(BodyKind.TEXT, 3),
            RequestBody(BodyKind.BINARY, []),
            RequestBody(BodyKind.FORM, {"x": "one"}),
        ):
            with self.subTest(body=body.kind), self.assertRaises(TransportError):
                prepare_request(
                    step(body=body),
                    target_policy=policy(),
                    base_url="https://example.invalid",
                )

    def test_unmanaged_file_hints_are_rejected(self) -> None:
        with self.assertRaises(TransportError):
            prepare_request(
                step(
                    body=RequestBody(
                        BodyKind.MULTIPART,
                        parts=(
                            MultipartPart(
                                "file", "C:/synthetic/private.txt", True, "private.txt"
                            ),
                        ),
                    )
                ),
                target_policy=policy(),
                base_url="https://example.invalid",
            )

    def test_response_repr_and_json_decode_are_safe(self) -> None:
        response = HttpResponseFacts(
            200,
            (("Set-Cookie", "synthetic-secret"),),
            b'{"answer":"synthetic-secret"}',
            29,
            False,
            True,
            3,
            1,
            2,
        )
        self.assertNotIn("synthetic-secret", repr(response))
        self.assertEqual(response.json_body(), {"answer": "synthetic-secret"})
        for body in (
            b'{"x":1,"x":2}',
            b'{"x":NaN}',
            b'{"x":1e999}',
            b"bad-synthetic-secret",
            b"\xff",
        ):
            facts = HttpResponseFacts(200, (), body, len(body), False, True, 3, 1, 2)
            with self.assertRaises(TransportError) as raised:
                facts.json_body()
            self.assertNotIn("synthetic-secret", str(raised.exception))

    def test_partial_cache_never_decodes_as_complete_json(self) -> None:
        with self.assertRaises(TransportError):
            HttpResponseFacts(200, (), b"{}", 5, True, True, 3, 1, 2).json_body()
