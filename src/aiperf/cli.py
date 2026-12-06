"""Local Python CLI; no Web runtime or shell execution required."""

import argparse
import asyncio
from dataclasses import asdict, replace
import json
import hashlib
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import sys

from aiperf.application.effect import EffectCoordinator
from aiperf.application.performance import PerformanceConfig, PerformanceCoordinator
from aiperf.application.policies import RetryPolicy
from aiperf.application.serialization import decode_workflow, only_keys
from aiperf.assets import AssetStore
from aiperf.datasets import DatasetFormat, iter_dataset_cases
from aiperf.errors import AIperfError
from aiperf.persistence.run_store import RunStore
from aiperf.transport import AiohttpTransport, TargetPolicy, TransportLimits


def read_json(path: Path, max_bytes: int = 4 * 1024 * 1024):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON keys")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError("nonfinite JSON number")

    with path.open("rb") as source:
        data = source.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("configuration exceeds size limit")
    return json.loads(
        data.decode("utf-8-sig"),
        object_pairs_hook=pairs,
        parse_constant=invalid_constant,
    )


def relative_file(root: Path, reference: str) -> Path:
    if not isinstance(reference, str) or not reference or "\x00" in reference:
        raise ValueError("invalid relative file reference")
    normalized = reference.replace("\\", "/")
    parts = PurePosixPath(normalized)
    windows = PureWindowsPath(reference)
    if (
        parts.is_absolute()
        or windows.drive
        or windows.root
        or ".." in parts.parts
        or ":" in normalized
    ):
        raise ValueError("file reference must remain below the configuration directory")
    resolved = root.joinpath(*parts.parts).resolve(strict=True)
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError("file reference is unavailable or outside its root")
    return resolved


def load_job(path: Path, workspace: Path):
    if not path.is_absolute() or not workspace.is_absolute():
        raise ValueError("config and workspace paths must be absolute")
    path = path.resolve(strict=True)
    root = path.parent
    config = read_json(path)
    only_keys(
        config,
        {
            "format",
            "test_kind",
            "run_id",
            "dataset",
            "workflow",
            "target",
            "limits",
            "credential_env",
            "asset_inputs",
            "effect",
            "performance",
        },
    )
    if config["format"] != "aiperf-local/1" or config["test_kind"] not in {
        "effect",
        "performance",
    }:
        raise ValueError("unsupported local execution format or mode")
    from aiperf.workflows.models import identifier

    identifier(config["run_id"])
    workflow = decode_workflow(config["workflow"])
    only_keys(config["dataset"], {"path", "format", "max_cases"})
    maximum = config["dataset"]["max_cases"]
    if type(maximum) is not int or not 1 <= maximum <= 100000:
        raise ValueError("dataset max_cases must be in 1..100000")
    cases = []
    for case in iter_dataset_cases(
        relative_file(root, config["dataset"]["path"]),
        DatasetFormat(config["dataset"]["format"]),
        dataset_root=root,
    ):
        if len(cases) == maximum:
            raise ValueError("dataset exceeds configured case limit")
        cases.append(case)
    if not cases:
        raise ValueError("dataset is empty")
    store = AssetStore(workspace / "assets")
    assets = {}
    inputs = config.get("asset_inputs", [])
    if not isinstance(inputs, list):
        raise ValueError("asset_inputs must be a list")
    fields = set()
    for item in inputs:
        only_keys(item, {"field", "max_bytes"})
        name = item["field"]
        if (
            not isinstance(name, str)
            or not name
            or name in fields
            or type(item["max_bytes"]) is not int
            or item["max_bytes"] < 1
        ):
            raise ValueError("asset input fields must be distinct with positive limits")
        fields.add(name)
        for index, case in enumerate(cases):
            value = case.values.get(name)
            references = value if isinstance(value, list) else [value]
            imported = []
            for reference in references:
                source = relative_file(root, reference)
                with source.open("rb") as handle:
                    asset = store.store(
                        handle, filename=source.name, max_bytes=item["max_bytes"]
                    )
                assets[asset.asset_id] = asset
                imported.append(asset.asset_id)
            values = dict(case.values)
            values[name] = imported if isinstance(value, list) else imported[0]
            cases[index] = replace(case, values=values)
    only_keys(
        config["target"],
        {"allowed_origins", "authorization_acknowledged", "base_url", "ca_file"},
    )
    target = config["target"]
    policy = TargetPolicy(
        tuple(target["allowed_origins"]), target["authorization_acknowledged"]
    )
    limits = TransportLimits(**config["limits"])
    credentials = config.get("credential_env", {})
    if not isinstance(credentials, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in credentials.items()
    ):
        raise ValueError(
            "credential_env must map credential names to environment names"
        )
    secrets = {}
    for name, variable in credentials.items():
        value = os.environ.get(variable)
        if not value:
            raise ValueError(
                "required local credential environment variable is unavailable"
            )
        secrets[name] = value
    ssl_context = None
    if "ca_file" in target:
        import ssl

        ssl_context = ssl.create_default_context(
            cafile=str(relative_file(root, target["ca_file"]))
        )
    transport = AiohttpTransport(
        target_policy=policy,
        limits=limits,
        base_url=target.get("base_url"),
        secrets=secrets,
        asset_store=store,
        assets=assets,
        ssl_context=ssl_context,
    )
    if config["test_kind"] == "effect":
        if "performance" in config:
            raise ValueError("effect cannot carry performance configuration")
        settings = config["effect"]
        only_keys(
            settings,
            {
                "retry",
                "transaction_timeout_seconds",
                "capture_limit_bytes",
                "concurrency",
                "max_capture_bytes",
            },
        )
        retry = dict(settings["retry"])
        if "retryable_conditions" in retry:
            retry["retryable_conditions"] = tuple(retry["retryable_conditions"])
        settings = dict(settings, retry=RetryPolicy(**retry))
    else:
        if "effect" in config:
            raise ValueError(
                "performance cannot carry effect/retry/recovery configuration"
            )
        settings = PerformanceConfig(**config["performance"])
    return config, tuple(cases), workflow, transport, settings


