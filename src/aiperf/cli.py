"""Local Python CLI; no Web runtime or shell execution required."""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

from aiperf.application.local_job import execute_job, load_job, read_json, relative_file
from aiperf.assets import AssetStore
from aiperf.errors import AIperfError
from aiperf.persistence.run_store import RunStore

__all__ = ["load_job", "main", "read_json", "relative_file"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="AI-PERF local offline API execution")
    parser.add_argument(
        "command",
        choices=(
            "run",
            "resume",
            "rerun-failed",
            "inspect",
            "summary",
            "export-capture",
            "validate-capture",
            "validate-task",
            "export-task",
            "serve",
        ),
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--run-id")
    parser.add_argument("--parent-run-id")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--package", type=Path)
    parser.add_argument("--limits", type=Path)
    parser.add_argument("--minimum-worker-version")
    parser.add_argument("--app-version", default="0.1.0")
    parser.add_argument("--engine-version", default="0.1.0")
    parser.add_argument("--include-assets", action="store_true")
    parser.add_argument("--allow-missing", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command in {"validate-capture", "validate-task"}:
            from aiperf.packages.common import PackageLimits

            if args.command == "validate-capture":
                from aiperf.packages.validation import validate_capture

                validator = validate_capture
            else:
                from aiperf.packages.task_validation import validate_task_package

                validator = validate_task_package

            if (
                args.package is None
                or args.limits is None
                or not args.limits.is_absolute()
            ):
                raise ValueError(
                    "validation requires package and absolute limits paths"
                )
            result = validator(args.package, PackageLimits(**read_json(args.limits)))
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "export-task":
            from aiperf.packages.common import PackageLimits
            from aiperf.packages.task_export import export_task_package

            if (
                args.config is None
                or not args.config.is_absolute()
                or args.workspace is None
                or not args.workspace.is_absolute()
                or args.output is None
                or not args.output.is_absolute()
                or args.limits is None
                or not args.limits.is_absolute()
                or not args.minimum_worker_version
            ):
                raise ValueError(
                    "task export requires absolute config, workspace, output, limits and minimum worker version"
                )
            result = export_task_package(
                args.config,
                args.workspace,
                args.output,
                PackageLimits(**read_json(args.limits)),
                minimum_worker_version=args.minimum_worker_version,
                app_version=args.app_version,
                engine_version=args.engine_version,
            )
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.workspace is None or not args.workspace.is_absolute():
            raise ValueError("workspace must be an absolute path")
        if args.command == "serve":
            if not 1024 <= args.port <= 65535:
                parser.error("--port must be in 1024..65535")
            try:
                import uvicorn

                from aiperf.web.app import create_app
            except ImportError:
                parser.error("serve requires the ai-perf[web] extra")
            uvicorn.run(
                create_app(args.workspace),
                host="127.0.0.1",
                port=args.port,
                workers=1,
                proxy_headers=False,
                access_log=False,
            )
            return 0
        if args.command in {"inspect", "summary", "export-capture"}:
            from aiperf.workflows.models import identifier

            identifier(args.run_id)
            if not (args.workspace / "runs" / args.run_id / "run.sqlite3").is_file():
                raise ValueError("run is unavailable")
            with RunStore(args.workspace / "runs" / args.run_id) as store:
                if args.command == "summary":
                    from aiperf.reporting import summarize

                    result = summarize(store)
                elif args.command == "export-capture":
                    from aiperf.packages import PackageLimits, export_capture

                    if (
                        args.output is None
                        or args.limits is None
                        or not args.limits.is_absolute()
                    ):
                        raise ValueError(
                            "export requires an output and absolute limits path"
                        )
                    result = export_capture(
                        store,
                        args.output,
                        PackageLimits(**read_json(args.limits)),
                        include_assets=args.include_assets,
                        asset_store=AssetStore(args.workspace / "assets"),
                        allow_missing=args.allow_missing,
                    )
                else:
                    result = {"records": store.records()}
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.config is None:
            raise ValueError("config is required")
        if args.command == "rerun-failed" and args.parent_run_id is None:
            raise ValueError("failed rerun requires a parent run")
        if args.command != "rerun-failed" and args.parent_run_id is not None:
            raise ValueError("parent run only applies to failed rerun")
        result = asyncio.run(
            execute_job(
                args.config,
                args.workspace,
                resume=args.command == "resume",
                parent_run_id=args.parent_run_id,
            )
        )
        print(json.dumps(asdict(result), ensure_ascii=False))
        return (
            0
            if getattr(result, "failed_cases", 0) == 0
            and getattr(result, "blocked_cases", 0) == 0
            and getattr(result, "failed_count", 0) == 0
            and getattr(result, "cancelled_count", 0) == 0
            and getattr(result, "status", "completed") == "completed"
            else 1
        )
    except KeyboardInterrupt:
        print(
            '{"code":"CANCELLED","message":"Run interrupted; committed records are retained"}',
            file=sys.stderr,
        )
        return 130
    except (
        AIperfError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        AttributeError,
        IndexError,
    ) as error:
        # Raw validation/library exceptions can contain credentials and paths.
        code = error.code if isinstance(error, AIperfError) else "LOCAL_CONFIG_ERROR"
        print(
            json.dumps(
                {
                    "code": code,
                    "message": "Local execution failed; check configuration and run records",
                }
            ),
            file=sys.stderr,
        )
        return 2
