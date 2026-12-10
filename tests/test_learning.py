import json
import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import Workbook
from test_core import CounterEnv

import sf_framework.evolution as evolution
import sf_framework.knowledge as knowledge_module
import sf_framework.runner as runner
from sf_framework.agents.trajectory import AgentTrajectory
from sf_framework.config import Config, load_config
from sf_framework.core import AgentResult, EpisodeSession, write_json
from sf_framework.experience import archive_attempt, merge_experiences, run_attempts
from sf_framework.knowledge import Knowledge, KnowledgeStore, frontmatter, skill_markdown
from sf_framework.learning_session import LearningSession, call_tool
from sf_framework.wiki_edit import edit_skill, ingest_pages, orphan_evidence_paths, page_data


def test_working_memory_tracks_goal_and_current_subgoal_per_attempt(tmp_path):
    config_path = tmp_path / "memory.toml"
    config_path.write_text(
        '[learning]\nmode = "frozen"\nworking_memory = true\nexperience = false\nskills = false\n'
    )
    config = load_config(config_path).learning
    store = KnowledgeStore(config)
    task = EpisodeSession(CounterEnv(), "first", 3, tmp_path / "first")
    session = LearningSession(task, config, store, Knowledge(), task.output)
    assert {tool["name"] for tool in session.tools} == {
        "sf_step",
        "sf_memory_read",
        "sf_memory_update",
    }
    assert session.instructions.index("Working memory") < session.instructions.index(
        task.instructions
    )
    assert "error" in session.call("sf_memory_update", {"subgoal": "Inspect the counter"})
    initial = {"goal": "Complete the task", "subgoal": "Inspect the counter"}
    assert session.call("sf_memory_update", initial) == initial
    assert "error" in session.call("sf_memory_update", {"subgoal": "Finish", "notes": "extra"})
    assert not call_tool(session, "action", "sf_step", {"action": "wait"})["done"]
    current = {**initial, "subgoal": "Finish"}
    assert session.call("sf_memory_update", {"subgoal": "Finish"}) == current
    assert session.call("sf_memory_read", {}) == current
    assert task.steps == 1
    log = (task.output / "learning_events.jsonl").read_text().splitlines()
    assert json.loads(log[-1])["result"] == current

    next_task = EpisodeSession(CounterEnv(), "second", 3, tmp_path / "second")
    next_session = LearningSession(next_task, config, store, Knowledge(), next_task.output)
    assert next_session.call("sf_memory_read", {}) == {"goal": "", "subgoal": ""}


class LearningSuite:
    default_max_steps = 1

    def task_ids(self):
        return ["source", "reuse", "another", "validation-old", "validation-fast", "validation-safe"]

    def make_environment(self):
        return CounterEnv()

    def metadata(self):
        return {"name": "learning-test", "version": "v1"}


class Maintainer:
    def run(self, session, output):
        context = json.loads(session.prompt.rsplit("\n", 1)[-1])
        phase = context["phase"]
        role = "maintainer" if phase == "ingest" else "dreaming"
        schema = knowledge_module.SCHEMA_DIR / role / "AGENTS.md"
        expected = schema.read_text(encoding="utf-8").strip()
        if phase != "ingest":
            filename = "repair_links.md" if phase == "lint" else f"{phase}.md"
            expected += "\n\n" + schema.with_name(filename).read_text(encoding="utf-8").strip()
        assert session.instructions == expected
        assert "operation" not in context
        phase_tools = {
            "ingest": {"sf_raw_list", "sf_raw_read", "sf_raw_tool_result", "sf_evidence_submit"},
            "lint": {"sf_raw_tool_result"},
            "consolidate": {"sf_raw_tool_result", "sf_experience_merge"},
            "skill": set(),
        }
        if phase != "consolidate":
            assert "unavailable" in session.call("sf_experience_merge", {})["error"]
        if phase != "ingest":
            assert "unavailable" in session.call("sf_evidence_submit", {})["error"]
        submit_name = "sf_skill_submit" if phase == "skill" else "sf_submit"
        assert {tool["name"] for tool in session.tools} == (
            {"sf_wiki_list", "sf_wiki_read", submit_name} | phase_tools[phase]
        )
        submit = next(tool for tool in session.tools if tool["name"] == submit_name)["inputSchema"]
        if phase == "skill":
            assert set(submit["properties"]) == {"action", "skill", "content", "edits", "purpose"}
            assert set(submit["required"]) == {"action", "skill", "purpose"}
            assert "unavailable" in session.call("sf_submit", {})["error"]
        else:
            assert set(submit["required"]) == {"update_index", "append_log"}
            assert "unavailable" in session.call("sf_skill_submit", {})["error"]
        if phase == "ingest":
            batch_dirs = context["new_raw_directories"]
            raw_dir, = batch_dirs
        else:
            assert "sources" not in context and "new_raw_directories" not in context
            raw_dir = next((session.workspace / "raw").iterdir()).relative_to(session.workspace).as_posix()
        acp_path = f"{raw_dir}/acp_trajectory.jsonl"
        listed = session.call("sf_raw_list", {"path": raw_dir})
        trace = session.call("sf_raw_read", {"path": acp_path})
        if phase == "ingest":
            assert acp_path in {entry["path"] for entry in listed["entries"]}
            assert "action" in trace["content"] and "sf_step" in trace["content"]
        else:
            assert "unavailable" in listed["error"] and "unavailable" in trace["error"]
        raw_result = session.call("sf_raw_tool_result", {"path": raw_dir, "tool_call_id": "action"})
        if phase == "skill":
            assert "unavailable" in raw_result["error"]
        else:
            assert json.loads(raw_result["content"])["done"] is True
        visible = {
            item["path"] for item in session.call("sf_wiki_list", {"path": "wiki/"})["entries"]
        }
        assert {"wiki/experiences", "wiki/evidences", "wiki/keywords.md", "wiki/archived-keywords.md"} <= visible
        assert ("wiki/skills" in visible) is (phase != "ingest")
        if phase == "ingest":
            assert "error" in session.call("sf_wiki_list", {"path": "wiki/skills"})
            assert "error" in session.call("sf_wiki_read", {"path": "wiki/skills/skill-history.md"})
        if context["phase"] == "ingest":
            source, = context["sources"]
            attempt = source["id"]
            assert source == {
                "id": attempt, "score": 1.0, "success": True, "raw_path": f"raw/{attempt}",
            }
            assert batch_dirs == [source["raw_path"]]
            date = context["date"]
            name = f"counter-{attempt}"
            path = "experiences/finish-directly.md"
            link = f"- [Finish result](../evidences/{name}.md)\n"
            evidence = {
                "path": f"evidences/{name}.md",
                "content": frontmatter("evidence", "Counter finished", date, index=name,
                                       attempt_id=attempt, tool_call_id="action")
                + "## Observation\n\nThe finish action completed the task.\n\n"
                + "## Why it matters\n\nIt confirms the finish procedure.\n\n"
                + f"[Raw trace](../../raw/{attempt}/acp_trajectory.jsonl)\n",
            }
            if not context["keywords"]:
                for marker, replacement, error in (
                    (f'index: "{name}"', 'index: "unrelated"', f"must match its page ID: {name}"),
                    ("\n---\n", "\ntopic: counter\n---\n", "topic field"),
                ):
                    invalid = evidence | {"content": evidence["content"].replace(marker, replacement, 1)}
                    rejected = session.call("sf_evidence_submit", {"create_evidence": [invalid]})
                    assert error in rejected["error"]
                bad_name = f"{name}-bad"
                invalid = {
                    "path": f"evidences/{bad_name}.md",
                    "content": evidence["content"].replace(f'index: "{name}"', f'index: "{bad_name}"')
                    .replace('tool_call_id: "action"', 'tool_call_id: "missing"'),
                }
                rejected = session.call("sf_evidence_submit", {"create_evidence": [evidence, invalid]})
                assert invalid["path"] in rejected["error"] and "Unknown result" in rejected["error"]
                assert not session.call("sf_wiki_list", {"path": "wiki/evidences"})["entries"]
            evidence_path = f"wiki/{evidence['path']}"
            assert session.call("sf_evidence_submit", {"create_evidence": [evidence]}) == {
                "accepted": True, "done": False, "evidence_paths": [evidence_path],
            }
            assert not session.done
            assert session.call("sf_wiki_read", {"path": evidence_path})["content"] == evidence["content"]
            assert not (session.workspace / evidence_path).exists()
            new_explanation = "It confirms the finish procedure for a ready counter."
            update = {"update_evidence": [{
                "path": evidence_path,
                "edits": [{
                    "op": "replace", "target": "It confirms the finish procedure.",
                    "content": new_explanation,
                }],
            }]}
            assert session.call("sf_evidence_submit", update)["evidence_paths"] == [evidence_path]

            index = session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"]
            creates = []
            edits = []
            topic = "counter completion"
            if path in index:
                assert topic in context["keywords"]
                previous = session.call("sf_wiki_read", {"path": f"wiki/{path}"})["content"]
                existing_raw = session.call("sf_raw_list", {})["entries"]
                prior = next(entry["path"] for entry in existing_raw if entry["path"] != batch_dirs[0])
                original = session.call("sf_raw_read", {"path": f"{prior}/result.json"})
                assert "task_id" not in json.loads(original["content"])
                prior_link = next(line for line in previous.splitlines() if line.startswith("- ["))
                ops = [
                    {"op": "insert_after", "target": prior_link, "content": "\n" + link.rstrip()},
                    {"op": "append", "content": "\n"},
                ]
                if "Send finish to the counter." in previous:
                    ops.append({"op": "replace", "target": "Send finish to the counter.",
                                "content": "Send finish when the counter is ready."})
                edits.append({"path": path, "edits": ops})
            else:
                creates.append({
                    "path": "finish-directly.md",
                    "content": frontmatter("experience", "Finish directly", date, index="finish-directly", updated=date,
                                           required_tools=["sf_step"], keywords=topic)
                    + "## Applies when\n\nCounter ready.\n\n"
                    + "## Strategy\n\nSend finish to the counter.\n\n"
                    + f"## Evidence\n\n{link}",
                })
                index += f"- [Finish directly]({path}): active — counter ready — finish\n"
            proposal = {
                "create_patterns": creates, "update_patterns": edits,
                "update_index": index, "append_log": "Observed the counter finish action.",
            }
            if not edits:
                assert context["keywords"] == {}
                rejected = session.call("sf_submit", proposal)
                assert "Unknown topic keyword" in rejected["error"]
                path_list = session.call("sf_wiki_list", {"path": "wiki/evidences"})["entries"]
                assert [item["path"] for item in path_list] == [evidence_path]
                assert new_explanation in session.call("sf_wiki_read", {"path": evidence_path})["content"]
                proposal["add_keywords"] = {topic: "Finish when the counter is ready."}
                rejected = session.call("sf_submit", proposal | {
                    "create_patterns": [*creates, evidence],
                })
                assert "Expected a page under experiences/" in rejected["error"]
                original_index = index.rsplit("- [Finish directly]", 1)[0]
                rejected = session.call("sf_submit", {
                    **proposal, "update_index": original_index,
                })
                assert "exactly one" in rejected["error"]
                for prefix, error in (("", "must start with"), ("retired — ", "does not match experience status")):
                    rejected = session.call("sf_submit", {
                        **proposal, "update_index": index.replace(": active — ", f": {prefix}"),
                    })
                    assert error in rejected["error"]
                rejected = session.call("sf_submit", {
                    **proposal, "update_index": index.replace(": active — ", ": active — Success pattern — "),
                })
                assert "Use applicability and strategy" in rejected["error"]
                rejected = session.call("sf_submit", {
                    **proposal, "update_index": index.replace('index: "index"', 'index: "other-index"'),
                })
                assert "Frontmatter index must match its page ID: index" in rejected["error"]
                for marker, replacement, error in (
                    ('index: "finish-directly"\n', "", "Provide nonempty text for index"),
                    ('index: "finish-directly"', 'index: "Finish--Directly"', "single hyphens"),
                    ('index: "finish-directly"', 'index: "unrelated"', "must match its page ID: finish-directly"),
                    ("\n---\n", "\ntopic: counter\n---\n", "topic field"),
                    ("\n---\n", "\nsuccess: true\n---\n", "Remove the success field"),
                    ("\n---\n", "\nscope: source\n---\n", "Remove the scope field"),
                    ('keywords: "counter completion"', "keywords: []", "keywords"),
                    (
                        "## Applies when", "## Trigger\n\nCounter ready.\n\n## Applies when",
                        "Trigger section",
                    ),
                ):
                    page, = creates
                    invalid = page | {"content": page["content"].replace(marker, replacement, 1)}
                    rejected = session.call("sf_submit", {
                        **proposal, "create_patterns": [invalid],
                    })
                    assert error in rejected["error"]
        elif context["phase"] == "consolidate":
            assert "# Dreaming" in session.instructions
            assert "orphan_evidence" not in context
            index = session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"]
            proposal = {"update_index": index, "append_log": "Reviewed the batch."}
        else:
            assert "# Dreaming" in session.instructions
            if "finish-directly" in context["active_experience_ids"]:
                index = session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"]
                assert "finish-directly.md" in index
                history = session.call("sf_wiki_read", {"path": context["skill_history"]})["content"]
                prior_decisions = [batch["skill"] for batch in session.knowledge.journal if batch["skill"]]
                if prior_decisions:
                    assert prior_decisions[-1]["reason"] in history and "```diff" in history
                evidence = session.knowledge.entries["finish-directly"]["evidence"]
                if len(evidence) > 1:
                    edited = session.call("sf_wiki_read", {"path": "wiki/experiences/finish-directly.md"})
                    assert "Send finish when the counter is ready." in edited["content"]
                attempt_id = evidence[-1]["attempt_id"]
                skill = {
                    "id": "finish-counter",
                    "description": "Finish the counter",
                    "applies_when": "Counter is ready",
                    "inputs": "",
                    "steps": ["Send finish and check the result for completion."],
                    "required_tools": ["sf_step"],
                    "experience_versions": {attempt_id: 1},
                }
                skill_path = "skills/finish-counter/SKILL.md"
                prior = session.call("sf_wiki_read", {"path": f"wiki/{skill_path}"})

                def skill_proposal():
                    draft = skill_markdown(skill) + "\n## Notes\n\nCheck the counter state first.\n"
                    payload = {
                        "skill": skill["id"],
                        "purpose": "Candidate finish procedure. It applies finish-directly.",
                    }
                    if "content" in prior:
                        return {
                            **payload, "action": "patch",
                            "edits": [{"op": "replace", "target": prior["content"], "content": draft}],
                        }
                    return {**payload, "action": "create", "content": draft}

                rejected = session.call("sf_skill_submit", skill_proposal())
                assert attempt_id in rejected["error"] and not session.done
                skill["experience_versions"] = {}
                rejected = session.call("sf_skill_submit", skill_proposal())
                assert "cite at least one" in rejected["error"] and not session.done
                skill["experience_versions"] = {"finish-directly": 1}
                skill["required_tools"] = ["sf_missing"]
                rejected = session.call("sf_skill_submit", skill_proposal())
                assert "Skill tools must be supported" in rejected["error"] and not session.done
                skill["required_tools"] = ["sf_step"]
                proposal = skill_proposal()
            else:
                return AgentResult(session.finished_status, message="No supported Skill.")
        assert session.call(submit_name, proposal) == {
            "accepted": True,
            "done": True,
        }
        return AgentResult("completed", model="scripted-maintainer")


