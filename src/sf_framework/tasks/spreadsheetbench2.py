"""Run and grade SpreadsheetBench 2 workbook tasks with the upstream evaluator."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from sf_framework.config import EvaluationConfig, ExecutionConfig, TaskConfig
from sf_framework.core import EvaluationInput, Grade, fingerprint, sha256_file
from sf_framework.execution import (
    COMMAND_OUTPUT_LIMIT,
    WORKSPACE_TOOLS,
    WorkspaceExecution,
    WorkspaceSession,
    _decode_command_output,
    resolve_docker_image,
)

IMAGE = "sf-spreadsheetbench2:a7bdc2d"
CATEGORIES = ("Debugging", "Financial_Model", "Template")
VIEW_XLSX = Path(__file__).resolve().parents[1] / "_vendor" / "spreadsheetbench2" / "view_xlsx"
VIEW_XLSX_CONTAINER = "/sf-view-xlsx"
VIEW_XLSX_PROPERTIES = {
    "file_path": {"type": "string", "description": "Path to an .xlsx or .xlsm workbook."},
    "mode": {
        "type": "string",
        "enum": ["list", "content"],
        "description": "List visible sheets or read sheet content. Content is the default.",
    },
    "sheet": {"type": "string", "description": "Sheet to read. Defaults to the first visible sheet."},
    "start_row": {"type": "integer", "minimum": 1, "description": "First row to show, inclusive."},
    "end_row": {"type": "integer", "minimum": 1, "description": "Last row to show, inclusive."},
}
VIEW_XLSX_TOOL = {
    "name": "view_xlsx",
    "description": "Inspect an Excel workbook. List its visible sheets, or read cell values and formulas in one sheet.",
    "inputSchema": {
        "type": "object",
        "properties": VIEW_XLSX_PROPERTIES,
        "required": ["file_path"],
        "additionalProperties": False,
    },
}
ARCHIVED_VIEW_XLSX_TOOL = {
    **VIEW_XLSX_TOOL,
    "description": (
        "Inspect a read-only archived Excel workbook. Pass a knowledge-relative file_path, "
        "such as raw/<attempt-id>/workspace/input/example.xlsx. Use list mode to find sheets "
        "and specify a row range to read cell values and formulas."
    ),
}
SPREADSHEET_TOOLS = [
    *WORKSPACE_TOOLS,
    VIEW_XLSX_TOOL,
    {
        "name": "submit",
        "description": "Finish the task and submit the workbook saved at the requested output path.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    },
]


def _workbook_output_name(case_id: str) -> str:
    return f"{case_id}_output.xlsx"


def archived_workbook_paths(attempt: Path, task_id: str) -> dict[str, Path]:
    """Locate the staged input and the grader's submission in a saved attempt."""
    case_id = task_id.rsplit("/", 1)[-1]
    if not case_id or Path(case_id).name != case_id or case_id in {".", ".."}:
        return {}
    workspace = attempt / "workspace"
    input_dir = workspace / "input"
    if workspace.is_symlink() or input_dir.is_symlink():
        return {}
    inputs = [
        path for path in input_dir.glob("*")
        if path.suffix.lower() in {".xlsx", ".xlsm"}
        and not path.is_symlink() and path.is_file()
    ]
    paths = {"input_path": inputs[0]} if len(inputs) == 1 else {}
    name = _workbook_output_name(case_id)
    for directory in (workspace, workspace / "artifacts"):
        output = directory / name
        if not directory.is_symlink() and not output.is_symlink() and output.is_file():
            paths["output_path"] = output
            break
    return paths


def _view_xlsx_args(arguments: object) -> list[str]:
    if not isinstance(arguments, dict) or arguments.keys() - VIEW_XLSX_PROPERTIES.keys():
        raise ValueError("Provide view_xlsx arguments as an object with the supported fields.")
    path = arguments.get("file_path")
    mode = arguments.get("mode", "content")
    sheet = arguments.get("sheet")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Provide a workbook path in file_path.")
    if mode not in ("list", "content"):
        raise ValueError("Set mode to list or content.")
    if "sheet" in arguments and (not isinstance(sheet, str) or not sheet.strip()):
        raise ValueError("Provide a nonempty sheet name.")
    command = [f"--mode={mode}"]
    if sheet is not None:
        command.append(f"--sheet={sheet}")
    for field in ("start_row", "end_row"):
        if field in arguments:
            value = arguments[field]
            if type(value) is not int or value < 1:
                raise ValueError(f"Provide a positive integer in {field}.")
            command.append(f"--{field}={value}")
    if "end_row" in arguments and arguments["end_row"] < arguments.get("start_row", 1):
        raise ValueError("end_row must be greater than or equal to start_row.")
    return [*command, "--", path]


