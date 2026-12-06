"""Load and run the shared local effect and performance configuration."""

import asyncio
import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory

from aiperf.application.effect import EffectCoordinator
from aiperf.application.performance import PerformanceConfig, PerformanceCoordinator
from aiperf.application.policies import RetryPolicy
from aiperf.application.serialization import decode_workflow, only_keys
from aiperf.assets import AssetStore
from aiperf.datasets import DatasetCatalog, DatasetFormat, iter_dataset_cases
from aiperf.persistence.capture import _disk_call
from aiperf.persistence.run_store import RunStore
from aiperf.transport import AiohttpTransport, TargetPolicy, TransportLimits
from aiperf.workflows.models import identifier, positive_number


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


def validate_job(config: dict):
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
    identifier(config["run_id"])
    workflow = decode_workflow(config["workflow"])
    dataset = config["dataset"]
    only_keys(dataset, {"path", "dataset_id", "format", "max_cases"})
    maximum = dataset["max_cases"]
    if type(maximum) is not int or not 1 <= maximum <= 100000:
        raise ValueError("dataset max_cases must be in 1..100000")
    if ("path" in dataset) == ("dataset_id" in dataset):
        raise ValueError("dataset must select exactly one of path or dataset_id")
    if "path" in dataset:
        if "format" not in dataset:
            raise ValueError("path datasets require an explicit format")
        DatasetFormat(dataset["format"])
    elif "format" in dataset:
        DatasetFormat(dataset["format"])
    only_keys(
        config["target"],
        {"allowed_origins", "authorization_acknowledged", "base_url", "ca_file"},
    )
    target = config["target"]
    if not isinstance(target["allowed_origins"], list):
        raise TypeError("allowed_origins must be a list")
    policy = TargetPolicy(
        tuple(target["allowed_origins"]), target["authorization_acknowledged"]
    )
    limits = TransportLimits(**config["limits"])
    if target.get("base_url") is not None:
        policy.check(target["base_url"])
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
        concurrency = settings.get("concurrency", 1)
        if type(concurrency) is not int or not 1 <= concurrency <= 100:
            raise ValueError("concurrency must be in 1..100")
        positive_number(settings["transaction_timeout_seconds"])
        size = settings["capture_limit_bytes"]
        total = settings.get("max_capture_bytes")
        if (
            type(size) is not int
            or size < 1
            or (total is not None and (type(total) is not int or total < 1))
        ):
            raise ValueError("capture limits must be positive integers")
        retry = dict(settings["retry"])
        if "retryable_conditions" in retry:
            retry["retryable_conditions"] = tuple(retry["retryable_conditions"])
        settings = dict(settings, retry=RetryPolicy(**retry))
    else:
        if any(policy.response_check is not None for policy in workflow.policies):
            raise ValueError("performance cannot carry a business response check")
        if "effect" in config:
            raise ValueError(
                "performance cannot carry effect/retry/recovery configuration"
            )
        settings = PerformanceConfig(**config["performance"])
    return workflow, policy, limits, settings


def load_job(path: Path, workspace: Path, *, document: dict | None = None):
    if not path.is_absolute() or not workspace.is_absolute():
        raise ValueError("config and workspace paths must be absolute")
    path = path.resolve(strict=True)
    root = path.parent
    config = read_json(path) if document is None else document
    workflow, policy, limits, settings = validate_job(config)
    target = config["target"]
    maximum = config["dataset"]["max_cases"]
    cases = []

    def append_cases(source: Path, source_format: DatasetFormat, dataset_root: Path):
        for case in iter_dataset_cases(
            source, source_format, dataset_root=dataset_root
        ):
            if len(cases) == maximum:
                raise ValueError("dataset exceeds configured case limit")
            cases.append(case)

    if "dataset_id" in config["dataset"]:
        catalog = DatasetCatalog(workspace / "datasets")
        record = catalog.get(config["dataset"]["dataset_id"])
        if (
            "format" in config["dataset"]
            and DatasetFormat(config["dataset"]["format"]) is not record.source_format
        ):
            raise ValueError("dataset format does not match its catalog record")
        source_bytes = catalog.read_source(record.dataset_id)
        with TemporaryDirectory(prefix="aiperf-catalog-source-") as temporary:
            dataset_root = Path(temporary).resolve()
            source = dataset_root / ("source." + record.source_format.value)
            source.write_bytes(source_bytes)
            append_cases(source, record.source_format, dataset_root)
    else:
        append_cases(
            relative_file(root, config["dataset"]["path"]),
            DatasetFormat(config["dataset"]["format"]),
            root,
        )
    if not cases:
        raise ValueError("dataset is empty")
    store = AssetStore(workspace / "assets")
    assets = {}
    inputs = config.get("asset_inputs", [])
    if not isinstance(inputs, list):
        raise TypeError("asset_inputs must be a list")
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
    return config, tuple(cases), workflow, transport, settings


async def execute_job(
    path: Path,
    workspace: Path,
    *,
    resume: bool = False,
    parent_run_id: str | None = None,
    document: dict | None = None,
):
    config, cases, workflow, transport, settings = await _disk_call(
        load_job, path, workspace, document=document
    )
    if config["test_kind"] == "performance" and resume:
        raise ValueError("performance cannot resume; create a new run")
    lineage = None
    if parent_run_id is not None:
        from aiperf.application.serialization import case_document, workflow_document
        from aiperf.persistence.run_store import canonical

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
        try:
            async with transport:
                if config["test_kind"] == "effect":
                    summary = await EffectCoordinator(
                        workflow, transport, store, **settings
                    ).run(config["run_id"], cases, resume=resume, lineage=lineage)
                else:
                    summary = await PerformanceCoordinator(
                        workflow, transport, store, settings
                    ).run(config["run_id"], cases)
        except asyncio.CancelledError:
            # The coordinators handle active workers. Cover cancellations during
            # checkpoint setup as well, while this process still owns the Run.
            if await _disk_call(store.status) == "running":
                await _disk_call(store.set_status, "interrupted")
            raise
    return summary