class Solver:
    def __init__(self, baseline_ties):
        self.baseline_ties = baseline_ties

    def run(self, session, output):
        assert "Learning workflow" in session.instructions
        assert "Independent maintainer test schema" not in session.instructions
        assert "sf_raw_read" not in {tool["name"] for tool in session.tools}
        if (
            not session.task_id.startswith("validation-")
            and "finish-counter" in session.available_skills
        ):
            skill = session.call("sf_skill_read", {"skill_id": "finish-counter"})
            assert skill["path"] == "wiki/skills/finish-counter/SKILL.md"
            assert "## Notes\n\nCheck the counter state first." in skill["content"]
        if session.task_id == "reuse":
            assert '"counter completion": "Finish when the counter is ready."' in session.instructions
            matches = session.call("sf_experience_search", {
                "query": 'lex: "counter completion"\nvec: How do I finish a ready counter?',
            })
            summary = matches["entries"][0]
            assert summary["id"] == "finish-directly"
            assert summary["strategy"].startswith("Send finish")
            assert summary["required_tools"] == ["sf_step"]
            assert summary["keywords"] == "counter completion"
            detail = session.call("sf_experience_read", {"entry_id": "finish-directly"})["entry"]
            page = "experiences/finish-directly.md"
            assert detail["path"] == summary["path"] == f"wiki/{page}"
            assert detail["content"] == session.knowledge.pages[page]
            assert {"evidence", "counterexamples"}.isdisjoint(detail)
        action = "finish"
        if session.task_id.startswith("validation-"):
            candidate = session.knowledge.skills.get("finish-counter")
            # The third candidate regresses so the test exercises rejection against the stored record.
            passes_two_tasks = self.baseline_ties if candidate is None else candidate["version"] < 3
            succeeds = {"validation-fast", "validation-safe"} if passes_two_tasks else {"validation-old"}
            action = "finish" if session.task_id in succeeds else "wait"
        trace = AgentTrajectory()
        trace.message("user", session.prompt)
        arguments = {"action": action}
        trace.start_tool("action", "sf_step", arguments)
        payload = call_tool(session, "action", "sf_step", arguments)
        trace.record_tool_result("action", json.dumps(payload))
        trace.finish_tool("action", "completed")
        trace.save(output, [], [], None)
        return AgentResult("completed", model="scripted-solver")


def test_bad_training_artifacts_do_not_stop_other_tasks_or_ingestion(tmp_path, monkeypatch):
    tasks = ["source", "another", "third", "fourth"]
    config = Config()
    config.agent.kind = "scripted"
    config.run.task_ids = tasks
    config.run.root = str(tmp_path / "experiment")
    config.learning.mode = "evolve"
    config.learning.experience = False
    config.learning.skills = False
    config.learning.working_memory = True
    config.learning.mini_batch_size = 3
    config.learning.batch_size = 4

    class GroupSuite(LearningSuite):
        def task_ids(self):
            return tasks

    def solve(session, output):
        result = Solver(False).run(session, output)
        if session.task_id == "source":
            (output / "acp_trajectory.jsonl").write_text("{corrupt\n")
        return result

    def save_result(path, value):
        if path.name == "result.json" and value.get("episode_index") == 1:
            raise OSError("raw result unavailable")
        write_json(path, value)

    monkeypatch.setattr(runner, "task_suite", lambda _: GroupSuite())
    monkeypatch.setattr(runner, "agent", lambda _: SimpleNamespace(run=solve))
    monkeypatch.setattr(runner, "write_json", save_result)

    report = runner.run(config)
    assert report["complete"] and report["learning"]["complete"]
    assert report["agent_statuses"] == {"completed": 3, "error": 1}
    root = Path(config.run.root)
    decision = root / "train/learning/batches/00000/ingestion/00000/decision.json"
    errors = json.loads(decision.read_text())["source_errors"]
    assert [item["task_id"] for item in errors] == ["source", "another"]
    assert "JSONDecodeError" in errors[0]["error"]
    assert "result.json" in errors[1]["error"]
    config.resolve_run_paths()
    assert KnowledgeStore(config.learning).load().source_tasks == [
        ["alfworld", "third"], ["alfworld", "fourth"],
    ]
    assert runner.run(config, resume=True)["results"] == report["results"]


