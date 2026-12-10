import json
from pathlib import Path
import unittest

from aiperf.requests import BodyKind, CurlImportError, parse_curl, parse_curl_document


class CurlImportTests(unittest.TestCase):
    def test_imports_multiple_commands_from_mixed_document_with_source_lines(
        self,
    ) -> None:
        document = "\n".join(
            (
                "说明文字",
                "```bash",
                "curl --url https://example.test/chat \\",
                "  --header 'Content-Type: application/json' \\",
                "  --header 'Authorization: bearer-secret' \\",
                '  --data-raw \'{"question":"hello"}\'',
                "```",
                "响应示例：",
                '{"answer":"not a command"}',
                "curl https://example.test/health",
            )
        )

        candidates = parse_curl_document(document)

        self.assertEqual(len(candidates), 2)
        self.assertEqual(
            (candidates[0].source_start_line, candidates[0].source_end_line), (3, 6)
        )
        self.assertEqual(candidates[0].status, "supported")
        self.assertEqual(
            candidates[0].result.request.steps[0].body.value, {"question": "hello"}
        )
        self.assertIn(
            "{{secrets.AUTHORIZATION}}",
            repr(candidates[0].result.request.steps[0].headers),
        )
        self.assertNotIn("bearer-secret", repr(candidates))
        self.assertEqual(
            (candidates[1].source_start_line, candidates[1].source_end_line), (10, 10)
        )

    def test_unsupported_candidate_is_reported_without_echoing_values(self) -> None:
        candidates = parse_curl_document(
            "header\n"
            "curl --proxy http://private-secret.example https://example.test\n"
            "response\n"
        )

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].status, "unsupported")
        self.assertEqual(candidates[0].error_code, "CURL_IMPORT_REJECTED")
        self.assertNotIn("private-secret", repr(candidates))

    def test_imports_posix_line_continuations_with_lf_and_crlf(self) -> None:
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=repr(newline)):
                command = (" " + "\\" + newline).join(
                    (
                        "curl 'https://example.test/chat'",
                        "--header 'Content-Type: application/json'",
                        '--data \'{"query":"example"}\'',
                    )
                )
                result = parse_curl(command)
                self.assertEqual(
                    result.request.steps[0].body.value, {"query": "example"}
                )
                self.assertFalse(result.redirect_requested)

    def test_normalizes_html_escaped_curl_paste_and_keeps_tls_verification(
        self,
    ) -> None:
        command = r"""curl -k -X POST 'https\://example.test/dify/v1/chat-messages' \
--header 'Authorization: Bearer synthetic-token' \
--header 'Content-Type: application/json' \
--data '{\
&#x20; "inputs":{"userId":"1","kbCodes":"#S1-4#S5-1#"},\
&#x20; "query": "并网的整体流程是怎么样子的？",\
&#x20; "response_mode": "blocking",\
&#x20; "user": "test"\
}'"""

        result = parse_curl(command)

        step = result.request.steps[0]
        self.assertEqual(step.url, "https://example.test/dify/v1/chat-messages")
        self.assertEqual(step.method, "POST")
        self.assertEqual(
            step.body.value,
            {
                "inputs": {"userId": "1", "kbCodes": "#S1-4#S5-1#"},
                "query": "并网的整体流程是怎么样子的？",
                "response_mode": "blocking",
                "user": "test",
            },
        )
        self.assertEqual(result.credential_refs, ("AUTHORIZATION",))
        self.assertTrue(
            any(
                "certificate verification enabled" in warning
                for warning in result.warnings
            )
        )
        self.assertTrue(any("backslash" in warning for warning in result.warnings))
        self.assertNotIn("synthetic-token", repr(result))

    def test_records_redirect_intent_without_enabling_request_redirects(self) -> None:
        for option in ("-L", "--location"):
            with self.subTest(option=option):
                result = parse_curl(f"curl {option} https://example.test/path")
                self.assertTrue(result.redirect_requested)
                self.assertIn("Redirects remain disabled", result.warnings[0])
                self.assertEqual(
                    result.request.steps[0].url, "https://example.test/path"
                )

    def test_rejects_shell_control_after_line_continuation(self) -> None:
        for suffix in ("| whoami", "&& whoami", "$(whoami)", "`whoami`"):
            with self.subTest(suffix=suffix):
                with self.assertRaises(CurlImportError):
                    parse_curl("curl https://example.test " + "\\\n" + suffix)

    def test_preserves_single_quoted_backslash_newline_as_literal_data(self) -> None:
        literal = "first" + "\\\n" + "second"
        result = parse_curl("curl https://example.test --data-raw '" + literal + "'")
        self.assertEqual(result.request.steps[0].body.value, literal)

    def test_redacts_additional_credential_names_and_typed_binary_payloads(
        self,
    ) -> None:
        payload = json.dumps(
            {
                "passwd": "synthetic-pass",
                "private_key": "synthetic-key",
                "hmac": "synthetic-hmac",
                "weather": "[]",
            }
        )
        for option in ("--data-raw", "--data-binary"):
            with self.subTest(option=option):
                result = parse_curl(
                    "curl https://example.test -H 'Content-Type: application/json' "
                    + option
                    + " '"
                    + payload
                    + "'"
                )
                self.assertNotIn("synthetic-", repr(result))
                self.assertEqual(
                    result.credential_refs, ("HMAC", "PASSWD", "PRIVATE_KEY")
                )
                self.assertEqual(result.request.steps[0].body.kind, BodyKind.JSON)
                self.assertEqual(result.request.steps[0].body.value["weather"], "[]")

    def test_redacts_form_content_sent_with_data_binary(self) -> None:
        result = parse_curl(
            "curl https://example.test -H 'Content-Type: application/x-www-form-urlencoded' "
            "--data-binary 'passwd=synthetic-pass&name=example'"
        )
        self.assertNotIn("synthetic-pass", repr(result))
        self.assertEqual(result.request.steps[0].body.kind, BodyKind.FORM)

    def test_preserves_llm_token_limits_without_preserving_authentication_tokens(
        self,
    ) -> None:
        result = parse_curl(
            "curl https://example.test -H 'Content-Type: application/json' "
            '--data \'{"max_tokens":128,"max_completion_tokens":64,'
            '"usage":{"prompt_tokens":12,"completion_tokens":3,"total_tokens":15},'
            '"api_token":"synthetic-credential"}\''
        )
        body = result.request.steps[0].body.value
        self.assertEqual(body["max_tokens"], 128)
        self.assertEqual(body["max_completion_tokens"], 64)
        self.assertEqual(
            body["usage"],
            {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        )
        self.assertEqual(result.credential_refs, ("API_TOKEN",))
        self.assertNotIn("synthetic-credential", repr(result))

    def test_preserves_token_limits_in_query_and_form_fields(self) -> None:
        result = parse_curl(
            "curl 'https://example.test?max_tokens=128&access_token=synthetic-auth' "
            "-H 'Content-Type: application/x-www-form-urlencoded' --data 'max_new_tokens=32'"
        )
        step = result.request.steps[0]
        self.assertEqual(step.query[0].value, "128")
        self.assertFalse(step.query[0].sensitive)
        self.assertEqual(step.body.value, (("max_new_tokens", "32"),))
        self.assertNotIn("synthetic-auth", repr(result))

    def test_rejects_header_line_breaks_without_echoing_values(self) -> None:
        with self.assertRaises(CurlImportError) as raised:
            parse_curl(
                "curl https://example.test -H 'X-Test: synthetic-value\r\nX-Other: injected'"
            )
        self.assertNotIn("synthetic-value", str(raised.exception))

    def test_imports_synthetic_chat_and_workflow_examples_preserving_body_types(
        self,
    ) -> None:
        root = (
            Path(__file__).resolve().parents[2] / "examples" / "offline-ai-components"
        )
        chat = parse_curl((root / "chat" / "request.curl").read_text(encoding="utf-8"))
        self.assertTrue(chat.redirect_requested)
        self.assertIn("userinput.query", chat.request.steps[0].body.value["inputs"])
        workflow = parse_curl(
            (root / "forecast" / "request.curl").read_text(encoding="utf-8")
        )
        self.assertEqual(
            workflow.request.steps[0].body.value["inputs"]["weather"], "[]"
        )
        self.assertEqual(
            workflow.request.steps[0].body.value["inputs"]["holidays"], "[]"
        )

    def test_imports_request_headers_query_and_json_body(self) -> None:
        result = parse_curl(
            "curl --request POST 'https://example.test/api?fixed=1' "
            "-H 'Content-Type: application/json' -H 'X-Trace: abc' "
            '--data-raw \'{"prompt":"hello"}\''
        )

        step = result.request.steps[0]
        self.assertEqual(step.method, "POST")
        self.assertEqual(step.url, "https://example.test/api")
        self.assertEqual(
            [(item.name, item.value) for item in step.query], [("fixed", "1")]
        )
        self.assertEqual(step.body.kind, BodyKind.JSON)
        self.assertEqual(step.body.value, {"prompt": "hello"})
        self.assertEqual(result.warnings, ())

    def test_preserves_repeated_headers_and_multipart_file_as_hint(self) -> None:
        result = parse_curl(
            "curl https://example.test/upload -H 'X-Tag: one' -H 'X-Tag: two' "
            "-F 'prompt=hello' -F 'files=@C:/private/report.pdf'"
        )

        step = result.request.steps[0]
        self.assertEqual(
            [header.value for header in step.headers if header.name == "X-Tag"],
            ["one", "two"],
        )
        self.assertEqual(step.body.kind, BodyKind.MULTIPART)
        file_part = step.body.parts[1]
        self.assertTrue(file_part.is_file)
        self.assertEqual(file_part.value, "C:/private/report.pdf")
        self.assertIn(
            "file path was retained only as an import hint", result.warnings[0]
        )

    def test_replaces_sensitive_values_with_secret_references(self) -> None:
        result = parse_curl(
            "curl 'https://example.test?token=real-token' "
            "-H 'Authorization: Bearer real-auth' -F 'api_key=real-key'"
        )

        step = result.request.steps[0]
        self.assertEqual(step.query[0].value, "{{secrets.TOKEN}}")
        self.assertEqual(step.headers[0].value, "{{secrets.AUTHORIZATION}}")
        self.assertEqual(step.body.parts[0].value, "{{secrets.API_KEY}}")
        self.assertEqual(result.credential_refs, ("API_KEY", "AUTHORIZATION", "TOKEN"))
        self.assertNotIn("real-", repr(result))

    def test_rejects_shell_operators_and_unsupported_options(self) -> None:
        for command in (
            "curl https://example.test | powershell -Command whoami",
            "curl https://example.test && echo unsafe",
            "curl https://example.test; echo unsafe",
            "curl https://example.test > output.txt",
            "curl https://example.test $(whoami)",
            "curl https://example.test `whoami`",
            "curl https://example.test --config secrets.txt",
            "curl https://example.test --next https://other.test",
            "curl https://example.test --proxy-command evil",
            "curl https://example.test --unknown value",
            "curl https://example.test -d @private.json",
            "curl https://example.test --data-binary @private.bin",
            "curl https://example.test -F 'file=<private.txt'",
            "curl https://example.test -F 'file=@private.txt;type=text/plain'",
        ):
            with self.subTest(command=command):
                with self.assertRaises(CurlImportError):
                    parse_curl(command)

    def test_accepts_equals_forms_and_preserves_duplicate_query_and_form_fields(
        self,
    ) -> None:
        result = parse_curl(
            "curl --url='https://example.test/path?a=1&a=2' "
            "--request=POST --header='Content-Type: application/x-www-form-urlencoded' "
            "--data=x=1 --data=y=2"
        )

        step = result.request.steps[0]
        self.assertEqual(
            [(item.name, item.value) for item in step.query], [("a", "1"), ("a", "2")]
        )
        self.assertEqual(step.method, "POST")
        self.assertEqual(step.body.kind, BodyKind.FORM)
        self.assertEqual(step.body.value, (("x", "1"), ("y", "2")))

    def test_redacts_secrets_inside_json_body(self) -> None:
        result = parse_curl(
            "curl https://example.test -H 'Content-Type: application/json' "
            '--data-raw \'{"prompt":"hello","api_key":"private-value"}\''
        )
        body = result.request.steps[0].body.value
        self.assertEqual(body, {"prompt": "hello", "api_key": "{{secrets.API_KEY}}"})
        self.assertEqual(result.credential_refs, ("API_KEY",))
        self.assertNotIn("private-value", repr(result))

    def test_rejects_malformed_json_without_echoing_payload(self) -> None:
        with self.assertRaises(CurlImportError) as raised:
            parse_curl(
                "curl https://example.test -H 'Content-Type: application/json' "
                '--data-raw \'{"password":"private-value"\''
            )
        self.assertNotIn("private-value", str(raised.exception))

    def test_data_raw_treats_leading_at_as_literal_text(self) -> None:
        result = parse_curl("curl https://example.test --data-raw @literal-text")
        self.assertEqual(result.request.steps[0].body.value, "@literal-text")

    def test_combines_repeated_data_options_in_curl_order(self) -> None:
        result = parse_curl("curl https://example.test -d first=1 --data-raw second=2")
        self.assertEqual(result.request.steps[0].body.value, "first=1&second=2")

    def test_rejects_url_userinfo_and_redacts_malformed_secret_inputs(self) -> None:
        with self.assertRaises(CurlImportError) as raised:
            parse_curl("curl https://user:super-secret@example.test")
        self.assertNotIn("super-secret", str(raised.exception))

        with self.assertRaises(CurlImportError) as raised:
            parse_curl("curl https://example.test -H 'Authorization: super-secret' -X")
        self.assertNotIn("super-secret", str(raised.exception))

        with self.assertRaises(CurlImportError):
            parse_curl("curl 'https://@example.test/'")

    def test_drops_url_fragment_from_http_request_target(self) -> None:
        result = parse_curl("curl 'https://example.test/path?x=1#client-fragment'")
        step = result.request.steps[0]
        self.assertEqual(step.url, "https://example.test/path")
        self.assertEqual([(item.name, item.value) for item in step.query], [("x", "1")])

    def test_rejects_empty_or_non_curl_input(self) -> None:
        for command in ("", "wget https://example.test", "curl"):
            with self.subTest(command=command):
                with self.assertRaises(CurlImportError):
                    parse_curl(command)


if __name__ == "__main__":
    unittest.main()
