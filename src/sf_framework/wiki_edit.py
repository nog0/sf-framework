from __future__ import annotations

import copy
import re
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
    matches_scope,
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


def page_data(content: str, kind: str, *, default_keyword: str | None = None) -> tuple[dict, str]:
    match = re.match(r"\A---\r?\n(.*?)^---[^\S\r\n]*\r?\n(.*)\Z", content, re.S | re.M)
    if not match:
        raise ValueError(f"{kind} page needs YAML frontmatter")
    try:
        meta = yaml.safe_load(match[1])
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid {kind} YAML frontmatter") from exc
    if not isinstance(meta, dict) or meta.get("type") != kind:
        raise ValueError(f"Expected frontmatter type: {kind}")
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
        if type(meta.get("success")) is not bool:
            raise ValueError("Experience frontmatter needs boolean success")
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


def lint_wiki(knowledge: Knowledge) -> dict:
    repairs = reconcile_keywords(knowledge)
    pages = wiki_documents(knowledge)
    evidence = {
        path.removeprefix("evidences/").removesuffix(".md")
        for path in pages if path.startswith("evidences/") and PAGE.fullmatch(path)
    }
    linked = set()
    orphan_experiences = []
    experiences_without_support = []
    for path, content in pages.items():
        if not path.startswith("experiences/") or not PAGE.fullmatch(path):
            continue
        fields = sections(content)
        support = set(EVIDENCE_LINK.findall(fields.get("evidence", ""))) & evidence
        counterexamples = set(EVIDENCE_LINK.findall(fields.get("counterexamples", ""))) & evidence
        refs = support | counterexamples
        if not refs:
            orphan_experiences.append(f"wiki/{path}")
        if not support:
            experiences_without_support.append(f"wiki/{path}")
        linked.update(refs)
    return {
        "orphan_evidence": [f"wiki/evidences/{name}.md" for name in sorted(evidence - linked)],
        "orphan_experiences": sorted(orphan_experiences),
        "experiences_without_support": sorted(experiences_without_support),
        "keyword_repairs": repairs,
    }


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


def edit_pages(knowledge: Knowledge, proposal: dict) -> tuple[dict[str, str], str, str]:
    current = wiki_documents(knowledge)
    changed: dict[str, str] = {}
    index = required_text(proposal.get("update_index"), "update_index")
    summary = required_text(proposal.get("append_log"), "append_log").strip()
    _, index_body = page_data(index, "index")
    for key in ("create_patterns", "update_patterns"):
        edits = proposal.get(key, [])
        if not isinstance(edits, list):
            raise ValueError(f"{key} must be an array")
        for edit in edits:
            if not isinstance(edit, dict):
                raise ValueError(f"{key} items must be objects")
            path = required_text(edit.get("path"), "path").removeprefix("wiki/")
            if "/" not in path:
                path = f"experiences/{path}"
            if not PAGE.fullmatch(path) or path == "experiences/index.md":
                raise ValueError(
                    f"Invalid Wiki page path {path!r}. Use experiences/<id>.md or "
                    "evidences/<id>.md with lowercase letters, digits, and hyphens in the ID."
                )
            if path in changed:
                raise ValueError(f"Submit each page once: {path}")
            if key == "create_patterns":
                if path in current:
                    raise ValueError(f"Page already exists: {path}")
                changed[path] = required_text(edit.get("content"), "content")
            else:
                if path not in current:
                    raise ValueError(f"Page does not exist: {path}")
                changed[path] = _patch(current[path], edit.get("edits"))
    items = [m for line in index_body.splitlines() if (m := INDEX_LINK.fullmatch(line))]
    patterns = {path for path in (current | changed) if path.startswith("experiences/")}
    if {item["path"] for item in items} != patterns or len(items) != len(patterns):
        raise ValueError("index.md must contain exactly one single-line link for each experience")
    for item in items:
        path, label = item.groups()
        entry = knowledge.entries.get(path.removeprefix("experiences/").removesuffix(".md"))
        if path in changed:
            metadata, _ = page_data(changed[path], "experience")
            success = metadata["success"]
            status = metadata.get("status", entry["status"] if entry else "active")
        else:
            success = entry.get(
                "success", entry["evidence"][0]["success"] if entry["evidence"] else True
            )
            status = entry["status"]
        index_status, separator, label = label.partition(" — ")
        if not separator or index_status not in {"active", "retired"}:
            raise ValueError(f"Index line must start with active or retired followed by ' — ': {path}")
        if index_status != status:
            raise ValueError(f"Index status does not match experience status ({status}): {path}")
        markers = ("success pattern", "成功") if success else ("failure pattern", "失败")
        if not label.lower().startswith(markers):
            raise ValueError(f"Index label does not match experience success: {path}")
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