def test_skill_validation_counts_failed_and_missing_results_as_zero(tmp_path, monkeypatch):
    config = Config()
    config.learning.root = str(tmp_path / "knowledge")
    config.learning.validation_task_ids = [
        "ok", "timeout", "agent-error", "grading-error", "cleanup-error", "missing",
    ]
    store = KnowledgeStore(config.learning)

    def result(task_id, *, agent_status="completed", evaluation_status="completed", details=None):
        return {
            "task_id": task_id,
            "score": 1.0,
            "success": True,
            "attempt_directory": f"episodes/{task_id}/attempt_001",
            "agent_status": agent_status,
            "evaluation": {"status": evaluation_status},
            "agent": {"details": details or {}},
        }

    def evaluate(trial, **kwargs):
        path = Path(trial.run.output)
        write_json(path / "manifest.json", {
            "config": trial.as_dict(),
            "learning": {"schema_hashes": {"executor": "executor-schema"}},
        })
        return {"results": [
            result("grading-error", evaluation_status="error"),
            result("ok"),
            result("cleanup-error", details={"cleanup_error": "failed to stop container"}),
            result("timeout", agent_status="timeout"),
            result("agent-error", agent_status="error"),
        ]}

    monkeypatch.setattr(runner, "run", evaluate)
    decision = evolution._validate_skill(config, store, Knowledge(), Knowledge(), tmp_path)
    assert decision["candidate_mean_score"] == decision["baseline_mean_score"] == 1 / 6
    assert decision["accepted"]
    for rows in (decision["candidate_results"], decision["baseline_results"]):
        assert [row["task_id"] for row in rows] == config.learning.validation_task_ids
        assert [row["score"] for row in rows] == [1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        assert [row["success"] for row in rows] == [True, False, False, False, False, False]
        assert rows[-1]["attempt_directory"] is None


@pytest.mark.parametrize("baseline_ties", [False, True])
def test_evolution_accepts_candidates_that_meet_or_exceed_the_validation_best(tmp_path, monkeypatch, baseline_ties):
    monkeypatch.setattr(runner, "task_suite", lambda _: LearningSuite())

    class GradedSolver(Solver):
        def run(self, session, output):
            result = super().run(session, output)
            getattr(session, "session", session).grade_details["id"] = session.task_id
            return result

    def make_solver(settings):
        assert settings.kind == "scripted"
        return GradedSolver(baseline_ties)

    def make_maintainer(settings):
        assert settings.kind == "scripted-maintainer"
        assert settings.model == "separate-model"
        return Maintainer()

    monkeypatch.setattr(runner, "agent", make_solver)
    monkeypatch.setattr(evolution, "agent", make_maintainer)
    qmd = os.getenv("SF_TEST_QMD")
    if not qmd:
        monkeypatch.setattr(KnowledgeStore, "prepare_index", lambda *_: None)
        monkeypatch.setattr(
            KnowledgeStore, "search", lambda _, knowledge, query, allowed, **kwargs: sorted(allowed)
        )
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[run]\nroot = "experiment"\n'
        '[agent]\nkind = "scripted"\n'
        '[maintainer]\nkind = "scripted-maintainer"\nmodel = "separate-model"\n'
    )
    config = load_config(config_path)
    config.run.task_ids = ["source", "reuse"]
    config.run.workers = 2
    config.learning.mode = "evolve"
    if qmd:
        config.learning.qmd_binary = qmd
    config.learning.validation_task_ids = ["validation-old", "validation-fast", "validation-safe"]
    experiment = tmp_path / "experiment"
    root = experiment / "knowledge"
    out = experiment / "train"
    schemas = tmp_path / "package-schemas"
    shutil.copytree(knowledge_module.SCHEMA_DIR, schemas)
    monkeypatch.setattr(knowledge_module, "SCHEMA_DIR", schemas)
    schema = schemas / "maintainer" / "AGENTS.md"
    schema.write_text("# Independent maintainer test schema\n", encoding="utf-8")

    def interrupt_first_decision(path, value):
        if path.name == "decision.json" and path.parent.parent.name == "batches" and not interrupted:
            interrupted.append(path.parent)
            raise KeyboardInterrupt
        write_json(path, value)

    interrupted = []
    monkeypatch.setattr(evolution, "write_json", interrupt_first_decision)
    with pytest.raises(KeyboardInterrupt):
        runner.run(config)
    pending = interrupted[0] / ".pending-wiki.json"
    assert pending.is_file()
    report = runner.run(config, resume=True)
    assert not pending.exists()
    assert report["successes"] == 2
    assert report["execution"]["mini_batch_size"] == 1
    source, reuse = report["results"]
    assert source["learning"]["wiki_revision"] != reuse["learning"]["wiki_revision"]
    assert reuse["steps"] == 1
    assert reuse["learning_tool_calls"] == 3
    assert reuse["execution_tool_calls"] == 1
    assert reuse["tool_calls"] == reuse["execution_tool_calls"] + reuse["learning_tool_calls"]
    assert not (out / "episodes").exists()
    assert (experiment / "test").is_dir()
    first = json.loads((out / "learning/batches/00000/decision.json").read_text())["skill"]
    for label in ("baseline", "candidate"):
        path = out / "learning/batches/00000/validation" / label / "summary.json"
        validation_report = json.loads(path.read_text())
        assert validation_report["execution"]["workers"] == 2
        assert all(row["worker"].startswith("sf-worker_") for row in validation_report["results"])
    assert first["accepted"]
    assert first["reason"] == ("matched the validation best" if baseline_ties else "new validation best")
    assert first["baseline_mean_score"] == (2 / 3 if baseline_ties else 1 / 3)
    assert first["candidate_mean_score"] == first["best_mean_score"] == 2 / 3
    assert first["baseline_results"][0]["success"] is not baseline_ties
    assert not first["candidate_results"][0]["success"]
    second_batch = out / "learning/batches/00001"
    second = json.loads((second_batch / "decision.json").read_text())["skill"]
    assert second["accepted"]
    assert second["reason"] == "matched the validation best"
    assert second["version"] == 2
    assert second["historical_best_mean_score"] == second["candidate_mean_score"] == 2 / 3
    assert second["best_mean_score"] == 2 / 3
    assert second["validation_protocol"] == first["validation_protocol"]
    assert not (second_batch / "validation" / "baseline").exists()
    config.learning.root = str(root)
    store = KnowledgeStore(config.learning)
    knowledge = store.load()
    assert knowledge.skills["finish-counter"]["version"] == 2
    assert len(knowledge.entries["finish-directly"]["evidence"]) == 2
    for ref in knowledge.entries["finish-directly"]["evidence"]:
        page = f"evidences/{ref['evidence_id']}.md"
        assert "It confirms the finish procedure for a ready counter." in knowledge.pages[page]
        assert (root / "wiki" / page).read_text(encoding="utf-8") == knowledge.pages[page]
    assert knowledge.entries["finish-directly"]["recommendation"] == (
        "Send finish when the counter is ready."
    )
    assert knowledge.entries["finish-directly"]["evidence"][-1]["knowledge_exposed"] is True
    assert not (root / "schema").exists()
    assert "Independent maintainer test schema" in schema.read_text()
    manifest = json.loads((out / "manifest.json").read_text())
    assert set(manifest["learning"]["schema_hashes"]) == {"executor", "maintainer", "dreaming"}
    assert manifest["learning"]["raw_directory"] == "../knowledge/raw"
    assert manifest["environment"]["version"] == "v1"
    assert manifest["learning"]["scope"] == {
        "task_kind": config.task.kind,
        "execution_kind": "step",
    }
    assert "validation_scope" not in first
    assert {path.name for path in (root / "raw").iterdir()} == {
        source["attempt_id"], reuse["attempt_id"]
    }
    archive = root / "raw" / source["attempt_id"]
    assert root / source["attempt_directory"] == archive
    for name in ("result.json", "acp_trajectory.jsonl", "llm_trajectory.jsonl"):
        assert (archive / name).is_file()
    archived_result = json.loads((archive / "result.json").read_text())
    assert "task_id" not in archived_result
    assert "id" not in archived_result["evaluation"]["details"]
    assert [row["task_id"] for row in run_attempts(out, manifest)] == manifest["task_ids"]
    assert archived_result["run_fingerprint"] == manifest["fingerprint"]
    assert archived_result["learning"]["wiki_revision"] == source["learning"]["wiki_revision"]
    assert "scope" not in archived_result["learning"]
    assert "kind" not in archived_result["evaluation"]
    assert not list(experiment.rglob("reference.json"))
    wiki = root / "wiki"
    assert not (root / "snapshots").exists()
    assert not (root / "current.json").exists()
    evidence_id = f"counter-{source['attempt_id']}"
    expected_pages = [
        ("index.md", "index", "index"),
        ("logs.md", "log", "logs"),
        ("keywords.md", "keywords", "keywords"),
        ("archived-keywords.md", "archived-keywords", "archived-keywords"),
        ("skills/skill-history.md", "skill-history", "skill-history"),
        ("skills/finish-counter/SKILL.md", "skill", "finish-counter"),
        ("experiences/finish-directly.md", "experience", "finish-directly"),
        (f"evidences/{evidence_id}.md", "evidence", evidence_id),
    ]
    for path, kind, page_id in expected_pages:
        meta, _ = page_data((wiki / path).read_text(), kind)
        assert meta["index"] == page_id
    assert "[Maintenance log](logs.md)" in (wiki / "index.md").read_text()
    assert f"../../raw/{source['attempt_id']}/acp_trajectory.jsonl" in (
        wiki / "evidences" / f"counter-{source['attempt_id']}.md"
    ).read_text()
    assert (wiki / "experiences" / "finish-directly.md").is_file()
    assert first["proposal_summary"] == "Candidate finish procedure. It applies finish-directly."
    history = (wiki / "skills" / "skill-history.md").read_text()
    assert first["proposal_summary"] in history
    assert history.count("· Accepted") == 2
    assert "Candidate mean" in history and "```diff" in history
    assert "Validation scope" not in history
    log = (wiki / "logs.md").read_text()
    assert log.count("ingest | 1 attempts") == 2
    assert "accepted: matched the validation best" in log
    assert ("accepted: new validation best" in log) is not baseline_ties
    resumed = runner.run(config, resume=True)
    assert resumed["execution"]["reused_results"] == 2
    assert resumed["results"] == report["results"]
    assert evolution.learn_from_run(config, experiment) == knowledge.id
    assert (wiki / "logs.md").read_text() == log
    assert store.validation_best(first["validation_protocol"]) == 2 / 3
    old_workspace_schema = root / "schema" / "maintainer" / "AGENTS.md"
    old_workspace_schema.parent.mkdir(parents=True)
    old_workspace_schema.write_text("", encoding="utf-8")
    config.learning.mode = "frozen"
    config.run.task_ids = ["reuse"]
    raw_ids = {path.name for path in (root / "raw").iterdir()}

    class UpdatedLearningSuite(LearningSuite):
        def metadata(self):
            return {**super().metadata(), "version": "v2"}

    with monkeypatch.context() as updated_environment:
        updated_environment.setattr(runner, "task_suite", lambda _: UpdatedLearningSuite())
        updated_environment.setattr(config.task, "action_mode", "generation")
        assert runner.run(config)["successes"] == 1
    test_manifest = json.loads((experiment / "test/manifest.json").read_text())
    assert test_manifest["environment"]["version"] == "v2"
    assert test_manifest["config"]["task"]["action_mode"] != manifest["config"]["task"]["action_mode"]
    assert test_manifest["learning"]["scope"] == manifest["learning"]["scope"]
    test_result = json.loads((experiment / "test/episodes/00000/attempt_001/result.json").read_text())
    assert "scope" not in test_result["learning"]
    assert "kind" not in test_result["evaluation"]
    assert {path.name for path in (root / "raw").iterdir()} == raw_ids
    config.learning.mode = "evolve"
    config.run.root = None
    config.run.output = str(tmp_path / "next-run")
    config.run.task_ids = ["source"]
    runner.run(config)
    replay = Path(config.run.output) / "learning/batches/00000/decision.json"
    subsequent = json.loads(replay.read_text())["skill"]
    assert not subsequent["accepted"]
    assert subsequent["reason"] == "below the validation best"
    assert subsequent["candidate_mean_score"] == 1 / 3
    assert subsequent["historical_best_mean_score"] == subsequent["best_mean_score"] == 2 / 3
    assert "baseline_mean_score" not in subsequent
    assert store.load().skills["finish-counter"]["version"] == 2
    assert {row["attempt_id"] for row in run_attempts(out, manifest)} == raw_ids
    config.run.root = str(experiment)
    config.run.task_ids = ["source", "reuse"]
    for filename in ("AGENTS.md", "repair_links.md", "consolidate.md", "skill.md"):
        path = schemas / "dreaming" / filename
        original = path.read_text(encoding="utf-8")
        path.write_text(original + "\n# Revised Dreaming schema\n", encoding="utf-8")
        with pytest.raises(ValueError, match="learning schemas changed"):
            runner.run(config, resume=True)
        path.write_text(original, encoding="utf-8")
    schema.write_text("# Revised maintainer schema\n", encoding="utf-8")
    with pytest.raises(ValueError, match="learning schemas changed"):
        runner.run(config, resume=True)


