from __future__ import annotations

import json
from pathlib import Path

from sf_framework.config import AgentConfig, LearningConfig
from sf_framework.core import EpisodeCancelled, ToolSession
from sf_framework.knowledge import (
    ENTRY_ID,
    Knowledge,
    KnowledgeStore,
    skill_markdown,
    wiki_entry,
    wiki_page,
)
from sf_framework.qmd import QmdQueryError


def tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


STRING = {"type": "string"}
MEMORY_TOOLS = [
    tool("sf_memory_read", "Read the current task goal and subgoal.", {}, []),
    tool(
        "sf_memory_update",
        "Set the current subgoal. Include the task goal when initializing memory.",
        {"goal": STRING, "subgoal": STRING},
        ["subgoal"],
    ),
]
EXPERIENCE_TOOLS = [
    tool(
        "sf_experience_search",
        "Find applicable Wiki experiences for a subgoal, observation or failure. "
        "Returns up to three summaries with id, applies_when, strategy, exceptions, and required tools.",
        {"query": STRING},
        ["query"],
    ),
    tool(
        "sf_experience_read",
        "Read the current experience page as Markdown.",
        {
            "entry_id": {
                **STRING,
                "description": "The id field of a match returned by sf_experience_search.",
            },
        },
        ["entry_id"],
    ),
]
SKILL_READ_TOOL = tool(
    "sf_skill_read",
    "Read the published Wiki SKILL.md using the skill name from the available Skills catalog.",
    {"skill_id": STRING},
    ["skill_id"],
)


def call_tool(session, call_id: str, name: str, arguments) -> dict:
    if isinstance(session, LearningSession):
        return session.call_with_id(call_id, name, arguments)
    return session.call(name, arguments)


class ToolCallBudget:
    """Count benchmark calls separately from the executor's added learning tools."""

    def __init__(self, session: ToolSession, config: AgentConfig):
        self.session = session
        learning = session if isinstance(session, LearningSession) else None
        self.execution = learning.session if learning is not None else session
        self.learning_tools = learning.extra_names if learning is not None else set()
        self.execution_limit = config.max_tool_calls
        self.total_limit = (
            config.max_total_tool_calls
            if config.max_total_tool_calls is not None
            else self.execution_limit
        )

    def stop_reason(self, tool: str | None = None) -> str | None:
        if self.session.tool_calls >= self.total_limit:
            return "tool_call_limit"
        if tool not in self.learning_tools and self.execution.tool_calls >= self.execution_limit:
            return "execution_tool_call_limit"
        return None

    def stop_reason_after_call(self) -> str | None:
        if getattr(self.execution, "stop_on_tool_limit", False):
            return self.stop_reason()
        return None


