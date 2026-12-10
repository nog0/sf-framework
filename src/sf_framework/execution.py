"""Step environments and isolated workspaces share the agent tool interface."""

from __future__ import annotations

import math
import mmap
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from sf_framework.config import ExecutionConfig
from sf_framework.core import AgentResult, EpisodeCancelled, EpisodeSession

WORKSPACE_TOOLS = [
    {
        "name": "sf_exec",
        "description": "Run a shell command in the task container, starting in /workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        },
    }
]
COMMAND_TIMEOUT_ERROR = "Workspace command deadline exceeded"
COMMAND_OUTPUT_LIMIT = 65536

# Report the child's status independently so an explicit exit 124 or 137 is
# distinguishable from the container timeout supervisor's own exit status.
_REPORT_COMMAND_STATUS = r"""
/bin/sh -c "$1"
printf '%s%03d\n' "$2" "$?" >&2
"""


class StepExecution:
    def __init__(self, config: ExecutionConfig):
        if config.options:
            raise ValueError("execution.kind=step does not take options")

    def metadata(self) -> dict:
        return {}

    def max_steps(self, suite, requested: int | None) -> int:
        if not hasattr(suite, "make_environment") or not hasattr(suite, "default_max_steps"):
            raise ValueError("execution.kind=step requires a task suite with a step environment")
        return requested if requested is not None else suite.default_max_steps

    def start(self, suite, task_id, output, max_steps, stop_event, label) -> EpisodeSession:
        env = suite.make_environment()
        try:
            if set_artifact_directory := getattr(env, "set_artifact_directory", None):
                set_artifact_directory(output)
            return EpisodeSession(
                env, task_id, max_steps, output, stop_event=stop_event, label=label
            )
        except BaseException:
            env.close()
            raise