def test_task_ingestion_resumes_before_one_batch_dream(tmp_path, monkeypatch):
    events = []
    interrupted = False
    before_merge = None

    def run_solver(session, output):
        events.append(("execute", session.task_id))
        expected = set() if session.task_id == "source" else {"pattern-source"}
        assert set(session.knowledge.entries) == expected
        return Solver(False).run(session, output)

    def run_maintainer(session, output):
        nonlocal interrupted, before_merge
        context = json.loads(session.prompt.rsplit("\n", 1)[-1])
        index = session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"]
        proposal = {"update_index": index, "append_log": "Maintained counter evidence."}
        if context["phase"] == "ingest":
            source, = context["sources"]
            attempt = source["id"]
            raw = session.call("sf_raw_read", {"path": f"{source['raw_path']}/result.json"})
            raw_result = json.loads(raw["content"])
            assert "task_id" not in raw_result
            task = config.run.task_ids[raw_result["episode_index"]]
            events.append(("ingest", task))
            assert "# Dreaming" not in session.instructions
            assert context["new_raw_directories"] == [f"raw/{attempt}"]
            if task == "another" and not interrupted:
                interrupted = True
                raise KeyboardInterrupt
            date = context["date"]
            topic = "counter completion" if task == "source" else "finishing counter"
            proposal["add_keywords"] = {topic: "Finish a ready counter."}
            assert set(context["keywords"]) == (set() if task == "source" else {"counter completion"})
            evidence_names = [f"proof-{task}"] + (["orphan"] if task == "source" else [])
            evidence_pages = [
                {
                    "path": f"evidences/{name}.md",
                    "content": frontmatter(
                        "evidence", "Observed finish", date, index=name, attempt_id=attempt, tool_call_id="action"
                    ) + "## Observation\n\nCounter completed.\n\n"
                    + "## Why it matters\n\nFinish works when ready.\n\n"
                    + f"[Raw trace](../../raw/{attempt}/acp_trajectory.jsonl)\n",
                }
                for name in evidence_names
            ]
            result = session.call("sf_evidence_submit", {"create_evidence": evidence_pages})
            assert result["evidence_paths"] == [f"wiki/{page['path']}" for page in evidence_pages]
            path = f"experiences/pattern-{task}.md"
            proposal["create_patterns"] = [{
                "path": path,
                "content": frontmatter(
                    "experience", f"Pattern {task}", date, index=f"pattern-{task}", updated=date,
                    required_tools=["sf_step"], keywords=topic,
                ) + "## Applies when\n\nCounter ready.\n\n## Strategy\n\nSend finish.\n\n"
                + f"## Evidence\n\n- [Proof](../evidences/proof-{task}.md)\n",
            }]
            proposal["update_index"] += (
                f"- [Pattern {task}]({path}): active — counter ready — send finish\n"
            )
        elif context["phase"] == "lint":
            events.append(("lint", len(context["active_experience_ids"])))
            schema = knowledge_module.SCHEMA_DIR / "dreaming"
            assert session.instructions == "\n\n".join(
                (schema / name).read_text(encoding="utf-8").strip()
                for name in ("AGENTS.md", "repair_links.md")
            )
            assert "operation" not in context and "keyword_references" not in context
            assert context["orphan_evidence"] == ["wiki/evidences/orphan.md"]
            orphan = session.call("sf_wiki_read", {"path": context["orphan_evidence"][0]})
            assert orphan["path"] == "wiki/evidences/orphan.md"
            assert "sf_wiki_lint" not in session.tool_names
            assert "unavailable" in session.call("sf_experience_merge", {})["error"]
            proposal["update_patterns"] = [{
                "path": "experiences/pattern-source.md",
                "edits": [{"op": "append", "content": "- [Recovered](../evidences/orphan.md)\n"}],
            }]
        else:
            events.append(("dream", len(context["active_experience_ids"])))
            assert context["phase"] == "consolidate" and "# Dreaming" in session.instructions
            assert "operation" not in context
            assert "orphan_evidence" not in context
            assert context["keyword_references"] == {
                "counter completion": ["wiki/experiences/pattern-source.md"],
                "finishing counter": ["wiki/experiences/pattern-another.md"],
            }
            before_merge = session.knowledge
            assert "unavailable" in session.call("sf_keyword_merge", {})["error"]
            duplicate = {
                "path": "experiences/pattern-another.md",
                "edits": [{
                    "op": "replace", "target": "\n---\n",
                    "content": "\nstatus: retired\nmerged_into: pattern-source\n---\n",
                }],
            }
            bypass = session.call("sf_submit", {
                **proposal,
                "update_index": index.replace(
                    "(experiences/pattern-another.md): active —",
                    "(experiences/pattern-another.md): retired —",
                ),
                "update_patterns": [duplicate],
            })
            assert "Use sf_experience_merge" in bypass["error"]
            path = "wiki/experiences/pattern-source.md"
            content = session.call("sf_wiki_read", {"path": path})["content"]
            args = {
                "target": "pattern-source", "sources": ["pattern-source", "pattern-another"],
                "content": content, "keyword": "counter completion",
            }
            failed_merge = session.call("sf_experience_merge", args)
            assert "must retain all source evidence" in failed_merge["error"]
            assert session.call("sf_experience_merge", {
                **args, "content": content + "- [Other task](../evidences/proof-another.md)\n",
            }) == {
                "target_path": path, "retired_paths": ["wiki/experiences/pattern-another.md"],
                "active_experience_ids": ["pattern-source"],
                "removed_keywords": ["finishing counter"],
                "keywords_changed": True, "archived_keywords_changed": True,
                "keyword_references": {"counter completion": [path]},
                "keywords": {"counter completion": "Finish a ready counter."},
                "archived_keywords": {"finishing counter": "Finish a ready counter."},
            }
            proposal["update_index"] = session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"]
            proposal["update_patterns"] = [{
                "path": path,
                "edits": [{
                    "op": "replace", "target": "Counter ready.",
                    "content": "The counter reports that it is ready.",
                }],
            }]
        submitted = session.call("sf_submit", proposal)
        assert submitted == {"accepted": True, "done": True}
        return AgentResult("completed")

    monkeypatch.setattr(runner, "task_suite", lambda _: LearningSuite())
    monkeypatch.setattr(runner, "agent", lambda _: SimpleNamespace(run=run_solver))
    monkeypatch.setattr(evolution, "agent", lambda _: SimpleNamespace(run=run_maintainer))
    monkeypatch.setattr(KnowledgeStore, "prepare_index", lambda *_: None)
    config = Config()
    config.agent.kind = "scripted"
    config.run.task_ids = ["source", "another"]
    config.run.output = str(tmp_path / "run")
    config.learning.mode = "evolve"
    config.learning.root = str(tmp_path / "knowledge")
    config.learning.batch_size = 2
    config.learning.skills = False

    with pytest.raises(KeyboardInterrupt):
        runner.run(config)
    assert set(KnowledgeStore(config.learning).load().entries) == {"pattern-source"}
    report = runner.run(config, resume=True)

    assert events == [
        ("execute", "source"), ("ingest", "source"),
        ("execute", "another"), ("ingest", "another"),
        ("ingest", "another"), ("lint", 2), ("dream", 2),
    ]
    knowledge = KnowledgeStore(config.learning).load()
    winner, duplicate = knowledge.entries["pattern-source"], knowledge.entries["pattern-another"]
    assert "scope" not in winner and len(winner["evidence"]) == 3
    assert winner["applies_when"] == "The counter reports that it is ready."
    assert duplicate["status"] == "retired" and duplicate["merged_into"] == winner["id"]
    assert winner["keywords"] == "counter completion"
    assert duplicate["keywords"] == "finishing counter"
    assert set(knowledge.keywords) == {"counter completion"}
    assert set(knowledge.archived_keywords) == {"finishing counter"}
    published = Path(config.learning.root) / "wiki"
    assert "finishing counter" not in (published / "keywords.md").read_text()
    archived, _ = page_data((published / "archived-keywords.md").read_text(), "archived-keywords")
    assert archived["terms"] == knowledge.archived_keywords
    assert "Removed from the active keyword list: `finishing counter`" in (
        published / "logs.md"
    ).read_text()
    assert "Merged experiences" in (published / "logs.md").read_text()
    published_index = (published / "index.md").read_text()
    assert "(experiences/pattern-source.md): active" in published_index
    assert "(experiences/pattern-another.md): retired" in published_index
    decision = json.loads(
        (tmp_path / "run" / "learning/batches/00000/decision.json").read_text()
    )
    proposal_path = tmp_path / "run" / "learning/batches/00000/dreaming/consolidate/proposal.json"
    replayed, _, _ = ingest_pages(
        before_merge, json.loads(proposal_path.read_text()), [], dreaming=True,
    )
    assert replayed.entries == knowledge.entries and replayed.keywords == knowledge.keywords
    assert replayed.archived_keywords == knowledge.archived_keywords
    assert decision["dreaming"]["orphan_evidence_before"] == ["orphan"]
    assert decision["dreaming"]["orphan_evidence_after"] == []
    assert {item["operation"] for item in decision["dreaming"]["updates"]} == {"revise", "merge"}

    selected = list(reversed(report["results"]))
    original_root = Path(config.learning.root)
    directories = [original_root / item["attempt_directory"] for item in selected]
    config.learning.root = str(tmp_path / "imported-knowledge")
    imported = []

    def import_maintainer(session, output):
        context = json.loads(session.prompt.splitlines()[-1])
        proposal = {
            "update_index": session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"],
            "append_log": "Reviewed the supplied materials.",
        }
        if context["phase"] == "ingest":
            paths = context["new_raw_directories"]
            assert paths == [item["attempt_directory"] for item in selected]
            assert [item["raw_path"] for item in context["sources"]] == paths
            assert all(
                set(item) == {"id", "score", "success", "raw_path"}
                for item in context["sources"]
            )
            imported.append(paths)
            evidence_pages = [
                {
                    "path": f"evidences/finish-{source['id']}.md",
                    "content": frontmatter(
                        "evidence", "Observed finish", context["date"], index=f"finish-{source['id']}",
                        attempt_id=source["id"], tool_call_id="action",
                    ) + "## Observation\n\nCounter completed.\n\n"
                    + "## Why it matters\n\nIt confirms the strategy.\n\n"
                    + f"[Raw trace](../../{source['raw_path']}/acp_trajectory.jsonl)\n",
                }
                for source in context["sources"]
            ]
            assert session.call("sf_evidence_submit", {"create_evidence": evidence_pages})["accepted"]
        assert session.call("sf_submit", proposal) == {"accepted": True, "done": True}
        return AgentResult("completed")

    monkeypatch.setattr(evolution, "agent", lambda _: SimpleNamespace(run=import_maintainer))
    revision = evolution.learn_from_run(config, Path(config.run.output), attempt_dirs=directories)
    imported_store = KnowledgeStore(config.learning)
    assert len(imported) == 1
    assert set(imported_store.load(revision).evidences) == {
        f"finish-{item['attempt_id']}" for item in selected
    }
    assert "ingest | 2 attempts" in (imported_store.root / "wiki" / "logs.md").read_text()


def test_parallel_training_publishes_each_group_before_running_the_next(tmp_path, monkeypatch):
    tasks = [f"task-{index}" for index in range(10)]
    groups = [tasks[:4], tasks[4:6], tasks[6:]]
    barriers = [threading.Barrier(len(group), timeout=5) for group in groups]
    ingestion_calls = []
    dreaming_catalogs = []
    skill_catalogs = []
    config = Config()
    config.agent.kind = "scripted"
    config.run.task_ids = tasks
    config.run.root = str(tmp_path / "experiment")
    config.learning.mode = "evolve"
    config.learning.mini_batch_size = 4
    config.learning.batch_size = 6
    config.learning.validation_task_ids = ["validation"]

    class GroupSuite(LearningSuite):
        def task_ids(self):
            return [*tasks, "validation"]

    def run_solver(session, output):
        group_index = next(i for i, group in enumerate(groups) if session.task_id in group)
        assert set(session.knowledge.entries) == {f"pattern-{i}" for i in range(group_index)}
        if group_index:
            assert session.call("sf_experience_read", {"entry_id": "pattern-0"})["entry"]["content"]
            assert (tmp_path / "experiment/knowledge/wiki/experiences/pattern-0.md").is_file()
        assert len([event for event in session.knowledge.journal if event.get("phase") == "dreaming"]) == (
            group_index // 2
        )
        barriers[group_index].wait()
        return Solver(False).run(session, output)

    def run_maintainer(session, output):
        context = json.loads(session.prompt.splitlines()[-1])
        if context["phase"] == "skill":
            skill_catalogs.append(context["active_experience_ids"])
            return AgentResult("agent_stopped", message="No supported Skill.")
        proposal = {
            "update_index": session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"],
            "append_log": "Reviewed the Wiki.",
        }
        if context["phase"] == "ingest":
            assert context["new_raw_directories"] == [source["raw_path"] for source in context["sources"]]
            task_ids = []
            date = context["date"]
            group_index = len(ingestion_calls)
            pages = []
            evidence = []
            for source in context["sources"]:
                raw = session.call("sf_raw_read", {"path": f"{source['raw_path']}/result.json"})
                raw_result = json.loads(raw["content"])
                assert "task_id" not in raw_result
                task_id = tasks[raw_result["episode_index"]]
                task_ids.append(task_id)
                name = f"proof-{task_id}"
                evidence.append(f"- [Proof](../evidences/{name}.md)\n")
                pages.append({
                    "path": f"evidences/{name}.md",
                    "content": frontmatter(
                        "evidence", "Observed finish", date, index=name,
                        attempt_id=source["id"], tool_call_id="action",
                    ) + "## Observation\n\nCounter completed.\n\n"
                    + "## Why it matters\n\nFinish works when ready.\n\n"
                    + f"[Raw trace](../../{source['raw_path']}/acp_trajectory.jsonl)\n",
                })
            ingestion_calls.append(task_ids)
            title = f"Counter pattern {group_index}"
            path = f"experiences/pattern-{group_index}.md"
            keyword = "counter completion"
            if group_index == 0:
                proposal["add_keywords"] = {keyword: "Finish a ready counter."}
            assert session.call("sf_evidence_submit", {"create_evidence": pages})["accepted"]
            proposal["create_patterns"] = [{
                "path": path,
                "content": frontmatter(
                    "experience", title, date, index=f"pattern-{group_index}", updated=date,
                    required_tools=["sf_step"], keywords=keyword,
                ) + "## Applies when\n\nCounter ready.\n\n## Strategy\n\nSend finish.\n\n"
                + "## Evidence\n\n" + "".join(evidence),
            }]
            proposal["update_index"] += (
                f"- [{title}]({path}): active — counter ready — send finish\n"
            )
        else:
            assert context["phase"] == "consolidate"
            dreaming_catalogs.append(context["active_experience_ids"])
            if len(dreaming_catalogs) == 1:
                return AgentResult("agent_stopped", message="Reviewed the Wiki. No edits are needed.")
        assert session.call("sf_submit", proposal) == {"accepted": True, "done": True}
        return AgentResult("completed")

    train = tmp_path / "experiment/train"
    batches = train / "learning/batches"
    first_group = batches / "00000/ingestion/00000"
    interrupted = False

    def interrupt_after_group_publication(path, value):
        nonlocal interrupted
        if path == first_group / "decision.json" and not interrupted:
            interrupted = True
            raise KeyboardInterrupt
        write_json(path, value)

    monkeypatch.setattr(runner, "task_suite", lambda _: GroupSuite())
    monkeypatch.setattr(runner, "agent", lambda _: SimpleNamespace(run=run_solver))
    monkeypatch.setattr(evolution, "agent", lambda _: SimpleNamespace(run=run_maintainer))
    monkeypatch.setattr(evolution, "write_json", interrupt_after_group_publication)
    monkeypatch.setattr(KnowledgeStore, "prepare_index", lambda *_: None)

    with pytest.raises(KeyboardInterrupt):
        runner.run(config)
    assert ingestion_calls == groups[:1]
    assert not dreaming_catalogs
    checkpoint = first_group / ".pending-wiki.json"
    assert checkpoint.is_file()
    first_revision = json.loads(checkpoint.read_text())["decision"]["wiki_revision"]
    assert json.loads((train / "summary.json").read_text())["learning"]["final_wiki_revision"] == first_revision
    with monkeypatch.context() as changed_mini_batch:
        changed_mini_batch.setattr(config.learning, "mini_batch_size", 2)
        with pytest.raises(ValueError, match="Resume rejected"):
            runner.run(config, resume=True)

    config.run.workers = 2
    report = runner.run(config, resume=True)
    assert not checkpoint.exists()
    assert report["execution"]["workers"] == 2
    assert report["execution"]["mini_batch_size"] == 4
    assert ingestion_calls == groups
    assert dreaming_catalogs == [["pattern-0", "pattern-1"], ["pattern-0", "pattern-1", "pattern-2"]]
    assert skill_catalogs == dreaming_catalogs
    assert report["successes"] == len(tasks)
    assert report["learning"]["published_batches"] == 2
    first_decision = json.loads((batches / "00000/decision.json").read_text())["dreaming"]
    assert first_decision["steps"]["consolidate"] == {
        "accepted": False,
        "reason": "Maintainer exited without an accepted sf_submit.",
    }
    assert first_decision["updates"] == []
    second_decision = json.loads((batches / "00006/decision.json").read_text())["dreaming"]
    assert second_decision["steps"]["consolidate"] == {"accepted": True}
    assert second_decision["updates"] == []
    log = (tmp_path / "experiment/knowledge/wiki/logs.md").read_text()
    assert "Maintainer exited without an accepted sf_submit." in log
    first_batch = json.loads((batches / "00000/published.json").read_text())
    revisions = [row["learning"]["wiki_revision"] for row in report["results"]]
    assert revisions == (
        [report["learning"]["initial_wiki_revision"]] * 4
        + [first_revision] * 2
        + [first_batch["wiki_revision"]] * 4
    )


