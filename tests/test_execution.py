import threading
from tempfile import TemporaryFile

import pytest

import sf_framework.execution as execution
from sf_framework.config import ExecutionConfig


def test_workspace_commands_stop_after_consecutive_timeouts(tmp_path, monkeypatch):
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\nshift 2\n"$@"\n')
    docker.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    session = execution.WorkspaceSession(
        "task", tmp_path, "Inspect the workbook", str(docker), "task-container",
        0.1, threading.Event(), "test", max_consecutive_execution_timeouts=3,
    )

    def command(text):
        return session.call("sf_exec", {"command": text})

    first = command("printf scanning; sleep 2")
    assert first["stdout"] == "scanning"
    assert first["timed_out"] and first["consecutive_timeouts"] == 1
    assert first["max_consecutive_execution_timeouts"] == 3
    assert "Try a shorter command" in first["error"]
    assert command("sleep 2")["consecutive_timeouts"] == 2

    for exit_code in (124, 137):
        assert command(f"printf diagnostic >&2; exit {exit_code}") == {
            "exit_code": exit_code, "stdout": "", "stderr": "diagnostic",
            "error": f"Command exited with status {exit_code}",
        }
    assert command("sleep 2")["consecutive_timeouts"] == 1
    assert command("sleep 2")["consecutive_timeouts"] == 2
    with pytest.raises(TimeoutError, match="3 consecutive timeouts"):
        command("sleep 2")


def test_command_status_preserves_stderr_from_background_children():
    with TemporaryFile() as stderr:
        stderr.write(b"before sf-exit-test:137\nafter")
        stderr.flush()
        assert execution._read_command_status(stderr, b"sf-exit-test:") == (137, b"before after")


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, "3"])
def test_workspace_requires_a_positive_integer_timeout_limit(limit):
    config = ExecutionConfig("workspace", {"max_consecutive_execution_timeouts": limit})
    with pytest.raises(ValueError, match="max_consecutive_execution_timeouts must be a positive integer"):
        execution.WorkspaceExecution(config)
