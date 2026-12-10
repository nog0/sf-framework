from __future__ import annotations

import copy
import importlib.metadata
import inspect
import json
import math
import os
import platform
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, closing
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from sf_framework.config import Config, EvaluationConfig
from sf_framework.core import (
    AgentResult,
    EpisodeCancelled,
    EvaluationInput,
    fingerprint,
    sha256_file,
    write_json,
)
from sf_framework.experience import raw_attempt_result, run_attempts
from sf_framework.knowledge import Knowledge, KnowledgeStore
from sf_framework.learning_session import LearningSession
from sf_framework.progress import RunProgress
from sf_framework.registry import agent, evaluator, execution_backend, task_suite
from sf_framework.workspace_archive import copy_workspace_files, finalize_workspace_archive


def summarize(results: list[dict], planned: int, score_range=(0, 1)) -> dict:
    n = len(results)
    successes = sum(bool(x["success"]) for x in results)
    p = successes / n if n else 0
    z = 1.96
    center = (p + z * z / (2 * n)) / (1 + z * z / n) if n else 0
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n) if n else 0
    mean_score = sum(r["score"] for r in results) / n if n else None
    normalized = None
    if mean_score is not None and score_range is not None:
        lo, hi = score_range
        if hi > lo:
            normalized = 100 * (mean_score - lo) / (hi - lo)
    calls = [r.get("agent", {}).get("model_calls") for r in results]
    steps = [r["steps"] for r in results if r["steps"] is not None]
    return {
        "planned": planned,
        "evaluated": n,
        "complete": n == planned and all(r["agent_status"] != "interrupted" for r in results),
        "successes": successes,
        "success_rate": p if n else None,
        "success_rate_wilson_95": [center - half, center + half] if n else None,
        "mean_score": mean_score,
        "mean_score_0_100": normalized,
        "score_range": score_range,
        "total_observed_model_calls": sum(x for x in calls if x is not None),
        "mean_steps": sum(steps) / len(steps) if steps else None,
        "agent_statuses": dict(Counter(r["agent_status"] for r in results)),
        "stopped_reasons": dict(Counter(r["stopped_reason"] for r in results)),
        "results": results,
    }


def _identity(manifest: dict) -> dict:
    identity = copy.deepcopy(manifest)
    identity.pop("fingerprint", None)
    identity["config"]["run"].pop("workers", None)
    return identity


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append_event(path: Path, event: dict) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")


