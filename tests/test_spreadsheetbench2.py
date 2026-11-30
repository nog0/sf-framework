import json
import shlex
from threading import Event
from types import SimpleNamespace

import sf_framework.execution as execution
import sf_framework.tasks.spreadsheetbench2 as spreadsheetbench2
from sf_framework.config import ExecutionConfig, TaskConfig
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
    monkeypatch.setattr(execution.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=0))
    backend = spreadsheetbench2.SpreadsheetBench2Execution(ExecutionConfig("spreadsheetbench2"))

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
