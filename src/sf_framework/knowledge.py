from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock
from time import monotonic

from sf_framework.config import LearningConfig
from sf_framework.core import EpisodeCancelled, fingerprint, write_json
from sf_framework.qmd import (
    MCP_MAX_TYPED_QUERIES,
    QUERY_TIMEOUT,
    QmdMcp,
    QmdTransportError,
    check_cancelled,
    query_arguments,
)

ENTRY_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
INDEX_LINK = re.compile(r"^- \[[^\]\n]+\]\((?P<path>experiences/[^\n()]+\.md)\): (?P<label>\S.*)$")
SCHEMA_DIR = Path(__file__).with_name("schemas")
SCOPE_FIELDS = ("task_kind", "execution_kind")


def wiki_date() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def frontmatter(kind: str, title: str, date: str, **metadata) -> str:
    tags = {"experience": "experiences", "evidence": "evidences"}.get(kind, kind)
    values = {"type": kind, "title": title, "date": date, "tags": ["wiki", f"wiki/{tags}"]}
    values.update(metadata)
    lines = [f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in values.items()]
    return "---\n" + "\n".join(lines) + "\n---\n\n"


def matches_scope(item: dict, context: dict) -> bool:
    if item.get("scope") == "portable":
        return True
    return (
        item["task_kind"] in {"*", context["task_kind"]}
        and item.get("execution_kind") in (None, context.get("execution_kind"))
    )


def skill_markdown(skill: dict) -> str:
    header = frontmatter(
        "skill", skill.get("title", skill["id"]), skill.get("date", wiki_date()),
        name=skill["id"], description=skill["description"],
        experience_ids=list(skill["experience_versions"]),
    )
    sections = [
        ("Applies when", skill["applies_when"]),
        ("Inputs", skill["inputs"]),
        ("Tools", ", ".join(skill["required_tools"])),
        ("Procedure", "\n".join(f"{i}. {step}" for i, step in enumerate(skill["steps"], 1))),
        ("Verification", skill["verification"]),
        ("Fallback", skill["fallback"]),
    ]
    return (
        header
        + "\n\n".join(f"## {name}\n\n{value}" for name, value in sections)
        + "\n"
    )


def experience_markdown(entry: dict) -> str:
    lines = [f"# {entry['title']}"]
    if keyword := entry.get("keywords"):
        lines.append(f"\nKeyword: {keyword}")
    lines.extend([
        f"\nApplies when: {entry['applies_when']}",
        f"\nStrategy: {entry['recommendation']}",
        f"\nExceptions: {entry['exceptions']}",
        f"\nTools: {', '.join(entry['required_tools'])}",
    ])
    return "\n".join(lines) + "\n"


@dataclass
class Knowledge:
    entries: dict[str, dict] = field(default_factory=dict)
    skills: dict[str, dict] = field(default_factory=dict)
    imported: list[str] = field(default_factory=list)
    source_tasks: list[list[str]] = field(default_factory=list)
    journal: list[dict] = field(default_factory=list)
    pages: dict[str, str] = field(default_factory=dict)
    evidences: dict[str, dict] = field(default_factory=dict)
    keywords: dict[str, str] = field(default_factory=dict)
    archived_keywords: dict[str, str] = field(default_factory=dict)

    def data(self) -> dict:
        # Preserve the content IDs of snapshots written before the journal existed.
        return {
            key: value for key, value in vars(self).items()
            if key not in {"journal", "pages", "evidences", "keywords", "archived_keywords"} or value
        }

    @property
    def active_keywords(self) -> dict[str, str]:
        used = {entry.get("keywords") for entry in self.entries.values() if entry["status"] == "active"}
        return {term: description for term, description in self.keywords.items() if term in used}

    @property
    def id(self) -> str:
        return fingerprint(self.data())


