"""Load and run the shared local effect and performance configuration."""

import asyncio
import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from types import MappingProxyType

from aiperf.application.effect import EffectCoordinator
from aiperf.application.performance import PerformanceConfig, PerformanceCoordinator
from aiperf.application.policies import RetryPolicy
from aiperf.application.serialization import decode_workflow, only_keys
from aiperf.assets import AssetRecord, AssetStore
from aiperf.datasets import (
    DatasetCase,
    DatasetCatalog,
    DatasetFormat,
    iter_dataset_cases,
)
from aiperf.persistence.capture import _disk_call
from aiperf.persistence.run_store import RunStore
from aiperf.protocols import CVMetricProfile
from aiperf.tokenization.catalog import TokenizerProfileCatalog, TokenizerProfileRecord
from aiperf.transport import AiohttpTransport, TargetPolicy, TransportLimits
from aiperf.workflows.models import identifier, positive_number


@dataclass(frozen=True, slots=True)
class PreparedExportJob:
    """Validated, immutable local inputs for task-package export."""

    config: Mapping[str, object]
    cases: tuple[DatasetCase, ...]
    workflow: object
    settings: object
    stream_profiles: Mapping[str, object]
    cv_profiles: Mapping[str, object]
    assets: Mapping[str, AssetRecord]
    tokenizer_profiles: tuple[TokenizerProfileRecord, ...]
    ca_file: Path | None


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze(item) for item in value)
    return value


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
            "name",
            "test_kind",
            "run_id",
            "dataset",
            "workflow",
            "streaming_profiles",
            "cv_profiles",
            "target",
            "limits",
            "credential_env",
            "asset_inputs",
            "managed_assets",
            "parent_run_id",
            "case_ids",
            "effect",
            "performance",
        },
    )
    if "name" in config and (
        not isinstance(config["name"], str)
        or not config["name"].strip()
        or len(config["name"]) > 200
        or any(ord(char) < 32 for char in config["name"])
    ):
        raise ValueError("job name is invalid")
    if config["format"] != "aiperf-local/1" or config["test_kind"] not in {
        "effect",
        "performance",
    }:
        raise ValueError("unsupported local execution format or mode")
    identifier(config["run_id"])
    workflow = decode_workflow(config["workflow"])
    from aiperf.protocols import GenerationProfile

    raw_profiles = config.get("streaming_profiles", {})
    if not isinstance(raw_profiles, dict):
        raise TypeError("streaming_profiles must be an object")
    step_ids = {step.step_id for step in workflow.request.steps}
    if not set(raw_profiles).issubset(step_ids):
        raise ValueError("streaming profiles must reference workflow steps")
    stream_profiles = {}
    for step_id, raw in raw_profiles.items():
        if not isinstance(raw, dict):
            raise TypeError("streaming profile must be an object")
        only_keys(
            raw,
            {
                "model_id",
                "content_event_types",
                "finish_event_types",
                "error_event_types",
                "usage_event_types",
                "text_pointer",
                "usage_pointer",
                "finish_pointer",
                "finish_values",
                "one_token_per_content_event",
                "max_event_bytes",
            },
        )
        values = dict(raw)
        for key in (
            "content_event_types",
            "finish_event_types",
            "error_event_types",
            "usage_event_types",
            "finish_values",
        ):
            if key in values:
                values[key] = tuple(values[key])
        stream_profiles[step_id] = GenerationProfile(**values)
    if config.get("test_kind") != "performance" and stream_profiles:
        raise ValueError("streaming metrics require performance mode")
    raw_cv_profiles = config.get("cv_profiles", {})
    if not isinstance(raw_cv_profiles, dict) or len(raw_cv_profiles) > 128:
        raise TypeError("cv_profiles must be a bounded object")
    if not set(raw_cv_profiles).issubset(step_ids):
        raise ValueError("CV profiles must reference existing workflow steps")
    cv_profiles = {
        step_id: CVMetricProfile.from_document(raw_profile)
        for step_id, raw_profile in raw_cv_profiles.items()
    }
    if config.get("test_kind") != "performance" and cv_profiles:
        raise ValueError("CV metrics require performance mode")
    dataset = config["dataset"]
    only_keys(dataset, {"path", "dataset_id", "snapshot_run_id", "format", "max_cases"})
    maximum = dataset["max_cases"]
    if type(maximum) is not int or not 1 <= maximum <= 100000:
        raise ValueError("dataset max_cases must be in 1..100000")
    selectors = [
        key for key in ("path", "dataset_id", "snapshot_run_id") if key in dataset
    ]
    if len(selectors) != 1:
        raise ValueError("dataset must select exactly one source")
    if "path" in dataset:
        if "format" not in dataset:
            raise ValueError("path datasets require an explicit format")
        DatasetFormat(dataset["format"])
    elif "dataset_id" in dataset and "format" in dataset:
        DatasetFormat(dataset["format"])
    if "snapshot_run_id" in dataset:
        identifier(dataset["snapshot_run_id"])
        if "format" in dataset:
            raise ValueError("Run snapshot datasets do not accept a source format")
    parent_run_id = config.get("parent_run_id")
    case_ids = config.get("case_ids")
    if parent_run_id is not None:
        identifier(parent_run_id)
        if (
            config["test_kind"] != "effect"
            or dataset.get("snapshot_run_id") != parent_run_id
        ):
            raise ValueError("effect child runs must use their parent Run snapshot")
        if case_ids is not None and (
            not isinstance(case_ids, list)
            or not case_ids
            or len(case_ids) > 100_000
            or any(
                not isinstance(case_id, str) or not case_id or len(case_id) > 256
                for case_id in case_ids
            )
            or len(set(case_ids)) != len(case_ids)
        ):
            raise ValueError("selected case IDs must be distinct nonempty strings")
    elif case_ids is not None:
        raise ValueError("case_ids require a parent effect Run")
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
        if settings.measurement_scope == "call_only" and cv_profiles:
            step_order = {
                step.step_id: index for index, step in enumerate(workflow.request.steps)
            }
            start_order = step_order[settings.call_only_start_step]
            if any(step_order[step_id] < start_order for step_id in cv_profiles):
                raise ValueError(
                    "CV metric profiles must be in the measured call_only scope"
                )
    return workflow, policy, limits, settings, stream_profiles, cv_profiles


