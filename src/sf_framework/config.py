from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


@dataclass
class TaskConfig:
    kind: str = "alfworld"
    split: str = "test"
    root: str = "data/alfworld"
    action_mode: str = "admissible"
    catalog: str = "full"
    games_subdir: str = "json_2.1.1"
    seed: int = 233
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentConfig:
    kind: str = "codex"
    model: str | None = None
    auth: str = "existing"
    codex_acp_binary: str = "codex-acp"
    codex_home: str | None = None
    provider: str | None = None
    base_url: str | None = None
    api_key_env: str = "OPENAI_API_KEY"
    reasoning_effort: str | None = None
    timeout_seconds: float = 1800
    max_model_calls: int = 200
    max_tool_calls: int = 400
    max_total_tool_calls: int | None = None
    temperature: float | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunConfig:
    output: str = "runs/default"
    episodes: int | None = 1
    start: int = 0
    task_ids: list[str] = field(default_factory=list)
    max_steps: int | None = None
    workers: int = 1
    root: str | None = None


@dataclass
class ExecutionConfig:
    kind: str = "step"
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class EvaluationConfig:
    kind: str = "environment"
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class LearningConfig:
    mode: str = "off"
    working_memory: bool = False
    experience: bool = True
    skills: bool = True
    root: str = "knowledge"
    qmd_binary: str = "qmd"
    qmd_mode: str = "query"
    mini_batch_size: int = 1
    batch_size: int = 1
    validation_task_ids: list[str] = field(default_factory=list)


@dataclass
class Config:
    task: TaskConfig = field(default_factory=TaskConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    run: RunConfig = field(default_factory=RunConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    evaluation: EvaluationConfig = field(default_factory=EvaluationConfig)
    learning: LearningConfig = field(default_factory=LearningConfig)
    maintainer: AgentConfig | None = None

    def resolve_run_paths(self) -> None:
        if self.run.root is not None:
            root = Path(self.run.root).expanduser().resolve()
            self.run.root = str(root)
            self.run.output = str(root / ("train" if self.learning.mode == "evolve" else "test"))
            self.learning.root = str(root / "knowledge")

    @property
    def maintainer_agent(self) -> AgentConfig:
        return self.maintainer if self.maintainer is not None else self.agent

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.maintainer is None:
            del data["maintainer"]
        return data

    def validate(self) -> None:
        learning = self.learning
        if learning.mode not in {"off", "frozen", "evolve"}:
            raise ValueError("learning.mode must be off, frozen or evolve")
        if learning.qmd_mode != "query":
            raise ValueError('learning.qmd_mode must be "query"')
        if type(learning.mini_batch_size) is not int or learning.mini_batch_size < 1:
            raise ValueError("learning.mini_batch_size must be a positive integer")
        if type(learning.batch_size) is not int or learning.batch_size < 1:
            raise ValueError("learning.batch_size must be a positive integer")
        if len(set(learning.validation_task_ids)) != len(learning.validation_task_ids):
            raise ValueError("Learning validation task IDs must be distinct")
        if learning.mode == "evolve" and learning.skills and not learning.validation_task_ids:
            raise ValueError("Skill evolution needs validation task IDs")
        if type(self.run.workers) is not int or self.run.workers < 1:
            raise ValueError("run.workers must be a positive integer")
        if self.task.action_mode not in {"admissible", "generation"}:
            raise ValueError("task.action_mode must be admissible or generation")
        if self.run.start < 0 or (self.run.episodes is not None and self.run.episodes < 1):
            raise ValueError("start must be nonnegative and episodes must be positive")
        if self.run.max_steps is not None and self.run.max_steps < 1:
            raise ValueError("max_steps must be positive")
        agents = [("agent", self.agent)]
        if self.maintainer is not None:
            agents.append(("maintainer", self.maintainer))
        for name, settings in agents:
            if settings.auth not in {"existing", "chatgpt", "api_key", "provider"}:
                raise ValueError(f"{name}.auth must be existing, chatgpt, api_key or provider")
            if min(settings.timeout_seconds, settings.max_model_calls) <= 0:
                raise ValueError("Agent budgets must be positive")
            if type(settings.max_tool_calls) is not int or settings.max_tool_calls < 1:
                raise ValueError(f"{name}.max_tool_calls must be a positive integer")
            if settings.max_total_tool_calls is not None and (
                type(settings.max_total_tool_calls) is not int
                or settings.max_total_tool_calls < settings.max_tool_calls
            ):
                raise ValueError(f"{name}.max_total_tool_calls must be an integer >= max_tool_calls")
            if settings.kind == "openai_chat" and not settings.model:
                raise ValueError("openai_chat requires an explicit model")
            if settings.base_url and not settings.base_url.startswith(("http://", "https://")):
                raise ValueError("base_url must be an HTTP(S) URL")
            if settings.base_url and ("@" in settings.base_url or "?" in settings.base_url):
                raise ValueError("Keep credentials out of base_url; use api_key_env")


def load_config(path: Path) -> Config:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    types = {
        "task": TaskConfig,
        "agent": AgentConfig,
        "run": RunConfig,
        "execution": ExecutionConfig,
        "evaluation": EvaluationConfig,
        "learning": LearningConfig,
        "maintainer": AgentConfig,
    }
    if unknown := set(data) - types.keys():
        raise ValueError(f"Unknown config sections: {sorted(unknown)}")
    sections = {}
    for name, cls in types.items():
        if name == "maintainer" and name not in data:
            continue
        values = data.get(name, {})
        if name == "learning":
            # Older run configurations can start a new run using just their validation IDs.
            values.pop("regression_task_ids", None)
            if "snapshot" in values:
                raise ValueError("Use learning.root to select a Wiki workspace; remove learning.snapshot")
        unknown = set(values) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError(f"Unknown {name} options: {sorted(unknown)}")
        sections[name] = cls(**values)
    cfg = Config(**sections)
    # Paths are relative to the config file, not the caller's working directory.
    path_settings = [
        (cfg.task, "root"), (cfg.run, "output"), (cfg.agent, "codex_home"),
        (cfg.learning, "root"), (cfg.run, "root"),
    ]
    if cfg.maintainer is not None:
        path_settings.append((cfg.maintainer, "codex_home"))
    for obj, key in path_settings:
        value = getattr(obj, key)
        if value:
            p = Path(value).expanduser()
            setattr(obj, key, str((path.parent / p).resolve() if not p.is_absolute() else p))
    cfg.validate()
    if Path(cfg.learning.qmd_binary).parent != Path(".") or "/" in cfg.learning.qmd_binary:
        cfg.learning.qmd_binary = str((path.parent / cfg.learning.qmd_binary).resolve())
    return cfg