def wiki_log(journal: list[dict]) -> str:
    sections = ["# Wiki maintenance log"]
    for batch in journal:
        attempts = batch["attempts"]
        label = "Dreaming" if batch.get("phase") == "dreaming" else f"ingest | {len(attempts)} attempts"
        lines = [f"## [{batch['at'][:10]}] {label}", "", batch["at"]]
        if batch.get("summary"):
            lines.extend(("", batch["summary"], ""))
        for attempt in attempts:
            attempt_id = attempt["attempt_id"]
            lines.append(f"- [Raw attempt `{attempt_id}`](../raw/{attempt_id}/result.json)")
            for update in attempt["updates"]:
                if update["status"] == "accepted":
                    entry_id = update["id"]
                    lines.append(
                        f"  - `{update['operation']}` "
                        f"[`{entry_id}`]({wiki_page(entry_id)}) (revision {update['revision']})"
                    )
                else:
                    lines.append(f"  - Rejected proposal: {' '.join(update['reason'].split())}")
            if not attempt["updates"] and "wiki_updates" not in batch:
                lines.append("  - No Wiki changes.")
        for update in batch.get("wiki_updates", []):
            entry_id = update["id"]
            lines.append(
                f"- `{update['operation']}` [`{entry_id}`]({wiki_page(entry_id)})"
                f" (revision {update['revision']})"
            )
        skill = batch["skill"]
        if skill is not None:
            status = "accepted" if skill["accepted"] else "rejected"
            name = f"`{skill['skill_id']}` version {skill['version']}" if "skill_id" in skill else ""
            reason = " ".join(skill["reason"].split())
            lines.append(f"- Skill {name + ' ' if name else ''}{status}: {reason}")
            if skill.get("proposal_summary"):
                lines.extend(("", skill["proposal_summary"]))
        sections.append("\n".join(lines))
    date = journal[0]["at"][:10] if journal else wiki_date()
    return frontmatter("log", "Wiki maintenance log", date) + "\n\n".join(sections) + "\n"


def wiki_page(entry_id: str) -> str:
    return f"experiences/{entry_id}.md"


def keyword_references(knowledge: Knowledge) -> dict[str, list[str]]:
    references: dict[str, list[str]] = {}
    for entry_id, entry in sorted(knowledge.entries.items()):
        if entry["status"] == "active" and (keyword := entry.get("keywords")) in knowledge.keywords:
            references.setdefault(keyword, []).append(f"wiki/{wiki_page(entry_id)}")
    return references


def evidence_id(ref: dict) -> str:
    return ref.get("evidence_id") or "evidence-" + fingerprint(
        [ref["attempt_id"], ref["tool_call_id"]]
    )[:16]


def wiki_entry(entry: dict) -> str:
    date = entry.get("date", wiki_date())
    success = entry.get("success", entry["evidence"][0]["success"] if entry["evidence"] else True)
    header = frontmatter(
        "experience", entry["title"], date, updated=entry.get("updated", date),
        success=success,
        scope=entry.get("scope", "source"), required_tools=entry["required_tools"],
        status=entry["status"],
        **({"keywords": entry["keywords"]} if "keywords" in entry else {}),
        **({"merged_into": entry["merged_into"]} if entry.get("merged_into") else {}),
    )
    sections = [
        f"# {entry['title']}",
        f"## Applies when\n\n{entry['applies_when']}",
        f"## Strategy\n\n{entry['recommendation']}",
        f"## Exceptions\n\n{entry['exceptions']}",
    ]
    for heading, refs in (
        ("Evidence", entry["evidence"]),
        ("Counterexamples", entry.get("counterexamples", [])),
    ):
        if not refs:
            continue
        lines = []
        for ref in refs:
            attempt_id = ref["attempt_id"]
            call = f"[`{attempt_id}/{ref['tool_call_id']}`](../evidences/{evidence_id(ref)}.md)"
            lines.append(f"- `{ref.get('task_kind', entry['task_kind'])}` {call}")
        sections.append(f"## {heading}\n\n" + "\n".join(lines) + "\n")
    return header + "\n\n".join(sections) + "\n"


def wiki_index_line(entry_id: str, entry: dict) -> str:
    outcome = entry.get("success", entry["evidence"][0]["success"] if entry["evidence"] else True)
    label = "Success pattern" if outcome else "Failure pattern"
    synopsis = " ".join(f"{entry['applies_when']} — {entry['recommendation']}".split())
    title = " ".join(entry["title"].split())
    return f"- [{title}]({wiki_page(entry_id)}): {entry['status']} — {label} — {synopsis}"


def wiki_index(entries: dict[str, dict]) -> str:
    ordered = sorted(entries.items(), key=lambda item: (item[1]["title"].casefold(), item[0]))
    lines = [wiki_index_line(entry_id, entry) for entry_id, entry in ordered]
    return (
        frontmatter("index", "Experience Wiki", wiki_date())
        + "# Experience Wiki\n\n[Maintenance log](logs.md)\n\n" + "\n".join(lines) + "\n"
    )


def index_with_status(index: str, entries: dict[str, dict]) -> str:
    statuses = {wiki_page(entry_id): entry["status"] for entry_id, entry in entries.items()}
    lines = index.splitlines(keepends=True)
    for position, line in enumerate(lines):
        match = INDEX_LINK.fullmatch(line.rstrip("\r\n"))
        if match is None or match["path"] not in statuses:
            continue
        label = match["label"]
        prefix, _, rest = label.partition(" — ")
        if prefix in {"active", "retired"}:
            label = rest
        status = statuses[match["path"]]
        lines[position] = f"{line[:match.start('label')]}{status} — {label}{line[match.end():]}"
    return "".join(lines)


