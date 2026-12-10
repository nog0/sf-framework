from __future__ import annotations

import copy
import re
from collections.abc import Sequence
from datetime import date

import yaml

from sf_framework.experience import identifier
from sf_framework.knowledge import (
    ENTRY_ID,
    INDEX_LINK,
    SCOPE_FIELDS,
    Knowledge,
    evidence_id,
    index_with_status,
    wiki_documents,
    wiki_entry,
    wiki_evidence_records,
    wiki_index,
    wiki_index_line,
    wiki_page,
)

PAGE = re.compile(r"(?:experiences|evidences)/[a-z0-9]+(?:-[a-z0-9]+)*\.md")
EVIDENCE_LINK = re.compile(r"\]\(\.\./evidences/([a-z0-9]+(?:-[a-z0-9]+)*)\.md\)")


def required_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Provide nonempty text for {field}")
    return value


def keyword_text(value: object, field: str) -> str:
    text = required_text(value, field)
    if text != text.strip() or text.splitlines() != [text] or any(c in text for c in '"\0'):
        raise ValueError(f"{field} must be a single trimmed topic without double quotes")
    return text


def page_data(
    content: str, kind: str, *, expected_index: str | None = None, default_keyword: str | None = None,
) -> tuple[dict, str]:
    match = re.match(r"\A---\r?\n(.*?)^---[^\S\r\n]*\r?\n(.*)\Z", content, re.S | re.M)
    if not match:
        raise ValueError(f"{kind} page needs YAML frontmatter")
    try:
        meta = yaml.safe_load(match[1])
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid {kind} YAML frontmatter") from exc
    if not isinstance(meta, dict) or meta.get("type") != kind:
        raise ValueError(f"Expected frontmatter type: {kind}")
    index = required_text(meta.get("index"), "index")
    if not ENTRY_ID.fullmatch(index):
        raise ValueError("Use lowercase letters and digits separated by single hyphens in frontmatter index")
    if expected_index is not None and index != expected_index:
        raise ValueError(f"Frontmatter index must match its page ID: {expected_index}")
    required_text(meta.get("title"), "title")
    if kind in {"experience", "evidence"} and "topic" in meta:
        raise ValueError("Use a descriptive title and remove the topic field")
    tags = meta.get("tags")
    tag = {"experience": "experiences", "evidence": "evidences"}.get(kind, kind)
    if not isinstance(tags, list) or "wiki" not in tags or f"wiki/{tag}" not in tags:
        raise ValueError(f"Provide tags [wiki, wiki/{tag}]")
    for key in ("date", "updated") if kind == "experience" else ("date",):
        value = str(meta.get(key))
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"Provide {key} in YYYY-MM-DD format") from exc
        if value != parsed.isoformat():
            raise ValueError(f"Provide {key} in YYYY-MM-DD format")
        meta[key] = value
    if kind == "experience":
        if "success" in meta:
            raise ValueError("Remove the success field from experience frontmatter")
        if "scope" in meta:
            raise ValueError("Remove the scope field from experience frontmatter")
        keyword_text(meta.get("keywords", default_keyword), "keywords")
    return meta, match[2]


def _markdown(meta: dict, body: str) -> str:
    header = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False)
    return f"---\n{header}---\n{body}"


def sections(body: str) -> dict[str, str]:
    headings = list(re.finditer(r"^##\s+([^\n]+)\n", body, re.M))
    return {
        heading[1].strip().lower(): body[heading.end() : end].strip()
        for heading, end in zip(headings, [m.start() for m in headings[1:]] + [len(body)])
    }


def orphan_evidence_paths(knowledge: Knowledge) -> list[str]:
    pages = wiki_documents(knowledge)
    evidence = {
        path.removeprefix("evidences/").removesuffix(".md")
        for path in pages if path.startswith("evidences/") and PAGE.fullmatch(path)
    }
    linked = set()
    for path, content in pages.items():
        if not path.startswith("experiences/") or not PAGE.fullmatch(path):
            continue
        fields = sections(content)
        linked.update(EVIDENCE_LINK.findall(fields.get("evidence", "")))
        linked.update(EVIDENCE_LINK.findall(fields.get("counterexamples", "")))
    return [f"wiki/evidences/{name}.md" for name in sorted(evidence - linked)]


