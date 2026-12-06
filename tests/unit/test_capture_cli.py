from contextlib import redirect_stdout
from dataclasses import asdict
import io
import json
from unittest.mock import patch
import unittest

from aiperf.cli import execute_job, main
from aiperf.packages import PackageLimits
from tests.unit import test_local_cli as fixtures


class CaptureCliTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.LocalCliTests.asyncSetUp
    asyncTearDown = fixtures.LocalCliTests.asyncTearDown
    upload = fixtures.LocalCliTests.upload
    call = fixtures.LocalCliTests.call
    write_config = fixtures.LocalCliTests.write_config

    async def test_cli_run_summary_export_and_independent_validate(self):
        config = self.write_config()
        workspace = self.root / "workspace"
        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            await execute_job(config, workspace)
        limits = self.root / "limits.json"
        limits.write_text(
            json.dumps(asdict(PackageLimits(100, 1048576, 8388608, 10485760, 100)))
        )
        output = self.root / "capture.zip"
        for args in (
            ["summary", "--workspace", str(workspace), "--run-id", "local"],
            [
                "export-capture",
                "--workspace",
                str(workspace),
                "--run-id",
                "local",
                "--output",
                str(output),
                "--limits",
                str(limits),
                "--include-assets",
            ],
            ["validate-capture", "--package", str(output), "--limits", str(limits)],
        ):
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(main(args), 0)
            data = json.loads(stdout.getvalue())
            self.assertEqual(data["run_id"], "local")
            self.assertNotIn("synthetic-secret", stdout.getvalue())
        self.assertEqual(len(self.calls), 2)

    async def test_configured_total_capture_limit_is_enforced(self):
        config = self.write_config()
        document = json.loads(config.read_text())
        document["effect"]["max_capture_bytes"] = 1
        config.write_text(json.dumps(document))
        with patch.dict("os.environ", {"AIPERF_TEST_KEY": "synthetic-secret"}):
            result = await execute_job(config, self.root / "workspace")
        self.assertEqual(result.failed_cases, 1)
        self.assertEqual(self.calls, [])
