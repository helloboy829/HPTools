import asyncio
import gzip
import io
import socket
import ssl
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from aiohttp import web

from aiperf.assets import AssetStore
from aiperf.persistence import ResponseCapture
from aiperf.requests import (
    BodyKind,
    MultipartPart,
    NameValue,
    RequestBody,
    RequestSpec,
    RequestStep,
)
from aiperf.transport import (
    AiohttpTransport,
    TargetPolicy,
    TransportError,
    TransportLimits,
)


class HttpTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.counts = Counter()
        self.requests = []
        self.stream_started = asyncio.Event()
        self.stream_release = asyncio.Event()
        self.long_response = b"x" * (256 * 1024)
        app = web.Application(client_max_size=8 * 1024 * 1024)
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.server = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await self.server.setup()
        site = web.TCPSite(self.server, "127.0.0.1", 0)
        await site.start()
        self.origin = "http://127.0.0.1:" + str(
            site._server.sockets[0].getsockname()[1]
        )
        self.policy = TargetPolicy((self.origin,), True)
        self.transports = []

    async def asyncTearDown(self) -> None:
        self.stream_release.set()
        for transport in self.transports:
            await transport.close()
        await self.server.cleanup()

    def transport(
        self, *, cache=1024 * 1024, maximum=2 * 1024 * 1024, total=2, **kwargs
    ):
        transport = AiohttpTransport(
            target_policy=self.policy,
            limits=TransportLimits(min(0.5, total), total, cache, maximum, 4),
            base_url=self.origin,
            **kwargs,
        )
        self.transports.append(transport)
        return transport

    def step(self, path="/echo", *, method="POST", **kwargs):
        return RequestStep("one", "synthetic", method, path, **kwargs)

    async def handle(self, request):
        self.counts[request.path] += 1
        record = {
            "method": request.method,
            "path": request.raw_path,
            "headers": tuple(
                (name.decode(), value.decode()) for name, value in request.raw_headers
            ),
        }
        self.requests.append(record)
        if request.path == "/multipart":
            reader = await request.multipart()
            parts = []
            while (part := await reader.next()) is not None:
                parts.append(
                    {
                        "name": part.name,
                        "filename": part.filename,
                        "body": bytes(await part.read()),
                    }
                )
            record["parts"] = parts
            return web.json_response({"id": "synthetic-file-id"})
        record["body"] = await request.read()
        if request.path == "/redirect":
            return web.Response(
                status=302, headers={"Location": self.origin + "/redirect-destination"}
            )
        if request.path == "/drop":
            request.transport.close()
            return web.Response()
        if request.path == "/partial":
            response = web.StreamResponse(headers={"Content-Length": "100"})
            await response.prepare(request)
            await response.write(b"abc")
            request.transport.close()
            return response
        if request.path == "/wait":
            self.stream_started.set()
            await self.stream_release.wait()
            return web.Response(body=b"late")
        if request.path == "/sse":
            response = web.StreamResponse(
                headers={
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                }
            )
            await response.prepare(request)
            try:
                for event in (
                    b": ping\n\n",
                    b'event: message\ndata: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
                    b'event: token\ndata: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
                    b'event: usage\ndata: {"completion_tokens":1}\n\n',
                    b"event: done\ndata: [DONE]\n\n",
                ):
                    await response.write(event)
                    await asyncio.sleep(0.01)
                await response.write_eof()
            except (ConnectionResetError, RuntimeError):
                pass
            return response
        if request.path == "/chunks":
            response = web.StreamResponse()
            await response.prepare(request)
            try:
                for part in (b"first", b"second", b"third"):
                    await response.write(part)
                    await asyncio.sleep(0.025)
                await response.write_eof()
            except (ConnectionResetError, RuntimeError):
                pass
            return response
        if request.path == "/stream":
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(b"first")
            self.stream_started.set()
            await self.stream_release.wait()
            try:
                await response.write(b"last")
                await response.write_eof()
            except (ConnectionResetError, RuntimeError):
                pass
            return response
        if request.path == "/large":
            return web.Response(body=self.long_response)
        if request.path == "/gzip":
            return web.Response(
                body=gzip.compress(self.long_response),
                headers={"Content-Encoding": "gzip"},
            )
        if request.path == "/error":
            return web.Response(status=503, body=b"service error")
        if request.path == "/cookie":
            return web.Response(
                body=b"okay",
                headers={"Set-Cookie": "synthetic_session=secret-value; Path=/"},
            )
        if request.path == "/secret-echo":
            return web.Response(body=request.headers["Authorization"].encode())
        return web.json_response(
            {"answer": "synthetic answer", "nested_json": "[]"},
            headers=[("X-Tag", "one"), ("X-Tag", "two")],
        )

    async def test_real_json_query_duplicate_headers_and_response_facts(self):
        transport = self.transport()
        facts = await transport.send(
            self.step(
                "/echo?a=first",
                query=(NameValue("a", "second"), NameValue("empty", "")),
                headers=(NameValue("X-Tag", "one"), NameValue("X-Tag", "two")),
                body=RequestBody(BodyKind.JSON, {"question": "中文", "weather": "[]"}),
            )
        )
        self.assertEqual(facts.http_status, 200)
        self.assertTrue(facts.response_complete)
        self.assertFalse(facts.body_truncated)
        self.assertEqual(facts.json_body()["nested_json"], "[]")
        self.assertEqual(
            self.requests[0]["body"], '{"question":"中文","weather":"[]"}'.encode()
        )
        self.assertEqual(self.requests[0]["path"], "/echo?a=first&a=second&empty=")
        self.assertEqual(
            [
                value
                for name, value in self.requests[0]["headers"]
                if name.lower() == "x-tag"
            ],
            ["one", "two"],
        )
        self.assertEqual(
            [value for name, value in facts.headers if name.lower() == "x-tag"],
            ["one", "two"],
        )
        self.assertLessEqual(facts.response_headers_ms, facts.first_body_byte_ms)
        self.assertLessEqual(facts.first_body_byte_ms, facts.elapsed_ms)

    async def test_stream_observer_receives_timestamped_chunks_while_full_body_is_consumed(
        self,
    ):
        observations = []

        async def observe(chunk, elapsed_ms):
            observations.append((chunk, elapsed_ms))

        facts = await self.transport(cache=3).send(
            self.step("/chunks", method="GET"), chunk_observer=observe
        )

        self.assertEqual(facts.received_bytes, len(b"firstsecondthird"))
        self.assertEqual(
            b"".join(chunk for chunk, _ in observations), b"firstsecondthird"
        )
        self.assertGreaterEqual(len(observations), 2)
        self.assertEqual(
            sorted(time for _, time in observations), [time for _, time in observations]
        )
        self.assertTrue(
            all(time >= facts.response_headers_ms for _, time in observations)
        )
        self.assertTrue(facts.body_truncated)

    async def test_stream_observer_failure_is_a_safe_transport_error(self):
        async def observe(_chunk, _elapsed_ms):
            raise RuntimeError("must not be exposed")

        with self.assertRaises(TransportError) as raised:
            await self.transport().send(
                self.step("/chunks", method="GET"), chunk_observer=observe
            )

        self.assertEqual(raised.exception.code, "STREAM_OBSERVER_ERROR")
        self.assertNotIn("must not be exposed", str(raised.exception))

    async def test_stream_observer_timeout_keeps_response_incomplete(self):
        async def observe(_chunk, _elapsed_ms):
            await asyncio.sleep(0.1)

        with self.assertRaises(TransportError) as raised:
            await self.transport(total=0.02).send(
                self.step("/chunks", method="GET"), chunk_observer=observe
            )

        self.assertEqual(raised.exception.code, "REQUEST_TIMEOUT")
        self.assertFalse(raised.exception.details["response_complete"])

    async def test_http_workflow_attempt_records_streaming_metrics_without_body_text(
        self,
    ):
        from aiperf.application.http_workflow import HttpWorkflowAttempt
        from aiperf.protocols import GenerationProfile
        from aiperf.workflows import TransactionIdentity, WorkflowSpec

        step = self.step("/sse", method="GET")
        spec = WorkflowSpec(RequestSpec((step,)))
        adapter = HttpWorkflowAttempt(
            self.transport(),
            spec,
            identity=TransactionIdentity("run", 1, "case"),
            stream_profiles={
                "one": GenerationProfile(
                    model_id="qwen-fixture",
                    content_event_types=("token",),
                    usage_event_types=("usage",),
                    finish_event_types=("done",),
                    text_pointer="/choices/0/delta/content",
                    usage_pointer="/completion_tokens",
                )
            },
        )

        result = await adapter(step)
        generation = adapter.facts["one"]["generation"]

        self.assertTrue(result.protocol_complete)
        self.assertEqual(generation["ttft_ms"], generation["ttft_ms"])
        self.assertGreater(generation["ttft_ms"], 0)
        self.assertEqual(generation["output_tokens"]["source"], "server_usage")
        self.assertEqual(generation["output_tokens"]["token_count"], 1)
        self.assertNotIn("output_text", generation)
        self.assertNotIn("hello", repr(generation))

    async def test_form_text_binary_and_none_bodies_on_wire(self):
        cases = (
            (RequestBody(BodyKind.FORM, (("tag", "a"), ("tag", "b"))), b"tag=a&tag=b"),
            (RequestBody(BodyKind.TEXT, "中文"), "中文".encode()),
            (RequestBody(BodyKind.BINARY, b"\x00\xff"), b"\x00\xff"),
            (RequestBody(BodyKind.NONE), b""),
        )
        transport = self.transport()
        for body, expected in cases:
            with self.subTest(kind=body.kind):
                await transport.send(self.step(body=body))
                self.assertEqual(self.requests[-1]["body"], expected)

    async def test_managed_files_multifile_order_and_handles_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = AssetStore(Path(temporary) / "中文 assets")
            first = store.store(
                io.BytesIO(b"first original file"), filename="a.txt", max_bytes=1024
            )
            second = store.store(
                io.BytesIO(b"second original file"), filename="b.txt", max_bytes=1024
            )
            opened = []
            original_open = store.open

            def tracked_open(*args, **kwargs):
                handle = original_open(*args, **kwargs)
                opened.append(handle)
                return handle

            transport = self.transport(
                asset_store=store,
                assets={first.asset_id: first, second.asset_id: second},
            )
            with patch.object(store, "open", side_effect=tracked_open):
                facts = await transport.send(
                    self.step(
                        "/multipart",
                        body=RequestBody(
                            BodyKind.MULTIPART,
                            parts=(
                                MultipartPart("question", "example"),
                                MultipartPart("files", first.asset_id, True, "a.txt"),
                                MultipartPart("files", second.asset_id, True, "b.txt"),
                            ),
                        ),
                    )
                )
            self.assertEqual(facts.json_body()["id"], "synthetic-file-id")
            parts = self.requests[0]["parts"]
            self.assertEqual(
                [part["name"] for part in parts], ["question", "files", "files"]
            )
            self.assertEqual(
                [part["body"] for part in parts],
                [b"example", b"first original file", b"second original file"],
            )
            self.assertTrue(opened)
            self.assertTrue(all(handle.closed for handle in opened))

    async def test_multipart_text_is_real_multipart(self):
        await self.transport().send(
            self.step(
                "/multipart",
                body=RequestBody(
                    BodyKind.MULTIPART,
                    parts=(MultipartPart("tag", "one"), MultipartPart("tag", "two")),
                ),
            )
        )
        self.assertEqual(
            [part["body"] for part in self.requests[0]["parts"]], [b"one", b"two"]
        )

    async def test_cancelled_file_request_closes_open_asset_handles(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = AssetStore(Path(temporary) / "assets")
            asset = store.store(
                io.BytesIO(b"synthetic file"), filename="a.txt", max_bytes=1024
            )
            opened = []
            original_open = store.open

            def tracked_open(*args, **kwargs):
                handle = original_open(*args, **kwargs)
                opened.append(handle)
                return handle

            transport = self.transport(
                asset_store=store, assets={asset.asset_id: asset}
            )
            with patch.object(store, "open", side_effect=tracked_open):
                task = asyncio.create_task(
                    transport.send(
                        self.step(
                            "/wait",
                            body=RequestBody(
                                BodyKind.MULTIPART,
                                parts=(
                                    MultipartPart(
                                        "file", asset.asset_id, True, "a.txt"
                                    ),
                                ),
                            ),
                        )
                    )
                )
                try:
                    await asyncio.wait_for(self.stream_started.wait(), timeout=2)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            self.assertTrue(opened)
            self.assertTrue(all(handle.closed for handle in opened))
            self.assertEqual(self.counts["/wait"], 1)

    async def test_unknown_asset_missing_secret_and_unauthorized_target_send_nothing(
        self,
    ):
        transport = self.transport()
        requests = (
            self.step(
                body=RequestBody(
                    BodyKind.MULTIPART,
                    parts=(MultipartPart("file", "0" * 64, True, "a.txt"),),
                )
            ),
            self.step(headers=(NameValue("Authorization", "{{secrets.MISSING}}"),)),
            RequestStep("other", "example", "GET", "http://other.invalid:1234"),
        )
        for request in requests:
            with (
                self.subTest(request=request.step_id),
                self.assertRaises(TransportError),
            ):
                await transport.send(request)
        self.assertEqual(len(self.requests), 0)

    async def test_small_cache_consumes_entire_delayed_response(self):
        transport = self.transport(cache=2)
        task = asyncio.create_task(transport.send(self.step("/stream")))
        await self.stream_started.wait()
        await asyncio.sleep(0.02)
        self.assertFalse(task.done())
        self.stream_release.set()
        facts = await task
        self.assertEqual(facts.body, b"fi")
        self.assertEqual(facts.received_bytes, len(b"firstlast"))
        self.assertTrue(facts.response_complete)
        self.assertTrue(facts.body_truncated)
        self.assertGreaterEqual(facts.elapsed_ms, 15)

    async def test_full_artifact_is_saved_independently_of_small_response_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            capture = ResponseCapture(
                root, max_bytes=len(self.long_response), secret_literals=()
            )
            async with capture:
                facts = await self.transport(cache=8).send(
                    self.step("/large"), response_sink=capture.write
                )
            self.assertEqual(facts.body, self.long_response[:8])
            self.assertTrue(facts.body_truncated)
            self.assertTrue(facts.response_complete)
            self.assertTrue(capture.artifact.complete)
            self.assertEqual(capture.artifact.source_bytes, facts.received_bytes)
            self.assertEqual(
                (root / capture.artifact.storage_ref).read_bytes(), self.long_response
            )

    async def test_hard_response_limit_fails_instead_of_short_success(self):
        with self.assertRaises(TransportError) as raised:
            await self.transport(cache=8, maximum=16).send(self.step("/large"))
        self.assertEqual(raised.exception.code, "RESPONSE_TOO_LARGE")
        self.assertEqual(raised.exception.details["http_status"], 200)
        self.assertGreaterEqual(raised.exception.details["received_bytes"], 17)
        self.assertFalse(raised.exception.details["response_complete"])
        self.assertGreaterEqual(raised.exception.details["elapsed_ms"], 0)

    async def test_decompressed_response_is_counted_and_limited(self):
        facts = await self.transport(cache=32).send(self.step("/gzip"))
        self.assertEqual(facts.received_bytes, len(self.long_response))
        with self.assertRaises(TransportError) as raised:
            await self.transport(cache=8, maximum=16).send(self.step("/gzip"))
        self.assertEqual(raised.exception.code, "RESPONSE_TOO_LARGE")

    async def test_redirect_is_not_followed_and_http_error_is_returned_once(self):
        transport = self.transport()
        facts = await transport.send(self.step("/redirect", method="GET"))
        self.assertEqual(facts.http_status, 302)
        self.assertEqual(self.counts["/redirect-destination"], 0)
        facts = await transport.send(self.step("/error"))
        self.assertEqual(facts.http_status, 503)
        self.assertEqual(self.counts["/error"], 1)

    async def test_disconnected_get_is_not_retried_even_with_reused_connection(self):
        transport = self.transport()
        await transport.send(self.step("/echo", method="GET"))
        with self.assertRaises(TransportError) as raised:
            await transport.send(self.step("/drop", method="GET"))
        self.assertEqual(raised.exception.code, "CONNECTION_RESET")
        self.assertEqual(self.counts["/drop"], 1)

    async def test_partial_response_is_not_marked_complete(self):
        with self.assertRaises(TransportError) as raised:
            await self.transport().send(self.step("/partial"))
        self.assertEqual(raised.exception.code, "CONNECTION_RESET")

    async def test_timeout_and_cancellation_close_resources(self):
        with self.assertRaises(TransportError) as raised:
            await self.transport(total=0.05).send(self.step("/wait"))
        self.assertEqual(raised.exception.code, "REQUEST_TIMEOUT")
        task = asyncio.create_task(self.transport().send(self.step("/wait")))
        await asyncio.sleep(0.02)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_unavailable_endpoint_has_safe_connection_error(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            origin = "http://127.0.0.1:" + str(listener.getsockname()[1])
            transport = AiohttpTransport(
                target_policy=TargetPolicy((origin,), True),
                limits=TransportLimits(0.1, 0.5, 1024, 1024, 1),
            )
            async with transport:
                with self.assertRaises(TransportError) as raised:
                    await transport.send(
                        RequestStep(
                            "one",
                            "synthetic",
                            "GET",
                            origin + "/?token=synthetic-secret",
                        )
                    )
            # A bound socket without listen() can refuse immediately or time out
            # depending on the host TCP stack (notably on Windows).
            self.assertIn(raised.exception.code, {"CONNECT_ERROR", "CONNECT_TIMEOUT"})
            self.assertIsNone(raised.exception.details["http_status"])
            self.assertEqual(raised.exception.details["received_bytes"], 0)
            self.assertFalse(raised.exception.details["response_complete"])
            self.assertNotIn("synthetic-secret", str(raised.exception.to_dict()))
            self.assertNotIn(origin, str(raised.exception.to_dict()))

    async def test_stream_timeout_persists_partial_instead_of_complete_artifact(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            capture = ResponseCapture(root, max_bytes=1024, secret_literals=())
            with self.assertRaises(TransportError) as raised:
                async with capture:
                    await self.transport(total=0.1).send(
                        self.step("/stream"), response_sink=capture.write
                    )
            self.assertEqual(raised.exception.code, "REQUEST_TIMEOUT")
            self.assertEqual(raised.exception.details["http_status"], 200)
            self.assertEqual(raised.exception.details["received_bytes"], 5)
            self.assertFalse(raised.exception.details["response_complete"])
            self.assertGreater(raised.exception.details["elapsed_ms"], 0)
            self.assertFalse(capture.artifact.complete)
            self.assertEqual(
                (root / capture.artifact.storage_ref).read_bytes(), b"first"
            )

    async def test_step_timeout_can_shorten_but_not_extend_run_limit(self):
        with self.assertRaises(TransportError) as raised:
            await self.transport(total=1).send(self.step("/wait", timeout_seconds=0.05))
        self.assertEqual(raised.exception.code, "REQUEST_TIMEOUT")
        with self.assertRaises(TransportError) as raised:
            await self.transport(total=0.05).send(
                self.step("/wait", timeout_seconds=10)
            )
        self.assertEqual(raised.exception.code, "REQUEST_TIMEOUT")

    async def test_cookies_and_environment_proxy_are_not_reused(self):
        transport = self.transport()
        with patch.dict(
            "os.environ",
            {
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "NO_PROXY": "",
            },
        ):
            await transport.send(self.step("/cookie"))
            await transport.send(self.step("/echo"))
        self.assertFalse(
            any(
                name.lower() == "cookie" for name, value in self.requests[-1]["headers"]
            )
        )

    async def test_secret_injection_and_redacted_response_artifact(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            transport = self.transport(secrets={"AUTH": "Bearer synthetic-auth-value"})
            capture = ResponseCapture(
                root, max_bytes=1024, secret_literals=(b"synthetic-auth-value",)
            )
            async with capture:
                facts = await transport.send(
                    self.step(
                        "/secret-echo",
                        headers=(NameValue("Authorization", "{{secrets.AUTH}}", True),),
                    ),
                    response_sink=capture.write,
                )
            self.assertEqual(facts.http_status, 200)
            self.assertEqual(
                (root / capture.artifact.storage_ref).read_bytes(), b"Bearer [REDACTED]"
            )
            self.assertNotIn("synthetic-auth-value", repr(facts))

    async def test_sink_failure_and_slow_sink_are_explicit(self):
        async def broken(chunk):
            raise RuntimeError("synthetic-secret")

        with self.assertRaises(TransportError) as raised:
            await self.transport().send(self.step(), response_sink=broken)
        self.assertEqual(raised.exception.code, "CAPTURE_WRITE_ERROR")
        self.assertNotIn("synthetic-secret", str(raised.exception))

        async def slow(chunk):
            await asyncio.sleep(1)

        with self.assertRaises(TransportError) as raised:
            await self.transport(total=0.05).send(self.step(), response_sink=slow)
        self.assertEqual(raised.exception.code, "REQUEST_TIMEOUT")

    async def test_context_manager_owns_session_and_closed_transport_rejects_send(self):
        transport = self.transport()
        async with transport:
            await transport.send(self.step())
        self.assertTrue(transport.closed)
        self.assertTrue(transport._session.closed)
        await transport.close()
        with self.assertRaises(TransportError):
            await transport.send(self.step())

    async def test_tls_verification_cannot_be_disabled(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with self.assertRaises(ValueError):
            self.transport(ssl_context=context)