def _patch(content: str, edits: object) -> str:
    if not isinstance(edits, list) or not edits:
        raise ValueError("Provide a nonempty edits array")
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("Each patch must be an object")
        op, text = edit.get("op"), edit.get("content")
        if not isinstance(text, str):
            raise ValueError("Patch content must be a string")
        if op == "append":
            content += text
            continue
        if op not in ("replace", "insert_after"):
            raise ValueError("Patch operation must be append, replace or insert_after")
        target = required_text(edit.get("target"), "target")
        start = content.find(target)
        if start < 0 or content.find(target, start + 1) >= 0:
            raise ValueError("Patch target must match exactly once")
        end = start + len(target)
        content = content[: end if op == "insert_after" else start] + text + content[end:]
    return content


def _page_edits(
    current: dict[str, str], proposal: dict, *, directory: str | None = None,
) -> dict[str, str]:
    changed: dict[str, str] = {}
    suffix = "evidence" if directory == "evidences" else "patterns"
    for action in ("create", "update"):
        key = f"{action}_{suffix}"
        edits = proposal.get(key, [])
        if not isinstance(edits, list):
            raise ValueError(f"{key} must be an array")
        for edit in edits:
            if not isinstance(edit, dict):
                raise ValueError(f"{key} items must be objects")
            path = required_text(edit.get("path"), "path").removeprefix("wiki/")
            if "/" not in path:
                path = f"{directory or 'experiences'}/{path}"
            if not PAGE.fullmatch(path) or path == "experiences/index.md":
                raise ValueError(
                    f"Invalid Wiki page path {path!r}. Use experiences/<id>.md or "
                    "evidences/<id>.md with lowercase letters, digits, and hyphens in the ID."
                )
            if directory is not None and not path.startswith(f"{directory}/"):
                raise ValueError(f"Expected a page under {directory}/: {path}")
            if path in changed:
                raise ValueError(f"Submit each page once: {path}")
            if action == "create":
                if path in current:
                    raise ValueError(f"Page already exists: {path}")
                changed[path] = required_text(edit.get("content"), "content")
            else:
                if path not in current:
                    raise ValueError(f"Page does not exist: {path}")
                changed[path] = _patch(current[path], edit.get("edits"))
    return changed


def edit_pages(
    knowledge: Knowledge, proposal: dict, *, experience_only: bool = False,
) -> tuple[dict[str, str], str, str]:
    current = wiki_documents(knowledge)
    index = required_text(proposal.get("update_index"), "update_index")
    summary = required_text(proposal.get("append_log"), "append_log").strip()
    _, index_body = page_data(index, "index", expected_index="index")
    changed = _page_edits(
        current, proposal, directory="experiences" if experience_only else None,
    )
    items = [m for line in index_body.splitlines() if (m := INDEX_LINK.fullmatch(line))]
    patterns = {path for path in (current | changed) if path.startswith("experiences/")}
    if {item["path"] for item in items} != patterns or len(items) != len(patterns):
        raise ValueError("index.md must contain exactly one single-line link for each experience")
    for item in items:
        path, label = item.groups()
        entry = knowledge.entries.get(path.removeprefix("experiences/").removesuffix(".md"))
        if path in changed:
            metadata, _ = page_data(changed[path], "experience")
            status = metadata.get("status", entry["status"] if entry else "active")
        else:
            status = entry["status"]
        index_status, separator, synopsis = label.partition(" — ")
        if not separator or index_status not in {"active", "retired"}:
            raise ValueError(f"Index line must start with active or retired followed by ' — ': {path}")
        if index_status != status:
            raise ValueError(f"Index status does not match experience status ({status}): {path}")
        if not synopsis.strip() or synopsis.partition(" — ")[0].strip().casefold() in {
            "success pattern", "failure pattern", "成功", "失败",
        }:
            raise ValueError(f"Use applicability and strategy after the index status: {path}")
    return changed, index, summary