def load_job(
    path: Path,
    workspace: Path,
    *,
    document: dict | None = None,
    resolve_credentials: bool = True,
    create_transport: bool = True,
):
    if not path.is_absolute() or not workspace.is_absolute():
        raise ValueError("config and workspace paths must be absolute")
    if create_transport is not True and resolve_credentials:
        raise ValueError("no-transport preparation cannot resolve credentials")
    path = path.resolve(strict=True)
    root = path.parent
    config = read_json(path) if document is None else document
    workflow, policy, limits, settings, stream_profiles, cv_profiles = validate_job(
        config
    )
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

    dataset = config["dataset"]
    if "snapshot_run_id" in dataset:
        parent_root = workspace / "runs" / dataset["snapshot_run_id"]
        with RunStore.open_history(parent_root) as parent:
            if parent.status() == "running":
                raise ValueError("cannot rerun while the parent Run is active")
            parent_snapshot, _ = parent.snapshot()
        if parent_snapshot.get("format") != "aiperf-local-effect/1":
            raise ValueError("only effect Run snapshots can be reused")
        cases = [DatasetCase(**item) for item in parent_snapshot["cases"]]
        if len(cases) > maximum:
            raise ValueError("parent snapshot exceeds configured case limit")
    elif "dataset_id" in dataset:
        catalog = DatasetCatalog(workspace / "datasets")
        record = catalog.get(dataset["dataset_id"])
        if (
            "format" in dataset
            and DatasetFormat(dataset["format"]) is not record.source_format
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
            relative_file(root, dataset["path"]),
            DatasetFormat(dataset["format"]),
            root,
        )
    if not cases:
        raise ValueError("dataset is empty")
    store = AssetStore(workspace / "assets")
    tokenizer_registry = None
    if config["test_kind"] == "performance":
        tokenizer_registry = TokenizerProfileCatalog(
            workspace / "tokenizers", store
        ).registry(
            model_ids=tuple(profile.model_id for profile in stream_profiles.values())
        )
        tokenizer_registry.verify_resources()
    assets = {}
    managed_assets = config.get("managed_assets", [])
    if not isinstance(managed_assets, list) or len(managed_assets) > 128:
        raise ValueError("managed_assets must be a bounded list")
    for item in managed_assets:
        only_keys(
            item, {"asset_id", "sha256", "size_bytes", "safe_name", "storage_ref"}
        )
        asset = AssetRecord(**item)
        if asset.asset_id in assets:
            raise ValueError("managed asset IDs must be unique")
        store.verify(asset)
        assets[asset.asset_id] = asset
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
    if resolve_credentials:
        for name, variable in credentials.items():
            value = os.environ.get(variable)
            if not value:
                raise ValueError(
                    "required local credential environment variable is unavailable"
                )
            secrets[name] = value
    transport = None
    if create_transport:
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
    return (
        config,
        tuple(cases),
        workflow,
        transport,
        settings,
        stream_profiles,
        cv_profiles,
        tokenizer_registry,
        dict(assets),
    )