def run(
    config: Config,
    *,
    resume=False,
    retry_errors=False,
    executor_schema: str | None = None,
    validation_knowledge: Knowledge | None = None,
) -> dict:
    # Advisory process lock prevents two evaluations from writing the same run.
    import fcntl

    if config.run.root is not None:
        config = copy.deepcopy(config)
        config.resolve_run_paths()
    config.validate()
    if config.run.root is not None:
        for name in ("train", "test", "knowledge"):
            (Path(config.run.root) / name).mkdir(parents=True, exist_ok=True)
    output = Path(config.run.output)
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".run.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"Another evaluation is using {output}") from exc
        try:
            with closing(KnowledgeStore(config.learning, executor_schema=executor_schema)) as store:
                return _run(
                    config, store, resume=resume, retry_errors=retry_errors,
                    validation_knowledge=validation_knowledge,
                )
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _execute_episode(
    suite,
    executor,
    evaluation: EvaluationConfig,
    driver_factory,
    index: int,
    task_id: str,
    planned: int,
    max_steps: int | None,
    output: Path,
    stop_event: threading.Event,
    learning: tuple | None = None,
    *,
    progress: RunProgress,
    training: tuple[Path, str] | None = None,
) -> dict | None:
    if stop_event.is_set():
        return None
    item_id = None
    episode = None
    if training is not None:
        artifact_root, run_fingerprint = training
        item_id = uuid.uuid4().hex
        attempt = artifact_root / "raw" / item_id
    else:
        artifact_root = output
        episode = output / "episodes" / f"{index:05d}"
        attempt = episode / "attempt_001"
    worker = threading.current_thread().name
    started, started_at = time.monotonic(), _now()
    activity = None
    phase = "preparing the attempt"
    try:
        if episode is not None:
            attempt_number = 1
            while attempt.exists():
                attempt_number += 1
                attempt = episode / f"attempt_{attempt_number:03d}"
        attempt.mkdir(parents=True)
        activity = progress.start_task(worker, index, task_id)
        phase = "finalizing the task result"
        with ExitStack() as archive_resources:
            result = _run_attempt(
                suite, executor, evaluation, driver_factory, task_id, max_steps,
                attempt, stop_event, learning, activity, f"{index + 1}/{planned} {worker}",
                archive_resources=archive_resources if training is not None else None,
            )
    except (KeyboardInterrupt, EpisodeCancelled):
        stop_event.set()
        result = _task_failure(task_id, max_steps, AgentResult("interrupted"))
    except Exception as exc:
        outcome = AgentResult("error", message=f"{phase}: {type(exc).__name__}: {exc}")
        result = _task_failure(task_id, max_steps, outcome)

    metadata = {
        "episode_index": index,
        "worker": worker,
        "started_at": started_at,
        "finished_at": _now(),
        "elapsed_seconds": time.monotonic() - started,
        "attempt_directory": attempt.relative_to(artifact_root).as_posix(),
    }
    if learning is not None:
        _, _, knowledge = learning
        metadata["attempt_id"] = item_id or uuid.uuid4().hex
        metadata["learning"] = {"wiki_revision": knowledge.id}
        metadata["learning"].update(result.pop("learning", {}))
    if training is not None:
        metadata["run_fingerprint"] = run_fingerprint
    result.update(metadata)

    # Keep a summary row even if this task's own result cannot be persisted.
    for path in (attempt / "result.json", episode / "result.json" if episode else None):
        if path is None:
            continue
        try:
            if training is not None:
                stored = raw_attempt_result(result)
                write_json(path, stored)
                result = {**stored, "task_id": task_id}
            else:
                write_json(path, result)
        except Exception as exc:
            message = f"{path}: {type(exc).__name__}: {exc}"
            result = _task_artifact_failure(task_id, max_steps, result, message)
            result.update(metadata)
    if activity is not None:
        activity.finish(result)
    return result


def _task_failure(task_id, max_steps, outcome):
    return {
        "task_id": task_id,
        "steps": 0 if max_steps is not None else None,
        "agent_status": outcome.status,
        "stopped_reason": "interrupted" if outcome.status == "interrupted" else "environment_error",
        "error": outcome.message,
        "agent": asdict(outcome),
        "score": 0.0,
        "success": False,
        "evaluation": {"status": "skipped"},
    }


def _task_artifact_failure(task_id, max_steps, prior, message):
    errors = [*prior.get("artifact_errors", []), message]
    status = "interrupted" if prior["agent_status"] == "interrupted" else "error"
    original_error = prior.get("error") or prior.get("agent", {}).get("details", {}).get("error")
    if not original_error and prior["agent_status"] in {"error", "failed", "timeout"}:
        original_error = prior.get("agent", {}).get("message")
    outcome = AgentResult(status, message=original_error or f"Saving the task result: {message}")
    row = _task_failure(task_id, max_steps, outcome)
    row.update(
        steps=prior["steps"],
        stopped_reason="artifact_error" if status == "error" else "interrupted",
        score=float(prior["score"]),
        success=prior["success"],
        evaluation={"status": prior["evaluation"]["status"]},
        artifact_errors=errors,
    )
    if error := prior["evaluation"].get("error"):
        row["evaluation"]["error"] = error
    for key in ("tool_calls", "execution_tool_calls", "learning_tool_calls"):
        if key in prior:
            row[key] = prior[key]
    return row