def view_archived_workbook(path: Path, arguments: dict) -> dict:
    command = _view_xlsx_args({**arguments, "file_path": str(path)})
    with TemporaryFile() as stdout, TemporaryFile() as stderr:
        try:
            result = subprocess.run(
                [sys.executable, str(VIEW_XLSX), *command],
                stdout=stdout, stderr=stderr, timeout=30,
            )
        except subprocess.TimeoutExpired:
            return {"error": "Workbook inspection timed out. Request a smaller row range."}
        stdout.seek(0)
        stderr.seek(0)
        payload = {
            "exit_code": result.returncode,
            "stdout": _decode_command_output(stdout.read(COMMAND_OUTPUT_LIMIT + 1)),
            "stderr": _decode_command_output(stderr.read(COMMAND_OUTPUT_LIMIT + 1)),
        }
    if result.returncode:
        payload["error"] = f"Workbook viewer exited with status {result.returncode}."
    return payload

# Invoke the official UNO batch function directly so inputs and goldens can be
# recalculated too. Its directory CLI only selects files ending in output.xlsx.
_RECALCULATE = """
from pathlib import Path
import open_spreadsheet as upstream

def recalculate(names):
    paths = [Path(name).resolve() for name in names]
    before = {path: path.stat().st_ino for path in paths}
    if not upstream.start_libreoffice_service():
        raise RuntimeError("Could not start the official LibreOffice service")
    try:
        upstream.batch_open_files([str(path) for path in paths])
    finally:
        upstream.stop_libreoffice_service()
    return {path.name for path in paths if path.stat().st_ino == before[path]}
"""
_PREPARE_INPUT = (
    _RECALCULATE
    + """
if recalculate(["input.xlsx"]):
    raise RuntimeError("Input workbook recalculation failed")
"""
)
_GRADE = (
    _RECALCULATE
    + """
import json
from evaluation import process_single_item

request = json.loads(Path("request.json").read_text())
data = request["case"]
failed = recalculate(["golden.xlsx", "submission.xlsx"])
if "golden.xlsx" in failed:
    raise RuntimeError("Reference workbook recalculation failed")
if "submission.xlsx" in failed:
    report = {
        "id": data["id"],
        "error_message": "Submitted workbook could not be recalculated",
        "regression_accuracy": 0.0,
        "modification_accuracy": 0.0,
        "accuracy": 0.0,
        "missing_output": False,
    }
else:
    dataset = Path("dataset")
    for field, name in (("spreadsheet_path", "input.xlsx"), ("golden_response_path", "golden.xlsx")):
        path = dataset / data[field]
        path.parent.mkdir(parents=True, exist_ok=True)
        Path(name).rename(path)
    outputs = Path("outputs")
    outputs.mkdir()
    Path("submission.xlsx").rename(outputs / (str(data["id"]) + "_output.xlsx"))
    report, missing = process_single_item(
        data, dataset, outputs, {str(data["id"]): request["model_calls"]}, request["category"]
    )
    report["missing_output"] = missing
Path("report.json").write_text(json.dumps(report, ensure_ascii=False))
"""
)


@dataclass(frozen=True)
class WorkbookCase:
    category: str
    row: dict
    input_file: Path
    golden_file: Path

    @property
    def output_name(self) -> str:
        return _workbook_output_name(self.row["id"])


