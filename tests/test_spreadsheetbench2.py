import json
import shlex
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

import sf_framework.execution as execution
import sf_framework.runner as runner
import sf_framework.tasks.spreadsheetbench2 as spreadsheetbench2
from sf_framework.config import EvaluationConfig, ExecutionConfig, TaskConfig
from sf_framework.core import AgentResult
from sf_framework.execution import WorkspaceSession
from sf_framework.tasks.spreadsheetbench2 import VIEW_XLSX_CONTAINER, SpreadsheetBench2Session


def test_spreadsheet_tools_use_the_workspace_command_path_and_finish_on_submit(tmp_path, monkeypatch):
    args = ("Template/06_05", tmp_path, "Edit a workbook", "docker", "container", 60, Event(), "test")
    generic = WorkspaceSession(*args)
    session = SpreadsheetBench2Session(*args)
    assert [tool["name"] for tool in generic.tools] == ["sf_exec"]
    assert [tool["name"] for tool in session.tools] == ["sf_exec", "view_xlsx", "submit"]
    assert "error" in generic.call("submit", {})
    commands = []

    def execute(command):
        commands.append(shlex.split(command))
        return {"exit_code": 0, "stdout": "workbook view", "stderr": ""}

    monkeypatch.setattr(session, "execute_command", execute)
    path = "/workspace/input/work book.xlsx"
    result = session.call("view_xlsx", {
        "file_path": path, "mode": "content", "sheet": "Model; Draft", "start_row": 20, "end_row": 50,
    })
    assert result["stdout"] == "workbook view"
    assert commands == [[
        "python", VIEW_XLSX_CONTAINER, "--mode=content", "--sheet=Model; Draft",
        "--start_row=20", "--end_row=50", "--", path,
    ]]
    assert session.tool_calls == 1
    assert "error" in session.call("view_xlsx", {
        "file_path": path, "start_row": 8, "end_row": 2,
    })
    assert "error" in session.call("submit", {"path": path})
    assert not session.done
    assert session.call("submit", {}) == {"submitted": True, "done": True}
    assert session.done and session.tool_calls == 4
    assert "error" in session.call("sf_exec", {"command": "echo too late"})
    assert len(commands) == 1


def test_spreadsheet_sends_only_the_original_task_as_user_prompt(tmp_path, monkeypatch):
    category = tmp_path / "spreadsheetbench-v2/Debugging"
    category.mkdir(parents=True)
    data = [
        {
            "id": case_id,
            "instruction": f"Audit task {case_id}.\n\nKeep the original formulas where possible.",
            "spreadsheet_path": f"Workbook {case_id}_input.xlsx",
            "golden_response_path": f"{case_id}_reference.xlsx",
        }
        for case_id in ("05_06", "05_07")
    ]
    (category / "dataset.json").write_text(json.dumps(data))
    for row in data:
        (category / row["spreadsheet_path"]).touch()
        (category / row["golden_response_path"]).touch()
    suite = spreadsheetbench2.SpreadsheetBench2Suite(TaskConfig(
        root=str(tmp_path), options={"categories": ["Debugging"]},
    ))
    monkeypatch.setattr(execution, "resolve_docker_image", lambda _: ("docker", "image-id"))
    monkeypatch.setattr(spreadsheetbench2, "_run_workbook_job", lambda *_: None)
    commands = []

    def run_docker(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(execution.subprocess, "run", run_docker)
    backend = spreadsheetbench2.SpreadsheetBench2Execution(ExecutionConfig("spreadsheetbench2"))
    assert backend.metadata()["memory_limit"] == "1536m"

    for row in data:
        attempt = tmp_path / row["id"]
        attempt.mkdir()
        session = backend.start(suite, f"Debugging/{row['id']}", attempt, None, Event(), "test")
        assert session.prompt == row["instruction"]
        assert session.instructions == (
            SpreadsheetBench2Session.instructions
            + f"\n\nInput workbook: /workspace/input/{row['spreadsheet_path']}\n"
            + f"Output workbook: /workspace/{row['id']}_output.xlsx"
        )
        assert session.instructions.count("Change only the cells required by the task.") == 1
    assert len(commands) == len(data)
    assert all("--memory=1536m" in command for command in commands)


@pytest.mark.parametrize(
    "reason", ["continuation_limit", "execution_tool_call_limit", "tool_call_limit"]
)
@pytest.mark.parametrize("has_output", [False, True])
def test_spreadsheet_scores_after_limits_even_without_submit(tmp_path, monkeypatch, reason, has_output):
    task_id = "Template/12_01"
    name = "12_01_output.xlsx"
    reference = tmp_path / "reference.xlsx"
    reference.write_bytes(b"reference")
    suite = object.__new__(spreadsheetbench2.SpreadsheetBench2Suite)
    suite.evaluation_dir = tmp_path
    suite.cases = {
        task_id: SimpleNamespace(
            input_file=Path("input.xlsx"), output_name=name, golden_file=reference,
            row={}, category="Template",
        ),
    }

    def start(_, selected, attempt, max_steps, stop_event, label):
        workspace = attempt / "workspace"
        (workspace / "input").mkdir(parents=True)
        (workspace / "input/input.xlsx").write_bytes(b"input")
        if has_output:
            (workspace / name).write_bytes(b"edited workbook")
        session = SpreadsheetBench2Session(
            selected, workspace, "edit workbook", "docker", "test", 60, stop_event, label,
        )
        monkeypatch.setattr(session, "close", lambda: None)
        return session

    def grade_workbook(docker, image, job, evaluation_dir, command):
        assert (job / "submission.xlsx").read_bytes() == b"edited workbook"
        (job / "report.json").write_text('{"accuracy": 1, "missing_output": false}')

    monkeypatch.setattr(spreadsheetbench2, "resolve_docker_image", lambda _: ("docker", "image"))
    monkeypatch.setattr(spreadsheetbench2, "_run_workbook_job", grade_workbook)
    result = runner._execute_episode(
        suite, SimpleNamespace(start=start), EvaluationConfig("spreadsheetbench2"),
        lambda: SimpleNamespace(run=lambda *args: AgentResult(reason)),
        0, task_id, 1, None, tmp_path, Event(), progress=runner.RunProgress("test", 1, 1, {}),
        training=(tmp_path / "knowledge", "training"),
    )

    assert result["agent_status"] == reason and result["stopped_reason"] == reason
    assert result["truncated"]
    assert "kind" not in result["evaluation"]
    assert result["evaluation"]["status"] == "completed"
    assert result["evaluation"]["details"]["missing_output"] is not has_output
    workspace = tmp_path / "knowledge" / result["attempt_directory"] / "workspace"
    assert (workspace / "input/input.xlsx").read_bytes() == b"input"
    assert (workspace / "artifacts").is_dir() is has_output
    assert not (workspace / name).exists()
    if has_output:
        assert (workspace / "artifacts" / name).read_bytes() == b"edited workbook"
        assert result["score"] == 1 and result["success"]
    else:
        assert name in result["evaluation"]["details"]["error_message"]
        assert result["score"] == 0 and not result["success"]