def wiki_evidence_records(knowledge: Knowledge) -> dict[str, dict]:
    records = dict(knowledge.evidences)
    for entry in knowledge.entries.values():
        for ref in entry["evidence"] + entry.get("counterexamples", []):
            records.setdefault(evidence_id(ref), {
                **{key: entry.get(key) for key in SCOPE_FIELDS},
                **ref,
            })
    return records


def evidence_markdown(ref: dict) -> str:
    attempt, call = ref["attempt_id"], ref["tool_call_id"]
    title = f"Archived tool observation {call}"
    trace = ref.get("trajectory_file", "acp_trajectory.jsonl")
    source = (
        f"[Raw trace](../../raw/{attempt}/{trace})"
        if ref.get("archived") else f"`{attempt}/{call}`"
    )
    return (
        frontmatter("evidence", title, wiki_date(), attempt_id=attempt, tool_call_id=call)
        + f"# {title}\n\n## Observation\n\n{ref['observation']}\n\n"
        + f"## Why it matters\n\nCited in existing Wiki experience.\n\n{source}\n"
    )


def wiki_skill_history(journal: list[dict]) -> str:
    sections = ["# Skill history"]
    for batch in journal:
        skill = batch["skill"]
        if skill is None:
            continue
        outcome = "Accepted" if skill["accepted"] else "Rejected"
        name = skill.get("skill_id", "Skill proposal")
        lines = [f"## {batch['at']} · {name} · {outcome}", "", skill["reason"]]
        if "action" in skill:
            lines.append(f"- Proposed `{skill['action']}` as version {skill['version']}.")
        if scope := skill.get("validation_scope"):
            context = ", ".join(f"`{key}={value}`" for key, value in scope.items() if value is not None)
            lines.append(f"- Validation scope {context}.")
        if protocol := skill.get("validation_protocol"):
            lines.append(f"- Validation protocol `{protocol}`.")
            candidate = skill["candidate_mean_score"]
            previous = skill["historical_best_mean_score"]
            lines.append(f"- Candidate mean **{candidate}**, previous best **{previous}**.")
        if refs := skill.get("experience_versions"):
            citations = ", ".join(f"[`{key}`](../{wiki_page(key)}) v{version}" for key, version in refs.items())
            lines.append(f"- Cited experiences {citations}.")
        if purpose := skill.get("proposal_summary"):
            lines.extend(("", purpose))
        if diff := skill.get("skill_diff"):
            lines.extend(("", "```diff", diff, "```"))
        elif "skill_diff" in skill:
            lines.extend(("", "The proposal repeated the published Skill text."))
        sections.append("\n".join(lines))
    return frontmatter("skill-history", "Skill history", wiki_date()) + "\n\n".join(sections) + "\n"


def wiki_documents(knowledge: Knowledge) -> dict[str, str]:
    pages = {
        "logs.md": wiki_log(knowledge.journal),
        "skills/skill-history.md": wiki_skill_history(knowledge.journal),
    }
    for key, entry in knowledge.entries.items():
        if not ENTRY_ID.fullmatch(key):
            raise ValueError(f"Invalid experience ID: {key}")
        pages[wiki_page(key)] = wiki_entry(entry)
    for key, ref in wiki_evidence_records(knowledge).items():
        if not ENTRY_ID.fullmatch(key):
            raise ValueError(f"Invalid evidence ID: {key}")
        pages[f"evidences/{key}.md"] = evidence_markdown(ref)
    for key, skill in knowledge.skills.items():
        if not ENTRY_ID.fullmatch(key):
            raise ValueError(f"Invalid skill ID: {key}")
        pages[f"skills/{key}/SKILL.md"] = skill_markdown(skill)
    pages.update(knowledge.pages)
    index = pages.get("index.md")
    pages["index.md"] = index_with_status(index, knowledge.entries) if index else wiki_index(knowledge.entries)
    pages["keywords.md"] = frontmatter(
        "keywords", "Active experience keywords", wiki_date(),
        terms=dict(sorted(knowledge.active_keywords.items())),
    )
    pages["archived-keywords.md"] = frontmatter(
        "archived-keywords", "Archived experience keywords", wiki_date(),
        terms=dict(sorted(knowledge.archived_keywords.items())),
    )
    return pages