class SpreadsheetBench2Suite:
    def __init__(self, config: TaskConfig):
        if unknown := set(config.options) - {"categories"}:
            raise ValueError(f"Unknown SpreadsheetBench 2 task options: {sorted(unknown)}")
        categories = config.options.get("categories", list(CATEGORIES))
        if (
            not isinstance(categories, list)
            or not categories
            or any(category not in CATEGORIES for category in categories)
            or len(set(categories)) != len(categories)
        ):
            raise ValueError(f"Select distinct SpreadsheetBench 2 categories from {CATEGORIES}")
        root = Path(config.root).resolve()
        self.config = config
        self.dataset = root / "spreadsheetbench-v2"
        self.evaluation_dir = root / "upstream" / "evaluation"
        self.cases: dict[str, WorkbookCase] = {}
        self.indexes: list[Path] = []
        for category in categories:
            directory = self.dataset / category
            index = directory / "dataset.json"
            self.indexes.append(index)
            for row in json.loads(index.read_text(encoding="utf-8")):
                case_id = str(row["id"])
                if not case_id or Path(case_id).name != case_id or case_id in {".", ".."}:
                    raise ValueError(f"Invalid SpreadsheetBench 2 task ID: {case_id!r}")
                task_id = f"{category}/{case_id}"
                if task_id in self.cases:
                    raise ValueError(f"Duplicate SpreadsheetBench 2 task ID: {task_id}")
                self.cases[task_id] = WorkbookCase(
                    category,
                    row,
                    self._workbook_path(directory, row["spreadsheet_path"]),
                    self._workbook_path(directory, row["golden_response_path"]),
                )

    @staticmethod
    def _workbook_path(directory: Path, relative: str) -> Path:
        name = Path(relative)
        path = (directory / name).resolve()
        if name.is_absolute() or ".." in name.parts or not path.is_relative_to(directory):
            raise ValueError(f"Workbook must be inside its dataset category: {relative}")
        if not path.is_file():
            raise FileNotFoundError(path)
        return path

    def task_ids(self) -> list[str]:
        return list(self.cases)

    def inputs(self, task_id: str) -> Path:
        return self.cases[task_id].input_file

    def instruction(self, task_id: str) -> str:
        return self.cases[task_id].row["instruction"]

    def metadata(self) -> dict:
        workbooks = {
            path for case in self.cases.values() for path in (case.input_file, case.golden_file)
        }
        return {
            "name": "spreadsheetbench2",
            "split": self.config.split,
            "indexes_sha256": {path.parent.name: sha256_file(path) for path in self.indexes},
            "workbooks_sha256": fingerprint(
                {
                    str(path.relative_to(self.dataset)): sha256_file(path)
                    for path in sorted(workbooks)
                }
            ),
            "upstream_sha256": {
                name: sha256_file(self.evaluation_dir / name)
                for name in ("open_spreadsheet.py", "evaluation.py")
            },
        }


def _run_workbook_job(docker: str, image_id: str, directory: Path, upstream: Path, script: str):
    name = f"sf-spreadsheet-{uuid.uuid4().hex}"
    command = [
        docker,
        "run",
        "--rm",
        "--name",
        name,
        "--pull=never",
        "--network=none",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--env",
        "HOME=/tmp",
        "--env",
        "PYTHONPATH=/sf_upstream:/usr/lib/libreoffice/program:/usr/lib/python3/dist-packages",
        "--mount",
        f"type=bind,source={upstream},target=/sf_upstream,readonly",
        "--mount",
        f"type=bind,source={directory},target=/job",
        "--workdir",
        "/job",
        "--entrypoint",
        "python",
        image_id,
        "-c",
        script,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=180)
    except BaseException:
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run([docker, "rm", "-f", name], capture_output=True, timeout=15)
        raise
    if result.returncode:
        diagnostic = (result.stdout + "\n" + result.stderr).strip()[-3000:]
        raise RuntimeError(f"SpreadsheetBench 2 workbook job failed: {diagnostic}")


class SpreadsheetBench2Session(WorkspaceSession):
    archive_input_directory = Path("input")
    tools = SPREADSHEET_TOOLS
    finished_status = "agent_stopped"
    max_continuations = 3
    stop_on_tool_limit = True
    instructions = (
        "Use view_xlsx to inspect the workbook. List its visible sheets, then read relevant sheets "
        "and row ranges. Use sf_exec to run shell commands and make the requested edits. "
        "Make exactly one tool call per step and wait for its result before the next call. "
        "If you use exec to invoke tools, call only one registered tool per script. "
        "Preserve the workbook structure and formatting. Change only the cells required by the task. "
        "Save the workbook at the requested output path, verify it, and call submit to finish. "
    )

    def continuation_prompt(self) -> str:
        return (
            "Continue the same task using the existing workbook. "
            "If the workbook is already complete and verified, call submit with {} now. "
            "Otherwise, continue working, making exactly one tool call per step and waiting "
            "for its result before the next call."
        )

    def _call(self, name: str, arguments: object) -> dict:
        if self.done:
            return {"error": "The workbook has already been submitted."}
        if name == "submit":
            if arguments != {}:
                return {"error": "Pass an empty object to submit."}
            self.done = True
            return {"submitted": True, "done": True}
        if name != "view_xlsx":
            return super()._call(name, arguments)
        try:
            command = _view_xlsx_args(arguments)
        except ValueError as exc:
            return {"error": str(exc)}
        return super()._call("sf_exec", {
            "command": shlex.join(["python", VIEW_XLSX_CONTAINER, *command]),
        })


