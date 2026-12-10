import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from test_core import CounterEnv

import sf_framework.runner as runner
from sf_framework.config import Config, EvaluationConfig, LearningConfig, load_config
from sf_framework.core import AgentResult, EpisodeSession, Grade
from sf_framework.execution import WorkspaceSession
from sf_framework.experience import archive_attempt
from sf_framework.knowledge import Knowledge, KnowledgeStore


class Suite:
    default_max_steps = 3

    def task_ids(self):
        return ["a", "b"]

    def make_environment(self):
        return CounterEnv()

    def metadata(self):
        return {"name": "test-only", "version": 1}


class Driver:
    def __init__(self):
        self.calls = 0

    def run(self, session, output):
        self.calls += 1
        session.call("sf_step", {"action": "finish"})
        return AgentResult("completed", model="fake-test-model")


@pytest.mark.parametrize("produce_artifacts", [False, True])
def test_training_archives_workspace_after_scoring(tmp_path, monkeypatch, produce_artifacts):
    def start(suite, task_id, attempt, max_steps, stop_event, label):
        workspace = attempt / "workspace"
        workspace.mkdir()
        (workspace / "source.txt").write_text("original")
        (workspace / "untouched.txt").write_text("resource")
        session = WorkspaceSession(task_id, workspace, "Build", "docker", "test", 30, stop_event, label)
        monkeypatch.setattr(session, "close", lambda: None)
        return session

    def execute(session, attempt):
        workspace = session.workspace
        assert (workspace / "source.txt").read_text() == "original"
        if produce_artifacts:
            (workspace / "source.txt").write_text("modified")
            (workspace / "build").mkdir()
            (workspace / "build/result.txt").write_text("deliverable")
        return AgentResult("completed")

    training = tmp_path / "train"
    knowledge = tmp_path / "knowledge"
    training.mkdir()
    config = LearningConfig(mode="evolve", root=str(knowledge), experience=False, skills=False)
    result = runner._execute_episode(
        object(), SimpleNamespace(start=start), EvaluationConfig("file_text", {
            "path": "build/result.txt" if produce_artifacts else "source.txt",
            "expected": "deliverable" if produce_artifacts else "original",
        }), lambda: SimpleNamespace(run=execute), 0, "a", 1, None, training, Event(),
        learning=(config, KnowledgeStore(config), Knowledge()),
        progress=runner.RunProgress("test", 1, 1, {}), training=(knowledge, "run-fingerprint"),
    )

    assert result["success"] and result["workspace_archived"]
    attempt = knowledge / result["attempt_directory"]
    manifest = {"fingerprint": "run-fingerprint", "learning": {"raw_directory": "../knowledge/raw"}}
    imported = archive_attempt(tmp_path / "imported/raw", training, manifest, result)
    for root in (attempt, imported):
        workspace = root / "workspace"
        assert (workspace / "input/source.txt").read_text() == "original"
        assert (workspace / "input/untouched.txt").read_text() == "resource"
        assert not (workspace / "source.txt").exists()
        assert not (workspace / "artifacts/untouched.txt").exists()
        if produce_artifacts:
            assert (workspace / "artifacts/source.txt").read_text() == "modified"
            assert (workspace / "artifacts/build/result.txt").read_text() == "deliverable"
        else:
            assert not (workspace / "artifacts").exists()


def test_resume_and_manifest_reject_changed_conditions(tmp_path, monkeypatch):
    driver = Driver()
    monkeypatch.setattr(runner, "task_suite", lambda _: Suite())
    monkeypatch.setattr(runner, "agent", lambda _: driver)
    config = Config()
    config.agent.kind = "fake"
    config.run.output = str(tmp_path / "run")
    config.run.episodes = 2
    assert runner.run(config)["successes"] == 2
    assert driver.calls == 2
    assert runner.run(config, resume=True)["successes"] == 2
    assert driver.calls == 2
    config.run.max_steps = 7
    with pytest.raises(ValueError, match="Resume rejected"):
        runner.run(config, resume=True)


