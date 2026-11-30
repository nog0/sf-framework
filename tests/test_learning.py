import json
import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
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
from sf_framework.wiki_edit import edit_skill, ingest_pages, lint_wiki, merge_keyword, page_data

NO_KEYWORD_REPAIRS = {"archived_unused": [], "added_missing": []}
UNCHANGED_KEYWORD_LINT = {
    "keyword_repairs": NO_KEYWORD_REPAIRS,
    "keywords_changed": False,
    "archived_keywords_changed": False,
}


def test_working_memory_tracks_goal_and_current_subgoal_per_attempt(tmp_path):
    config_path = tmp_path / "memory.toml"
    config_path.write_text(
        '[learning]\nmode = "frozen"\nworking_memory = true\nexperience = false\nskills = false\n'
    )
    config = load_config(config_path).learning
    store = KnowledgeStore(config)
    scope = {"task_kind": "counter", "execution_kind": "step"}
    task = EpisodeSession(CounterEnv(), "first", 3, tmp_path / "first")
    session = LearningSession(task, config, store, Knowledge(), task.output, scope)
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
    next_session = LearningSession(next_task, config, store, Knowledge(), next_task.output, scope)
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
        expected = knowledge_module.SCHEMA_DIR / role / "AGENTS.md"
        assert session.instructions == expected.read_text(encoding="utf-8").strip()
        phase_tools = {
            "ingest": {"sf_raw_list", "sf_raw_read", "sf_raw_tool_result"},
            "dreaming": {"sf_raw_tool_result", "sf_wiki_lint"},
            "skill": set(),
        }
        if context.get("operation") == "consolidate":
            phase_tools["dreaming"].update({"sf_keyword_merge", "sf_experience_merge"})
        else:
            assert "unavailable" in session.call("sf_experience_merge", {})["error"]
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
        index = session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"]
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
            creates = [{
                "path": f"evidences/{name}.md",
                "content": frontmatter("evidence", "Counter finished", date,
                                       attempt_id=attempt, tool_call_id="action")
                + "## Observation\n\nThe finish action completed the task.\n\n"
                + "## Why it matters\n\nIt confirms the finish procedure.\n\n"
                + f"[Raw trace](../../raw/{attempt}/acp_trajectory.jsonl)\n",
            }]
            edits = []
            topic = "counter completion"
            if path in index:
                assert topic in context["keywords"]
                previous = session.call("sf_wiki_read", {"path": f"wiki/{path}"})["content"]
                existing_raw = session.call("sf_raw_list", {})["entries"]
                prior = next(entry["path"] for entry in existing_raw if entry["path"] != batch_dirs[0])
                original = session.call("sf_raw_read", {"path": f"{prior}/result.json"})
                assert json.loads(original["content"])["task_id"] in {"source", "reuse"}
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
                    "content": frontmatter("experience", "Finish directly", date, updated=date,
                                           success=True, required_tools=["sf_step"], keywords=topic)
                    + "## Applies when\n\nCounter ready.\n\n"
                    + "## Strategy\n\nSend finish to the counter.\n\n"
                    + f"## Evidence\n\n{link}",
                })
                index += f"- [Finish directly]({path}): active — Success pattern — counter ready — finish\n"
            proposal = {
                "create_patterns": creates, "update_patterns": edits,
                "update_index": index, "append_log": "Observed the counter finish action.",
            }
            if not edits:
                assert context["keywords"] == {}
                rejected = session.call("sf_submit", proposal)
                assert "Unknown topic keyword" in rejected["error"]
                proposal["add_keywords"] = {topic: "Finish when the counter is ready."}
                original_index = index.rsplit("- [Finish directly]", 1)[0]
                rejected = session.call("sf_submit", {
                    **proposal, "update_index": original_index,
                })
                assert "exactly one" in rejected["error"]
                for prefix, error in (("", "must start with"), ("retired — ", "does not match experience status")):
                    rejected = session.call("sf_submit", {
                        **proposal, "update_index": index.replace("active — Success pattern", f"{prefix}Success pattern"),
                    })
                    assert error in rejected["error"]
                assert not session.call("sf_wiki_list", {"path": "wiki/evidences"})["entries"]
                for position, marker, replacement, error in (
                    (0, "\n---\n", "\ntopic: counter\n---\n", "topic field"),
                    (1, "\n---\n", "\ntopic: counter\n---\n", "topic field"),
                    (1, 'keywords: "counter completion"', "keywords: []", "keywords"),
                    (
                        1, "## Applies when", "## Trigger\n\nCounter ready.\n\n## Applies when",
                        "Trigger section",
                    ),
                ):
                    old_pages = [dict(page) for page in creates]
                    content = old_pages[position]["content"]
                    old_pages[position]["content"] = content.replace(marker, replacement, 1)
                    rejected = session.call("sf_submit", {
                        **proposal, "create_patterns": old_pages,
                    })
                    assert error in rejected["error"]
        elif context["phase"] == "dreaming":
            assert "# Dreaming" in session.instructions
            assert context["operation"] == "consolidate"
            assert session.call("sf_wiki_lint", {}) == {
                "orphan_evidence": [], "orphan_experiences": [],
                "experiences_without_support": [], **UNCHANGED_KEYWORD_LINT,
            }
            proposal = {"update_index": index, "append_log": "Reviewed the batch."}
        else:
            assert "# Dreaming" in session.instructions
            if "finish-directly" in context["active_experience_ids"]:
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
                    "operation": "upsert",
                    "description": "Finish the counter",
                    "applies_when": "Counter is ready",
                    "inputs": "Counter observation",
                    "steps": ["Send finish"],
                    "required_tools": ["sf_step"],
                    "verification": "Check completion",
                    "fallback": "Inspect the current observation",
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
                skill["inputs"] = ""
                rejected = session.call("sf_skill_submit", skill_proposal())
                assert "Expected non-empty inputs" in rejected["error"] and not session.done
                skill["inputs"] = "Counter observation"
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
            detail = session.call(
                "sf_experience_read",
                {
                    "entry_id": "finish-directly",
                    "include_evidence": True,
                },
            )["entry"]
            page = "experiences/finish-directly.md"
            assert detail["path"] == summary["path"] == f"wiki/{page}"
            assert detail["content"] == session.knowledge.pages[page]
            evidence = detail["evidence"][0]
            assert "The finish action completed the task." in evidence["content"]
            assert evidence["content"] == session.knowledge.pages[evidence["path"].removeprefix("wiki/")]
        action = "finish"
        if session.task_id.startswith("validation-"):
            candidate = "finish-counter" in session.knowledge.skills
            succeeds = (
                {"validation-fast", "validation-safe"}
                if candidate or self.baseline_ties
                else {"validation-old"}
            )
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