@pytest.mark.parametrize("result", [
    AgentResult("timeout"),
    AgentResult("agent_stopped", details={"error": "Provider failure"}),
])
def test_dreaming_missing_submission_still_surfaces_agent_errors(tmp_path, monkeypatch, result):
    config = Config()
    store = KnowledgeStore(config.learning)
    monkeypatch.setattr(evolution, "agent", lambda _: SimpleNamespace(run=lambda *_: result))
    with pytest.raises(RuntimeError, match="Maintainer did not submit a proposal"):
        evolution.propose(
            config, "Review the Wiki.", tmp_path, threading.Event(), phase="consolidate",
            context={}, store=store, knowledge=Knowledge(),
        )
    assert not (tmp_path / "proposal.json").exists()


def test_experience_merge_creates_new_target_and_prunes_only_unused_source_keywords(tmp_path):
    date = "2026-11-25"
    topic = {
        "first check": "Check the first measure.",
        "second check": "Check the second measure.",
        "unrelated": "Recognize a different situation.",
        "history only": "A historical situation.",
        "unused": "A term with no experience.",
    }
    evidence = {
        name: {
            "evidence_id": name, "attempt_id": "attempt", "tool_call_id": name,
            "tool": "sf_exec" if name == "second" else "sf_step",
            "task_kind": "spreadsheet" if name == "second" else "test",
            "execution_kind": "workspace" if name == "second" else "step",
            "success": name == "first", "observation": "Recorded observation.",
        }
        for name in ("first", "second", "counter")
    }

    def page(name, title, links, *, counterexample=False, **metadata):
        content = frontmatter(
            "experience", title, date, index=name, updated=date, **metadata,
        ) + "## Applies when\n\nThe measure is available.\n\n## Strategy\n\nCheck it.\n\n## Evidence\n\n"
        content += "".join(f"- [{name}](../evidences/{name}.md)\n" for name in links)
        if counterexample:
            content += "\n## Counterexamples\n\n- [Missed check](../evidences/counter.md)\n"
        return content

    pages = {
        "first-pattern": page("first-pattern", "First pattern", ["first"], keywords="first check", counterexample=True),
        "second-pattern": page("second-pattern", "Second pattern", ["second"], keywords="second check"),
        "other-pattern": page("other-pattern", "Other pattern", ["first"], keywords="history only", status="retired"),
        "retained-pattern": page("retained-pattern", "Retained pattern", ["first"], keywords="first check"),
        "unrelated-pattern": page("unrelated-pattern", "Unrelated pattern", ["first"], keywords="unrelated"),
    }
    index = frontmatter("index", "Experience Wiki", date, index="index")
    for name, content in pages.items():
        meta, _ = page_data(content, "experience")
        status = meta.get("status", "active")
        index += f"- [{name}](experiences/{name}.md): {status} — original summary\n"
    knowledge, _, _ = ingest_pages(Knowledge(evidences=evidence), {
        "update_index": index, "append_log": "Seeded the Wiki.", "add_keywords": topic,
        "create_patterns": [{"path": f"{name}.md", "content": content} for name, content in pages.items()],
    }, [], dreaming=True)
    assert knowledge.keywords == {term: topic[term] for term in ("first check", "second check", "unrelated")}
    assert knowledge.archived_keywords == {term: topic[term] for term in ("history only", "unused")}
    session = evolution.MaintenanceSession(
        "", "", threading.Event(), tmp_path, knowledge,
        validate=lambda proposal: ingest_pages(knowledge, proposal, [], dreaming=True),
        phase="consolidate",
    )
    args = {
        "target": "combined-check", "sources": ["first-pattern", "second-pattern"],
        "content": page("combined-check", "Combined check", ["first", "second"], counterexample=True),
        "keyword": "combined check", "keyword_description": "Check both available measures.",
    }
    for invalid, detail in (
        ({"target": "Bad-name"}, "lowercase"),
        ({"target": "other-pattern"}, "or a new ID"),
        ({"sources": ["first-pattern", "first-pattern"]}, "distinct"),
        ({"sources": ["first-pattern", "other-pattern"]}, "active"),
        ({"keyword": "unrelated"}, "source experience's keyword"),
        ({"keyword_description": ""}, "keyword_description"),
        ({"content": page("combined-check", "Combined check", ["first", "second"])}, "retain all source counterexamples"),
        ({"content": args["content"].replace('index: "combined-check"', 'index: "first-pattern"')},
         "Frontmatter index must match its page ID: combined-check"),
    ):
        assert detail in session.call("sf_experience_merge", args | invalid)["error"]
    assert session.knowledge is knowledge and not session.merge_operations

    result = session.call("sf_experience_merge", args)
    assert result == {
        "target_path": "wiki/experiences/combined-check.md",
        "retired_paths": ["wiki/experiences/first-pattern.md", "wiki/experiences/second-pattern.md"],
        "active_experience_ids": ["combined-check", "retained-pattern", "unrelated-pattern"],
        "removed_keywords": ["second check"], "keywords_changed": True,
        "keyword_references": {
            "first check": ["wiki/experiences/retained-pattern.md"],
            "unrelated": ["wiki/experiences/unrelated-pattern.md"],
            "combined check": ["wiki/experiences/combined-check.md"],
        },
        "keywords": {
            "first check": topic["first check"], "unrelated": topic["unrelated"],
            "combined check": args["keyword_description"],
        },
        "archived_keywords_changed": True,
        "archived_keywords": {
            term: topic[term] for term in ("history only", "first check", "second check", "unused")
        },
    }
    meta, body = page_data(session.call("sf_wiki_read", {"path": result["target_path"]})["content"], "experience")
    assert meta["index"] == args["target"]
    assert meta["keywords"] == "combined check"
    assert body == page_data(args["content"], "experience", default_keyword="combined check")[1]
    for name, path in zip(args["sources"], result["retired_paths"]):
        meta, body = page_data(session.call("sf_wiki_read", {"path": path})["content"], "experience")
        assert meta["status"] == "retired" and meta["merged_into"] == "combined-check"
        original_meta, original_body = page_data(knowledge.pages[f"experiences/{name}.md"], "experience")
        assert meta["index"] == original_meta["index"] == name
        assert meta["keywords"] == original_meta["keywords"]
        assert "(combined-check.md)" in body
        assert original_body in body

    edits = []
    for path in (result["target_path"], "wiki/experiences/unrelated-pattern.md"):
        content = session.call("sf_wiki_read", {"path": path})["content"]
        old_keyword = next(line for line in content.splitlines() if line.startswith("keywords: "))
        edits.append({
            "path": path,
            "edits": [{"op": "replace", "target": old_keyword, "content": 'keywords: "first check"'}],
        })
    draft_index = session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"]
    assert "[Combined check](experiences/combined-check.md): active" in draft_index
    for name in ("first-pattern", "second-pattern", "other-pattern"):
        assert f"[{name}](experiences/{name}.md): retired — original summary" in draft_index
    assert session.call("sf_submit", {
        "update_index": draft_index, "append_log": "Merged counter checks.",
        "update_patterns": edits,
    }) == {"accepted": True, "done": True}
    replayed, _, summary = ingest_pages(knowledge, session.proposal, [], dreaming=True)
    assert replayed.entries["combined-check"]["status"] == "active"
    assert [ref["success"] for ref in replayed.entries["combined-check"]["evidence"]] == [True, False]
    assert replayed.entries["combined-check"]["keywords"] == "first check"
    assert replayed.entries["unrelated-pattern"]["status"] == "active"
    assert replayed.entries["unrelated-pattern"]["keywords"] == "first check"
    assert replayed.keywords == {"first check": topic["first check"]}
    assert replayed.archived_keywords == result["archived_keywords"] | {
        "combined check": args["keyword_description"], "unrelated": topic["unrelated"],
    }
    for name in ("first-pattern", "second-pattern", "other-pattern"):
        assert replayed.entries[name] == session.knowledge.entries[name]
    assert "combined-check" not in knowledge.entries
    assert "Removed from the active keyword list: `second check`" in summary

    # Reusing a historical term keeps the active and archived descriptions independent.
    new_path = "experiences/new-pattern.md"
    new_index = draft_index + f"- [New pattern]({new_path}): active — new summary\n"
    reused, _, _ = ingest_pages(replayed, {
        "update_index": new_index, "append_log": "Reused a historical topic.",
        "add_keywords": {"second check": "A fresh explanation."},
        "create_patterns": [{
            "path": new_path,
            "content": page("new-pattern", "New pattern", ["second"], keywords="second check"),
        }],
    }, [])
    assert reused.keywords["second check"] == "A fresh explanation."
    assert reused.archived_keywords["second check"] == topic["second check"]

    retire_proposal = {
        "update_index": new_index, "append_log": "Retired the new pattern.",
        "update_patterns": [{"path": new_path, "edits": [{
            "op": "replace", "target": "\n---\n", "content": "\nstatus: retired\n---\n",
        }]}],
    }
    with pytest.raises(ValueError, match="Index status does not match experience status"):
        ingest_pages(reused, retire_proposal, [], dreaming=True)
    retired_index = new_index.replace(f"({new_path}): active —", f"({new_path}): retired —")
    retired, _, _ = ingest_pages(reused, retire_proposal | {"update_index": retired_index}, [], dreaming=True)
    assert "second check" not in retired.keywords
    assert retired.archived_keywords == reused.archived_keywords
    assert retired.entries["new-pattern"]["keywords"] == "second check"
    revised, _, _ = ingest_pages(retired, {
        "update_index": retired_index, "append_log": "Clarified the retired page.",
        "update_patterns": [{"path": new_path, "edits": [{
            "op": "replace", "target": "Check it.", "content": "Check the second measure.",
        }]}],
    }, [])
    assert revised.archived_keywords == retired.archived_keywords
    with pytest.raises(ValueError, match="Keep the original keyword"):
        ingest_pages(revised, {
            "update_index": retired_index, "append_log": "Retagged the retired page.",
            "update_patterns": [{"path": new_path, "edits": [{
                "op": "replace", "target": 'keywords: "second check"', "content": 'keywords: "first check"',
            }]}],
        }, [], dreaming=True)


