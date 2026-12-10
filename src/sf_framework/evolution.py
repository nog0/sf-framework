from __future__ import annotations

import codecs
import copy
import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import unified_diff
from pathlib import Path
from statistics import fmean
from typing import Literal

from sf_framework.agents.trajectory import resolve_tool_result
from sf_framework.config import Config
from sf_framework.core import EpisodeCancelled, fingerprint, write_json
from sf_framework.experience import (
    archive_attempt,
    attempt_id,
    identifier,
    load_attempt,
    run_attempts,
    text_field,
    trajectory_records,
)
from sf_framework.knowledge import (
    Knowledge,
    KnowledgeStore,
    keyword_references,
    wiki_date,
    wiki_documents,
    wiki_page,
)
from sf_framework.learning_session import STRING, tool
from sf_framework.registry import agent
from sf_framework.tasks.spreadsheetbench2 import (
    ARCHIVED_VIEW_XLSX_TOOL,
    archived_workbook_paths,
    view_archived_workbook,
)
from sf_framework.wiki_edit import (
    edit_skill,
    ingest_pages,
    merge_experience_pages,
    orphan_evidence_paths,
    reconcile_keywords,
    stage_evidence_pages,
)

WikiReviewPhase = Literal["lint", "consolidate"]
MaintenancePhase = Literal["ingest", WikiReviewPhase, "skill"]


@dataclass(frozen=True)
class ArchivedReader:
    execution_kind: str
    tool: dict
    find_paths: Callable[[Path, str], dict[str, Path]]
    read: Callable[[Path, dict], dict]


ARCHIVED_READ_TOOLS = {
    "view_xlsx": ArchivedReader(
        "spreadsheetbench2", ARCHIVED_VIEW_XLSX_TOOL, archived_workbook_paths, view_archived_workbook,
    ),
}


class ProposalRejected(ValueError):
    """A maintainer stopped after submitting an invalid proposal."""


TEXT_EDITS = {
    "type": "array",
    "minItems": 1,
    "description": "Apply small, exact text patches in the given order.",
    "items": {
        "type": "object",
        "properties": {
            "op": {
                "type": "string",
                "enum": ["append", "replace", "insert_after"],
                "description": "Append to the page, replace the target, or insert after the target.",
            },
            "target": {
                **STRING,
                "description": (
                    "Required for replace and insert_after. Supply literal text occurring exactly "
                    "once in the page after earlier edits. Omit for append."
                ),
            },
            "content": {**STRING, "description": "Literal text to write, including any newlines."},
        },
        "required": ["op", "content"],
        "additionalProperties": False,
    },
}