@pytest.mark.parametrize("baseline_ties", [False, True])
def test_evolution_requires_a_strict_validation_record(tmp_path, monkeypatch, baseline_ties):
    monkeypatch.setattr(runner, "task_suite", lambda _: LearningSuite())

    def make_solver(settings):
        assert settings.kind == "scripted"
        return Solver(baseline_ties)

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
    assert reuse["learning_tool_calls"] == (2 if baseline_ties else 3)
    assert not (out / "episodes").exists()
    assert (experiment / "test").is_dir()
    first = json.loads((out / "learning/batches/00000/decision.json").read_text())["skill"]
    for label in ("baseline", "candidate"):
        path = out / "learning/batches/00000/validation" / label / "summary.json"
        validation_report = json.loads(path.read_text())
        assert validation_report["execution"]["workers"] == 2
        assert all(row["worker"].startswith("sf-worker_") for row in validation_report["results"])
    assert first["accepted"] is not baseline_ties
    assert first["baseline_mean_score"] == (2 / 3 if baseline_ties else 1 / 3)
    assert first["candidate_mean_score"] == first["best_mean_score"] == 2 / 3
    assert first["baseline_results"][0]["success"] is not baseline_ties
    assert not first["candidate_results"][0]["success"]
    second_batch = out / "learning/batches/00001"
    second = json.loads((second_batch / "decision.json").read_text())["skill"]
    assert not second["accepted"]
    assert second["historical_best_mean_score"] == second["candidate_mean_score"] == 2 / 3
    assert second["validation_protocol"] == first["validation_protocol"]
    assert not (second_batch / "validation" / "baseline").exists()
    config.learning.root = str(root)
    store = KnowledgeStore(config.learning)
    knowledge = store.load()
    assert ("finish-counter" in knowledge.skills) is not baseline_ties
    assert len(knowledge.entries["finish-directly"]["evidence"]) == 2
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
    assert first["validation_scope"] == manifest["learning"]["scope"]
    assert {path.name for path in (root / "raw").iterdir()} == {
        source["attempt_id"], reuse["attempt_id"]
    }
    archive = root / "raw" / source["attempt_id"]
    assert root / source["attempt_directory"] == archive
    for name in ("result.json", "acp_trajectory.jsonl", "llm_trajectory.jsonl"):
        assert (archive / name).is_file()
    assert json.loads((archive / "result.json").read_text())["run_fingerprint"] == manifest["fingerprint"]
    assert not list(experiment.rglob("reference.json"))
    wiki = root / "wiki"
    assert not (root / "snapshots").exists()
    assert not (root / "current.json").exists()
    assert (wiki / "skills" / "finish-counter" / "SKILL.md").is_file() is not baseline_ties
    assert "[Maintenance log](logs.md)" in (wiki / "index.md").read_text()
    assert f"../../raw/{source['attempt_id']}/acp_trajectory.jsonl" in (
        wiki / "evidences" / f"counter-{source['attempt_id']}.md"
    ).read_text()
    assert (wiki / "experiences" / "finish-directly.md").is_file()
    assert first["proposal_summary"] == "Candidate finish procedure. It applies finish-directly."
    history = (wiki / "skills" / "skill-history.md").read_text()
    assert first["proposal_summary"] in history
    assert "· Rejected" in history and "Candidate mean" in history and "```diff" in history
    assert ("· Accepted" in history) is not baseline_ties
    log = (wiki / "logs.md").read_text()
    assert log.count("ingest | 1 attempts") == 2
    assert "rejected: did not exceed the validation best" in log
    assert ("accepted: new validation best" in log) is not baseline_ties
    assert runner.run(config, resume=True)["execution"]["reused_results"] == 2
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
    assert (experiment / "test/episodes/00000/attempt_001/result.json").is_file()
    assert {path.name for path in (root / "raw").iterdir()} == raw_ids
    config.learning.mode = "evolve"
    config.run.root = None
    config.run.output = str(tmp_path / "next-run")
    config.run.task_ids = ["source"]
    runner.run(config)
    replay = Path(config.run.output) / "learning/batches/00000/decision.json"
    subsequent = json.loads(replay.read_text())["skill"]
    assert not subsequent["accepted"]
    assert "baseline_mean_score" not in subsequent
    assert {row["attempt_id"] for row in run_attempts(out, manifest)} == raw_ids
    config.run.root = str(experiment)
    config.run.task_ids = ["source", "reuse"]
    schema.write_text("# Revised maintainer schema\n", encoding="utf-8")
    with pytest.raises(ValueError, match="learning schemas changed"):
        runner.run(config, resume=True)