def test_orphan_evidence_paths_checks_current_markdown():
    knowledge = Knowledge(pages={
        "evidences/support.md": "Observed support.",
        "evidences/counterexample.md": "Observed counterexample.",
        "evidences/orphan.md": "Unlinked observation.",
        "experiences/connected.md": "## Evidence\n\n- [Support](../evidences/support.md)\n",
        "experiences/broken.md": (
            "## Strategy\n\nSee [orphan](../evidences/orphan.md).\n\n"
            "## Evidence\n\n- [Missing](../evidences/missing.md)\n"
        ),
        "experiences/counterexample-only.md": (
            "## Evidence\n\n- [Missing](../evidences/missing.md)\n\n"
            "## Counterexamples\n\n- [Counterexample](../evidences/counterexample.md)\n"
        ),
        "experiences/empty.md": "## Strategy\n\nCheck the outcome.\n",
    })

    assert orphan_evidence_paths(knowledge) == ["wiki/evidences/orphan.md"]


def test_dreaming_links_orphan_evidence_and_preserves_experience_status(tmp_path, monkeypatch):
    date = "2026-11-25"
    path = "experiences/check-ready.md"
    index = frontmatter("index", "Experience Wiki", date, index="index")
    index += f"- [Check ready]({path}): active — counter ready — check\n"
    content = frontmatter(
        "experience", "Check ready", date, index="check-ready", updated=date,
        keywords="readiness",
    ) + "## Applies when\n\nCounter ready.\n\n## Strategy\n\nCheck the state.\n\n"
    content += "## Evidence\n\n- [Check](../evidences/check.md)\n"
    initial = Knowledge(evidences={"check": {
        "evidence_id": "check", "attempt_id": "attempt", "tool_call_id": "check",
        "task_kind": "test", "execution_kind": "step", "tool": "sf_step",
        "success": True, "observation": "The counter was ready.",
    }})
    knowledge, _, _ = ingest_pages(initial, {
        "update_index": index, "append_log": "Seeded a pattern.",
        "add_keywords": {"readiness": "Check the state before acting."},
        "create_patterns": [{"path": path, "content": content}],
    }, [])
    knowledge.entries["check-ready"]["evidence"] = []
    knowledge.pages[path] = content.replace("../evidences/check.md", "../evidences/missing.md")
    phases = []

    def propose(*args, phase, context, knowledge, validate, **kwargs):
        phases.append(phase)
        proposal = {"update_index": index, "append_log": "Checked supporting links."}
        if phase == "consolidate":
            assert orphan_evidence_paths(knowledge) == []
            assert knowledge.keywords == {"verified readiness": "Counter ready."}
            assert knowledge.archived_keywords == {"readiness": "Check the state before acting."}
            return proposal

        assert context["orphan_evidence"] == ["wiki/evidences/check.md"]
        evidence_edit = {
            "op": "replace", "target": "../evidences/missing.md", "content": "../evidences/check.md",
        }
        retire_edit = {"op": "replace", "target": "\n---\n", "content": "\nstatus: retired\n---\n"}
        with pytest.raises(ValueError, match="Changing experience status belongs to consolidate"):
            validate(proposal | {
                "update_index": index.replace(": active —", ": retired —"),
                "update_patterns": [{"path": path, "edits": [evidence_edit, retire_edit]}],
            })
        keyword_edit = {
            "op": "replace", "target": 'keywords: "readiness"',
            "content": 'keywords: "verified readiness"',
        }
        return proposal | {"update_patterns": [{"path": path, "edits": [evidence_edit, keyword_edit]}]}

    monkeypatch.setattr(evolution, "propose", propose)
    final, decision, _ = evolution._dream(SimpleNamespace(
        knowledge=knowledge, config=Config(), output=tmp_path, stop_event=threading.Event(), store=None,
        artifact_sources=[],
    ))
    assert phases == ["lint", "consolidate"]
    assert decision["steps"] == {"lint": {"accepted": True}, "consolidate": {"accepted": True}}
    assert decision["orphan_evidence_before"] == ["check"]
    assert decision["orphan_evidence_after"] == []
    entry = final.entries["check-ready"]
    assert entry["status"] == "active"
    assert [ref["evidence_id"] for ref in entry["evidence"]] == ["check"]


def test_orphan_evidence_scan_leaves_keywords_for_dreaming_to_reconcile(monkeypatch):
    entries = {
        term: {
            "id": term, "revision": 1, "title": term, "status": "active", "keywords": term,
            "applies_when": f"When {term} applies.", "recommendation": "Check the result.",
            "exceptions": "", "required_tools": [], "evidence": [],
        }
        for term in ("known", "restored", "unlisted")
    }
    knowledge = Knowledge(
        entries=entries,
        keywords={"known": "Keep this wording.", "obsolete": "Archive this wording."},
        archived_keywords={"restored": "Use the historical description."},
    )
    expected_repairs = {"archived_unused": ["obsolete"], "added_missing": ["restored", "unlisted"]}
    expected_active = {
        "known": "Keep this wording.", "restored": "Use the historical description.",
        "unlisted": "When unlisted applies.",
    }
    expected_archive = {
        "restored": "Use the historical description.", "obsolete": "Archive this wording.",
    }
    assert orphan_evidence_paths(knowledge) == []
    assert knowledge.keywords == {"known": "Keep this wording.", "obsolete": "Archive this wording."}
    assert knowledge.archived_keywords == {"restored": "Use the historical description."}

    def dream_step(intake, draft, phase, instruction, *, context):
        assert phase == "consolidate"
        assert not context
        assert draft.keywords == expected_active
        assert draft.archived_keywords == expected_archive
        # Simulate a draft returned at the stage boundary with a missing and an unused term.
        keywords = draft.keywords | {"late-unused": "Store it."}
        del keywords["unlisted"]
        return Knowledge(**(draft.data() | {"keywords": keywords})), [], "Reviewed patterns."

    monkeypatch.setattr(evolution, "_dream_step", dream_step)
    final, decision, _ = evolution._dream(SimpleNamespace(knowledge=knowledge))
    assert decision["keyword_repairs_before"] == expected_repairs
    assert decision["keyword_repairs_after"] == {
        "archived_unused": ["late-unused"], "added_missing": ["unlisted"],
    }
    assert final.keywords == expected_active
    assert final.archived_keywords == expected_archive | {"late-unused": "Store it."}


@pytest.mark.parametrize(("section", "entry_key"), [("Evidence", "evidence"), ("Counterexamples", "counterexamples")])
def test_dreaming_submit_reconciles_keyword_with_evidence_or_counterexamples(tmp_path, section, entry_key):
    date = "2026-11-25"
    path = "experiences/check-ready.md"
    knowledge = Knowledge(evidences={"check": {
        "evidence_id": "check", "attempt_id": "attempt", "tool_call_id": "check",
        "task_kind": "test", "execution_kind": "step", "tool": "sf_step",
        "success": True, "observation": "The counter was ready.",
    }})
    session = evolution.MaintenanceSession(
        "", "", threading.Event(), tmp_path, knowledge, phase="consolidate",
        validate=lambda proposal: ingest_pages(knowledge, proposal, [], dreaming=True),
    )
    index = frontmatter("index", "Experience Wiki", date, index="index")
    link = "- [Check](../evidences/check.md)\n"
    content = frontmatter(
        "experience", "Check ready", date, index="check-ready", updated=date, keywords="readiness",
    ) + "## Applies when\n\nThe counter is about to finish.\n\n## Strategy\n\nCheck its state.\n\n"
    content += f"## {section}\n\n{link}"
    proposal = {
        "update_index": index + f"- [Check ready]({path}): active — check readiness\n",
        "append_log": "Added a readiness pattern.",
        "create_patterns": [{"path": path, "content": content}],
    }
    for invalid_content in (content.removesuffix(link), content + "- [Missing](../evidences/missing.md)\n"):
        rejected = session.call("sf_submit", proposal | {
            "create_patterns": [{"path": path, "content": invalid_content}],
        })
        assert not rejected["accepted"]
        assert "Evidence or Counterexamples" in rejected["error"]

    assert session.call("sf_submit", proposal) == {"accepted": True, "done": True}
    staged, _, _ = ingest_pages(knowledge, session.proposal, [], dreaming=True)
    assert staged.keywords == {"readiness": "The counter is about to finish."}
    entry = staged.entries["check-ready"]
    assert [ref["evidence_id"] for ref in entry[entry_key]] == ["check"]
    assert len(entry["evidence"]) + len(entry["counterexamples"]) == 1
    assert entry["task_kind"] == "test" and entry["execution_kind"] == "step"
    assert entry["required_tools"] == ["sf_step"]


def test_legacy_run_import_records_provenance_without_a_sidecar(tmp_path):
    train = tmp_path / "legacy"
    original = train / "episodes/00000/attempt_001"
    result = {
        "attempt_id": "legacy", "attempt_directory": "episodes/00000/attempt_001", "score": 1,
        "task_id": "Template/01_01",
        "learning": {
            "wiki_revision": "old-wiki",
            "scope": {"task_kind": "spreadsheetbench2", "execution_kind": "spreadsheetbench2"},
        },
        "evaluation": {
            "kind": "spreadsheetbench2", "status": "completed", "details": {"id": "01_01", "accuracy": 1},
        },
    }
    write_json(original / "result.json", result)
    (original / "acp_trajectory.jsonl").write_text('{"type":"user_message"}\n')
    manifest = {"fingerprint": "old-run"}
    raw = tmp_path / "knowledge" / "raw"

    assert run_attempts(train, manifest) == [result]
    target = archive_attempt(raw, train, manifest, result)
    assert not (target / "reference.json").exists()
    assert json.loads((target / "result.json").read_text()) == {
        **{key: value for key, value in result.items() if key != "task_id"}, "run_fingerprint": "old-run",
        "learning": {"wiki_revision": "old-wiki"},
        "evaluation": {"status": "completed", "details": {"accuracy": 1}},
    }
    assert json.loads((original / "result.json").read_text()) == result
    assert (target / "acp_trajectory.jsonl").read_bytes() == (
        original / "acp_trajectory.jsonl"
    ).read_bytes()
    assert archive_attempt(raw, train, manifest, result) == target
    with pytest.raises(ValueError, match="another source"):
        archive_attempt(raw, train, {"fingerprint": "different-run"}, result)