def merge_keyword(
    knowledge: Knowledge, arguments: dict, updated: str,
) -> tuple[list[dict], list[str]]:
    target = keyword_text(arguments["target"], "target")
    values = arguments["sources"]
    if not isinstance(values, list) or not values:
        raise ValueError("Provide at least one source keyword in sources")
    sources = [keyword_text(value, "source keyword") for value in values]
    if len(set(sources)) != len(sources):
        raise ValueError("Source keywords must be distinct")
    active_keywords = knowledge.active_keywords
    for keyword in sources:
        if keyword not in active_keywords:
            raise ValueError(f"Unknown topic keyword: {keyword}")
    retired = [keyword for keyword in sources if keyword != target]
    if not retired:
        raise ValueError("Provide at least one source keyword different from the target")
    description = None
    if target not in sources:
        if target.casefold() in {keyword.casefold() for keyword in active_keywords}:
            raise ValueError("Target must be one of the source keywords or a new active keyword")
        if "keyword_description" in arguments:
            description = required_text(arguments["keyword_description"], "keyword_description").strip()

    retired_set = set(retired)
    replacements, pages, updates = {}, {}, []
    for entry_id, entry in sorted(knowledge.entries.items()):
        if entry["status"] != "active" or entry.get("keywords") not in retired_set:
            continue
        path = wiki_page(entry_id)
        metadata, body = page_data(knowledge.pages.get(path) or wiki_entry(entry), "experience")
        metadata.update(keywords=target, updated=updated)
        pages[path] = _markdown(metadata, body)
        replacements[entry_id] = {
            **entry, "keywords": target, "updated": updated, "revision": entry["revision"] + 1,
        }
        updates.append({
            "id": entry_id, "revision": replacements[entry_id]["revision"],
            "operation": "keyword_merge", "status": "accepted",
        })
    knowledge.entries.update(replacements)
    knowledge.pages.update(pages)
    if description is not None:
        knowledge.keywords[target] = description
    reconcile_keywords(knowledge)
    return updates, retired


def _experience_entry(
    name: str, meta: dict, body: str, old: dict | None, records: dict[str, dict],
) -> dict:
    fields = sections(body)
    if "trigger" in fields:
        raise ValueError("Put applicability conditions in Applies when and remove the Trigger section")
    support = EVIDENCE_LINK.findall(fields.get("evidence", ""))
    counter = EVIDENCE_LINK.findall(fields.get("counterexamples", ""))
    if not support or set(support + counter) - records.keys():
        raise ValueError("Experience must link to existing evidence pages in its Evidence section")
    evidence = [records[key] for key in dict.fromkeys(support)]
    origin = old or evidence[0]
    scope = meta.get("scope", "source")
    tools = meta.get("required_tools", [evidence[0]["tool"]])
    if scope not in ("source", "portable"):
        raise ValueError("Experience scope must be source or portable")
    available = {ref["tool"] for ref in evidence}
    if old is not None:
        available.update(old["required_tools"])
    if not isinstance(tools, list) or any(
        not isinstance(tool, str) or tool not in available for tool in tools
    ):
        raise ValueError("required_tools must be tool names supported by the cited evidence")
    if any(not matches_scope({**origin, "scope": scope}, ref) for ref in evidence):
        raise ValueError("Source experience must cite evidence in its execution scope")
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
        **{key: meta[key] for key in ("title", "date", "updated", "success", "keywords")},
        "scope": scope,
        "applies_when": required_text(fields.get("applies when"), "Applies when"),
        "recommendation": required_text(fields.get("strategy"), "Strategy"),
        "exceptions": fields.get("exceptions", ""),
        "required_tools": sorted(set(tools)),
        "evidence": evidence,
        "counterexamples": [records[key] for key in dict.fromkeys(counter)],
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
    meta, body = page_data(content, "experience", default_keyword=keyword)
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
        meta, body = page_data(knowledge.pages.get(path) or wiki_entry(entry), "experience")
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


