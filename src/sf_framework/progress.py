from __future__ import annotations

import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from rich import box
from rich.console import Console, Group, NewLine
from rich.live import Live
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

MAX_PROGRESS_WIDTH = 100


def _display_text(value: str) -> str:
    return " ".join("".join(char for char in value if char.isprintable() or char.isspace()).split())


def _outcome(row: dict) -> str:
    if row["agent_status"] == "interrupted":
        return "Interrupted"
    if row["agent_status"] in {"error", "timeout", "failed"} or row.get("evaluation", {}).get("status") == "error":
        return "Error"
    return "Passed" if row["success"] else "Failed"


def _duration(seconds: float) -> str:
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


@dataclass
class TaskProgress:
    index: int
    name: str
    lock: threading.Lock
    started: float = field(default_factory=time.monotonic)
    phase: str = "Starting environment"
    calls: int = 0
    latest_call: str | None = None
    latest_tool: str = ""
    tool_status: str = ""
    finished: float | None = None

    def set_phase(self, phase: str) -> None:
        with self.lock:
            self.phase = phase

    def start_tool(self, call_id: str, name: str, arguments: object) -> None:
        label = _display_text(name)
        if name == "sf_step" and isinstance(arguments, dict) and isinstance(action := arguments.get("action"), str):
            label += f" · {_display_text(action)}"
        with self.lock:
            self.calls += 1
            self.latest_call = call_id
            self.latest_tool = label
            self.tool_status = "running"

    def finish_tool(self, call_id: str, status: str) -> None:
        with self.lock:
            if self.latest_call == call_id:
                self.tool_status = status

    @contextmanager
    def observe_tools(self):
        token = current_task.set(self)
        try:
            yield
        finally:
            current_task.reset(token)

    def finish(self, row: dict) -> None:
        with self.lock:
            self.phase = f"{_outcome(row)} · {row['score']:.3f}"
            self.finished = time.monotonic()


current_task: ContextVar[TaskProgress | None] = ContextVar("task_progress", default=None)
_active_console: ContextVar[Console | None] = ContextVar("progress_console", default=None)


class RunProgress:
    def __init__(
        self, label: str, total: int, workers: int, resumed: dict[int, dict],
        *, parallelism_label: str = "Workers", started: float | None = None,
    ):
        parent_console = _active_console.get()
        self.console = parent_console if parent_console is not None else Console(
            file=sys.stderr, force_terminal=sys.stderr.isatty(),
        )
        self.label, self.total, self.workers = label, total, workers
        self.parallelism_label = parallelism_label
        self.started = time.monotonic() if started is None else started
        self.outcomes = {index: _outcome(row) for index, row in resumed.items()}
        self.reused = sum(outcome != "Interrupted" for outcome in self.outcomes.values())
        self.tasks: dict[str, TaskProgress] = {}
        self.lock = threading.Lock()
        self.phase = ""
        self.live = None
        if self.console.is_terminal and not self.console.is_dumb_terminal:
            self.live = Live(
                console=self.console, get_renderable=self.render, refresh_per_second=4,
                transient=parent_console is not None, redirect_stdout=False, redirect_stderr=False,
            )

    def __enter__(self):
        self._token = _active_console.set(self.console)
        try:
            if self.live is not None:
                self.live.start(refresh=True)
            else:
                self.console.print(
                    Text(
                        f"{self.parallelism_label}: {self.workers}; "
                        f"pending: {self.total - self.reused}; reused: {self.reused}"
                    )
                )
        except BaseException:
            _active_console.reset(self._token)
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self.live is not None:
                self.live.stop()
        finally:
            _active_console.reset(self._token)

    def start_task(self, worker: str, index: int, task_id: str) -> TaskProgress:
        parts = task_id.rsplit("/", 3)
        name = parts[-3] if len(parts) >= 3 and parts[-1] == "game.tw-pddl" else task_id
        task = TaskProgress(index, _display_text(name), self.lock)
        with self.lock:
            self.tasks[worker] = task
        return task

    def set_phase(self, phase: str) -> None:
        with self.lock:
            self.phase = phase

    def record_result(self, row: dict) -> None:
        index = row["episode_index"]
        with self.lock:
            if index in self.outcomes:
                return
            outcome = self.outcomes[index] = _outcome(row)
        if self.live is None:
            self.console.print(Text(
                f"[{index + 1}/{self.total}] {_display_text(row['task_id'])} "
                f"{outcome.lower()} score={row['score']:.3f} status={_display_text(row['agent_status'])}"
            ), soft_wrap=True)

    def _timing(self, now: float, completed: int, phase: str) -> Text:
        elapsed = max(0, now - self.started)
        pending = self.total - completed
        finished_now = completed - self.reused
        sample_size = min(self.workers, self.total - self.reused)
        total_text, remaining_text = "—", "—"
        if pending == 0 and not phase:
            total_text, remaining_text = _duration(elapsed), _duration(0)
        elif pending > 0 and finished_now >= sample_size:
            remaining = elapsed * pending / finished_now
            total_text, remaining_text = _duration(elapsed + remaining), _duration(remaining)
        return Text(
            f"Elapsed {_duration(elapsed)}  ·  Est. total {total_text}  ·  Remaining {remaining_text}"
        )

    def render(self) -> Group:
        now = time.monotonic()
        width = min(MAX_PROGRESS_WIDTH, self.console.width)
        table = Table(width=width, box=box.ROUNDED, padding=(0, 1), border_style="dim")
        table.add_column("Task", no_wrap=True, overflow="ellipsis", ratio=1)
        table.add_column("Status", no_wrap=True, overflow="ellipsis", max_width=20)
        table.add_column("Calls", justify="right", no_wrap=True)
        table.add_column("Latest tool", no_wrap=True, overflow="ellipsis", ratio=1)
        table.add_column("Time", justify="right", no_wrap=True)
        with self.lock:
            counts = Counter(self.outcomes.values())
            completed = len(self.outcomes) - counts["Interrupted"]
            running = sum(task.finished is None for task in self.tasks.values())
            phase = self.phase
            for task in self.tasks.values():
                elapsed = (task.finished if task.finished is not None else now) - task.started
                latest = Text(task.latest_tool)
                if task.tool_status:
                    latest.append(f" [{task.tool_status}]", style="dim")
                table.add_row(
                    Text(f"{task.index + 1}/{self.total}  {task.name}"), Text(task.phase),
                    str(task.calls), latest, _duration(elapsed),
                )
        summary = Text(
            f"{self.label}  {completed}/{self.total} complete  ·  {running} running  ·  "
            f"{counts['Passed']} passed  ·  {counts['Failed']} failed  ·  "
            f"{counts['Error']} errors  ·  {counts['Interrupted']} interrupted"
        )
        if phase:
            summary.append(f"  ·  {phase}", style="cyan")
        return Group(
            summary, self._timing(now, completed, phase),
            ProgressBar(total=self.total, completed=completed, width=width), NewLine(), table,
        )