def test_maintenance_views_archived_workbooks_without_execution_tools(tmp_path, monkeypatch):
    config = Config()
    config.learning.root = str(tmp_path / "run" / "knowledge")
    store = KnowledgeStore(config.learning)
    original = tmp_path / "legacy" / "episode"
    workspace = original / "workspace"
    (workspace / "input").mkdir(parents=True)
    (workspace / "recalc").mkdir()
    for relative, value in (
        ("input/Workbook with spaces.xlsx", "Original"),
        ("recalc/07_02_output.xlsx", "Intermediate"),
        ("07_02_output.xlsx", "=3+4"),
    ):
        book = Workbook()
        book.active.title = "Model"
        book.active["A1"] = value
        book.save(workspace / relative)
    result = {"attempt_id": "scored", "attempt_directory": "episode", "task_id": "Template/07_02"}
    manifest = {"fingerprint": "legacy", "config": {"execution": {"kind": "spreadsheetbench2"}}}
    write_json(original / "result.json", result)
    target = archive_attempt(store.root / "raw", original.parent, manifest, result)
    assert not (target / "workspace/artifacts/recalc").exists()
    absent = store.root / "raw" / "inspected"
    absent.mkdir()
    (absent / "acp_trajectory.jsonl").write_text('{"type":"tool_call","tool":"view_xlsx"}\n')
    source = {"id": "scored", "task_id": result["task_id"], "execution_kind": "spreadsheetbench2"}
    phases = []

    def inspect(session, output):
        context = json.loads(session.prompt.splitlines()[-1])
        phases.append(context["phase"])
        assert session.agent_cwd == store.root
        assert {"view_xlsx", "sf_raw_list"} <= session.tool_names
        assert not {"sf_exec", "submit"} & session.tool_names
        assert "archived_artifacts" not in context
        assert "Workbook with spaces.xlsx" not in session.prompt
        assert "07_02_output.xlsx" not in session.prompt

        def list_paths(path):
            return {
                Path(entry["path"]).name: entry["path"]
                for entry in session.call("sf_raw_list", {"path": path})["entries"]
            }

        attempts = list_paths("raw/")
        if session.phase != "ingest":
            assert set(attempts) == {"scored"}
            assert "error" in session.call("sf_raw_list", {"path": "raw/inspected"})
        workspace = list_paths(list_paths(attempts["scored"])["workspace"])
        inputs = list_paths(workspace["input"])
        artifacts = list_paths(workspace["artifacts"])
        for path, expected in (
            (inputs["Workbook with spaces.xlsx"], "Original"),
            (artifacts["07_02_output.xlsx"], "=3+4"),
        ):
            original_bytes = (store.root / path).read_bytes()
            viewed = session.call("view_xlsx", {
                "file_path": path, "sheet": "Model", "start_row": 1, "end_row": 1,
            })
            assert viewed["exit_code"] == 0 and expected in viewed["stdout"], viewed
            assert (store.root / path).read_bytes() == original_bytes
            assert "error" in session.call("view_xlsx", {"file_path": str(store.root / path)})
        assert "error" in session.call("view_xlsx", {
            "file_path": "raw/scored/workspace/artifacts/recalc/07_02_output.xlsx",
        })
        submit = {"update_index": "# Experience Wiki\n", "append_log": "Reviewed workbooks."}
        if session.phase != "skill":
            assert session.call("sf_submit", submit)["accepted"]
        return AgentResult(session.finished_status)

    monkeypatch.setattr(evolution, "agent", lambda _: SimpleNamespace(run=inspect))
    for phase in ("ingest", "lint", "consolidate", "skill"):
        evolution.propose(
            config, "Review the archive.", tmp_path / phase, threading.Event(),
            phase=phase, context={}, store=store, knowledge=Knowledge(), artifact_sources=[source],
        )
    assert phases == ["ingest", "lint", "consolidate", "skill"]
    history_paths = evolution._archived_review(store.root, [], [{
        "attempt_id": "scored", "task_id": result["task_id"], "execution_kind": "spreadsheetbench2",
    }])
    assert history_paths["view_xlsx"] == {
        "raw/scored/workspace/input/Workbook with spaces.xlsx",
        "raw/scored/workspace/artifacts/07_02_output.xlsx",
    }
    paths = evolution._archived_review(store.root, [{**source, "id": "inspected"}], [])
    assert paths == {"view_xlsx": set()}
    assert not evolution._archived_review(store.root, [{**source, "execution_kind": "step"}], [])


@pytest.mark.parametrize("state_path", ["current.json", "wiki/.state.json"])
@pytest.mark.parametrize("layout", [2, 3, 4])
def test_rejects_old_wiki_layout_and_preserves_files(tmp_path, state_path, layout):
    cfg = Config()
    cfg.learning.root = str(tmp_path)
    old_state = tmp_path / state_path
    write_json(old_state, {"layout": layout, "knowledge": {"imported": ["kept-attempt"]}})
    old_index = tmp_path / "wiki" / "index.md"
    old_index.parent.mkdir(exist_ok=True)
    old_index.write_text("Old Wiki index.\n")
    original = old_state.read_bytes()
    store = KnowledgeStore(cfg.learning)

    with pytest.raises(ValueError, match="Unsupported Wiki layout.*use a new knowledge directory"):
        store.initialize()
    with pytest.raises(ValueError, match="Unsupported Wiki layout"):
        store.load()
    assert old_state.read_bytes() == original
    assert old_index.read_text() == "Old Wiki index.\n"


def test_maintenance_reads_complete_utf8_archive_without_leaving_raw(tmp_path):
    workspace = tmp_path / "knowledge"
    attempt = workspace / "raw" / "first"
    attempt.mkdir(parents=True)
    trace = 'a' * 11999 + '证据\r\n'
    (attempt / "trace.jsonl").write_bytes(trace.encode("utf-8"))
    outside = tmp_path / "outside.txt"
    outside.write_text("outside raw")
    (attempt / "linked.txt").symlink_to(outside)
    session = evolution.MaintenanceSession(
        "", "", threading.Event(), workspace, Knowledge(), phase="ingest"
    )

    path = "raw/first/trace.jsonl"
    first = session.call("sf_raw_read", {"path": path})
    second = session.call("sf_raw_read", {"path": path, "offset": first["next_offset"]})
    assert first["content"] + second["content"] == trace
    assert second["next_offset"] is None
    assert "error" in session.call("sf_raw_read", {"path": "raw/first/linked.txt"})
    assert "error" in session.call("sf_raw_read", {"path": "raw/../../outside.txt"})
    assert "error" in session.call("sf_raw_read", {"path": str(outside)})
    write_json(attempt / "acp_trajectory.json", [{
        "type": "tool_call", "tool": "sf_step", "tool_call_id": "action",
        "result_ref": {"source": "tool_results", "tool_call_id": "action"},
    }])
    write_json(attempt / "llm_trajectory.json", {
        "tool_results": [{"tool_call_id": "action", "result": {"observation": "证据"}}],
        "messages": [{"role": "user", "content": "Other context"}],
    })
    result = session.call("sf_raw_tool_result", {"path": "raw/first", "tool_call_id": "action"})
    assert json.loads(result["content"]) == {"observation": "证据"}


def test_skill_proposer_lists_evidence_and_skills_across_benchmarks(tmp_path, monkeypatch):
    config = Config()
    config.learning.root = str(tmp_path / "knowledge")
    store = KnowledgeStore(config.learning)
    scope = {"task_kind": "internal-benchmark", "execution_kind": "internal-benchmark"}
    output = tmp_path / "proposal"
    calls = []

    def inspect_session(session, output):
        calls.append(output)
        context = json.loads(session.prompt.splitlines()[-1])
        assert context["phase"] == "skill"
        assert context["active_experience_ids"] == ["check-counter", *historical_ids]
        assert context["active_skill_ids"] == ["counter-skill", "spreadsheet-skill"]
        assert {"validation_experience_tools", "validation_skill_ids"}.isdisjoint(context)
        assert not {"validation_scope", "task_kind", "execution_kind"} & context.keys()
        assert "internal-benchmark" not in session.prompt
        assert session.instructions == store.dreaming_schema("skill")
        assert {tool["name"] for tool in session.tools} == {
            "sf_wiki_list", "sf_wiki_read", "sf_skill_submit",
        }
        experience = session.call("sf_wiki_read", {"path": "wiki/experiences/check-counter.md"})
        meta, _ = page_data(experience["content"], "experience", default_keyword="counter check")
        assert meta["required_tools"] == ["sf_step"]
        assert "Check the counter." in experience["content"]
        assert "../evidences/check-proof.md" in experience["content"]
        assert "internal-benchmark" not in experience["content"]
        history = session.call("sf_wiki_read", {"path": "wiki/skills/skill-history.md"})["content"]
        assert "matched the validation best" in history
        assert "internal-benchmark" not in history
        return AgentResult(session.finished_status, message="No supported Skill.")

    monkeypatch.setattr(evolution, "agent", lambda _: SimpleNamespace(run=inspect_session))
    knowledge = Knowledge()
    assert evolution._propose_skill(config, store, knowledge, output, threading.Event()) is None
    assert not calls and not output.exists()

    evidence = {
        **scope, "attempt_id": "first", "tool_call_id": "check", "evidence_id": "check-proof",
        "tool": "sf_step", "observation": "The counter was checked.",
    }
    knowledge.entries["check-counter"] = {
        **scope, "id": "check-counter", "title": "Check the counter",
        "status": "active", "required_tools": ["sf_step"],
        "applies_when": "Before ending the task.", "recommendation": "Check the counter.",
        "exceptions": "", "evidence": [evidence], "counterexamples": [],
    }
    historical_ids = [f"historical-{i:02d}" for i in range(15)]
    for entry_id in historical_ids:
        knowledge.entries[entry_id] = {
            **knowledge.entries["check-counter"], "id": entry_id, "task_kind": "spreadsheet",
            "required_tools": ["sf_exec"],
            "evidence": [evidence | {
                "task_kind": "spreadsheet", "execution_kind": "workspace",
                "evidence_id": "other-proof", "tool": "sf_exec",
            }],
        }
    knowledge.skills["spreadsheet-skill"] = {
        "id": "spreadsheet-skill", "task_kind": "spreadsheet", "execution_kind": "workspace",
        "description": "Check the workbook", "applies_when": "A workbook is ready",
        "inputs": "Workbook", "required_tools": ["sf_exec"], "steps": ["Check the sheet"],
        "verification": "All checks pass", "fallback": "Inspect it", "experience_versions": {},
    }
    knowledge.skills["counter-skill"] = {**knowledge.skills["spreadsheet-skill"], **scope, "id": "counter-skill"}
    knowledge.journal.append({
        "at": "2026-01-01", "attempts": [],
        "skill": {"accepted": True, "reason": "matched the validation best", "validation_scope": scope},
    })
    assert "internal-benchmark" not in knowledge_module.wiki_skill_history(knowledge.journal)
    proposal = evolution._propose_skill(config, store, knowledge, output, threading.Event())
    assert proposal is None
    assert len(calls) == 1
    assert json.loads((output / "proposal.json").read_text()) is None