def test_task_ingestion_resumes_before_one_batch_dream(tmp_path, monkeypatch):
    events = []
    interrupted = False
    before_keyword_merge = None

    def run_solver(session, output):
        events.append(("execute", session.task_id))
        expected = set() if session.task_id == "source" else {"pattern-source"}
        assert set(session.knowledge.entries) == expected
        return Solver(False).run(session, output)

    def run_maintainer(session, output):
        nonlocal interrupted, before_keyword_merge
        context = json.loads(session.prompt.rsplit("\n", 1)[-1])
        index = session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"]
        proposal = {"update_index": index, "append_log": "Maintained counter evidence."}
        if context["phase"] == "ingest":
            source, = context["sources"]
            attempt = source["id"]
            raw = session.call("sf_raw_read", {"path": f"{source['raw_path']}/result.json"})
            task = json.loads(raw["content"])["task_id"]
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
            proposal["create_patterns"] = [
                {
                    "path": f"evidences/{name}.md",
                    "content": frontmatter(
                        "evidence", "Observed finish", date, attempt_id=attempt, tool_call_id="action"
                    ) + "## Observation\n\nCounter completed.\n\n"
                    + "## Why it matters\n\nFinish works when ready.\n\n"
                    + f"[Raw trace](../../raw/{attempt}/acp_trajectory.jsonl)\n",
                }
                for name in evidence_names
            ]
            path = f"experiences/pattern-{task}.md"
            proposal["create_patterns"].append({
                "path": path,
                "content": frontmatter(
                    "experience", f"Pattern {task}", date, updated=date, success=True,
                    scope="source", required_tools=["sf_step"], keywords=topic,
                ) + "## Applies when\n\nCounter ready.\n\n## Strategy\n\nSend finish.\n\n"
                + f"## Evidence\n\n- [Proof](../evidences/proof-{task}.md)\n",
            })
            proposal["update_index"] += (
                f"- [Pattern {task}]({path}): active — Success pattern — counter ready — send finish\n"
            )
        elif context["operation"] == "repair_links":
            events.append(("repair_links", len(context["active_experience_ids"])))
            assert session.call("sf_wiki_lint", {}) == {
                "orphan_evidence": ["wiki/evidences/orphan.md"], "orphan_experiences": [],
                "experiences_without_support": [],
                **UNCHANGED_KEYWORD_LINT,
            }
            assert "unavailable" in session.call("sf_keyword_merge", {})["error"]
            assert "unavailable" in session.call("sf_experience_merge", {})["error"]
            proposal["update_patterns"] = [{
                "path": "experiences/pattern-source.md",
                "edits": [{"op": "append", "content": "- [Recovered](../evidences/orphan.md)\n"}],
            }]
        else:
            events.append(("dream", len(context["active_experience_ids"])))
            assert context["phase"] == "dreaming" and "# Dreaming" in session.instructions
            assert context["operation"] == "consolidate"
            assert session.call("sf_wiki_lint", {}) == {
                "orphan_evidence": [], "orphan_experiences": [],
                "experiences_without_support": [], **UNCHANGED_KEYWORD_LINT,
            }
            assert context["keyword_references"] == {
                "counter completion": ["wiki/experiences/pattern-source.md"],
                "finishing counter": ["wiki/experiences/pattern-another.md"],
            }
            before_keyword_merge = session.knowledge
            args = {"target": "counter completion", "sources": ["finishing counter", "counter completion"]}
            assert "Unknown topic keyword" in session.call(
                "sf_keyword_merge", {**args, "sources": ["missing", "counter completion"]}
            )["error"]
            assert session.call("sf_keyword_merge", args) == {
                **args, "affected_paths": ["wiki/experiences/pattern-another.md"],
                "retired_keywords": ["finishing counter"],
                "keyword_references": {"counter completion": [
                    "wiki/experiences/pattern-another.md", "wiki/experiences/pattern-source.md",
                ]},
                "keywords_changed": True, "archived_keywords_changed": True,
                "keywords": {"counter completion": "Finish a ready counter."},
                "archived_keywords": {"finishing counter": "Finish a ready counter."},
            }
            draft = session.call("sf_wiki_read", {"path": "wiki/keywords.md"})["content"]
            assert "counter completion" in draft and "finishing counter" not in draft
            duplicate = {
                "path": "experiences/pattern-another.md",
                "edits": [{
                    "op": "insert_after", "target": "success: true",
                    "content": "\nstatus: retired\nmerged_into: pattern-source",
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
                "removed_keywords": [], "keywords_changed": False, "archived_keywords_changed": True,
                "keyword_references": {"counter completion": [path]},
                "archived_keywords": {
                    "counter completion": "Finish a ready counter.",
                    "finishing counter": "Finish a ready counter.",
                },
            }
            proposal["update_index"] = session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"]
            proposal["update_patterns"] = [{
                "path": path,
                "edits": [{"op": "replace", "target": 'scope: "source"', "content": "scope: portable"}],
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
        ("ingest", "another"), ("repair_links", 2), ("dream", 2),
    ]
    knowledge = KnowledgeStore(config.learning).load()
    winner, duplicate = knowledge.entries["pattern-source"], knowledge.entries["pattern-another"]
    assert winner["scope"] == "portable" and len(winner["evidence"]) == 3
    assert duplicate["status"] == "retired" and duplicate["merged_into"] == winner["id"]
    assert duplicate["keywords"] == winner["keywords"] == "counter completion"
    assert set(knowledge.keywords) == {"counter completion"}
    assert set(knowledge.archived_keywords) == {"counter completion", "finishing counter"}
    published = Path(config.learning.root) / "wiki"
    assert "finishing counter" not in (published / "keywords.md").read_text()
    archived, _ = page_data((published / "archived-keywords.md").read_text(), "archived-keywords")
    assert archived["terms"] == knowledge.archived_keywords
    assert "Merged `finishing counter` into topic keyword `counter completion`" in (
        published / "logs.md"
    ).read_text()
    assert "Merged experiences" in (published / "logs.md").read_text()
    published_index = (published / "index.md").read_text()
    assert "(experiences/pattern-source.md): active — Success pattern" in published_index
    assert "(experiences/pattern-another.md): retired — Success pattern" in published_index
    decision = json.loads(
        (tmp_path / "run" / "learning/batches/00000/decision.json").read_text()
    )
    proposal_path = tmp_path / "run" / "learning/batches/00000/dreaming/consolidate/proposal.json"
    replayed, _, _ = ingest_pages(
        before_keyword_merge, json.loads(proposal_path.read_text()), [], dreaming=True,
    )
    assert replayed.entries == knowledge.entries and replayed.keywords == knowledge.keywords
    assert replayed.archived_keywords == knowledge.archived_keywords
    assert decision["dreaming"]["orphan_evidence_before"] == ["orphan"]
    assert decision["dreaming"]["orphan_evidence_after"] == []
    assert {item["operation"] for item in decision["dreaming"]["updates"]} == {
        "revise", "merge", "generalize", "keyword_merge",
    }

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
            proposal["create_patterns"] = [
                {
                    "path": f"evidences/finish-{source['id']}.md",
                    "content": frontmatter(
                        "evidence", "Observed finish", context["date"],
                        attempt_id=source["id"], tool_call_id="action",
                    ) + "## Observation\n\nCounter completed.\n\n"
                    + "## Why it matters\n\nIt confirms the strategy.\n\n"
                    + f"[Raw trace](../../{source['raw_path']}/acp_trajectory.jsonl)\n",
                }
                for source in context["sources"]
            ]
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
                task_id = json.loads(raw["content"])["task_id"]
                task_ids.append(task_id)
                name = f"proof-{task_id}"
                evidence.append(f"- [Proof](../evidences/{name}.md)\n")
                pages.append({
                    "path": f"evidences/{name}.md",
                    "content": frontmatter(
                        "evidence", "Observed finish", date,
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
            pages.append({
                "path": path,
                "content": frontmatter(
                    "experience", title, date, updated=date, success=True,
                    scope="source", required_tools=["sf_step"], keywords=keyword,
                ) + "## Applies when\n\nCounter ready.\n\n## Strategy\n\nSend finish.\n\n"
                + "## Evidence\n\n" + "".join(evidence),
            })
            proposal["create_patterns"] = pages
            proposal["update_index"] += (
                f"- [{title}]({path}): active — Success pattern — counter ready — send finish\n"
            )
        else:
            assert context["operation"] == "consolidate"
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
            config, "Review the Wiki.", tmp_path, threading.Event(), phase="dreaming",
            context={"operation": "consolidate"}, store=store, knowledge=Knowledge(),
        )
    assert not (tmp_path / "proposal.json").exists()


def test_keyword_merge_archives_source_without_editing_retired_pages():
    date = "2026-11-24"
    path = "experiences/retired-pattern.md"
    body = "\n## Applies when\n\nCheck after a failed attempt.\n"
    original = frontmatter(
        "experience", "Retired pattern", date, updated=date,
        success=True, status="retired", keywords="fallback check",
    ) + body
    active_path = "experiences/active-pattern.md"
    knowledge = Knowledge(
        entries={
            "retired-pattern": {
                "id": "retired-pattern", "revision": 4, "status": "retired",
                "keywords": "fallback check",
            },
            "active-pattern": {"revision": 1, "status": "active", "keywords": "fallback check"},
            "recovery": {"status": "active", "keywords": "recovery"},
        },
        pages={
            path: original,
            active_path: frontmatter(
                "experience", "Active pattern", date, updated=date,
                success=True, status="active", keywords="fallback check",
            ) + body,
        },
        keywords={"fallback check": "Check after failure.", "recovery": "Recover from failure."},
        archived_keywords={"fallback check": "Historical description."},
    )
    assert knowledge_module.keyword_references(knowledge)["fallback check"] == [f"wiki/{active_path}"]
    updates, retired = merge_keyword(knowledge, {
        "target": "recovery", "sources": ["fallback check", "recovery"],
    }, "2026-11-25")
    assert retired == ["fallback check"]
    assert [(item["id"], item["revision"]) for item in updates] == [("active-pattern", 2)]
    assert knowledge.entries["retired-pattern"]["revision"] == 4
    assert knowledge.entries["retired-pattern"]["keywords"] == "fallback check"
    assert knowledge.pages[path] == original
    assert knowledge.keywords == {"recovery": "Recover from failure."}
    assert knowledge.archived_keywords == {"fallback check": "Historical description."}
    meta, updated_body = page_data(knowledge.pages[active_path], "experience")
    assert (meta["keywords"], meta["updated"], meta["status"]) == (
        "recovery", "2026-11-25", "active",
    )
    assert updated_body == "\n" + body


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
            "tool": "sf_step", "task_kind": "test", "execution_kind": "step",
            "success": name != "counter", "observation": "Recorded observation.",
        }
        for name in ("first", "second", "counter")
    }

    def page(title, links, *, counterexample=False, **metadata):
        content = frontmatter(
            "experience", title, date, updated=date, success=True, **metadata,
        ) + "## Applies when\n\nThe measure is available.\n\n## Strategy\n\nCheck it.\n\n## Evidence\n\n"
        content += "".join(f"- [{name}](../evidences/{name}.md)\n" for name in links)
        if counterexample:
            content += "\n## Counterexamples\n\n- [Missed check](../evidences/counter.md)\n"
        return content

    pages = [
        ("first-pattern", page("First pattern", ["first"], keywords="first check", counterexample=True)),
        ("second-pattern", page("Second pattern", ["second"], keywords="second check")),
        ("other-pattern", page("Other pattern", ["first"], keywords="history only", status="retired")),
        ("retained-pattern", page("Retained pattern", ["first"], keywords="first check")),
        ("unrelated-pattern", page("Unrelated pattern", ["first"], keywords="unrelated")),
    ]
    index = frontmatter("index", "Experience Wiki", date)
    for name, content in pages:
        meta, _ = page_data(content, "experience")
        status = meta.get("status", "active")
        index += f"- [{name}](experiences/{name}.md): {status} — Success pattern — original summary\n"
    knowledge, _, _ = ingest_pages(Knowledge(evidences=evidence), {
        "update_index": index, "append_log": "Seeded the Wiki.", "add_keywords": topic,
        "create_patterns": [{"path": f"{name}.md", "content": content} for name, content in pages],
    }, [], dreaming=True)
    assert knowledge.keywords == {term: topic[term] for term in ("first check", "second check", "unrelated")}
    assert knowledge.archived_keywords == {term: topic[term] for term in ("history only", "unused")}
    session = evolution.MaintenanceSession(
        "", "", threading.Event(), tmp_path, knowledge,
        validate=lambda proposal: ingest_pages(knowledge, proposal, [], dreaming=True),
        phase="dreaming", operation="consolidate",
    )
    args = {
        "target": "combined-check", "sources": ["first-pattern", "second-pattern"],
        "content": page("Combined check", ["first", "second"], counterexample=True),
        "keyword": "combined check", "keyword_description": "Check both available measures.",
    }
    for invalid, detail in (
        ({"target": "Bad-name"}, "lowercase"),
        ({"target": "other-pattern"}, "or a new ID"),
        ({"sources": ["first-pattern", "first-pattern"]}, "distinct"),
        ({"sources": ["first-pattern", "other-pattern"]}, "active"),
        ({"keyword": "unrelated"}, "source experience's keyword"),
        ({"keyword_description": ""}, "keyword_description"),
        ({"content": page("Combined check", ["first", "second"])}, "retain all source counterexamples"),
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
    assert meta["keywords"] == "combined check"
    assert body == page_data(args["content"], "experience", default_keyword="combined check")[1]
    for name, path in zip(args["sources"], result["retired_paths"]):
        meta, body = page_data(session.call("sf_wiki_read", {"path": path})["content"], "experience")
        assert meta["status"] == "retired" and meta["merged_into"] == "combined-check"
        original_meta, original_body = page_data(knowledge.pages[f"experiences/{name}.md"], "experience")
        assert meta["keywords"] == original_meta["keywords"]
        assert "(combined-check.md)" in body
        assert original_body in body

    keyword_args = {"target": "thorough check", "sources": ["combined check", "unrelated"]}
    before_keyword_merge = session.knowledge
    for invalid, detail in (
        ({"target": "first check"}, "one of the source keywords"),
        ({"sources": []}, "at least one source keyword"),
        ({"sources": ["combined check", "combined check"]}, "must be distinct"),
        ({"target": "combined check", "sources": ["combined check"]}, "different from the target"),
        ({"keyword_description": ""}, "keyword_description"),
    ):
        assert detail in session.call("sf_keyword_merge", keyword_args | invalid)["error"]
    assert session.knowledge is before_keyword_merge
    follow_up = session.call("sf_keyword_merge", keyword_args)
    assert follow_up == {
        **keyword_args,
        "retired_keywords": ["combined check", "unrelated"],
        "affected_paths": ["wiki/experiences/combined-check.md", "wiki/experiences/unrelated-pattern.md"],
        "keyword_references": {
            "first check": ["wiki/experiences/retained-pattern.md"],
            "thorough check": ["wiki/experiences/combined-check.md", "wiki/experiences/unrelated-pattern.md"],
        },
        "keywords_changed": True,
        "keywords": {"first check": topic["first check"], "thorough check": "The measure is available."},
        "archived_keywords_changed": True,
        "archived_keywords": result["archived_keywords"] | {
            "combined check": args["keyword_description"], "unrelated": topic["unrelated"],
        },
    }
    next_merge = session.call("sf_keyword_merge", {
        "target": "first check", "sources": list(follow_up["keyword_references"]),
    })
    assert next_merge["keyword_references"] == {"first check": [
        "wiki/experiences/combined-check.md", "wiki/experiences/retained-pattern.md",
        "wiki/experiences/unrelated-pattern.md",
    ]}
    draft_index = session.call("sf_wiki_read", {"path": "wiki/index.md"})["content"]
    assert "[Combined check](experiences/combined-check.md): active — Success pattern" in draft_index
    for name in ("first-pattern", "second-pattern", "other-pattern"):
        assert f"[{name}](experiences/{name}.md): retired — Success pattern — original summary" in draft_index
    assert session.call("sf_submit", {
        "update_index": draft_index, "append_log": "Merged counter checks.",
    }) == {"accepted": True, "done": True}
    replayed, _, summary = ingest_pages(knowledge, session.proposal, [], dreaming=True)
    assert replayed == session.knowledge
    assert replayed.entries["combined-check"]["status"] == "active"
    assert replayed.entries["combined-check"]["keywords"] == "first check"
    assert replayed.entries["unrelated-pattern"]["keywords"] == "first check"
    assert replayed.keywords == next_merge["keywords"]
    assert "combined-check" not in knowledge.entries
    assert "Removed from the active keyword list: `second check`" in summary

    # Reusing a historical term keeps the active and archived descriptions independent.
    new_path = "experiences/new-pattern.md"
    new_index = draft_index + f"- [New pattern]({new_path}): active — Success pattern — new summary\n"
    reused, _, _ = ingest_pages(replayed, {
        "update_index": new_index, "append_log": "Reused a historical topic.",
        "add_keywords": {"second check": "A fresh explanation."},
        "create_patterns": [{"path": new_path, "content": page("New pattern", ["second"], keywords="second check")}],
    }, [])
    assert reused.keywords["second check"] == "A fresh explanation."
    assert reused.archived_keywords["second check"] == topic["second check"]

    retire_proposal = {
        "update_index": new_index, "append_log": "Retired the new pattern.",
        "update_patterns": [{"path": new_path, "edits": [{
            "op": "insert_after", "target": "success: true", "content": "\nstatus: retired",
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


def test_wiki_lint_checks_current_markdown_and_live_evidence_links():
    knowledge = Knowledge(pages={
        "evidences/support.md": "Observed support.",
        "evidences/counterexample.md": "Observed counterexample.",
        "evidences/orphan.md": "Unlinked observation.",
        "experiences/connected.md": (
            "## Evidence\n\n- [Support](../evidences/support.md)\n\n"
            "## Counterexamples\n\n- [Counterexample](../evidences/counterexample.md)\n"
        ),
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

    assert lint_wiki(knowledge) == {
        "orphan_evidence": ["wiki/evidences/orphan.md"],
        "orphan_experiences": ["wiki/experiences/broken.md", "wiki/experiences/empty.md"],
        "experiences_without_support": [
            "wiki/experiences/broken.md", "wiki/experiences/counterexample-only.md", "wiki/experiences/empty.md",
        ],
        "keyword_repairs": NO_KEYWORD_REPAIRS,
    }


def test_dreaming_repairs_missing_support_and_preserves_experience_status_and_scope(tmp_path, monkeypatch):
    date = "2026-11-25"
    path = "experiences/check-ready.md"
    index = frontmatter("index", "Experience Wiki", date)
    index += f"- [Check ready]({path}): active — Success pattern — counter ready — check\n"
    content = frontmatter(
        "experience", "Check ready", date, updated=date, success=True,
        scope="portable", keywords="readiness",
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
    entry = knowledge.entries["check-ready"]
    entry["counterexamples"], entry["evidence"] = entry["evidence"], []
    knowledge.pages[path] = content.replace("## Evidence", "## Counterexamples")
    operations = []

    def propose(*args, context, knowledge, validate, **kwargs):
        operation = context["operation"]
        operations.append(operation)
        proposal = {"update_index": index, "append_log": "Checked supporting links."}
        if operation == "consolidate":
            assert lint_wiki(knowledge)["experiences_without_support"] == []
            return proposal

        evidence_edit = {"op": "replace", "target": "## Counterexamples", "content": "## Evidence"}
        for extra, submitted_index, message in (
            (
                {"op": "insert_after", "target": "success: true", "content": "\nstatus: retired"},
                index.replace(": active —", ": retired —"),
                "Changing experience status belongs to consolidate",
            ),
            (
                {"op": "replace", "target": 'scope: "portable"', "content": 'scope: "source"'},
                index,
                "Changing experience scope belongs to consolidate",
            ),
        ):
            with pytest.raises(ValueError, match=message):
                validate(proposal | {
                    "update_index": submitted_index,
                    "update_patterns": [{"path": path, "edits": [evidence_edit, extra]}],
                })
        return proposal | {"update_patterns": [{"path": path, "edits": [evidence_edit]}]}

    monkeypatch.setattr(evolution, "propose", propose)
    final, decision, _ = evolution._dream(SimpleNamespace(
        knowledge=knowledge, config=Config(), output=tmp_path, stop_event=threading.Event(), store=None,
    ))
    assert operations == ["repair_links", "consolidate"]
    assert decision["orphan_evidence_before"] == decision["orphan_experiences_before"] == []
    assert decision["experiences_without_support_before"] == ["check-ready"]
    assert decision["experiences_without_support_after"] == []
    entry = final.entries["check-ready"]
    assert (entry["status"], entry["scope"]) == ("active", "portable")
    assert [ref["evidence_id"] for ref in entry["evidence"]] == ["check"]


def test_wiki_lint_repairs_keywords_and_dreaming_rechecks_at_exit(tmp_path, monkeypatch):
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
    session = evolution.MaintenanceSession(
        "", "", threading.Event(), tmp_path, knowledge, phase="dreaming", operation="consolidate",
    )
    expected_repairs = {"archived_unused": ["obsolete"], "added_missing": ["restored", "unlisted"]}
    expected_active = {
        "known": "Keep this wording.", "restored": "Use the historical description.",
        "unlisted": "When unlisted applies.",
    }
    expected_archive = {
        "restored": "Use the historical description.", "obsolete": "Archive this wording.",
    }
    result = session.call("sf_wiki_lint", {})
    assert result == {
        "orphan_evidence": [],
        "orphan_experiences": [f"wiki/experiences/{term}.md" for term in entries],
        "experiences_without_support": [f"wiki/experiences/{term}.md" for term in entries],
        "keyword_repairs": expected_repairs,
        "keywords_changed": True, "keywords": expected_active,
        "archived_keywords_changed": True, "archived_keywords": expected_archive,
    }
    assert session.knowledge.entries == entries
    assert set(knowledge.keywords) == {"known", "obsolete"}
    second = session.call("sf_wiki_lint", {})
    assert {key: second[key] for key in UNCHANGED_KEYWORD_LINT} == UNCHANGED_KEYWORD_LINT

    def dream_step(intake, draft, operation, instruction):
        assert draft.keywords == expected_active
        assert draft.archived_keywords == expected_archive
        if operation == "repair_links":
            return draft, [], "Reviewed links."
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


def test_dreaming_submit_adds_missing_active_keyword(tmp_path):
    date = "2026-11-25"
    path = "experiences/check-ready.md"
    knowledge = Knowledge(evidences={"check": {
        "evidence_id": "check", "attempt_id": "attempt", "tool_call_id": "check",
        "task_kind": "test", "execution_kind": "step", "tool": "sf_step",
        "success": True, "observation": "The counter was ready.",
    }})
    session = evolution.MaintenanceSession(
        "", "", threading.Event(), tmp_path, knowledge, phase="dreaming", operation="consolidate",
        validate=lambda proposal: ingest_pages(knowledge, proposal, [], dreaming=True),
    )
    index = frontmatter("index", "Experience Wiki", date)
    assert session.call("sf_submit", {
        "update_index": index + f"- [Check ready]({path}): active — Success pattern — check readiness\n",
        "append_log": "Added a readiness pattern.",
        "create_patterns": [{
            "path": path,
            "content": frontmatter(
                "experience", "Check ready", date, updated=date, success=True, keywords="readiness",
            ) + "## Applies when\n\nThe counter is about to finish.\n\n## Strategy\n\nCheck its state.\n\n"
            + "## Evidence\n\n- [Check](../evidences/check.md)\n",
        }],
    }) == {"accepted": True, "done": True}
    staged, _, _ = ingest_pages(knowledge, session.proposal, [], dreaming=True)
    assert staged.keywords == {"readiness": "The counter is about to finish."}


def test_legacy_run_import_records_provenance_without_a_sidecar(tmp_path):
    train = tmp_path / "legacy"
    original = train / "episodes/00000/attempt_001"
    result = {"attempt_id": "legacy", "attempt_directory": "episodes/00000/attempt_001", "score": 1}
    write_json(original / "result.json", result)
    (original / "acp_trajectory.jsonl").write_text('{"type":"user_message"}\n')
    manifest = {"fingerprint": "old-run"}
    raw = tmp_path / "knowledge" / "raw"

    assert run_attempts(train, manifest) == [result]
    target = archive_attempt(raw, train, manifest, result)
    assert not (target / "reference.json").exists()
    assert json.loads((target / "result.json").read_text()) == {
        **result, "run_fingerprint": "old-run",
    }
    assert (target / "acp_trajectory.jsonl").read_bytes() == (
        original / "acp_trajectory.jsonl"
    ).read_bytes()
    assert archive_attempt(raw, train, manifest, result) == target
    with pytest.raises(ValueError, match="another source"):
        archive_attempt(raw, train, {"fingerprint": "different-run"}, result)


def test_legacy_workspace_loads_current_state_into_wiki(tmp_path):
    cfg = Config()
    cfg.learning.root = str(tmp_path)
    knowledge = Knowledge(imported=["kept-attempt"])
    old = tmp_path / "snapshots" / knowledge.id / "snapshot.json"
    write_json(old, knowledge.data())
    legacy = tmp_path / "current.json"
    write_json(legacy, {"snapshot": knowledge.id, "validation_best": {"suite": 0.75}})
    store = KnowledgeStore(cfg.learning)

    store.initialize()

    assert store.load().imported == ["kept-attempt"]
    assert store.validation_best("suite") == 0.75
    assert (tmp_path / "wiki" / "index.md").is_file()
    assert (tmp_path / "wiki" / "logs.md").is_file()
    assert old.is_file() and legacy.is_file()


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


def test_skill_proposer_reviews_the_full_wiki_and_can_decline(tmp_path, monkeypatch):
    config = Config()
    config.learning.root = str(tmp_path / "knowledge")
    store = KnowledgeStore(config.learning)
    scope = {"task_kind": "counter", "execution_kind": "step"}
    output = tmp_path / "proposal"
    calls = []

    def inspect_session(session, output):
        calls.append(output)
        context = json.loads(session.prompt.splitlines()[-1])
        assert context["phase"] == "skill"
        assert context["active_experience_ids"] == ["check-counter", *historical_ids]
        assert context["validation_scope"] == scope
        assert context["active_skill_ids"] == ["spreadsheet-skill"]
        assert session.instructions == store.schema("dreaming")
        assert {tool["name"] for tool in session.tools} == {
            "sf_wiki_list", "sf_wiki_read", "sf_skill_submit",
        }
        experience = session.call("sf_wiki_read", {"path": "wiki/experiences/check-counter.md"})
        assert "Check the counter." in experience["content"]
        assert "content" in session.call("sf_wiki_read", {"path": "wiki/skills/skill-history.md"})
        return AgentResult(session.finished_status, message="No supported Skill.")

    monkeypatch.setattr(evolution, "agent", lambda _: SimpleNamespace(run=inspect_session))
    knowledge = Knowledge()
    assert evolution._propose_skill(config, store, knowledge, scope, output, threading.Event()) is None
    assert not calls and not output.exists()

    knowledge.entries["check-counter"] = {
        "id": "check-counter", "title": "Check the counter", "task_kind": "counter",
        "status": "active", "scope": "source", "required_tools": ["sf_step"],
        "applies_when": "Before ending the task.", "recommendation": "Check the counter.",
        "exceptions": "", "evidence": [], "counterexamples": [],
    }
    historical_ids = [f"historical-{i:02d}" for i in range(15)]
    for entry_id in historical_ids:
        knowledge.entries[entry_id] = {
            **knowledge.entries["check-counter"], "id": entry_id, "task_kind": "spreadsheet",
            "required_tools": ["sf_exec"],
        }
    knowledge.skills["spreadsheet-skill"] = {
        "id": "spreadsheet-skill", "status": "active", "task_kind": "spreadsheet",
        "description": "Check the workbook", "applies_when": "A workbook is ready",
        "inputs": "Workbook", "required_tools": ["sf_exec"], "steps": ["Check the sheet"],
        "verification": "All checks pass", "fallback": "Inspect it", "experience_versions": {},
    }
    proposal = evolution._propose_skill(config, store, knowledge, scope, output, threading.Event())
    assert proposal is None
    assert len(calls) == 1
    assert json.loads((output / "proposal.json").read_text()) is None


def test_skill_submission_patches_exact_text_without_editing_the_wiki_index():
    content = frontmatter(
        "skill", "Verify output", "2026-11-23", description="Verify the output.",
        experience_ids=["verify-output"],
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
    assert updated.startswith(content.split("## Procedure")[0])
    assert updated.endswith("Inspect the source.\n\nUse the task requirements.\n")
    assert purpose == proposal["purpose"]
    assert knowledge.pages == {"index.md": index, path: content}
    with pytest.raises(ValueError, match="target must match exactly once"):
        edit_skill(knowledge, {**proposal, "edits": [{"op": "replace", "target": "##", "content": ""}]})
    with pytest.raises(ValueError, match="Use edits for patch"):
        edit_skill(knowledge, {**proposal, "content": content})


def test_portable_experience_search_and_evidence_cross_benchmarks(tmp_path, monkeypatch):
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
    spreadsheet = source("spreadsheetbench2", "sf_exec", "workspace")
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
            {**common, "id": "verify-outcome", "scope": "portable", "required_tools": []},
            {
                **common,
                "id": "verify-step-outcome",
                "scope": "portable",
                "required_tools": ["sf_step"],
            },
            {**common, "id": "verify-checkout"},
        ],
    )
    assert all(row["status"] == "accepted" for row in decisions)
    assert knowledge.entries["verify-checkout"]["scope"] == "source"
    decisions = merge_experiences(
        knowledge,
        spreadsheet,
        [
            {"id": item_id, "operation": "support", "tool_call_id": "check"}
            for item_id in ("verify-outcome", "verify-step-outcome", "verify-checkout")
        ],
    )
    assert [row["status"] for row in decisions] == ["accepted", "rejected", "rejected"]
    portable = knowledge.entries["verify-outcome"]
    assert "topic" not in portable and "trigger" not in portable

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
    assert "- [Validate the output](experiences/verify-outcome.md): active — Success pattern" in index
    page = (wiki / "experiences" / "verify-outcome.md").read_text()
    assert "topic:" not in page and "## Trigger" not in page
    assert f"## Applies when\n\n{common['applies_when']}\n" in page
    knowledge = store.load(knowledge.id)
    task = SimpleNamespace(
        tools=[{"name": "sf_exec"}],
        instructions="",
        prompt="",
        tool_calls=0,
        stop_event=threading.Event(),
    )
    session = LearningSession(task, config.learning, store, knowledge, tmp_path, spreadsheet)
    matches = session.call("sf_experience_search", {
        "query": "vec: How can I validate the task output against its requirements?",
    })["entries"]
    assert [item["id"] for item in matches] == ["verify-outcome"]
    assert matches[0]["title"] == "Validate the output" and matches[0]["scope"] == "portable"
    assert matches[0]["applies_when"] == common["applies_when"]
    assert matches[0]["strategy"] == common["recommendation"]
    assert {"topic", "trigger", "recommendation", "evidence"}.isdisjoint(matches[0])
    entry_id = matches[0]["id"]
    without_evidence = session.call("sf_experience_read", {"entry_id": entry_id})["entry"]
    assert "evidence" not in without_evidence and "counterexamples" not in without_evidence
    detail = session.call(
        "sf_experience_read",
        {
            "entry_id": entry_id,
            "include_evidence": True,
        },
    )["entry"]
    assert detail["applies_when"] == matches[0]["applies_when"]
    assert detail["content"] == page
    assert detail["strategy"] == matches[0]["strategy"]
    assert 'attempt_id: "webshop"' in detail["evidence"][0]["content"]
    assert 'attempt_id: "spreadsheetbench2"' in detail["evidence"][1]["content"]
    skill = evolution._skill_candidate(
        knowledge,
        spreadsheet,
        {
            "id": "verify-workbook",
            "operation": "upsert",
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
    assert skill["task_kind"] == "spreadsheetbench2"
    assert skill["experience_versions"] == {"verify-outcome": 2}
    assert skill["source_attempt_ids"] == sorted([webshop["id"], spreadsheet["id"]])
    assert "experience_ids" not in skill
    knowledge.skills[skill["id"]] = skill
    with pytest.raises(ValueError, match="original execution scope"):
        evolution._skill_candidate(knowledge, webshop, {"id": skill["id"], "operation": "retire"})
    retired = evolution._skill_candidate(knowledge, spreadsheet, {"id": skill["id"], "operation": "retire"})
    assert retired == {**skill, "status": "retired", "version": 2}
    spreadsheet["exposure"] = [{"kind": "skill", "id": skill["id"], "version": skill["version"]}]
    support = [{"id": "verify-outcome", "operation": "support", "tool_call_id": "check"}]
    assert merge_experiences(knowledge, spreadsheet, support)[0]["status"] == "accepted"
    assert knowledge.entries["verify-outcome"]["evidence"][-1]["knowledge_exposed"] is True


def test_skill_candidate_accepts_exposed_evidence_and_keeps_supplemental_citations():
    scope = {"task_kind": "alfworld", "execution_kind": "step"}
    other = {"task_kind": "webshop", "execution_kind": "step"}
    observed = {**scope, "tool": "sf_step", "attempt_id": "current", "knowledge_exposed": True}
    cross_scope = {**other, "tool": "sf_search", "attempt_id": "other", "knowledge_exposed": True}
    historical = {**observed, "tool": "sf_inspect", "attempt_id": "historical"}
    knowledge = Knowledge(entries={
        "current": {**scope, "revision": 4, "status": "active", "scope": "portable", "evidence": [observed, cross_scope]},
        "other": {**other, "revision": 2, "status": "active", "evidence": [cross_scope]},
        "historical": {**scope, "revision": 3, "status": "retired", "evidence": [historical]},
    })
    patch = {
        "id": "check-state", "operation": "upsert", "description": "Check the state before continuing.",
        "applies_when": "The next action depends on the current state.", "inputs": "The task state.",
        "steps": ["Check the current state."], "required_tools": ["sf_step"],
        "verification": "Confirm the state from the result.", "fallback": "Inspect prior observations.",
        "experience_ids": ["historical", "current", "other"],
    }
    skill = evolution._skill_candidate(knowledge, scope, patch)
    assert skill["experience_versions"] == {"current": 4, "historical": 3, "other": 2}
    assert skill["source_attempt_ids"] == ["current", "historical", "other"]

    for tool in ("sf_inspect", "sf_search"):
        with pytest.raises(ValueError, match="Skill tools must be supported"):
            evolution._skill_candidate(knowledge, scope, patch | {"required_tools": [tool]})
    with pytest.raises(ValueError, match="at least one active Wiki experience compatible"):
        evolution._skill_candidate(knowledge, scope, patch | {"experience_ids": ["historical", "other"]})


