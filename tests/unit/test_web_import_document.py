from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

WEB_API_INSTALLED = all(find_spec(name) for name in ("fastapi", "uvicorn", "httpx"))


@unittest.skipUnless(WEB_API_INSTALLED, "requires FastAPI and httpx")
class CurlDocumentWebApiTests(unittest.TestCase):
    origin = "http://127.0.0.1:8993"

    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="curl-document-")
        self.addCleanup(self.temporary.cleanup)
        from fastapi.testclient import TestClient

        from aiperf.web.app import create_app

        self.client = self.enterContext(
            TestClient(
                create_app(
                    Path(self.temporary.name), dist=Path(self.temporary.name) / "dist"
                ),
                base_url=self.origin,
            )
        )

    def test_imports_supported_candidates_and_redacts_credentials(self):
        document = "\n".join(
            (
                "Requests:",
                "```bash",
                "curl --url https://example.test/chat \\",
                " --header 'Content-Type: application/json' \\",
                " --header 'Authorization: secret-value' \\",
                ' --data-raw \'{"question":"hello"}\'',
                "```",
                'Response: {"answer":"not a command"}',
                "curl https://example.test/health",
            )
        )
        response = self.client.post(
            "/api/v1/requests/parse-curl-document",
            json={"document": document},
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(
            (items[0]["source_start_line"], items[0]["source_end_line"]), (3, 6)
        )
        self.assertEqual(items[0]["status"], "supported")
        self.assertEqual(items[0]["draft"]["body"]["value"], {"question": "hello"})
        self.assertEqual(items[0]["credential_refs"], ["AUTHORIZATION"])
        self.assertIn("{{secrets.AUTHORIZATION}}", str(items[0]["draft"]))
        self.assertNotIn("secret-value", response.text)
        self.assertEqual(items[1]["source_start_line"], 9)

    def test_unsupported_command_remains_visible_as_safe_diagnostic(self):
        response = self.client.post(
            "/api/v1/requests/parse-curl-document",
            json={"document": "curl --config private-file https://example.test\n"},
            headers={"Origin": self.origin},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["items"][0]["status"], "unsupported")
        self.assertEqual(
            response.json()["items"][0]["error_code"], "CURL_IMPORT_REJECTED"
        )
        self.assertNotIn("private-file", response.text)

    def test_document_parse_is_same_origin_and_only_returns_candidates(self):
        response = self.client.post(
            "/api/v1/requests/parse-curl-document",
            json={"document": 'plain text\n{"method":"POST"}'},
            headers={"Origin": "http://example.invalid"},
        )
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