class SpreadsheetBench2Execution(WorkspaceExecution):
    memory_limit = "1536m"

    def __init__(self, config: ExecutionConfig):
        super().__init__(
            ExecutionConfig(config.kind, {"image": IMAGE, **config.options}),
            session_type=SpreadsheetBench2Session,
        )

    def metadata(self) -> dict:
        return {**super().metadata(), "view_xlsx_sha256": sha256_file(VIEW_XLSX)}

    def start(self, suite, task_id, output, max_steps, stop_event, label) -> WorkspaceSession:
        session = super().start(suite, task_id, output, max_steps, stop_event, label)
        case = suite.cases[task_id]
        session.instructions += (
            f"\n\nInput workbook: /workspace/input/{case.input_file.name}\n"
            f"Output workbook: /workspace/{case.output_name}"
        )
        return session

    def stage_inputs(self, suite, task_id, workspace: Path) -> list[str]:
        if not isinstance(suite, SpreadsheetBench2Suite):
            raise ValueError("SpreadsheetBench 2 execution requires its task suite")
        input_dir = workspace / "input"
        input_dir.mkdir()
        source = suite.inputs(task_id)
        staged = input_dir / "input.xlsx"
        shutil.copyfile(source, staged)
        _run_workbook_job(
            self.docker, self.image_id, input_dir, suite.evaluation_dir, _PREPARE_INPUT
        )
        staged.rename(input_dir / source.name)
        return [
            "--mount", f"type=bind,source={input_dir},target=/workspace/input,readonly",
            "--mount", f"type=bind,source={VIEW_XLSX},target={VIEW_XLSX_CONTAINER},readonly",
        ]


class SpreadsheetBench2Evaluator:
    def __init__(self, config: EvaluationConfig):
        if unknown := set(config.options) - {"image"}:
            raise ValueError(f"Unknown SpreadsheetBench 2 evaluation options: {sorted(unknown)}")
        self.image = config.options.get("image", IMAGE)
        self.docker, self.image_id = resolve_docker_image(self.image)

    def metadata(self, task_metadata: dict) -> dict:
        return {"score_range": [0, 1], "grader": "upstream", "image_id": self.image_id}

    def evaluate(self, episode: EvaluationInput) -> Grade:
        suite = episode.task_suite
        if not isinstance(suite, SpreadsheetBench2Suite) or episode.workspace is None:
            raise ValueError("SpreadsheetBench 2 grading requires its task suite and workspace")
        case = suite.cases[episode.task_id]
        submission = episode.workspace / case.output_name
        if not submission.is_file() or submission.is_symlink():
            return Grade(
                0.0,
                False,
                {
                    "missing_output": True,
                    "error_message": f"No valid output workbook at the expected path: {submission.name}",
                },
            )

        with TemporaryDirectory(prefix="sf-spreadsheet-grade-") as temp:
            job = Path(temp)
            shutil.copyfile(episode.workspace / "input" / case.input_file.name, job / "input.xlsx")
            shutil.copyfile(case.golden_file, job / "golden.xlsx")
            shutil.copyfile(submission, job / "submission.xlsx")
            (job / "request.json").write_text(
                json.dumps(
                    {
                        "case": case.row,
                        "category": case.category,
                        "model_calls": episode.agent.model_calls or 0,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            _run_workbook_job(self.docker, self.image_id, job, suite.evaluation_dir, _GRADE)
            details = json.loads((job / "report.json").read_text(encoding="utf-8"))
        return Grade(float(details["accuracy"]), details["accuracy"] == 1.0, details)