class PartialEvaluator:
    def __init__(self, config):
        self.score = config.options["score"]

    def metadata(self, task_metadata):
        return {"score_range": [0, 1]}

    def evaluate(self, episode):
        assert episode.environment_grade.success
        assert episode.workspace is None
        return Grade(self.score, False, {"rule": "test_override"})


def test_evaluator_can_change_the_grade_without_changing_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "task_suite", lambda _: Suite())
    monkeypatch.setattr(runner, "agent", lambda _: Driver())
    config = Config()
    config.agent.kind = "fake"
    config.run.output = str(tmp_path / "run")
    config.evaluation.kind = f"{__name__}:PartialEvaluator"
    config.evaluation.options = {"score": 0.25}
    result = runner.run(config)["results"][0]
    assert result["terminated"] and result["stopped_reason"] == "terminal"
    assert result["execution_tool_calls"] == result["tool_calls"] == 1
    assert result["learning_tool_calls"] == 0
    assert result["score"] == 0.25 and not result["success"]
    assert result["evaluation"]["status"] == "completed"
    config.evaluation.options["score"] = 0.5
    with pytest.raises(ValueError, match="Resume rejected"):
        runner.run(config, resume=True)


@pytest.mark.parametrize("verifier_error", [False, True])
def test_live_evaluator_scores_before_session_cleanup(tmp_path, monkeypatch, verifier_error):
    calls = []

    class Session:
        workspace = None
        environment_grade = None
        evaluation_context = object()

        def close(self):
            calls.append("close")

        def execution_result(self, outcome):
            return {"task_id": "a", "steps": None, "agent_status": outcome.status}

    session = Session()

    class Executor:
        def start(self, *_):
            return session

    class Agent:
        def run(self, *_):
            calls.append("solve")
            return AgentResult("completed")

    class Evaluator:
        def evaluate(self, episode):
            calls.append("grade")
            assert episode.evaluation_context is session.evaluation_context
            if verifier_error:
                raise RuntimeError("verifier crashed")
            return Grade(1.0, True)

    monkeypatch.setattr(runner, "evaluator", lambda _: Evaluator())
    result = runner._execute_episode(
        Suite(),
        Executor(),
        Config().evaluation,
        Agent,
        0,
        "a",
        1,
        None,
        tmp_path,
        runner.threading.Event(),
        progress=runner.RunProgress("test", 1, 1, {}),
    )
    assert calls == ["solve", "grade", "close"]
    assert result["evaluation"]["status"] == ("error" if verifier_error else "completed")
    assert result["success"] is not verifier_error