def prepare_export_job(
    path: Path, workspace: Path, *, document: dict | None = None
) -> PreparedExportJob:
    """Validate local task inputs without resolving credentials or creating Transport."""
    (
        config,
        cases,
        workflow,
        transport,
        settings,
        stream_profiles,
        cv_profiles,
        tokenizer_registry,
        assets,
    ) = load_job(
        path,
        workspace,
        document=document,
        resolve_credentials=False,
        create_transport=False,
    )
    if transport is not None:
        raise RuntimeError("export preparation must not create an HTTP transport")
    tokenizer_records = ()
    if tokenizer_registry is not None:
        matched_profile_ids = {
            item["profile_id"] for item in tokenizer_registry.snapshot()
        }
        catalog = TokenizerProfileCatalog(
            workspace / "tokenizers", AssetStore(workspace / "assets")
        )
        tokenizer_records = tuple(
            record
            for record in catalog.list()
            if record.model.profile_id in matched_profile_ids
        )
    ca_file = (
        relative_file(path.resolve(strict=True).parent, config["target"]["ca_file"])
        if config["target"].get("ca_file")
        else None
    )
    frozen_settings = _freeze(settings)
    return PreparedExportJob(
        config=_freeze(config),
        cases=tuple(cases),
        workflow=workflow,
        settings=frozen_settings,
        stream_profiles=MappingProxyType(dict(stream_profiles)),
        cv_profiles=MappingProxyType(dict(cv_profiles)),
        assets=MappingProxyType(dict(assets)),
        tokenizer_profiles=tokenizer_records,
        ca_file=ca_file,
    )


async def execute_job(
    path: Path,
    workspace: Path,
    *,
    resume: bool = False,
    parent_run_id: str | None = None,
    case_ids: tuple[str, ...] | None = None,
    document: dict | None = None,
):
    (
        config,
        cases,
        workflow,
        transport,
        settings,
        stream_profiles,
        cv_profiles,
        tokenizer_registry,
        _assets,
    ) = await _disk_call(load_job, path, workspace, document=document)
    if config["test_kind"] == "performance" and resume:
        raise ValueError("performance cannot resume; create a new run")
    if resume:
        parent_run_id = None
        case_ids = None
    else:
        if parent_run_id is None:
            parent_run_id = config.get("parent_run_id")
        if case_ids is None and config.get("case_ids") is not None:
            case_ids = tuple(config["case_ids"])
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
            known_ids = {case.case_id for case in cases}
            if case_ids is not None and not set(case_ids).issubset(known_ids):
                raise ValueError("selected case IDs do not match the parent snapshot")
            for case in cases:
                history = parent.attempts(case.case_id)
                completed = any(item["status"] == "completed" for item in history)
                if (case_ids is not None and case.case_id in case_ids) or (
                    case_ids is None and not completed
                ):
                    selected.append(case)
                    attempts[case.case_id] = [item["attempt_index"] for item in history]
            if not selected:
                raise ValueError(
                    "parent Run has no selected failed or unfinished cases"
                )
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
                        workflow,
                        transport,
                        store,
                        stream_profiles=stream_profiles,
                        **settings,
                    ).run(config["run_id"], cases, resume=resume, lineage=lineage)
                else:
                    summary = await PerformanceCoordinator(
                        workflow,
                        transport,
                        store,
                        settings,
                        stream_profiles=stream_profiles,
                        tokenizer_registry=tokenizer_registry,
                        cv_profiles=cv_profiles,
                    ).run(config["run_id"], cases)
        except asyncio.CancelledError:
            # The coordinators handle active workers. Cover cancellations during
            # checkpoint setup as well, while this process still owns the Run.
            if await _disk_call(store.status) == "running":
                await _disk_call(store.set_status, "interrupted")
            raise
    return summary