def reconcile_keywords(knowledge: Knowledge) -> dict[str, list[str]]:
    active_topics = {}
    retired_topics = set()
    for _, entry in sorted(knowledge.entries.items()):
        keyword = entry.get("keywords")
        if not keyword:
            continue
        if entry["status"] == "active":
            active_topics.setdefault(keyword, entry)
        elif entry["status"] == "retired":
            retired_topics.add(keyword)

    unused = sorted(knowledge.keywords.keys() - active_topics.keys())
    missing = sorted(active_topics.keys() - knowledge.keywords.keys())
    archived = knowledge.archived_keywords.copy()
    for keyword in unused:
        archived.setdefault(keyword, knowledge.keywords[keyword])
    active = {
        keyword: description for keyword, description in knowledge.keywords.items()
        if keyword in active_topics
    }
    for keyword in missing:
        entry = active_topics[keyword]
        description = entry.get("applies_when") or entry.get("title") or keyword
        active[keyword] = archived.get(keyword, " ".join(description.split()))
    for keyword in sorted(retired_topics.intersection(active)):
        archived.setdefault(keyword, active[keyword])
    knowledge.keywords = active
    knowledge.archived_keywords = archived
    return {"archived_unused": unused, "added_missing": missing}


def _experience_entry(
    name: str, meta: dict, body: str, old: dict | None, records: dict[str, dict],
) -> dict:
    fields = sections(body)
    if "trigger" in fields:
        raise ValueError("Put applicability conditions in Applies when and remove the Trigger section")
    support = EVIDENCE_LINK.findall(fields.get("evidence", ""))
    counter = EVIDENCE_LINK.findall(fields.get("counterexamples", ""))
    citations = set(support + counter)
    if not citations or citations - records.keys():
        raise ValueError("Experience must link to existing evidence pages in Evidence or Counterexamples")
    evidence = [records[key] for key in dict.fromkeys(support)]
    counterexamples = [records[key] for key in dict.fromkeys(counter)]
    tool_evidence = evidence or counterexamples
    origin = old or tool_evidence[0]
    tools = meta.get("required_tools", [tool_evidence[0]["tool"]])
    available = {ref["tool"] for ref in tool_evidence}
    if old is not None:
        available.update(old["required_tools"])
    if not isinstance(tools, list) or any(
        not isinstance(tool, str) or tool not in available for tool in tools
    ):
        raise ValueError("required_tools must be tool names supported by the cited evidence")
    status = meta.get("status", old["status"] if old else "active")
    if status not in ("active", "retired"):
        raise ValueError("Experience status must be active or retired")
    if old and "retired" in (status, old["status"]) and meta["keywords"] != old.get("keywords"):
        raise ValueError("Keep the original keyword on retired experiences")
    merged_into = old.get("merged_into") if old else None
    if meta.get("merged_into") != merged_into:
        raise ValueError("Use sf_experience_merge to set merged_into")
    if merged_into is not None and status != "retired":
        raise ValueError("A merged experience must stay retired")
    return {
        "id": name,
        "revision": old["revision"] + 1 if old else 1,
        "status": status,
        **{key: origin.get(key) for key in SCOPE_FIELDS},
        **{key: meta[key] for key in ("title", "date", "updated", "keywords")},
        "applies_when": required_text(fields.get("applies when"), "Applies when"),
        "recommendation": required_text(fields.get("strategy"), "Strategy"),
        "exceptions": fields.get("exceptions", ""),
        "required_tools": sorted(set(tools)),
        "evidence": evidence,
        "counterexamples": counterexamples,
        **({"merged_into": merged_into} if merged_into is not None else {}),
    }