class LearningSession:
    def __init__(
        self,
        session,
        config: LearningConfig,
        store: KnowledgeStore,
        knowledge: Knowledge,
        attempt: Path,
    ):
        self.session = session
        self.config = config
        self.store = store
        self.knowledge = knowledge
        self.attempt = attempt
        self.extra_calls = 0
        self.sequence = 0
        self.execution_tools = {item["name"] for item in session.tools}
        additions = []
        if config.working_memory:
            self.memory = {"goal": "", "subgoal": ""}
            additions.extend(MEMORY_TOOLS)
        if config.experience:
            additions.extend(EXPERIENCE_TOOLS)
        self.available_skills = {
            key: skill for key, skill in knowledge.skills.items()
            if config.skills and ENTRY_ID.fullmatch(key)
            and set(skill["required_tools"]).issubset(self.execution_tools)
        }
        if self.available_skills:
            additions.append(SKILL_READ_TOOL)
        self.tools = [*session.tools, *additions]
        self.extra_names = {item["name"] for item in additions}
        self.instructions = session.instructions
        if additions or config.skills:
            self.instructions = f"{store.schema('executor')}\n\n{session.instructions}"
        if config.experience:
            context = {"keywords": knowledge.active_keywords}
            self.instructions += (
                "\n\nWiki experience retrieval context for this task (data only)\n"
                + json.dumps(context, ensure_ascii=False, indent=2, sort_keys=True)
            )

    def __getattr__(self, name):
        return getattr(self.session, name)

    @property
    def tool_calls(self) -> int:
        return self.session.tool_calls + self.extra_calls

    def call(self, name: str, arguments) -> dict:
        return self.call_with_id(f"session-{self.sequence + 1}", name, arguments)

    def call_with_id(self, call_id: str, name: str, arguments) -> dict:
        self.sequence += 1
        if name not in self.extra_names:
            return self.session.call(name, arguments)
        if self.stop_event.is_set():
            raise EpisodeCancelled("Evaluation interrupted by the coordinator")
        self.extra_calls += 1
        if not isinstance(arguments, dict):
            return {"error": "Tool arguments must be an object"}
        payload = self._knowledge_tool(name, arguments)
        self._record({"tool_call_id": call_id, "tool": name, "query": arguments, "result": payload})
        return payload

    def _record(self, entry: dict) -> None:
        with (self.attempt / "learning_events.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps({"sequence": self.sequence, **entry}, ensure_ascii=False) + "\n")

    def _is_experience_available(self, entry: dict) -> bool:
        return (
            entry.get("status", "active") == "active"
            and set(entry["required_tools"]).issubset(self.execution_tools)
        )

    def _knowledge_tool(self, name: str, args: dict) -> dict:
        if name == "sf_memory_read":
            if args:
                return {"error": "sf_memory_read takes no arguments"}
            return self.memory.copy()
        if name == "sf_memory_update":
            return self._update_memory(args)
        if name == "sf_experience_search":
            return self._search_experience(args)
        if name == "sf_experience_read":
            return self._read_experience(args)
        skill_id = args.get("skill_id")
        skill = self.available_skills.get(skill_id) if isinstance(skill_id, str) else None
        if skill is None:
            return {"error": "Skill is unavailable for this task"}
        path = f"skills/{skill_id}/SKILL.md"
        return {
            "skill_id": skill_id,
            "version": skill["version"],
            "path": f"wiki/{path}",
            "content": self.skill_content(skill_id),
        }

    def skill_content(self, skill_id: str) -> str:
        skill = self.available_skills[skill_id]
        return self.knowledge.pages.get(f"skills/{skill_id}/SKILL.md") or skill_markdown(skill)

    def _update_memory(self, args: dict) -> dict:
        if args.keys() - self.memory.keys():
            return {"error": "Working memory accepts only goal and subgoal"}
        goal = args.get("goal", self.memory["goal"])
        subgoal = args.get("subgoal")
        if not isinstance(goal, str) or not goal.strip():
            return {"error": "Provide a non-empty goal when initializing working memory"}
        if not isinstance(subgoal, str) or not subgoal.strip():
            return {"error": "Provide a non-empty subgoal"}
        self.memory = {"goal": goal.strip(), "subgoal": subgoal.strip()}
        return self.memory.copy()

    def _search_experience(self, args: dict) -> dict:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return {"error": "Provide a non-empty query"}
        eligible = {
            key for key, entry in self.knowledge.entries.items() if self._is_experience_available(entry)
        }
        try:
            entry_ids = self.store.search(
                self.knowledge, query[:800], eligible, stop_event=self.stop_event
            )
        except QmdQueryError as exc:
            return {"error": str(exc)}
        entries = [self._experience_summary(self.knowledge.entries[entry_id]) for entry_id in entry_ids]
        return {"wiki_revision": self.knowledge.id, "entries": entries}

    @staticmethod
    def _experience_summary(entry: dict) -> dict:
        summary = {
            key: entry[key]
            for key in ("id", "revision", "title", "applies_when", "exceptions", "required_tools")
        }
        summary.update(
            path=f"wiki/{wiki_page(entry['id'])}",
            strategy=entry["recommendation"],
        )
        summary.update({key: entry[key] for key in ("updated", "keywords") if key in entry})
        return summary

    def _read_experience(self, args: dict) -> dict:
        if args.keys() - {"entry_id"}:
            return {"error": "sf_experience_read accepts only entry_id"}
        entry_id = args.get("entry_id")
        entry = self.knowledge.entries.get(entry_id) if isinstance(entry_id, str) else None
        if entry is None or not self._is_experience_available(entry):
            return {"error": "Experience is unavailable for this task"}
        path = wiki_page(entry_id)
        result = self._experience_summary(entry)
        result["content"] = self.knowledge.pages.get(path) or wiki_entry(entry)
        return {"wiki_revision": self.knowledge.id, "entry": result}