async def execute_job(
    path: Path,
    workspace: Path,
    *,
    resume: bool = False,
    parent_run_id: str | None = None,
):
    config, cases, workflow, transport, settings = await asyncio.to_thread(
        load_job, path, workspace
    )
    if config["test_kind"] == "performance" and resume:
        raise ValueError("performance cannot resume; create a new run")
    lineage = None
    if parent_run_id is not None:
        from aiperf.application.serialization import case_document, workflow_document
        from aiperf.persistence.run_store import canonical
        from aiperf.workflows.models import identifier

        identifier(parent_run_id)
        if (
            resume
            or config["test_kind"] != "effect"
            or config["run_id"] == parent_run_id
        ):
            raise ValueError("failed rerun requires a new effect run")
        parent_root = workspace / "runs" / parent_run_id
        if not (parent_root / "run.sqlite3").is_file():
            raise ValueError("parent run is unavailable")
        with RunStore(parent_root) as parent:
            source, digest = parent.snapshot()
            if (
                source.get("format") != "aiperf-local-effect/1"
                or canonical(source["workflow"])
                != canonical(workflow_document(workflow))
                or canonical(source["cases"])
                != canonical([case_document(c) for c in cases])
                or canonical(source["transport"])
                != canonical(transport.configuration_facts())
            ):
                raise ValueError("failed rerun inputs must match the parent run")
            selected = []
            attempts = {}
            for case in cases:
                history = parent.attempts(case.case_id)
                if not any(item["status"] == "completed" for item in history):
                    selected.append(case)
                    attempts[case.case_id] = [item["attempt_index"] for item in history]
            if not selected:
                raise ValueError("parent run has no failed or unfinished cases")
            cases = tuple(selected)
            lineage = {
                "parent_run_id": parent_run_id,
                "root_run_id": (source.get("lineage") or {}).get(
                    "root_run_id", parent_run_id
                ),
                "parent_snapshot_sha256": digest,
                "source_attempts": attempts,
                "source_dataset_sha256": hashlib.sha256(
                    canonical(source["cases"])
                ).hexdigest(),
            }
    with RunStore(workspace / "runs" / config["run_id"]) as store:
        if resume:
            from aiperf.application.serialization import case_document
            from aiperf.persistence.run_store import canonical

            source, _ = store.snapshot()
            if source.get("lineage"):
                expected = source["lineage"]["source_dataset_sha256"]
                if (
                    hashlib.sha256(
                        canonical([case_document(c) for c in cases])
                    ).hexdigest()
                    != expected
                ):
                    raise ValueError("failed rerun source dataset changed")
                selected_ids = {c["case_id"] for c in source["cases"]}
                cases = tuple(c for c in cases if c.case_id in selected_ids)
        async with transport:
            if config["test_kind"] == "effect":
                summary = await EffectCoordinator(
                    workflow, transport, store, **settings
                ).run(config["run_id"], cases, resume=resume, lineage=lineage)
            else:
                summary = await PerformanceCoordinator(
                    workflow, transport, store, settings
                ).run(config["run_id"], cases)
    return summary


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
        ),
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--parent-run-id")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--package", type=Path)
    parser.add_argument("--limits", type=Path)
    parser.add_argument("--include-assets", action="store_true")
    parser.add_argument("--allow-missing", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "validate-capture":
            from aiperf.packages.common import PackageLimits
            from aiperf.packages.validation import validate_capture

            if (
                args.package is None
                or args.limits is None
                or not args.limits.is_absolute()
            ):
                raise ValueError(
                    "validation requires package and absolute limits paths"
                )
            result = validate_capture(
                args.package, PackageLimits(**read_json(args.limits))
            )
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.workspace is None or not args.workspace.is_absolute():
            raise ValueError("workspace must be an absolute path")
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