def _require_retained_evidence(entry: dict, sources: list[dict]) -> None:
    for kind in ("evidence", "counterexamples"):
        required = {evidence_id(ref) for source in sources for ref in source.get(kind, [])}
        if required - {evidence_id(ref) for ref in entry[kind]}:
            raise ValueError(f"Merge target must retain all source {kind}")


def merge_experience_pages(
    knowledge: Knowledge, arguments: dict, updated: str,
) -> tuple[list[dict], list[str], str]:
    target = arguments["target"]
    names = arguments["sources"]
    if not isinstance(names, list) or len(names) < 2:
        raise ValueError("Provide at least two source experience IDs")
    for name in [target, *names]:
        if not isinstance(name, str) or not ENTRY_ID.fullmatch(name) or name == "index":
            raise ValueError("Use experience IDs with lowercase letters, digits, and single hyphens")
    if len(set(names)) != len(names):
        raise ValueError("Source experience IDs must be distinct")
    sources = []
    for name in names:
        entry = knowledge.entries.get(name)
        if entry is None or entry["status"] != "active":
            raise ValueError(f"Source must be an active experience: {name}")
        sources.append(entry)
    old = knowledge.entries.get(target)
    if old is not None and target not in names:
        raise ValueError("Target must be one of the source experiences or a new ID")

    keyword = keyword_text(arguments["keyword"], "keyword")
    source_keywords = {entry["keywords"] for entry in sources}
    active_keywords = knowledge.active_keywords
    description = None
    if keyword not in active_keywords:
        if keyword.casefold() in {term.casefold() for term in active_keywords}:
            raise ValueError("Use the exact spelling of an existing topic keyword")
        description = required_text(arguments.get("keyword_description"), "keyword_description").strip()
    elif keyword not in source_keywords:
        raise ValueError("Choose a source experience's keyword or introduce a new topic keyword")

    content = required_text(arguments["content"], "content")
    meta, body = page_data(content, "experience", expected_index=target, default_keyword=keyword)
    if meta.get("keywords") != keyword:
        meta["keywords"] = keyword
        content = _markdown(meta, body)
    merged = _experience_entry(target, meta, body, old, wiki_evidence_records(knowledge))
    if merged["status"] != "active":
        raise ValueError("Merge target must be an active experience")
    _require_retained_evidence(merged, sources)

    target_path = wiki_page(target)
    index = knowledge.pages.get("index.md") or wiki_index(knowledge.entries)
    lines = index.splitlines()
    new_line = wiki_index_line(target, merged)
    for position, line in enumerate(lines):
        match = INDEX_LINK.fullmatch(line)
        if match and match["path"] == target_path:
            lines[position] = new_line
            break
    else:
        lines.append(new_line)
    entries = {target: merged}
    pages = {target_path: content}
    for entry in sources:
        name = entry["id"]
        if name == target:
            continue
        path = wiki_page(name)
        meta, body = page_data(
            knowledge.pages.get(path) or wiki_entry(entry), "experience", expected_index=name,
        )
        metadata = {"status": "retired", "merged_into": target, "updated": updated}
        entries[name] = {**entry, **metadata, "revision": entry["revision"] + 1}
        pages[path] = _markdown(meta | metadata, f"\n[Merged into `{target}`]({target}.md)\n\n{body}")

    pages["index.md"] = index_with_status("\n".join(lines) + "\n", knowledge.entries | entries)
    knowledge.entries.update(entries)
    knowledge.pages.update(pages)
    if description is not None:
        knowledge.keywords[keyword] = description
    reconcile_keywords(knowledge)
    removed = sorted(source_keywords - knowledge.keywords.keys())
    updates = [
        {"id": name, "revision": entry["revision"], "operation": "merge", "status": "accepted"}
        for name, entry in entries.items()
    ]
    links = ", ".join(f"[`{name}`]({wiki_page(name)})" for name in names)
    note = f"- Merged experiences {links} into [`{target}`]({target_path})."
    if description is not None:
        note += f" Added topic keyword `{keyword}`."
    if removed:
        note += " Removed from the active keyword list: " + ", ".join(f"`{term}`" for term in removed) + "."
    return updates, removed, note