def resolve_docker_image(image: str) -> tuple[str, str]:
    if not isinstance(image, str) or not image or image.startswith("-"):
        raise ValueError("Docker image must be an image name or ID")
    docker = shutil.which("docker")
    if not docker:
        raise ValueError("Docker is required")
    result = subprocess.run(
        [docker, "image", "inspect", "--format", "{{.Id}}", image],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise ValueError(f"Image must be available locally: {result.stderr.strip()}")
    return docker, result.stdout.strip()


class WorkspaceExecution:
    memory_limit = "512m"

    def __init__(self, config: ExecutionConfig, *, session_type: type[WorkspaceSession] | None = None):
        options = config.options
        if unknown := set(options) - {
            "image", "command_timeout_seconds", "max_consecutive_execution_timeouts",
        }:
            raise ValueError(f"Unknown workspace execution options: {sorted(unknown)}")
        self.image = options.get("image", "ubuntu:24.04")
        self.command_timeout = options.get("command_timeout_seconds", 30)
        if (
            type(self.command_timeout) not in (int, float)
            or not math.isfinite(self.command_timeout)
            or self.command_timeout <= 0
        ):
            raise ValueError("execution.options.command_timeout_seconds must be positive")
        self.max_consecutive_execution_timeouts = options.get("max_consecutive_execution_timeouts", 1)
        if (
            type(self.max_consecutive_execution_timeouts) is not int
            or self.max_consecutive_execution_timeouts < 1
        ):
            raise ValueError("execution.options.max_consecutive_execution_timeouts must be a positive integer")
        self.docker, self.image_id = resolve_docker_image(self.image)
        self.session_type = session_type or WorkspaceSession

    def metadata(self) -> dict:
        return {
            "image": self.image,
            "image_id": self.image_id,
            "network": "none",
            "memory_limit": self.memory_limit,
        }

    def max_steps(self, suite, requested: int | None) -> None:
        if not hasattr(suite, "instruction") or not hasattr(suite, "inputs"):
            raise ValueError("execution.kind=workspace requires task instructions and inputs")
        if requested is not None:
            raise ValueError("Workspace execution uses tool and time budgets; omit run.max_steps")

    def stage_inputs(self, suite, task_id, workspace: Path) -> list[str]:
        inputs = suite.inputs(task_id)
        if inputs.is_dir():
            shutil.copytree(inputs, workspace, dirs_exist_ok=True)
        return []

    def start(self, suite, task_id, output, max_steps, stop_event, label) -> WorkspaceSession:
        if stop_event.is_set():
            raise EpisodeCancelled("Evaluation interrupted by the coordinator")
        prompt = suite.instruction(task_id)
        workspace = (output / "workspace").resolve()
        workspace.mkdir()
        mounts = self.stage_inputs(suite, task_id, workspace)
        name = f"sf-workspace-{uuid.uuid4().hex}"
        session = self.session_type(
            task_id, workspace, prompt, self.docker, name, self.command_timeout, stop_event, label,
            max_consecutive_execution_timeouts=self.max_consecutive_execution_timeouts,
        )
        command = [
            self.docker,
            "run",
            "--detach",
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
            "--pids-limit=128",
            f"--memory={self.memory_limit}",
            "--cpus=1",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--mount",
            f"type=bind,source={workspace},target=/workspace",
            *mounts,
            "--workdir",
            "/workspace",
            "--env",
            "HOME=/workspace",
            "--entrypoint",
            "/bin/sh",
            self.image_id,
            "-c",
            "exec sleep infinity",
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            if result.returncode != 0:
                raise RuntimeError(f"Could not start workspace container: {result.stderr.strip()}")
        except BaseException:
            session.close()
            raise
        return session


class WorkspaceToolSession:
    tools = WORKSPACE_TOOLS
    instructions = (
        "Complete the task using sf_exec. This tool runs commands in an isolated task container. "
        "Inspect its files and write the requested deliverables in /workspace. "
        "Use only sf_exec for task work. Finish with a brief account of what you produced."
    )
    done = False
    environment_grade = None
    finished_status = "completed"
    workspace: Path | None = None

    def __init__(self, task_id: str, prompt: str, stop_event: threading.Event, label: str):
        self.task_id = task_id
        self.prompt = prompt
        self.stop_event = stop_event
        self.label = label
        self.tool_calls = 0

    def call(self, name: str, arguments: Any) -> dict:
        if self.stop_event.is_set():
            raise EpisodeCancelled("Evaluation interrupted by the coordinator")
        self.tool_calls += 1
        return self._call(name, arguments)

    def _call(self, name: str, arguments: Any) -> dict:
        if (
            name != "sf_exec"
            or not isinstance(arguments, dict)
            or set(arguments) != {"command"}
            or not isinstance(arguments["command"], str)
            or not arguments["command"].strip()
            or "\0" in arguments["command"]
        ):
            return {"error": 'Use sf_exec({"command": "shell command"}).'}
        payload = self.execute_command(arguments["command"])
        if payload["exit_code"]:
            payload.setdefault("error", f"Command exited with status {payload['exit_code']}")
        return payload

    def execution_result(self, agent: AgentResult) -> dict:
        return {
            "task_id": self.task_id,
            "steps": None,
            "max_steps": None,
            "terminated": agent.status == "completed",
            "truncated": agent.status in {
                "timeout", "model_call_limit", "tool_call_limit", "execution_tool_call_limit",
                "continuation_limit",
            },
            "stopped_reason": "agent_finished" if agent.status == "completed" else agent.status,
            "agent_status": agent.status,
            "tool_calls": self.tool_calls,
            "workspace": self.workspace.name if self.workspace is not None else None,
            "agent": asdict(agent),
        }


class WorkspaceSession(WorkspaceToolSession):
    archive_input_directory = Path(".")

    def __init__(
        self,
        task_id: str,
        workspace: Path,
        prompt: str,
        docker: str,
        container: str,
        command_timeout: float,
        stop_event: threading.Event,
        label: str,
        *,
        max_consecutive_execution_timeouts: int = 1,
    ):
        super().__init__(task_id, prompt, stop_event, label)
        self.workspace = workspace
        self.docker = docker
        self.container = container
        self.command_timeout = command_timeout
        self.max_consecutive_execution_timeouts = max_consecutive_execution_timeouts
        self.consecutive_execution_timeouts = 0

    def execute_command(self, command: str) -> dict:
        cmd = [self.docker, "exec", self.container]
        command_deadline = deadline = time.monotonic() + self.command_timeout
        status_marker = None
        if self.max_consecutive_execution_timeouts > 1:
            status_marker = f"sf-exit-{uuid.uuid4().hex}:"
            cmd.extend([
                "timeout", "--signal=KILL", f"{self.command_timeout}s",
                "/bin/sh", "-c", _REPORT_COMMAND_STATUS, "sf_exec", command, status_marker,
            ])
            # Let the in-container supervisor stop the command and its children
            # before the host-side deadline handles a stuck Docker connection.
            deadline += 5
        else:
            cmd.extend(["/bin/sh", "-c", command])
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            with subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr
            ) as proc:
                try:
                    while proc.poll() is None:
                        if self.stop_event.is_set():
                            raise EpisodeCancelled("Evaluation interrupted by the coordinator")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError(COMMAND_TIMEOUT_ERROR)
                        try:
                            proc.wait(timeout=min(remaining, 0.2))
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    if proc.poll() is None:
                        proc.kill()
            exit_code = proc.returncode
            timed_out = (
                status_marker is not None
                and exit_code in (124, 137)
                and time.monotonic() >= command_deadline
            )
            stdout.seek(0)
            stderr.seek(0)
            if status_marker is not None and exit_code == 0:
                exit_code, stderr_output = _read_command_status(stderr, status_marker.encode("ascii"))
            else:
                stderr_output = stderr.read(COMMAND_OUTPUT_LIMIT + 1)
            payload = {
                "exit_code": exit_code,
                "stdout": _decode_command_output(stdout.read(COMMAND_OUTPUT_LIMIT + 1)),
                "stderr": _decode_command_output(stderr_output),
            }
            if timed_out:
                self.consecutive_execution_timeouts += 1
                if self.consecutive_execution_timeouts >= self.max_consecutive_execution_timeouts:
                    raise TimeoutError(
                        f"{COMMAND_TIMEOUT_ERROR} ({self.consecutive_execution_timeouts} consecutive timeouts)"
                    )
                payload.update(
                    error=f"Command exceeded {self.command_timeout}s. Try a shorter command.",
                    timed_out=True,
                    consecutive_timeouts=self.consecutive_execution_timeouts,
                    max_consecutive_execution_timeouts=self.max_consecutive_execution_timeouts,
                )
            else:
                self.consecutive_execution_timeouts = 0
        return payload

    def close(self) -> None:
        result = subprocess.run(
            [self.docker, "rm", "-f", self.container], capture_output=True, text=True, timeout=30
        )
        if result.returncode and "No such container" not in result.stderr:
            raise RuntimeError(f"Could not stop workspace container: {result.stderr.strip()}")


def _read_command_status(stderr, marker: bytes) -> tuple[int, bytes]:
    if stderr.seek(0, os.SEEK_END):
        # A background child can append stderr after the main shell writes its status.
        with mmap.mmap(stderr.fileno(), 0, access=mmap.ACCESS_READ) as output:
            offset = output.rfind(marker)
            start = offset + len(marker)
            status = output[start:start + 4]
            if offset >= 0 and len(status) == 4 and status[:3].isdigit() and status[3:] == b"\n":
                limit = COMMAND_OUTPUT_LIMIT + 1
                before = output[:min(offset, limit)]
                tail = start + 4
                return int(status[:3]), before + output[tail:tail + limit - len(before)]
    raise RuntimeError("Workspace command did not report its exit status")


def _decode_command_output(value: bytes) -> str:
    output = value[:COMMAND_OUTPUT_LIMIT].decode("utf-8", errors="replace")
    if len(value) > COMMAND_OUTPUT_LIMIT:
        output += "\n[output truncated]"
    return output