def test_partial_agent_failure_is_preserved_and_retry_is_separate(tmp_path, monkeypatch):
    class Failing:
        def run(self, session, output):
            session.call("sf_step", {"action": "wait"})
            raise RuntimeError("transport lost")

    monkeypatch.setattr(runner, "task_suite", lambda _: Suite())
    monkeypatch.setattr(runner, "agent", lambda _: Failing())
    config = Config()
    config.agent.kind = "fake"
    config.run.output = str(tmp_path / "run")
    first = runner.run(config)
    assert first["results"][0]["steps"] == 1
    assert first["agent_statuses"] == {"error": 1}
    monkeypatch.setattr(runner, "agent", lambda _: Driver())
    assert runner.run(config, resume=True, retry_errors=True)["successes"] == 1
    episode = tmp_path / "run/episodes/00000"
    failed = json.loads((episode / "attempt_001/result.json").read_text())
    retried = json.loads((episode / "attempt_002/result.json").read_text())
    assert failed["agent_status"] == "error" and failed["steps"] == 1
    assert retried["success"] and retried["steps"] == 1


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("phase", ["prepare", "cleanup", "finalize", "persist"])
def test_one_task_failure_does_not_stop_the_run(tmp_path, monkeypatch, workers, phase):
    config = Config()
    config.agent.kind = "fake"
    config.run.output = str(tmp_path / "run")
    config.run.episodes = 2
    config.run.workers = workers
    episode = Path(config.run.output) / "episodes/00000"
    inject = True
    real_mkdir = Path.mkdir
    real_close = EpisodeSession.close
    real_result = EpisodeSession.execution_result
    real_write = runner.write_json

    def mkdir(path, *args, **kwargs):
        if inject and phase == "prepare" and path == episode / "attempt_001":
            raise OSError("attempt directory unavailable")
        return real_mkdir(path, *args, **kwargs)

    def close(session):
        real_close(session)
        if inject and phase == "cleanup" and session.task_id == "a":
            raise RuntimeError("task cleanup failed")

    def execution_result(session, outcome):
        if inject and phase == "finalize" and session.task_id == "a":
            raise ValueError("cannot build result")
        return real_result(session, outcome)

    def write(path, value):
        if inject and phase == "persist" and path == episode / "result.json":
            raise OSError("episode result unavailable")
        return real_write(path, value)

    driver = Driver()
    monkeypatch.setattr(Path, "mkdir", mkdir)
    monkeypatch.setattr(EpisodeSession, "close", close)
    monkeypatch.setattr(EpisodeSession, "execution_result", execution_result)
    monkeypatch.setattr(runner, "write_json", write)
    monkeypatch.setattr(runner, "task_suite", lambda _: Suite())
    monkeypatch.setattr(runner, "agent", lambda _: driver)

    summary = runner.run(config)
    failed, other = summary["results"]
    assert summary["complete"] and not summary["execution"]["interrupted"]
    assert failed["agent_status"] == "error"
    assert "kind" not in failed["evaluation"]
    assert other["task_id"] == "b" and other["success"]
    if phase == "prepare":
        assert "attempt directory unavailable" in failed["error"]
    else:
        assert failed["evaluation"]["status"] == "completed" and failed["score"] == 1
    assert runner.run(config, resume=True)["results"] == summary["results"]

    previous_calls = driver.calls
    inject = False
    retried = runner.run(config, resume=True, retry_errors=True)
    assert retried["agent_statuses"] == {"completed": 2}
    assert retried["execution"]["new_results"] == 1
    assert driver.calls == previous_calls + 1


def test_config_paths_and_unknown_fields(tmp_path):
    p = tmp_path / "configs" / "test.toml"
    p.parent.mkdir()
    p.write_text('[task]\nroot="../data"\n[run]\noutput="../out"\n')
    config = load_config(p)
    assert config.task.root == str(tmp_path / "data")
    p.write_text('[agent]\nmodle="typo"\n')
    with pytest.raises(ValueError, match="Unknown agent"):
        load_config(p)


def test_requested_task_ids_are_validated(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "task_suite", lambda _: Suite())
    config = Config()
    config.run.output = str(tmp_path / "run")
    config.run.task_ids = ["outside-split"]
    with pytest.raises(ValueError, match="task_ids"):
        runner.run(config)


def test_plugin_factory_without_modifying_core():
    from sf_framework.registry import resolve

    assert resolve("sf_framework.config:Config", {}) is Config


def test_summary_retains_errors_in_denominator():
    rows = [
        {
            "success": True,
            "score": 1,
            "steps": 1,
            "agent_status": "completed",
            "stopped_reason": "terminal",
        },
        {
            "success": False,
            "score": 0,
            "steps": 1,
            "agent_status": "error",
            "stopped_reason": "error",
        },
    ]
    report = runner.summarize(rows, 3)
    assert report["success_rate"] == 0.5 and report["mean_score_0_100"] == 50
    assert not report["complete"]


def test_general_task_score_range_is_explicit():
    rows = [
        {
            "success": True,
            "score": 7,
            "steps": 1,
            "agent_status": "completed",
            "stopped_reason": "terminal",
        }
    ]
    assert runner.summarize(rows, 1, (0, 10))["mean_score_0_100"] == 70
    assert runner.summarize(rows, 1, None)["mean_score_0_100"] is None


def test_output_lock_rejects_concurrent_run(tmp_path):
    import fcntl

    config = Config()
    config.run.output = str(tmp_path)
    with (tmp_path / ".run.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="Another evaluation"):
            runner.run(config)


def test_total_tool_call_budget_cannot_be_lower_than_execution_budget():
    config = Config()
    config.agent.max_tool_calls = 100
    config.agent.max_total_tool_calls = 99
    with pytest.raises(ValueError, match="max_total_tool_calls"):
        config.validate()
    config.agent.max_total_tool_calls = 100
    config.validate()