def _register_evidence(
    staged: Knowledge, changed: dict[str, str], sources: Sequence[dict],
) -> dict[str, dict]:
    records = wiki_evidence_records(staged)
    by_attempt = {source["id"]: source for source in sources}
    added = {}
    for path, content in changed.items():
        if not path.startswith("evidences/"):
            continue
        name = path.removeprefix("evidences/").removesuffix(".md")
        meta, body = page_data(content, "evidence", expected_index=name)
        attempt = required_text(meta.get("attempt_id"), "attempt_id")
        call = required_text(meta.get("tool_call_id"), "tool_call_id")
        explanation = sections(body)
        required_text(explanation.get("observation"), "Observation")
        required_text(explanation.get("why it matters"), "Why it matters")
        previous = records.get(name)
        if previous and (attempt, call) != (previous["attempt_id"], previous["tool_call_id"]):
            raise ValueError("An existing evidence page must keep its original source")
        source = by_attempt.get(attempt)
        event = source["events"].get(call) if source else None
        trace = (previous or event or {}).get("trajectory_file", "acp_trajectory.jsonl")
        if f"](../../raw/{attempt}/{trace})" not in body and not (
            previous and not previous.get("archived")
        ):
            raise ValueError("Evidence must link to its own raw trajectory file")
        if previous is not None:
            continue
        if event is None:
            raise ValueError(
                f"{path}: Unknown result for this batch: {attempt}/{call}. "
                "Check the exact tool_call_id in the cited attempt's ACP trajectory."
            )
        records[name] = added[name] = {
            **event,
            **{key: source[key] for key in SCOPE_FIELDS},
            "evidence_id": name,
            "success": source["success"],
            "score": source["score"],
            "run_fingerprint": source["run_fingerprint"],
            "attempt_directory": source["attempt_directory"],
            "archived": source["archived"],
            "knowledge_exposed": bool(source["exposure"]),
        }
    staged.evidences.update(added)
    return records


def stage_evidence_pages(
    draft: Knowledge, proposal: object, sources: Sequence[dict],
) -> list[str]:
    if not isinstance(proposal, dict):
        raise ValueError("Provide sf_evidence_submit arguments as an object")
    if proposal.keys() - {"create_evidence", "update_evidence"}:
        raise ValueError("Use create_evidence and update_evidence for evidence drafts")
    changed = _page_edits(wiki_documents(draft), proposal, directory="evidences")
    if not changed:
        raise ValueError("Provide at least one evidence page to create or update")
    _register_evidence(draft, changed, sources)
    draft.pages.update(changed)
    return [f"wiki/{path}" for path in changed]