def _run_attempt(
    suite, executor, evaluation, driver_factory, task_id, max_steps, attempt, stop_event,
    learning, activity, label, *, archive_resources: ExitStack | None = None,
):
    session = None
    outcome = AgentResult("error")
    assessment = {"status": "skipped"}
    score, success = 0.0, False
    learning_session = None
    workspace_archive = None
    if learning is not None:
        config, store, knowledge = learning

    def close_session():
        try:
            session.close()
        except (KeyboardInterrupt, EpisodeCancelled):
            stop_event.set()
            outcome.status = "interrupted"
        except Exception as exc:
            outcome.details["cleanup_error"] = f"{type(exc).__name__}: {exc}"
            if outcome.status not in {"error", "failed", "timeout", "interrupted"}:
                outcome.status = "error"

    with ExitStack() as cleanup:
        try:
            driver = driver_factory()
            session = executor.start(
                suite,
                task_id,
                attempt,
                max_steps,
                stop_event,
                label,
            )
            cleanup.callback(close_session)
            workspace = attempt.resolve() / "workspace"
            if (
                archive_resources is not None
                and session.workspace is not None
                and session.workspace.resolve() == workspace
            ):
                stage = Path(archive_resources.enter_context(
                    TemporaryDirectory(prefix=".workspace-archive-", dir=attempt),
                ))
                input_directory = getattr(session, "archive_input_directory", Path("."))
                copy_workspace_files(workspace / input_directory, stage / "workspace" / "input")
                workspace_archive = (workspace, stage, input_directory)
            if learning is not None:
                learning_session = LearningSession(
                    session, config, store, knowledge, attempt
                )
            activity.set_phase("Running agent")
            with activity.observe_tools():
                outcome = driver.run(learning_session or session, attempt)
        except (KeyboardInterrupt, EpisodeCancelled):
            stop_event.set()
            outcome = AgentResult("interrupted")
        except Exception as exc:
            outcome = AgentResult("error", message=f"{type(exc).__name__}: {exc}")

        context = getattr(session, "evaluation_context", None)
        if context is None:
            cleanup.close()
        if (
            session is not None
            and outcome.status != "interrupted"
            and not (session.workspace is not None and "cleanup_error" in outcome.details)
        ):
            activity.set_phase("Scoring")
            try:
                grader = evaluator(copy.deepcopy(evaluation))
                grade = grader.evaluate(
                    EvaluationInput(
                        task_id,
                        attempt,
                        outcome,
                        session.environment_grade,
                        session.workspace,
                        evaluation_context=context,
                        task_suite=suite,
                    )
                )
                if not math.isfinite(grade.score) or type(grade.success) is not bool:
                    raise ValueError("Evaluator must return a finite score and a boolean success")
                score, success = float(grade.score), grade.success
                assessment.update(status="completed", details=grade.details)
                if grading_error := getattr(grade, "error", None):
                    assessment.update(status="error", error=grading_error)
            except (KeyboardInterrupt, EpisodeCancelled):
                stop_event.set()
                outcome.status = "interrupted"
            except Exception as exc:
                assessment.update(status="error", error=f"{type(exc).__name__}: {exc}")

    result = {}
    try:
        result = (
            session.execution_result(outcome) if session is not None
            else _task_failure(task_id, max_steps, outcome)
        )
        if "tool_calls" in result:
            result["execution_tool_calls"] = result["tool_calls"]
            result["learning_tool_calls"] = 0
        if learning is not None:
            if learning_session is not None:
                result["tool_calls"] = learning_session.tool_calls
                result["learning_tool_calls"] = learning_session.extra_calls
            index_metadata = store.retrieval_metadata(knowledge)
            if index_metadata is not None:
                result["learning"] = {"retrieval": index_metadata}
    except EpisodeCancelled:
        raise
    except Exception as exc:
        outcome.details["result_error"] = f"{type(exc).__name__}: {exc}"
        if outcome.status != "interrupted":
            outcome.status = "error"
        failure = _task_failure(task_id, max_steps, outcome)
        failure["steps"] = result.get("steps", failure["steps"])
        failure["error"] = outcome.details["result_error"]
        result.update(failure)
    result.update(success=success, score=score, evaluation=assessment)
    if workspace_archive is not None and "cleanup_error" not in outcome.details:
        try:
            has_workspace = finalize_workspace_archive(*workspace_archive)
        except Exception as exc:
            message = f"Archiving workspace files: {type(exc).__name__}: {exc}"
            return _task_artifact_failure(task_id, max_steps, result, message)
        result.update(workspace="workspace" if has_workspace else None, workspace_archived=True)
    return result