def test_skill_submission_patches_exact_text_without_editing_the_wiki_index():
    content = frontmatter(
        "skill", "Verify output", "2026-11-23", index="verify-output", description="Verify the output.",
        experience_ids=["verify-output"], required_tools=["view_xlsx"],
    ) + "## Procedure\n\n1. Read the headers.\n\n## Fallback\n\nInspect the source.\n"
    path = "skills/verify-output/SKILL.md"
    index = "The existing Wiki index"
    knowledge = Knowledge(pages={"index.md": index, path: content})
    proposal = {
        "action": "patch",
        "skill": "verify-output",
        "purpose": "Use the verify-output pattern to check headers.",
        "edits": [
            {"op": "replace", "target": "Read the headers.", "content": "Read required headers."},
            {"op": "insert_after", "target": "Read required headers.", "content": "\n2. Compare them."},
            {"op": "append", "content": "\nUse the task requirements.\n"},
        ],
    }
    patch, updated, purpose = edit_skill(knowledge, proposal)
    assert patch["steps"] == ["Read required headers.", "Compare them."]
    assert patch["required_tools"] == ["view_xlsx"]
    assert updated.startswith(content.split("## Procedure")[0])
    assert updated.endswith("Inspect the source.\n\nUse the task requirements.\n")
    assert purpose == proposal["purpose"]
    assert knowledge.pages == {"index.md": index, path: content}
    with pytest.raises(ValueError, match="Skill action must be create or patch"):
        edit_skill(knowledge, {**proposal, "action": "retire"})
    with pytest.raises(ValueError, match="Remove status from Skill frontmatter"):
        edit_skill(knowledge, {**proposal, "edits": [{
            "op": "replace", "target": "\n---\n", "content": "\nstatus: retired\n---\n",
        }]})
    with pytest.raises(ValueError, match="Remove status from Skill frontmatter"):
        edit_skill(Knowledge(), {
            "action": "create", "skill": "verify-output", "purpose": proposal["purpose"],
            "content": content.replace("\n---\n", "\nstatus: retired\n---\n", 1),
        })
    with pytest.raises(ValueError, match="target must match exactly once"):
        edit_skill(knowledge, {**proposal, "edits": [{"op": "replace", "target": "##", "content": ""}]})
    with pytest.raises(ValueError, match="Use edits for patch"):
        edit_skill(knowledge, {**proposal, "content": content})
    with pytest.raises(ValueError, match="Frontmatter index must match its page ID: verify-output"):
        edit_skill(knowledge, {**proposal, "edits": [{
            "op": "replace", "target": 'index: "verify-output"', "content": 'index: "renamed-output"',
        }]})


def test_experiences_and_skills_can_be_used_across_benchmarks(tmp_path, monkeypatch):
    def source(kind, tool, execution):
        return {
            "id": kind,
            "task_id": "example",
            "task_kind": kind,
            "execution_kind": execution,
            "events": {
                "check": {
                    "attempt_id": kind,
                    "tool_call_id": "check",
                    "tool": tool,
                    "observation": "The deliverable matches the documented requirements.",
                }
            },
            "exposure": [],
            "success": True,
            "score": 1,
            "run_fingerprint": f"run-{kind}",
            "attempt_directory": "episodes/00000/attempt_001",
        }

    webshop = source("webshop", "sf_step", "step")
    spreadsheet = source("spreadsheetbench2", "sf_exec", "workspace") | {"success": False, "score": 0}
    common = {
        "operation": "add",
        "tool_call_id": "check",
        "title": "Validate the output",
        "applies_when": "The task has a verifiable outcome",
        "recommendation": "Check all requirements",
        "exceptions": "Use the evidence available to the current task",
    }
    knowledge = Knowledge()
    decisions = merge_experiences(
        knowledge,
        webshop,
        [
            {**common, "id": "verify-outcome", "required_tools": []},
            {**common, "id": "verify-step-outcome", "required_tools": ["sf_step"]},
            {**common, "id": "verify-checkout"},
        ],
    )
    assert all(row["status"] == "accepted" for row in decisions)
    assert knowledge.entries["verify-checkout"]["required_tools"] == ["sf_step"]
    decisions = merge_experiences(
        knowledge,
        spreadsheet,
        [
            {"id": item_id, "operation": "support", "tool_call_id": "check"}
            for item_id in ("verify-outcome", "verify-step-outcome", "verify-checkout")
        ],
    )
    assert all(row["status"] == "accepted" for row in decisions)
    experience = knowledge.entries["verify-outcome"]
    assert {"topic", "trigger", "success", "scope"}.isdisjoint(experience)
    assert [ref["success"] for ref in experience["evidence"]] == [True, False]
    assert [ref["execution_kind"] for ref in experience["evidence"]] == ["step", "workspace"]

    config = Config()
    config.task.kind = "spreadsheetbench2"
    config.learning.root = str(tmp_path / "knowledge")
    config.learning.mode = "frozen"
    qmd = os.getenv("SF_TEST_QMD")
    if qmd:
        config.learning.qmd_binary = qmd
    else:
        monkeypatch.setattr(KnowledgeStore, "prepare_index", lambda *_: None)
        monkeypatch.setattr(KnowledgeStore, "search", lambda *args, **kwargs: sorted(args[-1]))
    store = KnowledgeStore(config.learning)
    store.publish(store.load().id, knowledge)
    wiki = Path(config.learning.root) / "wiki"
    index = (wiki / "index.md").read_text()
    assert "- [Validate the output](experiences/verify-outcome.md): active" in index
    page = (wiki / "experiences" / "verify-outcome.md").read_text()
    assert "topic:" not in page and "success:" not in page and "scope:" not in page and "## Trigger" not in page
    assert f"## Applies when\n\n{common['applies_when']}\n" in page
    knowledge = store.load(knowledge.id)
    task = SimpleNamespace(
        tools=[{"name": "sf_exec"}],
        instructions="",
        prompt="",
        tool_calls=0,
        stop_event=threading.Event(),
    )
    session = LearningSession(task, config.learning, store, knowledge, tmp_path)
    matches = session.call("sf_experience_search", {
        "query": "vec: How can I validate the task output against its requirements?",
    })["entries"]
    assert [item["id"] for item in matches] == ["verify-outcome"]
    assert matches[0]["title"] == "Validate the output"
    assert matches[0]["applies_when"] == common["applies_when"]
    assert matches[0]["strategy"] == common["recommendation"]
    assert {"topic", "trigger", "recommendation", "evidence", "success", "scope"}.isdisjoint(matches[0])
    assert "unavailable" in session.call("sf_experience_read", {"entry_id": "verify-step-outcome"})["error"]
    entry_id = matches[0]["id"]
    read_tool = next(tool for tool in session.tools if tool["name"] == "sf_experience_read")
    assert set(read_tool["inputSchema"]["properties"]) == {"entry_id"}
    assert session.call("sf_experience_read", {"entry_id": entry_id, "include_evidence": True}) == {
        "error": "sf_experience_read accepts only entry_id",
    }
    detail = session.call("sf_experience_read", {"entry_id": entry_id})["entry"]
    assert {"evidence", "counterexamples"}.isdisjoint(detail)
    assert detail["applies_when"] == matches[0]["applies_when"]
    assert detail["content"] == page
    assert detail["strategy"] == matches[0]["strategy"]
    assert {"scope", "task_kind", "execution_kind"}.isdisjoint(detail)
    meta, _ = page_data(page, "experience", default_keyword="output verification")
    assert meta["index"] == entry_id
    skill = evolution._skill_candidate(
        knowledge,
        {
            "id": "verify-workbook",
            "description": "Verify a workbook",
            "applies_when": "A workbook is ready",
            "inputs": "Workbook",
            "steps": ["Check the sheet"],
            "required_tools": ["sf_exec"],
            "verification": "All checks pass",
            "fallback": "Inspect it",
            "experience_ids": ["verify-outcome"],
        },
    )
    assert {"task_kind", "execution_kind", "status"}.isdisjoint(skill)
    assert skill["experience_versions"] == {"verify-outcome": 2}
    assert skill["source_attempt_ids"] == sorted([webshop["id"], spreadsheet["id"]])
    assert "experience_ids" not in skill
    published = {**skill, "task_kind": "webshop", "execution_kind": "step"}
    knowledge.skills[skill["id"]] = published
    new_session = LearningSession(task, config.learning, store, knowledge, tmp_path)
    assert new_session.call("sf_skill_read", {"skill_id": skill["id"]})["version"] == 1
    task_without_tools = SimpleNamespace(**(vars(task) | {"tools": [{"name": "sf_step"}]}))
    unavailable = LearningSession(task_without_tools, config.learning, store, knowledge, tmp_path)
    assert skill["id"] not in unavailable.available_skills
    spreadsheet["exposure"] = [{"kind": "skill", "id": skill["id"], "version": skill["version"]}]
    support = [{"id": "verify-outcome", "operation": "support", "tool_call_id": "check"}]
    assert merge_experiences(knowledge, spreadsheet, support)[0]["status"] == "accepted"
    assert knowledge.entries["verify-outcome"]["evidence"][-1]["knowledge_exposed"] is True


def test_skill_candidate_accepts_support_from_different_tasks_and_backends():
    scope = {"task_kind": "alfworld", "execution_kind": "step"}
    other = {"task_kind": "other-task", "execution_kind": "workspace"}
    observed = {**scope, "tool": "sf_step", "attempt_id": "current", "knowledge_exposed": True}
    cross_scope = {**other, "tool": "sf_search", "attempt_id": "other", "knowledge_exposed": True}
    historical = {**observed, "tool": "sf_inspect", "attempt_id": "historical"}
    knowledge = Knowledge(entries={
        "current": {**other, "revision": 4, "status": "active", "evidence": [observed, cross_scope]},
        "other": {**other, "revision": 2, "status": "active", "evidence": [cross_scope]},
        "historical": {**scope, "revision": 3, "status": "retired", "evidence": [historical]},
    })
    patch = {
        "id": "check-state", "description": "Check the state before continuing.",
        "applies_when": "The next action depends on the current state.", "inputs": "The task state.",
        "steps": ["Check the current state."], "required_tools": ["sf_step"],
        "verification": "Confirm the state from the result.", "fallback": "Inspect prior observations.",
        "experience_ids": ["historical", "current", "other"],
    }
    skill = evolution._skill_candidate(knowledge, patch)
    assert skill["experience_versions"] == {"current": 4, "historical": 3, "other": 2}
    assert skill["source_attempt_ids"] == ["current", "historical", "other"]

    knowledge.skills[skill["id"]] = {**skill, **scope}
    revised = evolution._skill_candidate(knowledge, patch | {
        "experience_ids": ["other"], "required_tools": ["sf_search"],
    })
    assert revised["version"] == 2 and revised["required_tools"] == ["sf_search"]
    assert {"task_kind", "execution_kind"}.isdisjoint(revised)
    with pytest.raises(ValueError, match="Skill tools must be supported"):
        evolution._skill_candidate(knowledge, patch | {"required_tools": ["sf_inspect"]})
    with pytest.raises(ValueError, match="at least one active Wiki experience with supporting evidence"):
        evolution._skill_candidate(knowledge, patch | {"experience_ids": ["historical"]})


def test_skill_proposal_accepts_empty_inputs_and_required_tools():
    knowledge = Knowledge(entries={"review-conditions": {
        "id": "review-conditions",
        "title": "Review conditions",
        "task_kind": "test",
        "revision": 1,
        "status": "active",
        "applies_when": "The prerequisites are visible.",
        "recommendation": "Compare the current state with the prerequisites.",
        "exceptions": "",
        "required_tools": [],
        "evidence": [{
            "tool": "sf_step", "attempt_id": "first", "tool_call_id": "check",
            "observation": "The step reported that the prerequisites were met.",
        }],
    }})
    content = frontmatter(
        "skill", "Review conditions", "2026-12-05", index="review-conditions",
        description="Compare the observed state with the prerequisites.",
        experience_ids=["review-conditions"], required_tools=[],
    ) + (
        "## Applies when\n\nThe prerequisites are already visible.\n\n"
        "## Inputs\n\n"
        "## Procedure\n\n1. Check that the visible state meets the prerequisites.\n"
    )
    proposal = {
        "action": "create", "skill": "review-conditions", "content": content,
        "purpose": "Reuse a check that only depends on the visible state.",
    }
    for invalid_content in (
        content.replace("required_tools: []\n", "") + "\n## Tools\n\nsf_step\n",
        content.replace("required_tools: []", "required_tools: sf_step"),
        content.replace("required_tools: []", "required_tools: [1]"),
    ):
        with pytest.raises(ValueError, match="required_tools as a list of tool names in Skill frontmatter"):
            edit_skill(knowledge, proposal | {"content": invalid_content})
    patch, _, _ = edit_skill(knowledge, proposal)
    skill = evolution._skill_candidate(knowledge, patch)
    assert skill["inputs"] == ""
    assert skill["required_tools"] == []
    assert skill["steps"] == ["Check that the visible state meets the prerequisites."]
    assert {"verification", "fallback"}.isdisjoint(skill)