class KnowledgeStore:
    def __init__(self, config: LearningConfig, *, executor_schema: str | None = None):
        self.config = config
        self.root = Path(config.root).resolve()
        self.wiki = self.root / "wiki"
        self._index: TemporaryDirectory | None = None
        self._indexed_revision: str | None = None
        self._indexed_documents: dict[str, str] = {}
        self._qmd_server: QmdMcp | None = None
        self._index_lock = RLock()
        self._schemas: dict[str, str] = {}
        if executor_schema is not None:
            self._schemas["executor"] = executor_schema

    def schema(self, role: str) -> str:
        if role in self._schemas:
            return self._schemas[role]
        path = SCHEMA_DIR / role / "AGENTS.md"
        instructions = path.read_text(encoding="utf-8").strip()
        if not instructions:
            raise ValueError(f"Empty {role} schema: {path}")
        self._schemas[role] = instructions
        return instructions

    def schema_hashes(self) -> dict[str, str]:
        roles = (
            ("executor", "maintainer", "dreaming")
            if self.config.mode == "evolve" else ("executor",)
        )
        return {role: fingerprint(self.schema(role)) for role in roles}

    def _current_state(self) -> dict:
        state = self.wiki / ".state.json"
        if state.is_file():
            return json.loads(state.read_text())
        legacy = self.root / "current.json"
        if not legacy.is_file():
            return {"knowledge": {}}
        previous = json.loads(legacy.read_text())
        snapshot = previous["snapshot"]
        if snapshot == Knowledge().id:
            return {"knowledge": {}, "validation_best": previous.get("validation_best", {})}
        if not re.fullmatch(r"[a-f0-9]{64}", snapshot):
            raise ValueError("Invalid legacy knowledge snapshot ID")
        data = json.loads((self.root / "snapshots" / snapshot / "snapshot.json").read_text())
        if Knowledge(**data).id != snapshot:
            raise ValueError("Legacy knowledge snapshot content changed")
        return {"knowledge": data, "validation_best": previous.get("validation_best", {})}

    def validation_best(self, protocol: str) -> float | None:
        return self._current_state().get("validation_best", {}).get(protocol)

    def load(self, expected: str | None = None) -> Knowledge:
        knowledge = Knowledge(**self._current_state()["knowledge"])
        if expected is not None and knowledge.id != expected:
            raise ValueError("Wiki changed since this run last used it; start a new run")
        return knowledge

    def initialize(self) -> None:
        state = self._current_state()
        if state.get("layout") != 2 or not (self.wiki / "archived-keywords.md").is_file():
            knowledge = Knowledge(**state["knowledge"])
            self.publish(knowledge.id, knowledge)

    def _write_pages(self, knowledge: Knowledge) -> None:
        for directory in ("experiences", "evidences", "skills"):
            (self.wiki / directory).mkdir(parents=True, exist_ok=True)
        for name, content in wiki_documents(knowledge).items():
            page = self.wiki / name
            if not page.resolve().is_relative_to(self.wiki):
                raise ValueError(f"Wiki page escapes the workspace: {name}")
            page.parent.mkdir(parents=True, exist_ok=True)
            temp = page.with_suffix(".md.tmp")
            temp.write_text(content, encoding="utf-8")
            temp.replace(page)

    def publish(
        self, expected: str, knowledge: Knowledge, *, validation: dict | None = None
    ) -> str:
        import fcntl

        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".publish.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self._current_state()
            current, revision = Knowledge(**state["knowledge"]).id, knowledge.id
            if current not in {expected, revision}:
                raise ValueError("Wiki changed during maintenance; start a new run")
            if validation is not None and validation.get("best_mean_score") is not None:
                protocol = validation["validation_protocol"]
                scores = state.setdefault("validation_best", {})
                recorded = scores.get(protocol)
                score = validation["best_mean_score"]
                if validation["accepted"] and current != revision and recorded is not None:
                    if score <= recorded:
                        raise ValueError("Validation best changed during maintenance; start a new run")
                scores[protocol] = score if recorded is None else max(score, recorded)
            self._write_pages(knowledge)
            if state.get("layout") != 2:
                old_pages = [
                    self.wiki / f"{key}.md"
                    for key in knowledge.entries
                    if key not in {"index", "log", "logs"}
                ]
                old_pages.extend((self.wiki / "log.md", self.wiki / "entries" / "log.md"))
                for page in old_pages:
                    if page.is_file():
                        archived = self.root / ".legacy-wiki" / page.relative_to(self.wiki)
                        archived.parent.mkdir(parents=True, exist_ok=True)
                        if not archived.exists():
                            page.replace(archived)
            state["layout"] = 2
            state["knowledge"] = knowledge.data()
            write_json(self.wiki / ".state.json", state)
        return revision

    def _qmd(self, directory: Path, *arguments: str) -> str:
        command = [self.config.qmd_binary, *arguments]
        try:
            return subprocess.run(
                command,
                cwd=directory,
                env={**os.environ, "PWD": str(directory)},
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
            ).stdout
        except FileNotFoundError as exc:
            raise RuntimeError(
                "qmd is required for experience retrieval; install @tobilu/qmd"
            ) from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"qmd {arguments[0]} failed: {exc.stderr.strip()}") from exc

    def prepare_index(self, knowledge: Knowledge) -> None:
        if not self.config.experience:
            return
        with self._index_lock:
            revision = knowledge.id
            if self._indexed_revision == revision:
                return
            documents = {
                entry_id: experience_markdown(entry)
                for entry_id, entry in knowledge.entries.items() if entry["status"] == "active"
            }
            if documents != self._indexed_documents:
                try:
                    self._update_index(documents)
                except BaseException:
                    self.close()
                    raise
                self._indexed_documents = documents
            self._indexed_revision = revision

    def _update_index(self, documents: dict[str, str]) -> None:
        for entry_id in documents:
            if not ENTRY_ID.fullmatch(entry_id) or entry_id == "index":
                raise ValueError(f"Invalid experience ID: {entry_id}")
        initialize = self._index is None
        if initialize:
            self._index = TemporaryDirectory(prefix="sf-wiki-search-")
        directory = Path(self._index.name)
        search = directory / "search"
        search.mkdir(exist_ok=True)
        for entry_id in self._indexed_documents.keys() - documents.keys():
            (search / f"{entry_id}.md").unlink()
        for entry_id, text in documents.items():
            if self._indexed_documents.get(entry_id) != text:
                (search / f"{entry_id}.md").write_text(text, encoding="utf-8")
        if initialize:
            version = self._qmd(directory, "--version").strip()
            self._qmd(directory, "init")
            self._qmd(directory, "collection", "add", str(search), "--name", "experience")
        self._qmd(directory, "update")
        if documents:
            self._qmd(directory, "embed")
        if initialize:
            write_json(
                directory / ".qmd" / "sf-index.json",
                {"qmd_version": version, "mode": "query", "transport": "mcp-stdio"},
            )

    def _search_qmd(self, directory: Path, arguments: dict, stop_event: Event | None) -> list[dict]:
        deadline = monotonic() + QUERY_TIMEOUT
        for retry in (False, True):
            try:
                if self._qmd_server is None:
                    self._qmd_server = QmdMcp(self.config.qmd_binary, directory, deadline, stop_event)
                return self._qmd_server.search(arguments, deadline, stop_event)
            except QmdTransportError:
                self._close_qmd()
                if retry:
                    raise
            except (TimeoutError, EpisodeCancelled, KeyboardInterrupt):
                self._close_qmd()
                raise

    def search(
        self, knowledge: Knowledge, query: str, allowed: set[str], *, stop_event: Event | None = None
    ) -> list[str]:
        if not self.config.experience or not allowed or not query.strip():
            return []
        arguments = query_arguments(query)
        with self._index_lock:
            check_cancelled(stop_event)
            self.prepare_index(knowledge)
            if self._index is None or not self._indexed_documents:
                return []
            directory = Path(self._index.name)
            if len(arguments.get("searches", ())) > MCP_MAX_TYPED_QUERIES:
                # The CLI accepts query documents beyond the MCP schema's line limit.
                output = self._qmd(directory, "query", "-c", "experience", "--json", "--all", "--", query)
                rows = json.loads(output) if output.strip() else []
            else:
                rows = self._search_qmd(directory, arguments, stop_event)
        return list(
            dict.fromkeys(
                Path(row["file"]).stem for row in rows if Path(row["file"]).stem in allowed
            )
        )[:3]

    def retrieval_metadata(self, knowledge: Knowledge) -> dict | None:
        with self._index_lock:
            if not self._indexed_documents or self._indexed_revision != knowledge.id:
                return None
            path = Path(self._index.name) / ".qmd" / "sf-index.json"
            return json.loads(path.read_text())

    def _close_qmd(self) -> None:
        if self._qmd_server is not None:
            server, self._qmd_server = self._qmd_server, None
            server.close()

    def close(self) -> None:
        with self._index_lock:
            self._close_qmd()
            if self._index is not None:
                self._index.cleanup()
                self._index = None
            self._indexed_documents = {}
            self._indexed_revision = None
