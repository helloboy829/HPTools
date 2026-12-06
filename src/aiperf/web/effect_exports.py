"""Produce bounded, self-contained downloads for a finalized effect Run."""

from base64 import b64encode

from aiperf.packages import PackageError, PackageLimits, export_capture
from aiperf.packages.common import BoundedArchive
from aiperf.persistence.run_store import canonical
from aiperf.reporting.summary import effect_case_record

from .effect_details import BodyBudget, STEP_FIELDS, open_effect, read_body

ARCHIVE_LIMITS = PackageLimits(20_000, 64 << 20, 512 << 20, 520 << 20, 100)
BODY_LIMIT = 32 << 20
JSON_LIMIT = 64 << 20
ROW_LIMIT = 100_000


def case_rows(store, snapshot, *, preview):
    budget = BodyBudget(BODY_LIMIT)
    row_count = 0

    def use_row():
        nonlocal row_count
        row_count += 1
        if row_count > ROW_LIMIT:
            raise PackageError("PACKAGE_LIMIT_EXCEEDED", "effect_export_row_limit")

    for source_case in snapshot["cases"]:
        use_row()
        case_id = source_case["case_id"]
        history = store.attempts(case_id)
        case = effect_case_record(snapshot["run_id"], source_case, history)
        case["attempts"] = []
        for attempt in history:
            use_row()
            attempt["steps"] = []
            for source_step in store.iter_records(
                attempt=(case_id, attempt["attempt_index"])
            ):
                use_row()
                step = {key: source_step.get(key) for key in STEP_FIELDS}
                for side in ("input", "output"):
                    info, binary = read_body(
                        store.root,
                        source_step.get(side),
                        preview=preview,
                        budget=budget,
                    )
                    if binary is not None and not preview:
                        info["base64"] = b64encode(binary).decode("ascii")
                    step[side] = info
                attempt["steps"].append(step)
            case["attempts"].append(attempt)
        yield case


def write_json(path, metadata, cases):
    with path.open("wb") as handle:
        stream = BoundedArchive(handle, JSON_LIMIT)
        stream.write(b'{"format":"aiperf-effect-details/1","run":')
        stream.write(canonical(metadata))
        stream.write(b',"cases":[')
        for index, case in enumerate(cases):
            if index:
                stream.write(b",")
            stream.write(canonical(case))
        stream.write(b"]}\n")


def write_xlsx(path, metadata, cases):
    from xlsxwriter import Workbook

    with Workbook(path, {"constant_memory": True, "tmpdir": str(path.parent)}) as book:
        head = book.add_format(
            {"bold": True, "bg_color": "#E1ECFF", "font_color": "#183E71"}
        )
        body = book.add_format({"text_wrap": True, "valign": "top"})

        def sheet(name, headings):
            page = book.add_worksheet(name)
            page.freeze_panes(1, 0)
            page.set_column(0, len(headings) - 1, 18)
            page.write_row(0, 0, headings, head)
            return page

        def put(page, row, values):
            for column, value in enumerate(values):
                if isinstance(value, str):
                    page.write_string(row, column, value, body)
                elif value is not None:
                    page.write(row, column, value)

        run = sheet("运行", ("运行 ID", "状态", "快照 SHA-256", "正文说明"))
        run.set_column(2, 3, 58)
        put(
            run,
            1,
            (
                metadata["run_id"],
                metadata["status"],
                metadata["snapshot_sha256"],
                "文本每个产物最多展示 8 KiB，以预览截断列为准。二进制请使用 JSON 或 ZIP。",
            ),
        )
        case_page = sheet(
            "用例",
            ("用例 ID", "序号", "状态", "已选尝试", "尝试数", "错误码", "评估状态"),
        )
        attempts = sheet(
            "尝试",
            (
                "用例 ID",
                "尝试编号",
                "状态",
                "错误码",
                "开始时间 UTC",
                "结束时间 UTC",
                "下次重试 UTC",
            ),
        )
        steps = sheet(
            "步骤",
            (
                "用例 ID",
                "尝试编号",
                "步骤 ID",
                "步骤状态",
                "HTTP 状态",
                "错误码",
                "耗时 ms",
                "接收字节数",
                "响应完整",
                "发起网络请求",
                *(
                    f"{side}{label}"
                    for side in ("输入", "输出")
                    for label in (
                        "正文",
                        "产物状态",
                        "编码",
                        "落盘字节数",
                        "来源字节数",
                        "预览截断",
                    )
                ),
            ),
        )
        for column in (10, 16):
            steps.set_column(column, column, 56)
        case_row = attempt_row = step_row = 0
        for case_row, case in enumerate(cases, 1):
            identity = case["case_id"]
            put(
                case_page,
                case_row,
                (
                    identity,
                    case["ordinal"],
                    case["status"],
                    case["selected_attempt_index"],
                    case["attempt_count"],
                    case["error_code"],
                    case["evaluation_status"],
                ),
            )
            for attempt in case["attempts"]:
                attempt_row += 1
                index = attempt["attempt_index"]
                put(
                    attempts,
                    attempt_row,
                    (
                        identity,
                        index,
                        attempt["status"],
                        attempt["error_code"],
                        attempt["started_utc"],
                        attempt["finished_utc"],
                        attempt["next_retry_utc"],
                    ),
                )
                for step in attempt["steps"]:
                    step_row += 1
                    fields = [identity, index, *(step[key] for key in STEP_FIELDS)]
                    for side in ("input", "output"):
                        fields.extend(
                            step[side].get(key)
                            for key in (
                                "text",
                                "state",
                                "encoding",
                                "size_bytes",
                                "source_bytes",
                                "preview_truncated",
                            )
                        )
                    put(steps, step_row, fields)
        for page, last, column in (
            (case_page, case_row, 6),
            (attempts, attempt_row, 6),
            (steps, step_row, 21),
        ):
            page.autofilter(0, 0, last, column)


def export_effect(history, run_id, kind, path):
    with open_effect(history, run_id) as (store, snapshot, metadata):
        if kind == "zip":
            export_capture(store, path, ARCHIVE_LIMITS)
        elif kind == "json":
            write_json(path, metadata, case_rows(store, snapshot, preview=False))
        else:
            write_xlsx(path, metadata, case_rows(store, snapshot, preview=True))