def _run(
    config: Config,
    store: KnowledgeStore,
    *,
    resume=False,
    retry_errors=False,
    validation_knowledge: Knowledge | None = None,
) -> dict:
    started, started_at = time.monotonic(), _now()
    output = Path(config.run.output)
    if any(p.name != ".run.lock" for p in output.iterdir()) and not resume:
        raise ValueError(f"Output directory is not empty: {output}. Use --resume or a new path")
    suite = task_suite(config.task)
    available = suite.task_ids()
    if config.run.task_ids:
        selected = config.run.task_ids
        if len(set(selected)) != len(selected) or any(x not in available for x in selected):
            raise ValueError("task_ids must be distinct ids from the configured split")
    else:
        count = config.run.episodes
        selected = available[config.run.start : None if count is None else config.run.start + count]
        if not selected or (count is not None and len(selected) != count):
            raise ValueError(f"Requested range exceeds the {len(available)} available tasks")
    executor = execution_backend(config.execution)
    max_steps = executor.max_steps(suite, config.run.max_steps)
    if config.evaluation.kind == "environment" and config.execution.kind == "workspace":
        raise ValueError("Workspace execution requires a workspace evaluator, such as file_text")
    grader = evaluator(config.evaluation)
    environment_metadata = suite.metadata()
    coordinator_driver = agent(config.agent)
    source = Path(__file__).parent
    manifest = {
        "schema_version": 3,
        "config": config.as_dict(),
        "task_ids": selected,
        "max_steps": max_steps,
        "environment": environment_metadata,
        "execution": executor.metadata(),
        "evaluation": grader.metadata(environment_metadata),
        "agent_settings": coordinator_driver.metadata()
        if hasattr(coordinator_driver, "metadata")
        else {},
        "plugins_sha256": {
            name: sha256_file(Path(inspect.getfile(type(obj))))
            for name, obj in [
                ("task", suite),
                ("agent", coordinator_driver),
                ("execution", executor),
                ("evaluation", grader),
            ]
        },
        "framework_sha256": fingerprint(
            {str(p.relative_to(source)): sha256_file(p) for p in sorted(source.rglob("*.py"))}
        ),
        "python": {"executable": sys.executable, "version": platform.python_version()},
        "packages": dict(
            sorted(
                (p.metadata["Name"], p.version)
                for p in importlib.metadata.distributions()
                if p.metadata["Name"]
            )
        ),
        "protocol": "fresh agent and execution session per episode; independent task evaluator",
    }
    saved = output / "manifest.json"
    learning = config.learning
    initial_revision = None
    current_wiki_revision = None
    scope = {
        "task_kind": config.task.kind,
        "execution_kind": config.execution.kind,
    }
    if learning.mode == "evolve":
        reserved = set(learning.validation_task_ids)
        if reserved - set(available) or reserved.intersection(selected):
            raise ValueError(
                "Learning validation IDs must exist and be outside the acquisition tasks"
            )
        store.initialize()
        current_wiki_revision = store.load().id
    if learning.mode != "off":
        prior_manifest = json.loads(saved.read_text()) if saved.is_file() else {}
        if validation_knowledge is not None:
            initial_revision = validation_knowledge.id
        else:
            initial_revision = (
                prior_manifest.get("learning", {}).get("initial_wiki_revision")
                or current_wiki_revision
                or store.load().id
            )
        manifest["learning"] = {
            "initial_wiki_revision": initial_revision,
            "scope": scope,
            "schema_hashes": store.schema_hashes(),
        }
        if learning.mode == "evolve":
            manifest["learning"]["raw_directory"] = os.path.relpath(
                store.root / "raw", output.resolve()
            )
    if config.agent.kind == "codex":
        from sf_framework.agents.codex import acp_binary

        manifest["codex_acp_version"] = subprocess.check_output(
            [acp_binary(config.agent.codex_acp_binary), "--version"], text=True
        ).strip()
    manifest["fingerprint"] = fingerprint(_identity(manifest))
    score_range = manifest["evaluation"].get("score_range")
    if saved.exists():
        if _identity(json.loads(saved.read_text())) != _identity(manifest):
            raise ValueError(
                "Resume rejected: config, tasks, environment, dependencies, framework "
                "or learning schemas changed"
            )
    else:
        write_json(saved, manifest)

    results: dict[int, dict] = {}
    jobs = []
    training = (store.root, manifest["fingerprint"]) if learning.mode == "evolve" else None
    prior_training = {}
    if training is not None and resume:
        prior_training = {row["episode_index"]: row for row in run_attempts(output, manifest)}
    prior_artifact_errors = {}
    summary_path = output / "summary.json"
    if resume and summary_path.is_file():
        prior_artifact_errors = {
            row["episode_index"]: row
            for row in json.loads(summary_path.read_text())["results"]
            if row.get("artifact_errors")
        }
    for index, task_id in enumerate(selected):
        if training is not None:
            prior = prior_training.get(index)
        else:
            path = output / "episodes" / f"{index:05d}" / "result.json"
            prior = json.loads(path.read_text()) if path.exists() else None
        artifact_error = prior_artifact_errors.get(index)
        if artifact_error is not None and (
            prior is None or artifact_error["started_at"] >= prior["started_at"]
        ):
            prior = artifact_error
        if prior is not None:
            if prior.get("task_id") != task_id:
                raise ValueError(f"Saved task id differs from manifest at episode {index}")
            if hasattr(coordinator_driver, "restore_result"):
                coordinator_driver.restore_result(prior)
            needs_retry = prior["agent_status"] == "interrupted" or (
                retry_errors
                and (
                    prior["agent_status"] in {"error", "failed", "timeout"}
                    or prior.get("evaluation", {}).get("status") == "error"
                )
            )
            if not needs_retry:
                results[index] = prior
                continue
        jobs.append((index, task_id))
    reused = len(results)
    stop_event = threading.Event()
    scheduling = {"workers": config.run.workers}
    parallelism, parallelism_label = config.run.workers, "Workers"
    if learning.mode == "evolve":
        scheduling["mini_batch_size"] = learning.mini_batch_size
        parallelism, parallelism_label = learning.mini_batch_size, "Mini-batch size"
    progress = RunProgress(
        f"{output.parent.name}/{output.name}", len(selected), parallelism, results,
        parallelism_label=parallelism_label, started=started,
    )
    if jobs and parallelism > 1 and hasattr(coordinator_driver, "prepare"):
        coordinator_driver.prepare(output)

    def driver_factory():
        if parallelism == 1:
            return coordinator_driver
        if hasattr(coordinator_driver, "for_worker"):
            return coordinator_driver.for_worker()
        return agent(copy.deepcopy(config.agent))

    invocation_id = uuid.uuid4().hex
    _append_event(
        output / "invocations.jsonl",
        {
            "event": "start",
            "id": invocation_id,
            "started_at": started_at,
            "pid": os.getpid(),
            **scheduling,
            "pending": len(jobs),
            "reused": reused,
        },
    )

    def save_summary():
        report = summarize([results[i] for i in sorted(results)], len(selected), score_range)
        report["execution"] = {
            **scheduling,
            "elapsed_seconds_this_invocation": time.monotonic() - started,
            "new_results": len(results) - reused,
            "reused_results": reused,
            "interrupted": stop_event.is_set(),
        }
        if initial_revision is not None:
            report["learning"] = {"mode": learning.mode, "initial_wiki_revision": initial_revision}
            if learning.mode == "evolve":
                batches = list(output.glob("learning/batches/*/published.json"))
                report["learning"].update(
                    published_batches=len(batches),
                    complete=len(batches)
                    == (len(selected) + learning.batch_size - 1) // learning.batch_size,
                    final_wiki_revision=current_wiki_revision,
                )
        write_json(output / "summary.json", report)
        return report

    def collect(row):
        if row is not None:
            results[row["episode_index"]] = row
            progress.record_result(row)
            save_summary()

    def execute_batch(batch_jobs, knowledge: Knowledge | None):
        session_context = None if knowledge is None else (learning, store, knowledge)

        def execute(index, task_id):
            return _execute_episode(
                suite,
                executor,
                config.evaluation,
                driver_factory,
                index,
                task_id,
                len(selected),
                max_steps,
                output,
                stop_event,
                session_context,
                progress=progress,
                training=training,
            )

        if parallelism == 1:
            for index, task_id in batch_jobs:
                collect(execute(index, task_id))
                if stop_event.is_set():
                    raise KeyboardInterrupt
        elif batch_jobs:
            pool = ThreadPoolExecutor(
                max_workers=parallelism, thread_name_prefix="sf-worker"
            )
            futures = {}
            try:
                for index, task_id in batch_jobs:
                    future = pool.submit(execute, index, task_id)
                    futures[future] = index
                for future in as_completed(futures):
                    collect(future.result())
                    if stop_event.is_set():
                        raise KeyboardInterrupt
            except BaseException:
                stop_event.set()
                for future in futures:
                    future.cancel()
                # Running tasks save their partial attempts while queued work is canceled.
                for future, index in futures.items():
                    if not future.cancelled() and index not in results:
                        collect(future.result())
                raise
            finally:
                pool.shutdown(wait=True, cancel_futures=True)

    display = ExitStack()
    interrupted = False
    try:
        display.enter_context(progress)
        if learning.mode == "evolve":
            from sf_framework.evolution import evolve, ingest_group

            def restore_inputs(path):
                rows = json.loads(path.read_text())
                for row in rows:
                    results[row["episode_index"]] = row
                    progress.record_result(row)
                return rows

            pending = dict(jobs)
            revision = initial_revision
            for start in range(0, len(selected), learning.batch_size):
                end = min(start + learning.batch_size, len(selected))
                directory = output / "learning" / "batches" / f"{start:05d}"
                published = directory / "published.json"
                inputs = directory / "inputs.json"
                batch_base = revision
                if published.is_file():
                    record = json.loads(published.read_text())
                    if record["base_revision"] != batch_base:
                        raise ValueError("Saved learning batches have inconsistent Wiki revisions")
                    revision = record["wiki_revision"]
                    restore_inputs(inputs)
                    continue
                ingestions = []
                for group_start in range(start, end, learning.mini_batch_size):
                    group = directory / "ingestion" / f"{group_start:05d}"
                    group_inputs = group / "inputs.json"
                    indices = range(group_start, min(group_start + learning.mini_batch_size, end))
                    if group_inputs.is_file():
                        # Subsequent groups depend on these exact attempts and their edits.
                        rows = restore_inputs(group_inputs)
                    else:
                        group_jobs = [(i, pending[i]) for i in indices if i in pending]
                        if group_jobs:
                            progress.set_phase("Preparing experience index")
                            knowledge = store.load(revision)
                            store.prepare_index(knowledge)
                            progress.set_phase("Acquisition")
                            execute_batch(group_jobs, knowledge)
                        rows = [results[i] for i in indices]
                        write_json(group_inputs, rows)
                    if any(row["learning"]["wiki_revision"] != revision for row in rows):
                        raise ValueError("Training group attempts used different Wiki revisions")
                    progress.set_phase("Ingesting execution group")
                    decision = ingest_group(
                        config, store, revision, output, manifest, rows, group, stop_event,
                    )
                    ingestions.append(decision)
                    revision = decision["wiki_revision"]
                    current_wiki_revision = revision
                rows = [results[i] for i in range(start, end)]
                write_json(inputs, rows)
                progress.set_phase("Dreaming and validation" if learning.skills else "Dreaming")
                revision = evolve(
                    config,
                    store,
                    revision,
                    output,
                    manifest,
                    rows,
                    directory,
                    stop_event,
                    ingestions=ingestions,
                )
                write_json(published, {"base_revision": batch_base, "wiki_revision": revision})
                current_wiki_revision = revision
            progress.set_phase("")
        elif jobs:
            knowledge = validation_knowledge
            if knowledge is None and initial_revision is not None:
                knowledge = store.load(initial_revision)
            if knowledge is not None:
                progress.set_phase("Preparing experience index")
                store.prepare_index(knowledge)
                progress.set_phase("")
            execute_batch(jobs, knowledge)
    except KeyboardInterrupt:
        interrupted = True
    finally:
        try:
            if learning.mode == "evolve":
                current_wiki_revision = store.load().id
            summary = save_summary()
            _append_event(
                output / "invocations.jsonl",
                {
                    "event": "end",
                    "id": invocation_id,
                    "finished_at": _now(),
                    **scheduling,
                    "elapsed_seconds": time.monotonic() - started,
                    "interrupted": interrupted,
                    "new_results": len(results) - reused,
                    "reused": reused,
                },
            )
        finally:
            display.close()
    if interrupted:
        raise KeyboardInterrupt
    return summary