def ingest_pages(
    knowledge: Knowledge, proposal: dict, sources: list[dict], *, dreaming: bool = False
) -> tuple[Knowledge, list[dict], str]:
    staged = copy.deepcopy(knowledge)
    if dreaming:
        reconcile_keywords(staged)
    merges = proposal.get("merge_operations", [])
    if merges and not dreaming:
        raise ValueError("Wiki merges belong to Dreaming")
    updates, merge_notes = [], []
    merge_targets = set()
    for merge in merges:
        arguments, updated = merge["arguments"], merge["date"]
        if merge["tool"] == "sf_keyword_merge":
            affected, retired = merge_keyword(staged, arguments, updated)
            links = ", ".join(f"[`{item['id']}`]({wiki_page(item['id'])})" for item in affected)
            terms = ", ".join(f"`{term}`" for term in retired)
            note = f"- Merged {terms} into topic keyword `{arguments['target']}`."
            note += f" Updated {links}." if links else ""
        elif merge["tool"] == "sf_experience_merge":
            affected, _, note = merge_experience_pages(staged, arguments, updated)
            merge_targets.add(arguments["target"])
        else:
            raise ValueError(f"Unknown Wiki merge tool: {merge['tool']}")
        updates.extend(affected)
        merge_notes.append(note)
    changed, index, summary = edit_pages(staged, proposal)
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
    records = wiki_evidence_records(staged)
    by_attempt = {source["id"]: source for source in sources}
    for path, content in changed.items():
        if not path.startswith("evidences/"):
            continue
        name = path.removeprefix("evidences/").removesuffix(".md")
        meta, body = page_data(content, "evidence")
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
            raise ValueError(f"Unknown result for this batch: {attempt}/{call}")
        records[name] = staged.evidences[name] = {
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
    for path, content in changed.items():
        if not path.startswith("experiences/"):
            continue
        name = path.removeprefix("experiences/").removesuffix(".md")
        meta, body = page_data(content, "experience")
        old = staged.entries.get(name)
        entry = _experience_entry(name, meta, body, old, records)
        keyword = entry["keywords"]
        can_reconcile = dreaming and entry["status"] == "active"
        archived_topic = entry["status"] == "retired" and keyword in staged.archived_keywords
        if keyword not in staged.keywords and not (can_reconcile or archived_topic):
            raise ValueError(f"Unknown topic keyword: {keyword}. Use add_keywords to add it.")
        scope = entry["scope"]
        if not dreaming and (
            entry["status"] != (old["status"] if old else "active")
            or (old and old.get("scope", "source") != scope)
        ):
            raise ValueError("Experience consolidation belongs to Dreaming")
        if name in merge_targets and old["status"] == "active":
            if entry["status"] != "active":
                raise ValueError("Merge target must stay active")
            _require_retained_evidence(entry, [old])
        staged.entries[name] = entry
        operation = "revise" if old else "add"
        if old and scope == "portable" and old.get("scope", "source") != scope:
            operation = "generalize"
        updates.append(
            {"id": name, "revision": entry["revision"], "operation": operation, "status": "accepted"}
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
    meta, body = page_data(content, "skill")
    fields = sections(body)
    patch = {
        "id": skill_id,
        "operation": "retire" if meta.get("status") == "retired" else "upsert",
        "description": meta.get("description"),
        "experience_ids": meta.get("experience_ids", []),
        "applies_when": fields.get("applies when"),
        "inputs": fields.get("inputs"),
        "required_tools": [
            tool.strip() for tool in fields.get("tools", "").split(",") if tool.strip()
        ],
        "steps": re.findall(r"^\d+\. ([^\n]+)", fields.get("procedure", ""), re.M),
        "verification": fields.get("verification"),
        "fallback": fields.get("fallback"),
        "title": meta["title"],
        "date": meta["date"],
    }
    return patch, content, purpose