def _page_edit_fields(paths: str) -> tuple[dict, dict]:
    page_path = {
        **STRING,
        "description": (
            f"Wiki-relative path {paths}. "
            "Use lowercase letters, digits, and hyphens in the ID, such as second-book."
        ),
    }
    create = {
        "type": "array",
        "description": "New pages. Omit or leave empty when there are none.",
        "items": {
            "type": "object",
            "properties": {
                "path": page_path,
                "content": {**STRING, "description": "Complete Markdown with frontmatter index matching the page ID."},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    }
    update = {
        "type": "array",
        "description": "Changes to existing pages. Preserve each page's frontmatter index. Omit or leave empty when there are none.",
        "items": {
            "type": "object",
            "properties": {
                "path": page_path,
                "edits": TEXT_EDITS,
            },
            "required": ["path", "edits"],
            "additionalProperties": False,
        },
    }
    return create, update


def _evidence_submit_tool() -> dict:
    create, update = _page_edit_fields("evidences/<id>.md")
    return tool(
        "sf_evidence_submit",
        "Add or revise evidence in the current Wiki draft. Submit one or more evidence pages. "
        "On success, evidence_paths lists the pages you can read with sf_wiki_read and cite "
        "in experience edits. You can submit additional drafts before the final sf_submit.",
        {"create_evidence": create, "update_evidence": update},
        [],
    )


def _submit_tool(*, ingest: bool) -> dict:
    paths = "experiences/<id>.md" if ingest else "experiences/<id>.md or evidences/<id>.md"
    create, update = _page_edit_fields(paths)
    properties = {
        "create_patterns": create,
        "update_patterns": update,
        "add_keywords": {
            "type": "object",
            "description": (
                "Map each new standard topic keyword to a short applicability description. "
                "Use its exact key in the experience frontmatter keywords field."
            ),
            "additionalProperties": STRING,
        },
        "update_index": {
            **STRING,
            "description": (
                "Complete wiki/index.md with frontmatter index set to 'index' and one line per experience. "
                "After each link, use ': active — ' or ': retired — ', then applicability and strategy."
            ),
        },
        "append_log": {**STRING, "description": "Nonempty summary for this submission."},
    }
    description = (
        "Submit incremental Wiki edits. Include each affected page only once. "
        "Provide update_index and append_log for every submission. "
        "When a review yields no edits, submit the unchanged complete index and a summary of the review. "
        "Returns accepted and done on success, or an error to correct and resubmit."
    )
    if ingest:
        description += " Submit experience edits here. Accepted evidence drafts are included automatically."
    return tool("sf_submit", description, properties, ["update_index", "append_log"])


EXPERIENCE_MERGE_TOOL = tool(
    "sf_experience_merge",
    "Stage the consolidation of two or more active experiences. Replace a source or create a new "
    "target. Retire the other sources with links to the target and archive their original topics. "
    "Keep a term in the active vocabulary while an active page still uses it. "
    "Returns the complete list of active experience IDs in the current draft in active_experience_ids. "
    "Always returns the complete current map of active keyword references in keyword_references. "
    "Returns keywords_changed and archived_keywords_changed, plus the complete mapping for each "
    "changed vocabulary. Commit the draft with sf_submit.",
    {
        "target": {
            **STRING,
            "description": "A source ID or new ID such as verify-output. Use lowercase letters, digits, and hyphens.",
        },
        "sources": {
            "type": "array", "items": STRING, "minItems": 2, "uniqueItems": True,
            "description": "Distinct active experience IDs, given without the directory or .md suffix.",
        },
        "content": {
            **STRING,
            "description": (
                "Complete Markdown with frontmatter index matching the target ID. "
                "Include every source's evidence and counterexamples."
            ),
        },
        "keyword": {**STRING, "description": "One topic used by a source, or a new topic. Sets the target's keywords field."},
        "keyword_description": {**STRING, "description": "Required for a new topic. Briefly describe where it applies."},
    },
    ["target", "sources", "content", "keyword"],
)


def _skill_submit_tool() -> dict:
    return tool(
        "sf_skill_submit",
        "Submit one Skill candidate for validation. Create a new SKILL.md with content, or "
        "patch an existing SKILL.md with edits. In the resulting page's frontmatter, list only "
        "essential tools in required_tools. Use required_tools: [] for a procedure with no "
        "tool dependency. Explain the basis in purpose. "
        "Returns accepted and done on success, or an error to correct and resubmit.",
        {
            "action": {"type": "string", "enum": ["create", "patch"]},
            "skill": {
                **STRING,
                "description": "Skill name in lowercase hyphenated form, such as verify-output.",
            },
            "content": {
                **STRING,
                "description": "For create only. Supply complete SKILL.md with frontmatter index matching the skill name.",
            },
            "edits": {
                **TEXT_EDITS,
                "description": "For patch only. Apply small, exact text patches in order and preserve the frontmatter index.",
            },
            "purpose": {
                **STRING,
                "description": "Explain how the proposal follows from the cited Wiki patterns.",
            },
        },
        ["action", "skill", "purpose"],
    )


def _keyword_changes(previous: Knowledge, draft: Knowledge) -> dict:
    keywords_changed = previous.keywords != draft.keywords
    archived_keywords_changed = previous.archived_keywords != draft.archived_keywords
    result = {
        "keywords_changed": keywords_changed,
        "archived_keywords_changed": archived_keywords_changed,
    }
    if keywords_changed:
        result["keywords"] = draft.keywords.copy()
    if archived_keywords_changed:
        result["archived_keywords"] = draft.archived_keywords.copy()
    return result


class MaintenanceSession:
    offset = {
        "type": "integer",
        "minimum": 0,
        "description": "Defaults to 0. Continue with next_offset and the same other arguments.",
    }
    mcp_result = (
        " In Codex exec, read these fields from the MCP response's structuredContent object."
    )
    listing = (
        " Returns path, entries with path and type, and next_offset (null on the last page)."
        + mcp_result
    )
    text_page = " Returns path, content, and next_offset (null on the last page)." + mcp_result
    read_tools = [
        tool(
            "sf_raw_tool_result",
            "Follow an ACP result_ref to the full tool result in the same attempt. "
            "Returns path, tool_call_id, tool, content as JSON text, and next_offset "
            "(null on the last page). Join the pages before parsing the JSON."
            " Returns an error for an unknown call or a missing result." + mcp_result,
            {
                "path": {**STRING, "description": "Attempt directory, such as raw/<attempt-id>."},
                "tool_call_id": {**STRING, "description": "Exact tool_call_id from the ACP event."},
                "offset": offset,
            },
            ["path", "tool_call_id"],
        ),
        tool(
            "sf_wiki_list",
            "List a directory in the current Wiki draft." + listing,
            {
                "path": {**STRING, "description": "Directory, such as wiki/ or wiki/experiences/."},
                "offset": offset,
            },
            ["path"],
        ),
        tool(
            "sf_raw_list",
            "List archived files and directories under raw/." + listing,
            {
                "path": {**STRING, "description": "Directory, such as raw/<attempt-id>. Defaults to raw/."},
                "offset": offset,
            },
            [],
        ),
        tool(
            "sf_raw_read",
            "Read a UTF-8 file under raw/. Offset is measured in bytes." + text_page,
            {
                "path": {**STRING, "description": "File path from sf_raw_list, including raw/."},
                "offset": offset,
            },
            ["path"],
        ),
        tool(
            "sf_wiki_read",
            "Read Markdown from the current Wiki draft, including edits accepted in this batch."
            + text_page,
            {"path": {**STRING, "description": "File, such as wiki/index.md."}, "offset": offset},
            ["path"],
        ),
    ]
    finished_status = "agent_stopped"
    label = "knowledge maintenance"

    def __init__(
        self,
        prompt: str,
        instructions: str,
        stop_event: threading.Event,
        workspace: Path,
        knowledge: Knowledge,
        validate: Callable[[dict], object] | None = None,
        *,
        phase: MaintenancePhase,
        archived_paths: dict[str, set[str]] | None = None,
        evidence_sources: Sequence[dict] = (),
    ):
        self.prompt = prompt
        self.instructions = instructions
        self.stop_event = stop_event
        self.workspace = workspace
        self.agent_cwd = workspace.resolve()
        self.knowledge = knowledge
        self.phase = phase
        self.archived_paths = archived_paths or {}
        self.evidence_sources = evidence_sources
        skill = phase == "skill"
        available_reads = {"sf_wiki_list", "sf_wiki_read"}
        if phase in {"lint", "consolidate"}:
            available_reads.add("sf_raw_tool_result")
        elif phase == "ingest":
            available_reads.update({"sf_raw_list", "sf_raw_read", "sf_raw_tool_result"})
        if any(self.archived_paths.values()):
            available_reads.add("sf_raw_list")
        submit = _skill_submit_tool() if skill else _submit_tool(ingest=phase == "ingest")
        self.submit_name = submit["name"]
        self.tools = [item for item in self.read_tools if item["name"] in available_reads] + [submit]
        self.tools.extend(ARCHIVED_READ_TOOLS[name].tool for name in self.archived_paths)
        if phase == "ingest":
            self.tools.append(_evidence_submit_tool())
        elif phase == "consolidate":
            self.tools.append(EXPERIENCE_MERGE_TOOL)
        self.tool_names = {item["name"] for item in self.tools}
        self.submit_fields = submit["inputSchema"]["properties"].keys()
        self.tool_calls = 0
        self.proposal = None
        self.merge_operations: list[dict] = []
        self.evidence_edits: list[dict] = []
        self.validate = validate
        self.validation_error: str | None = None

    @property
    def done(self) -> bool:
        return self.proposal is not None

    def call(self, name: str, arguments) -> dict:
        self.tool_calls += 1
        if name not in self.tool_names:
            return {"error": f"Tool {name} is unavailable in the {self.phase} phase"}
        if name in self.archived_paths:
            return self._read_archived_artifact(name, arguments)
        if name == "sf_experience_merge":
            return self._merge_experiences(arguments)
        if name == "sf_evidence_submit":
            return self._submit_evidence(arguments)
        if name != self.submit_name:
            if not isinstance(arguments, dict):
                return {"error": "Provide tool arguments as an object"}
            offset = arguments.get("offset", 0)
            if type(offset) is not int or offset < 0:
                return {"error": "Provide a nonnegative integer offset"}
            path = arguments.get("path", "raw" if name == "sf_raw_list" else None)
            if not isinstance(path, str) or not path.strip() or "\0" in path:
                return {"error": "Provide a workspace-relative path"}
            try:
                if name == "sf_raw_tool_result":
                    return self._read_tool_result(path, arguments.get("tool_call_id"), offset)
                if name.startswith("sf_wiki_"):
                    return self._read_wiki(path, offset, listing=name == "sf_wiki_list")
                if name == "sf_raw_list" and self.phase != "ingest":
                    if not any(
                        Path(file).is_relative_to(path)
                        for paths in self.archived_paths.values() for file in paths
                    ):
                        raise ValueError("Use a Raw directory with artifacts in the current review")
                return self._read_raw(path, offset, listing=name == "sf_raw_list")
            except (OSError, OverflowError, RuntimeError, ValueError, KeyError, TypeError, IndexError):
                return {"error": "The requested path or offset is unavailable"}
        try:
            if not isinstance(arguments, dict):
                raise ValueError(f"Provide {name} arguments as an object")
            unsupported = arguments.keys() - self.submit_fields
            if unsupported:
                raise ValueError(f"Unsupported {name} fields: {', '.join(sorted(unsupported))}")
            proposal = arguments
            if self.evidence_edits:
                proposal = {**proposal, "evidence_edits": self.evidence_edits.copy()}
            if self.merge_operations:
                proposal = {**proposal, "merge_operations": self.merge_operations.copy()}
            if self.validate is not None:
                self.validate(proposal)
        except ValueError as exc:
            self.validation_error = str(exc)
            return {"accepted": False, "done": False, "error": self.validation_error}
        self.proposal = proposal
        return {"accepted": True, "done": True}

    def _submit_evidence(self, arguments) -> dict:
        draft = copy.copy(self.knowledge)
        draft.pages = self.knowledge.pages.copy()
        draft.evidences = self.knowledge.evidences.copy()
        try:
            paths = stage_evidence_pages(draft, arguments, self.evidence_sources)
        except ValueError as exc:
            return {"accepted": False, "done": False, "error": str(exc)}
        self.knowledge = draft
        self.evidence_edits.append(copy.deepcopy(arguments))
        return {"accepted": True, "done": False, "evidence_paths": paths}

    def _merge_experiences(self, arguments: object) -> dict:
        schema = EXPERIENCE_MERGE_TOOL["inputSchema"]
        if not isinstance(arguments, dict) or set(schema["required"]) - arguments.keys():
            return {"error": "Provide target, sources, content, and keyword"}
        if arguments.keys() - schema["properties"].keys():
            return {"error": "Unsupported sf_experience_merge arguments"}
        updated = wiki_date()
        draft = copy.deepcopy(self.knowledge)
        try:
            affected, removed, _ = merge_experience_pages(draft, arguments, updated)
        except ValueError as exc:
            return {"error": str(exc)}
        changes = _keyword_changes(self.knowledge, draft)
        self.knowledge = draft
        self.merge_operations.append({
            "tool": "sf_experience_merge", "arguments": copy.deepcopy(arguments), "date": updated,
        })
        target = arguments["target"]
        return {
            "target_path": f"wiki/{wiki_page(target)}",
            "retired_paths": [f"wiki/{wiki_page(item['id'])}" for item in affected if item["id"] != target],
            "active_experience_ids": _active_experience_ids(draft),
            "removed_keywords": removed,
            "keyword_references": keyword_references(draft),
            **changes,
        }

    def _raw_path(self, path: str) -> Path:
        relative = Path(path)
        raw = self.workspace / "raw"
        if relative.parts[:1] != ("raw",) or ".." in relative.parts:
            raise ValueError("Expected a path under raw/")
        target = (self.workspace / relative).resolve()
        if not target.is_relative_to(raw):
            raise ValueError("Expected a path under raw/")
        raw_parts = target.relative_to(raw).parts
        if raw_parts and raw_parts[0].startswith(".attempt-"):
            raise ValueError("Archive is still being staged")
        return target

    def _read_archived_artifact(self, name: str, arguments: object) -> dict:
        path = arguments.get("file_path") if isinstance(arguments, dict) else None
        if not isinstance(path, str) or "\0" in path:
            return {"error": "Provide a knowledge-relative archive path in file_path."}
        try:
            target = self._raw_path(path)
            raw_path = Path(path).as_posix()
            if raw_path not in self.archived_paths[name] or target != self.workspace / raw_path:
                raise ValueError("Use an archived file supported by this viewer in the current review.")
            if not target.is_file():
                raise ValueError("The archived file is missing.")
            return ARCHIVED_READ_TOOLS[name].read(target, arguments)
        except (OSError, RuntimeError, ValueError) as exc:
            return {"error": str(exc)}

    def _read_raw(self, path: str, offset: int, *, listing: bool) -> dict:
        target = self._raw_path(path)
        relative = Path(path)
        if listing:
            if relative == Path("raw") and self.phase != "ingest":
                attempts = {
                    Path(file).parts[1]
                    for paths in self.archived_paths.values() for file in paths
                }
                children = [target / attempt for attempt in sorted(attempts)]
            else:
                children = sorted(target.iterdir())
            entries = [
                {
                    "path": item.relative_to(self.workspace).as_posix(),
                    "type": "directory" if item.is_dir() else "file",
                }
                for item in children
                if not item.is_symlink()
                and (relative != Path("raw") or not item.name.startswith(".attempt-"))
            ]
            end = offset + 100
            return {
                "path": relative.as_posix(),
                "entries": entries[offset:end],
                "next_offset": end if end < len(entries) else None,
            }
        if not target.is_file():
            raise ValueError("Expected a file")
        page_size = 12000
        with target.open("rb") as source:
            source.seek(offset)
            data = source.read(page_size + 1)
        more = len(data) > page_size
        decoder = codecs.getincrementaldecoder("utf-8")()
        content = decoder.decode(data[:page_size], final=not more)
        return {
            "path": relative.as_posix(),
            "content": content,
            "next_offset": offset + len(content.encode("utf-8")) if more else None,
        }

    def _read_tool_result(self, path: str, call_id: object, offset: int) -> dict:
        attempt = self._raw_path(path)
        if attempt.parent != self.workspace / "raw" or not isinstance(call_id, str):
            raise ValueError("Provide a raw attempt directory and its tool_call_id")
        acp = trajectory_records(attempt, "acp_trajectory")
        event = next(
            (item for item in acp if item.get("type") == "tool_call"
             and item.get("tool_call_id") == call_id), None
        )
        if event is None:
            return {"error": "Tool call not found in this attempt"}
        llm = trajectory_records(attempt, "llm_trajectory")
        payload = resolve_tool_result(event, llm[0]) if llm else None
        if payload is None:
            return {"error": "This tool call has no recorded result"}
        return {
            "path": path, "tool_call_id": call_id, "tool": event["tool"],
            **self._text_page(json.dumps(payload, ensure_ascii=False), offset),
        }

    def _read_wiki(self, path: str, offset: int, *, listing: bool) -> dict:
        relative = Path(path)
        if relative.parts[:1] != ("wiki",) or ".." in relative.parts:
            raise ValueError("Expected a path under wiki/")
        directories = {"experiences", "evidences"}
        if self.phase != "ingest":
            directories.add("skills")
        elif relative.parts[:2] == ("wiki", "skills"):
            raise ValueError("Skill pages are available during batch maintenance")
        documents = {
            f"wiki/{name}": value
            for name, value in wiki_documents(self.knowledge, include_scope=self.phase != "skill").items()
            if self.phase != "ingest" or not name.startswith("skills/")
        }
        path = relative.as_posix()
        if listing:
            prefix = path + "/"
            entries = {
                prefix + part.partition("/")[0]: "directory" if "/" in part else "file"
                for key in documents
                if key.startswith(prefix)
                for part in (key.removeprefix(prefix),)
            }
            if path == "wiki":
                entries.update({f"wiki/{name}": "directory" for name in directories})
            elif not entries and path not in {f"wiki/{name}" for name in directories}:
                raise ValueError("Unknown Wiki directory")
            end = offset + 100
            return {
                "path": path,
                "entries": [{"path": key, "type": entries[key]} for key in sorted(entries)[offset:end]],
                "next_offset": end if end < len(entries) else None,
            }
        return {"path": path, **self._text_page(documents[path], offset)}

    @staticmethod
    def _text_page(content: str, offset: int) -> dict:
        end = offset + 12000
        return {
            "content": content[offset:end],
            "next_offset": end if end < len(content) else None,
        }


def _archived_review(
    root: Path, sources: Sequence[dict], references: Sequence[dict],
) -> dict[str, set[str]]:
    attempts = {}
    for source in (*sources, *references):
        attempt_id = source.get("id") or source.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id or Path(attempt_id).name != attempt_id:
            continue
        if attempt_id in {".", ".."} or attempt_id.startswith(".attempt-"):
            continue
        if not source.get("task_id"):
            continue
        attempts.setdefault(attempt_id, []).append(source)
    tool_paths = {}
    for name, reader in ARCHIVED_READ_TOOLS.items():
        for attempt_id, records in attempts.items():
            if not any(record.get("execution_kind") == reader.execution_kind for record in records):
                continue
            attempt = root / "raw" / attempt_id
            if not attempt.is_dir() or attempt.resolve() != attempt:
                continue
            task_id = records[0]["task_id"]
            paths = reader.find_paths(attempt, task_id)
            if not paths:
                try:
                    events = trajectory_records(attempt, "acp_trajectory")
                except (OSError, ValueError):
                    continue
                if not any(
                    event.get("type") == "tool_call" and event.get("tool") == name
                    for event in events
                ):
                    continue
            tool_paths.setdefault(name, set()).update(
                path.relative_to(root).as_posix() for path in paths.values()
            )
    return tool_paths


def propose(
    config: Config,
    instruction: str,
    output: Path,
    stop_event: threading.Event,
    *,
    phase: MaintenancePhase,
    context: dict,
    store: KnowledgeStore,
    knowledge: Knowledge,
    validate: Callable[[dict], object] | None = None,
    artifact_sources: Sequence[dict] = (),
) -> dict | None:
    context = {**context, "keywords": knowledge.active_keywords}
    archived_paths = _archived_review(
        store.root, artifact_sources,
        list(knowledge.evidences.values()) if phase != "ingest" else (),
    )
    if phase == "consolidate":
        context["keyword_references"] = keyword_references(knowledge)
    prompt = instruction + "\n" + json.dumps(
        {**context, "phase": phase, "date": wiki_date()}, ensure_ascii=False
    )
    target = output / "proposal.json"
    if target.is_file():
        saved = json.loads(target.read_text())
        if (phase == "skill" and saved is None) or validate is None:
            return saved
        try:
            validate(saved)
        except ValueError as exc:
            prompt = (
                "A previous proposal was rejected. Correct this error when submitting again.\n"
                f"{exc}\n\n{prompt}"
            )
        else:
            return saved
    output.mkdir(parents=True, exist_ok=True)
    trial = 1
    while (output / f"attempt_{trial:03d}").exists():
        trial += 1
    attempt = output / f"attempt_{trial:03d}"
    attempt.mkdir()
    instructions = store.schema("maintainer") if phase == "ingest" else store.dreaming_schema(phase)
    session = MaintenanceSession(
        prompt, instructions, stop_event, store.root, knowledge, validate,
        phase=phase, archived_paths=archived_paths,
        evidence_sources=artifact_sources if phase == "ingest" else (),
    )
    settings = copy.deepcopy(config.maintainer_agent)
    settings.max_total_tool_calls = None
    result = agent(settings).run(session, attempt)
    write_json(attempt / "agent.json", vars(result))
    if stop_event.is_set():
        raise KeyboardInterrupt
    if session.proposal is None:
        if session.validation_error is not None and result.status in {
            "agent_stopped",
            "completed",
            "model_call_limit",
            "tool_call_limit",
        }:
            raise ProposalRejected(session.validation_error)
        if result.status in {"agent_stopped", "completed"} and not result.details.get("error"):
            if phase == "skill":
                write_json(target, None)
                return None
            if phase in {"lint", "consolidate"}:
                raise ProposalRejected("Maintainer exited without an accepted sf_submit.")
        raise RuntimeError(f"Maintainer did not submit a proposal: {result.status}")
    write_json(target, session.proposal)
    return session.proposal


def _source_overview(source: dict) -> dict:
    return {
        key: source[key] for key in ("id", "score", "success")
    } | {"raw_path": f"raw/{source['id']}"}


def update_wiki(
    config: Config,
    store: KnowledgeStore,
    knowledge: Knowledge,
    sources: list[dict],
    output: Path,
    stop_event: threading.Event,
) -> tuple[Knowledge, list[dict], str]:
    def validate(proposal: dict) -> tuple[Knowledge, list[dict], str]:
        return ingest_pages(knowledge, proposal, sources)

    response = propose(
        config,
        "Draft evidence from the supplied Raw directories, then use it to submit experience edits.",
        output,
        stop_event,
        phase="ingest",
        context={
            "new_raw_directories": [f"raw/{source['id']}" for source in sources],
            "sources": [_source_overview(source) for source in sources],
        },
        store=store,
        knowledge=knowledge,
        validate=validate,
        artifact_sources=sources,
    )
    return validate(response)


class BatchIngestion:
    """Ingest a set of attempts together into a private Wiki draft."""

    def __init__(
        self,
        config: Config,
        store: KnowledgeStore,
        base_id: str,
        run_dir: Path,
        manifest: dict,
        output: Path,
        stop_event: threading.Event,
    ):
        self.config = config
        self.store = store
        self.knowledge = store.load(base_id)
        self.run_dir = run_dir
        self.manifest = manifest
        self.output = output
        self.stop_event = stop_event
        self.order = output / "ingestion-order.json"
        self.records = json.loads(self.order.read_text()) if self.order.is_file() else []
        self.seen = {
            attempt_id(manifest, result)
            for row in self.records for result in row["results"]
        }
        self.imported = set(self.knowledge.imported)
        self.has_new_attempts = False
        self.updates: list[dict] = []
        self.source_errors: list[dict] = []
        self.artifact_sources: list[dict] = []
        self.wiki_enabled = config.learning.experience or config.learning.skills
        for row in self.records:
            self._consume(row)

    def add_many(self, results: list[dict]) -> None:
        pending = {}
        for result in results:
            item_id = attempt_id(self.manifest, result)
            if item_id not in self.seen:
                pending.setdefault(item_id, result)
        if not pending:
            return
        row = {
            "results": list(pending.values()),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self.seen.update(pending)
        self.records.append(row)
        write_json(self.order, self.records)
        self._consume(row)

    def _consume(self, row: dict) -> None:
        sources = []
        for result in row["results"]:
            try:
                archived = archive_attempt(
                    self.store.root / "raw", self.run_dir, self.manifest, result
                )
                if archived.name in self.imported:
                    continue
                source = load_attempt(self.run_dir, self.manifest, result, archive=archived)
            except EpisodeCancelled:
                raise
            except Exception as exc:
                self.source_errors.append({
                    "attempt_id": attempt_id(self.manifest, result),
                    "task_id": result["task_id"],
                    "error": f"{type(exc).__name__}: {exc}",
                })
                continue
            self.has_new_attempts = True
            if source is None:
                continue
            sources.append(source)
            key = [source["task_kind"], source["task_id"]]
            if key not in self.knowledge.source_tasks:
                self.knowledge.source_tasks.append(key)
            self.imported.add(source["id"])
        if not sources:
            return
        self.knowledge.imported = sorted(self.imported)
        ids = [source["id"] for source in sources]
        location = self.output / "sources" / (ids[0] if len(ids) == 1 else fingerprint(ids))
        updates, summary = [], ""
        if self.wiki_enabled:
            self.knowledge, updates, summary = update_wiki(
                self.config,
                self.store,
                self.knowledge,
                sources,
                location / "ingest",
                self.stop_event,
            )
        self.updates.extend(updates)
        attempts = [{"attempt_id": item_id, "updates": []} for item_id in ids]
        event = {"at": row["at"], "attempts": attempts, "summary": summary, "skill": None}
        if len(attempts) == 1:
            attempts[0]["updates"] = updates
        else:
            event["wiki_updates"] = updates
        self.knowledge.journal.append(event)


def _active_experience_ids(knowledge: Knowledge) -> list[str]:
    return sorted(key for key, entry in knowledge.entries.items() if entry["status"] == "active")


def _wiki_catalog(knowledge: Knowledge) -> dict:
    return {
        "active_experience_ids": _active_experience_ids(knowledge),
        "active_skill_ids": sorted(knowledge.skills),
        "skill_history": "wiki/skills/skill-history.md",
    }


def _dream_step(
    intake: BatchIngestion,
    knowledge: Knowledge,
    phase: WikiReviewPhase,
    instruction: str,
    *,
    context: dict,
) -> tuple[Knowledge, list[dict], str]:
    def validate(proposal: dict) -> tuple[Knowledge, list[dict], str]:
        if phase == "lint" and proposal.get("merge_operations"):
            raise ValueError("Wiki merges belong to consolidate")
        staged, updates, summary = ingest_pages(knowledge, proposal, [], dreaming=True)
        if phase == "lint":
            for update in updates:
                entry_id = update["id"]
                previous = knowledge.entries.get(entry_id)
                current = staged.entries[entry_id]
                if current["status"] != (previous or {}).get("status", "active"):
                    raise ValueError(f"Changing experience status belongs to consolidate: {entry_id}")
        return staged, updates, summary

    response = propose(
        intake.config,
        instruction,
        intake.output / "dreaming" / phase,
        intake.stop_event,
        phase=phase,
        context={**_wiki_catalog(knowledge), **context},
        store=intake.store,
        knowledge=knowledge,
        validate=validate,
        artifact_sources=intake.artifact_sources,
    )
    return validate(response)


def _dream(intake: BatchIngestion) -> tuple[Knowledge, dict, str]:
    knowledge = copy.copy(intake.knowledge)
    keyword_repairs_before = reconcile_keywords(knowledge)
    orphan_evidence_before = orphan_evidence_paths(knowledge)
    phases: list[tuple[WikiReviewPhase, str, dict]] = []
    if orphan_evidence_before:
        phases.append((
            "lint", "Review orphan evidence and link it to applicable experiences.",
            {"orphan_evidence": orphan_evidence_before},
        ))
    if knowledge.entries or knowledge.evidences or knowledge.skills:
        phases.append(("consolidate", "Review the Wiki draft and merge or generalize experiences.", {}))
    steps, updates, summaries, rejections = {}, [], [], []
    for phase, instruction, context in phases:
        try:
            knowledge, changed, summary = _dream_step(intake, knowledge, phase, instruction, context=context)
        except ProposalRejected as exc:
            reason = str(exc)
            steps[phase] = {"accepted": False, "reason": reason}
            rejections.append(reason)
            summaries.append(f"Dreaming {phase} proposal rejected. {reason}")
        else:
            steps[phase] = {"accepted": True}
            updates.extend(changed)
            summaries.append(summary)

    keyword_repairs_after = reconcile_keywords(knowledge)
    orphan_evidence_after = orphan_evidence_paths(knowledge)
    decision = {
        "accepted": not rejections, "steps": steps, "updates": updates,
        "keyword_repairs_before": keyword_repairs_before,
        "keyword_repairs_after": keyword_repairs_after,
        "orphan_evidence_before": [Path(path).stem for path in orphan_evidence_before],
        "orphan_evidence_after": [Path(path).stem for path in orphan_evidence_after],
    }
    if rejections:
        decision["reason"] = "\n".join(rejections)
    return knowledge, decision, "\n\n".join(summaries)


def _skill_candidate(knowledge: Knowledge, patch: dict) -> dict:
    skill_id = identifier(patch)
    previous = knowledge.skills.get(skill_id)
    steps = patch.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 8:
        raise ValueError("Expected one to eight skill steps")
    steps = [text_field({"step": step}, "step") for step in steps]
    refs = patch.get("experience_ids", [])
    if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
        raise ValueError("experience_ids must be an array of Wiki entry ID strings")
    ref_ids = set(refs)
    unknown = sorted(ref_ids - knowledge.entries.keys())
    if unknown:
        raise ValueError(f"Unknown Wiki experience IDs: {unknown}")
    cited = {entry_id: knowledge.entries[entry_id] for entry_id in sorted(ref_ids)}
    observed = {
        ref["tool"]
        for entry in cited.values()
        if entry["status"] == "active"
        for ref in entry["evidence"]
    }
    if not observed:
        raise ValueError("A Skill must cite at least one active Wiki experience with supporting evidence")
    tools = set(patch["required_tools"])
    unsupported_tools = sorted(tools - observed)
    if unsupported_tools:
        raise ValueError(
            "Skill tools must be supported by the cited active Wiki evidence. "
            f"Unsupported tools in required_tools: {', '.join(unsupported_tools)}"
        )
    return {
        "id": skill_id,
        "version": (previous["version"] if previous else 0) + 1,
        "description": text_field(patch, "description"),
        "applies_when": text_field(patch, "applies_when"),
        "inputs": "" if patch.get("inputs") == "" else text_field(patch, "inputs"),
        **{key: text_field(patch, key) for key in ("verification", "fallback") if patch.get(key)},
        "steps": steps,
        "required_tools": sorted(tools),
        "experience_versions": {entry_id: entry["revision"] for entry_id, entry in cited.items()},
        "source_attempt_ids": sorted({ref["attempt_id"] for entry in cited.values() for ref in entry["evidence"]}),
    }


def _propose_skill(
    config: Config,
    store: KnowledgeStore,
    knowledge: Knowledge,
    output: Path,
    stop_event: threading.Event,
    *,
    artifact_sources: Sequence[dict] = (),
) -> tuple[dict, str, str] | None:
    catalog = _wiki_catalog(knowledge)
    if not (catalog["active_experience_ids"] or catalog["active_skill_ids"]):
        return None

    def validate(proposal: dict) -> tuple[dict, str, str]:
        patch, content, purpose = edit_skill(knowledge, proposal)
        candidate = _skill_candidate(knowledge, patch)
        candidate.update(title=patch["title"], date=patch["date"])
        return candidate, content, purpose

    response = propose(
        config,
        "Review the Wiki index and Skill history, then use relevant evidence to propose a Skill change.",
        output,
        stop_event,
        phase="skill",
        context=catalog,
        store=store,
        knowledge=knowledge,
        validate=validate,
        artifact_sources=artifact_sources,
    )
    return validate(response) if response is not None else None


def _validate_skill(
    config: Config,
    store: KnowledgeStore,
    base: Knowledge,
    candidate: Knowledge,
    output: Path,
) -> dict:
    from sf_framework.runner import run

    validation = config.learning.validation_task_ids
    for task_id in validation:
        if [config.task.kind, task_id] in base.source_tasks:
            raise ValueError(f"Skill validation task is already an acquisition source: {task_id}")
    def evaluate(label: str, knowledge: Knowledge) -> tuple[list[dict], float]:
        trial = copy.deepcopy(config)
        trial.run.root = None
        trial.run.task_ids = validation
        trial.run.output = str(output / label)
        trial.learning.mode = "frozen"
        trial.learning.experience = False
        path = Path(trial.run.output)
        report = run(
            trial,
            resume=(path / "manifest.json").exists(),
            retry_errors=True,
            executor_schema=store.schema("executor"),
            validation_knowledge=knowledge,
        )
        results = {result["task_id"]: result for result in report["results"]}
        rows = []
        for task_id in validation:
            result = results.get(task_id, {})
            usable = (
                result.get("evaluation", {}).get("status") == "completed"
                and result["agent_status"] not in {"error", "failed", "interrupted", "timeout"}
                and not result.get("agent", {}).get("details", {}).get("cleanup_error")
            )
            rows.append({
                "task_id": task_id,
                "score": result["score"] if usable else 0.0,
                "success": usable and result["success"],
                "attempt_directory": result.get("attempt_directory"),
                "score_source": "evaluation" if usable else "zero_for_failure",
            })
        return rows, fmean(row["score"] for row in rows)

    candidate_results, candidate_mean = evaluate("candidate", candidate)
    manifest = json.loads((output / "candidate" / "manifest.json").read_text())
    protocol = fingerprint(
        {
            "task_ids": sorted(validation),
            "config": {
                key: manifest["config"][key] for key in ("task", "execution", "evaluation", "agent")
            },
            "runtime": {
                key: manifest.get(key)
                for key in (
                    "environment", "execution", "evaluation", "max_steps",
                    "plugins_sha256", "agent_settings", "codex_acp_version",
                )
            },
            "executor_schema": manifest["learning"]["schema_hashes"]["executor"],
            "working_memory": config.learning.working_memory,
        }
    )
    previous_best = store.validation_best(protocol)
    initial_baseline = {}
    if previous_best is None:
        baseline_results, previous_best = evaluate("baseline", base)
        initial_baseline = {"baseline_results": baseline_results, "baseline_mean_score": previous_best}
    accepted = candidate_mean >= previous_best
    if not accepted:
        reason = "below the validation best"
    else:
        reason = "matched the validation best" if candidate_mean == previous_best else "new validation best"
    return {
        "accepted": accepted,
        "validation_protocol": protocol,
        "historical_best_mean_score": previous_best,
        "candidate_mean_score": candidate_mean,
        "best_mean_score": candidate_mean if accepted else previous_best,
        "reason": reason,
        "candidate_results": candidate_results,
        **initial_baseline,
    }


def _publish_maintenance(store: KnowledgeStore, output: Path, pending: dict) -> dict:
    decision = pending["decision"]
    base = decision["base_revision"]
    revision = decision["wiki_revision"]
    if revision != base:
        knowledge = Knowledge(**pending["knowledge"])
        if knowledge.id != revision:
            raise ValueError("Pending Wiki content does not match its recorded revision")
        store.publish(base, knowledge, validation=decision.get("skill"))
    write_json(output / "decision.json", decision)
    (output / ".pending-wiki.json").unlink()
    return decision


def _resume_maintenance(store: KnowledgeStore, base_id: str, output: Path) -> dict | None:
    finished = output / "decision.json"
    pending_path = output / ".pending-wiki.json"
    if finished.is_file():
        decision = json.loads(finished.read_text())
        if decision["base_revision"] != base_id:
            raise ValueError("Saved maintenance decision uses a different Wiki revision")
        pending_path.unlink(missing_ok=True)
        return decision
    if pending_path.is_file():
        pending = json.loads(pending_path.read_text())
        if pending["decision"]["base_revision"] != base_id:
            raise ValueError("Pending maintenance uses a different Wiki revision")
        return _publish_maintenance(store, output, pending)
    return None


def ingest_group(
    config: Config,
    store: KnowledgeStore,
    base_id: str,
    run_dir: Path,
    manifest: dict,
    results: list[dict],
    output: Path,
    stop_event: threading.Event,
) -> dict:
    saved = _resume_maintenance(store, base_id, output)
    if saved is not None:
        return saved
    intake = BatchIngestion(config, store, base_id, run_dir, manifest, output, stop_event)
    intake.add_many(results)
    pending = {
        "decision": {
            "base_revision": base_id,
            "wiki_revision": intake.knowledge.id,
            "experience": intake.updates,
            "has_new_attempts": intake.has_new_attempts,
        },
        "knowledge": intake.knowledge.data(),
    }
    if intake.source_errors:
        pending["decision"]["source_errors"] = intake.source_errors
    write_json(output / ".pending-wiki.json", pending)
    return _publish_maintenance(store, output, pending)


def evolve(
    config: Config,
    store: KnowledgeStore,
    base_id: str,
    run_dir: Path,
    manifest: dict,
    results: list[dict],
    output: Path,
    stop_event: threading.Event,
    *,
    ingestions: list[dict] | None = None,
) -> str:
    output.mkdir(parents=True, exist_ok=True)
    saved = _resume_maintenance(store, base_id, output)
    if saved is not None:
        return saved["wiki_revision"]
    intake = BatchIngestion(config, store, base_id, run_dir, manifest, output, stop_event)
    if ingestions is None:
        intake.add_many(results)
        experience = intake.updates
        has_new_attempts = intake.has_new_attempts
    else:
        experience = [update for decision in ingestions for update in decision["experience"]]
        has_new_attempts = any(decision["has_new_attempts"] for decision in ingestions)
    intake.artifact_sources = [
        {
            "id": attempt_id(manifest, result),
            "task_id": result["task_id"],
            "execution_kind": config.execution.kind,
        }
        for result in results
    ]
    knowledge = intake.knowledge
    dream_decision = None
    updates, summary = [], ""
    if has_new_attempts and intake.wiki_enabled and (
        knowledge.entries or knowledge.evidences or knowledge.skills or knowledge.keywords
    ):
        knowledge, dream_decision, summary = _dream(intake)
        updates = dream_decision["updates"]
    skill_decision = None
    if has_new_attempts and config.learning.skills:
        try:
            proposal = _propose_skill(
                config, store, knowledge, output / "skill", stop_event,
                artifact_sources=intake.artifact_sources,
            )
        except ProposalRejected as exc:
            skill_decision = {"accepted": False, "reason": str(exc)}
        else:
            if proposal is not None:
                skill, content, purpose = proposal
                skill_id = skill["id"]
                skill_path = f"skills/{skill_id}/SKILL.md"
                previous = wiki_documents(knowledge).get(skill_path, "")
                candidate = copy.deepcopy(knowledge)
                candidate.skills[skill_id] = skill
                candidate.pages[skill_path] = content
                skill_decision = _validate_skill(
                    config, store, knowledge, candidate, output / "validation",
                )
                skill_decision.update(
                    skill_id=skill_id,
                    version=skill["version"],
                    candidate_wiki_revision=candidate.id,
                    proposal_summary=purpose,
                    action="patch" if previous else "create",
                    experience_versions=skill["experience_versions"],
                    skill_diff="\n".join(unified_diff(
                        previous.splitlines(), content.splitlines(),
                        "published/SKILL.md" if previous else "/dev/null", "candidate/SKILL.md",
                        lineterm="",
                    )),
                )
                if skill_decision["accepted"]:
                    knowledge = candidate
    if dream_decision is not None or skill_decision is not None:
        knowledge.journal.append(
            {
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "phase": "dreaming",
                "attempts": [],
                "wiki_updates": updates,
                "summary": summary,
                "skill": (
                    {
                        key: value
                        for key, value in skill_decision.items()
                        if key not in {"baseline_results", "candidate_results"}
                    }
                    if skill_decision is not None
                    else None
                ),
            }
        )
    pending = {
        "decision": {
            "base_revision": base_id,
            "wiki_revision": knowledge.id,
            "experience": experience,
            "dreaming": dream_decision,
            "skill": skill_decision,
        },
        "knowledge": knowledge.data(),
    }
    if intake.source_errors:
        pending["decision"]["source_errors"] = intake.source_errors
    write_json(output / ".pending-wiki.json", pending)
    return _publish_maintenance(store, output, pending)["wiki_revision"]


def learn_from_run(
    config: Config, run_dir: Path, *, attempt_dirs: list[Path] | None = None
) -> str:
    import fcntl

    if config.run.root is not None:
        config = copy.deepcopy(config)
        config.resolve_run_paths()
    config.validate()
    if config.learning.mode != "evolve":
        raise ValueError("Historical learning requires learning.mode=evolve")
    if not (run_dir / "manifest.json").is_file() and (run_dir / "train" / "manifest.json").is_file():
        run_dir = run_dir / "train"
    manifest = json.loads((run_dir / "manifest.json").read_text())
    archived = manifest["config"]
    if (archived["task"]["kind"], archived["execution"]["kind"]) != (
        config.task.kind,
        config.execution.kind,
    ):
        raise ValueError("Historical run must use the configured task and execution kinds")
    rows = run_attempts(run_dir, manifest, attempt_dirs=attempt_dirs)
    reserved = set(config.learning.validation_task_ids)
    if reserved.intersection(row["task_id"] for row in rows):
        raise ValueError("Validation tasks cannot be imported as acquisition")
    store = KnowledgeStore(config.learning)
    store.initialize()
    base = store.load().id
    key = fingerprint([manifest["fingerprint"], base, config.as_dict(), store.schema_hashes(), rows])
    output = store.root / "imports" / key
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".import.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return evolve(config, store, base, run_dir, manifest, rows, output, threading.Event())
