import asyncio
from copy import deepcopy
from dataclasses import replace
import unittest

from aiperf.datasets.models import DatasetCase
from aiperf.errors import AIperfError
from aiperf.requests import (
    BodyKind,
    MultipartPart,
    NameValue,
    RequestBody,
    RequestSpec,
    RequestStep,
)
from aiperf.workflows import (
    ResponseExtraction,
    StepBinding,
    StepPolicy,
    StepResponse,
    TransactionIdentity,
    WorkflowRunner,
    WorkflowSpec,
)


def case(case_id="one", **values):
    return DatasetCase(
        case_id, 1, values, None, None, None, None, None, None, None, None, {}
    )


def two_step():
    return WorkflowSpec(
        RequestSpec(
            (
                RequestStep(
                    "upload",
                    "upload",
                    "POST",
                    "/upload",
                    body=RequestBody(BodyKind.JSON, {"question": ""}),
                ),
                RequestStep(
                    "call",
                    "call",
                    "POST",
                    "/call",
                    body=RequestBody(
                        BodyKind.JSON,
                        {"file_id": "", "question": "", "userinput.query": ""},
                    ),
                ),
            )
        ),
        (
            StepBinding("upload", "/values/question", "json_body", "/question"),
            StepBinding(
                "call",
                "",
                "json_body",
                "/file_id",
                source_step="upload",
                source_name="file_id",
            ),
            StepBinding("call", "/values/question", "json_body", "/question"),
            StepBinding("call", "/values/question", "json_body", "/userinput.query"),
        ),
        (ResponseExtraction("upload", "file_id", "/data/id"),),
    )


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def run_spec(self, spec, send, data=None, timeout=1):
        data = data or case(question="hello")
        return await WorkflowRunner(spec).run(
            data,
            TransactionIdentity("run", 1, data.case_id),
            send,
            timeout_seconds=timeout,
        )

    async def test_upload_extract_bind_and_template_case_unchanged(self):
        spec = two_step()
        original = deepcopy(spec)
        requests = []

        async def send(step):
            requests.append(step)
            return StepResponse(200, body_json={"data": {"id": "opaque-id"}})

        for _ in range(2):
            result = await self.run_spec(spec, send)
            self.assertTrue(result.success)
        self.assertEqual(
            requests[-1].body.value,
            {"file_id": "opaque-id", "question": "hello", "userinput.query": "hello"},
        )
        self.assertEqual(spec, original)

    async def test_concurrent_transactions_do_not_mix_ids(self):
        spec = two_step()
        checked = []

        def callback():
            async def send(step):
                if step.step_id == "upload":
                    question = step.body.value["question"]
                    await asyncio.sleep(0.02 if question == "a" else 0)
                    return StepResponse(
                        200, body_json={"data": {"id": question + "-id"}}
                    )
                checked.append(step.body.value)
                return StepResponse(200)

            return send

        results = await asyncio.gather(
            *(
                self.run_spec(spec, callback(), case(name, question=name))
                for name in ("a", "b")
            )
        )
        self.assertTrue(all(r.success for r in results))
        self.assertEqual({v["file_id"] for v in checked}, {"a-id", "b-id"})
        self.assertTrue(all(v["file_id"] == v["question"] + "-id" for v in checked))

    async def test_missing_null_empty_wrong_type_id_stops_second_request(self):
        for body in (
            {},
            {"data": {"id": None}},
            {"data": {"id": ""}},
            {"data": {"id": []}},
            {"data": {"id": 42}},
        ):
            calls = []

            async def send(step):
                calls.append(step.step_id)
                return StepResponse(200, body_json=body)

            result = await self.run_spec(two_step(), send)
            self.assertEqual(calls, ["upload"])
            self.assertEqual(result.error_code, "EXTRACTION_ERROR")
            self.assertEqual(result.steps[-1].status, "skipped")

    async def test_native_types_json_string_and_escaped_pointer(self):
        step = RequestStep(
            "call",
            "call",
            "POST",
            "/",
            body=RequestBody(BodyKind.JSON, {"a/b": {"~x": [None]}, "s": ""}),
        )
        spec = WorkflowSpec(
            RequestSpec((step,)),
            (
                StepBinding("call", "/values/object", "json_body", "/a~1b/~0x/0"),
                StepBinding(
                    "call", "/values/object", "json_body", "/s", encoding="json_string"
                ),
            ),
        )
        requests = []

        async def send(request):
            requests.append(request)
            return StepResponse(200)

        await self.run_spec(
            spec, send, case(object={"number": 1, "null": None, "text": "[]"})
        )
        self.assertEqual(
            requests[0].body.value["a/b"]["~x"][0],
            {"number": 1, "null": None, "text": "[]"},
        )
        self.assertEqual(
            requests[0].body.value["s"], '{"number":1,"null":null,"text":"[]"}'
        )

    async def test_ordered_targets_and_managed_files_preserve_duplicates(self):
        step = RequestStep(
            "s",
            "s",
            "POST",
            "/",
            query=(NameValue("q", "a"), NameValue("q", "b")),
            headers=(NameValue("X", "a"), NameValue("X", "b")),
            body=RequestBody(
                BodyKind.MULTIPART,
                parts=(
                    MultipartPart("files", "old", True, "a.txt"),
                    MultipartPart("files", "old", True, "b.txt"),
                ),
            ),
        )
        bindings = tuple(
            StepBinding("s", f"/values/{name}", kind, target_index=index)
            for name, kind, index in (
                ("q", "query", 1),
                ("h", "header", 0),
                ("a", "multipart", 0),
                ("b", "multipart", 1),
            )
        )
        requests = []

        async def send(request):
            requests.append(request)
            return StepResponse(200)

        result = await self.run_spec(
            WorkflowSpec(RequestSpec((step,)), bindings),
            send,
            case(q="new", h="header", a="a" * 64, b="b" * 64),
        )
        self.assertTrue(result.success)
        self.assertEqual([v.value for v in requests[0].query], ["a", "new"])
        self.assertEqual(
            [v.value for v in requests[0].body.parts], ["a" * 64, "b" * 64]
        )

    async def test_header_extraction_case_insensitive_and_ambiguity_rejected(self):
        spec = replace(
            two_step(),
            extractions=(
                ResponseExtraction(
                    "upload", "file_id", source="header", header_name="X-Id"
                ),
            ),
        )
        for headers, success in (
            ((("x-ID", "id"),), True),
            ((("X-ID", "one"), ("x-id", "two")), False),
            ((), False),
        ):

            async def send(step):
                return StepResponse(200, headers=headers)

            self.assertEqual((await self.run_spec(spec, send)).success, success)

    async def test_http_protocol_and_callback_failures_have_no_retries(self):
        for response in (
            StepResponse(503),
            StepResponse(200, protocol_complete=False),
            StepResponse(None, error_code="CONNECT_ERROR"),
        ):
            calls = []

            async def send(step):
                calls.append(step.step_id)
                return response

            result = await self.run_spec(two_step(), send)
            self.assertFalse(result.success)
            self.assertEqual(calls, ["upload"])

    async def test_callback_exception_and_result_repr_do_not_leak_contents(self):
        async def send(step):
            raise AIperfError(
                "CONNECT_ERROR", "synthetic-secret", {"body": "synthetic-secret"}
            )

        result = await self.run_spec(two_step(), send)
        self.assertNotIn("synthetic-secret", repr(result))
        response = StepResponse(
            200, headers=(("Cookie", "synthetic-secret"),), body_json="synthetic-secret"
        )
        self.assertNotIn("synthetic-secret", repr(response))

    async def test_timeout_and_cancel_never_send_later_steps(self):
        started = asyncio.Event()
        calls = []

        async def send(step):
            calls.append(step.step_id)
            started.set()
            await asyncio.Event().wait()

        result = await self.run_spec(two_step(), send, timeout=0.01)
        self.assertEqual(result.error_code, "WORKFLOW_TIMEOUT")
        self.assertEqual(calls, ["upload"])
        task = asyncio.create_task(self.run_spec(two_step(), send))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_binding_type_missing_value_and_array_index_errors_prevent_send(self):
        step = RequestStep("s", "s", "POST", "/", query=(NameValue("x", ""),))
        for pointer in ("/values/missing", "/values/object"):
            spec = WorkflowSpec(
                RequestSpec((step,)),
                (StepBinding("s", pointer, "query", target_index=0),),
            )

            async def send(request):
                self.fail("invalid request must not be sent")

            self.assertEqual(
                (await self.run_spec(spec, send, case(object={}))).error_code,
                "BINDING_ERROR",
            )

    def test_invalid_definitions_fail_early(self):
        spec = two_step()
        bad = (
            lambda: replace(spec, bindings=spec.bindings + (spec.bindings[0],)),
            lambda: replace(
                spec,
                bindings=(
                    StepBinding(
                        "upload",
                        "",
                        "json_body",
                        "/question",
                        source_step="call",
                        source_name="file_id",
                    ),
                ),
            ),
            lambda: replace(
                spec,
                bindings=(
                    StepBinding("call", "/values/a", "json_body", ""),
                    spec.bindings[-1],
                ),
            ),
            lambda: replace(
                spec,
                bindings=(StepBinding("call", "/values/a", "header", target_index=0),),
            ),
            lambda: StepBinding("call", "/bad~2", "json_body"),
            lambda: replace(spec, policies=(StepPolicy("unknown"),)),
            lambda: replace(spec, extractions=spec.extractions * 2),
        )
        for factory in bad:
            with self.assertRaises(ValueError):
                factory()