def ingest_pages(
    knowledge: Knowledge, proposal: dict, sources: list[dict], *, dreaming: bool = False
) -> tuple[Knowledge, list[dict], str]:
    staged = copy.deepcopy(knowledge)
    if dreaming:
        reconcile_keywords(staged)
    evidence_edits = proposal.get("evidence_edits", [])
    if evidence_edits and dreaming:
        raise ValueError("Evidence drafting belongs to ingestion")
    for evidence_edit in evidence_edits:
        stage_evidence_pages(staged, evidence_edit, sources)
    merges = proposal.get("merge_operations", [])
    if merges and not dreaming:
        raise ValueError("Wiki merges belong to Dreaming")
    updates, merge_notes = [], []
    merge_targets = set()
    for merge in merges:
        if merge["tool"] != "sf_experience_merge":
            raise ValueError(f"Unknown Wiki merge tool: {merge['tool']}")
        arguments = merge["arguments"]
        affected, _, note = merge_experience_pages(staged, arguments, merge["date"])
        merge_targets.add(arguments["target"])
        updates.extend(affected)
        merge_notes.append(note)
    changed, index, summary = edit_pages(staged, proposal, experience_only=not dreaming)
    additions = proposal.get("add_keywords", {})
    if not isinstance(additions, dict):
        raise ValueError("add_keywords must map new topic keywords to their descriptions")
    reserved = {keyword.casefold() for keyword in staged.keywords}
    for value, description in additions.items():
        keyword = keyword_text(value, "topic keyword")
        if keyword.casefold() in reserved:
            raise ValueError(f"Active topic keyword already exists: {keyword}")
        reserved.add(keyword.casefold())
        staged.keywords[keyword] = required_text(description, f"description for {keyword}").strip()
    records = _register_evidence(staged, changed, sources)
    for path, content in changed.items():
        if not path.startswith("experiences/"):
            continue
        name = path.removeprefix("experiences/").removesuffix(".md")
        meta, body = page_data(content, "experience", expected_index=name)
        old = staged.entries.get(name)
        entry = _experience_entry(name, meta, body, old, records)
        keyword = entry["keywords"]
        can_reconcile = dreaming and entry["status"] == "active"
        archived_topic = entry["status"] == "retired" and keyword in staged.archived_keywords
        if keyword not in staged.keywords and not (can_reconcile or archived_topic):
            raise ValueError(f"Unknown topic keyword: {keyword}. Use add_keywords to add it.")
        if not dreaming and entry["status"] != (old["status"] if old else "active"):
            raise ValueError("Experience consolidation belongs to Dreaming")
        if name in merge_targets and old["status"] == "active":
            if entry["status"] != "active":
                raise ValueError("Merge target must stay active")
            _require_retained_evidence(entry, [old])
        staged.entries[name] = entry
        updates.append(
            {"id": name, "revision": entry["revision"], "operation": "revise" if old else "add", "status": "accepted"}
        )
    staged.pages.update(changed)
    staged.pages["index.md"] = index
    reconcile_keywords(staged)
    if merge_notes:
        summary = f"{summary}\n\n" + "\n".join(merge_notes)
    return staged, updates, summary


def edit_skill(knowledge: Knowledge, proposal: dict) -> tuple[dict, str, str]:
    action = proposal.get("action")
    if action not in ("create", "patch"):
        raise ValueError("Skill action must be create or patch")
    skill_id = identifier({"id": required_text(proposal.get("skill"), "skill")})
    purpose = required_text(proposal.get("purpose"), "purpose").strip()
    path = f"skills/{skill_id}/SKILL.md"
    current = wiki_documents(knowledge).get(path)
    if action == "create":
        if "edits" in proposal:
            raise ValueError("Use content for create and omit edits")
        if current is not None:
            raise ValueError(f"Skill already exists: {skill_id}. Use patch to edit it.")
        content = required_text(proposal.get("content"), "content")
    else:
        if "content" in proposal:
            raise ValueError("Use edits for patch and omit top-level content")
        if current is None:
            raise ValueError(f"Skill does not exist: {skill_id}. Use create to add it.")
        content = _patch(current, proposal.get("edits"))
    meta, body = page_data(content, "skill", expected_index=skill_id)
    if "status" in meta:
        raise ValueError("Remove status from Skill frontmatter")
    tools = meta.get("required_tools")
    if not isinstance(tools, list) or any(not isinstance(name, str) or not name.strip() for name in tools):
        raise ValueError(
            "Provide required_tools as a list of tool names in Skill frontmatter. "
            "Use required_tools: [] for a procedure with no tool dependency."
        )
    fields = sections(body)
    patch = {
        "id": skill_id,
        "description": meta.get("description"),
        "experience_ids": meta.get("experience_ids", []),
        "applies_when": fields.get("applies when"),
        "inputs": fields.get("inputs"),
        "required_tools": tools,
        "steps": re.findall(r"^\d+\. ([^\n]+)", fields.get("procedure", ""), re.M),
        "verification": fields.get("verification"),
        "fallback": fields.get("fallback"),
        "title": meta["title"],
        "date": meta["date"],
    }
    return patch, content, purpose
