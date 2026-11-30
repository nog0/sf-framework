from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from sf_framework.agents.trajectory import resolve_tool_result
from sf_framework.core import fingerprint, write_json
from sf_framework.knowledge import ENTRY_ID, SCOPE_FIELDS, Knowledge, matches_scope


def json_lines(path: Path) -> list[dict]:
    return (
        [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        if (path.is_file())
        else []
    )


def trajectory_records(attempt: Path, name: str) -> list[dict]:
    jsonl = attempt / f"{name}.jsonl"
    if jsonl.is_file():
        return json_lines(jsonl)
    path = attempt / f"{name}.json"
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, list) else [data]


def attempt_id(manifest: dict, result: dict) -> str:
    value = result.get("attempt_id") or fingerprint(
        [manifest["fingerprint"], result["attempt_directory"], result.get("started_at")]
    )
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value):
        raise ValueError(f"Invalid raw attempt ID: {value!r}")
    return value


def run_attempts(
    run: Path, manifest: dict, *, attempt_dirs: list[Path] | None = None
) -> list[dict]:
    if attempt_dirs is not None:
        by_path = {
            _attempt_path(run, manifest, result): result for result in run_attempts(run, manifest)
        }
        selected = dict.fromkeys(path.resolve() for path in attempt_dirs)
        for directory in selected:
            if directory not in by_path:
                raise ValueError(f"Attempt directory does not belong to this run: {directory}")
        return [by_path[directory] for directory in selected]
    location = manifest.get("learning", {}).get("raw_directory")
    if location is None:
        return [
            json.loads(path.read_text())
            for path in sorted(run.glob("episodes/*/attempt_*/result.json"))
        ]
    raw = (run / location).resolve()
    rows = []
    for path in raw.glob("*/result.json"):
        if path.parent.name.startswith(".") or path.parent.is_symlink():
            continue
        row = json.loads(path.read_text())
        if row.get("run_fingerprint") == manifest["fingerprint"]:
            if _attempt_path(run, manifest, row) != path.parent:
                raise ValueError(f"Result does not match its raw attempt directory: {path}")
            rows.append(row)
    return sorted(
        rows,
        key=lambda row: (row["episode_index"], row["started_at"], row["attempt_id"]),
    )


def _attempt_path(run: Path, manifest: dict, result: dict) -> Path:
    location = manifest.get("learning", {}).get("raw_directory")
    if location is not None:
        item_id = attempt_id(manifest, result)
        raw = (run / location).resolve()
        path = (raw / item_id).resolve()
        if (
            result.get("run_fingerprint") != manifest["fingerprint"]
            or result["attempt_directory"] != f"raw/{item_id}"
            or path.parent != raw
        ):
            raise ValueError(f"Invalid raw result for this run: {item_id}")
        return path
    path = (run / result["attempt_directory"]).resolve()
    if not path.is_relative_to(run.resolve()):
        raise ValueError("Attempt path is outside its run")
    return path


def archive_attempt(raw: Path, run: Path, manifest: dict, result: dict) -> Path:
    source = _attempt_path(run, manifest, result)
    target = raw / attempt_id(manifest, result)
    reference = {
        "run_fingerprint": manifest["fingerprint"],
        "attempt_directory": result["attempt_directory"],
    }
    if not target.exists():
        raw.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".attempt-", dir=raw) as temporary:
            stage = Path(temporary) / "attempt"
            stage.mkdir()
            for name in (
                "acp_trajectory.jsonl",
                "acp_trajectory.json",
                "llm_trajectory.jsonl",
                "llm_trajectory.json",
                "learning_events.jsonl",
                "working_memory.json",
            ):
                path = source / name
                if path.is_file():
                    shutil.copyfile(path, stage / name)
            if not (source / "result.json").is_file():
                raise ValueError(f"Raw source has no result.json: {source}")
            archived = json.loads((source / "result.json").read_text())
            archived.update(reference, attempt_id=target.name)
            write_json(stage / "result.json", archived)
            try:
                stage.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
    saved = json.loads((target / "result.json").read_text(encoding="utf-8"))
    if "run_fingerprint" not in saved and (target / "reference.json").is_file():
        saved = json.loads((target / "reference.json").read_text(encoding="utf-8"))
    if any(saved[key] != reference[key] for key in ("run_fingerprint", "attempt_directory")):
        raise ValueError(f"Raw attempt ID already belongs to another source: {target.name}")
    return target


def load_attempt(
    run: Path, manifest: dict, result: dict, *, archive: Path | None = None
) -> dict | None:
    if (
        result.get("evaluation", {}).get("status") != "completed"
        or result.get("agent_status") in {"error", "failed", "interrupted", "timeout"}
        or result.get("agent", {}).get("details", {}).get("cleanup_error")
    ):
        return None
    attempt = archive if archive is not None else _attempt_path(run, manifest, result)
    task = manifest["config"]["task"]
    source_id = attempt_id(manifest, result)
    acp = trajectory_records(attempt, "acp_trajectory")
    llm = trajectory_records(attempt, "llm_trajectory")
    learning = json_lines(attempt / "learning_events.jsonl")
    learning_call_ids = {event["tool_call_id"] for event in learning}
    events = {}
    for event in acp:
        if (
            event.get("type") != "tool_call"
            or event.get("tool_call_id") in learning_call_ids
            or event.get("tool", "").startswith(("sf_memory_", "sf_experience_", "sf_skill_"))
        ):
            continue
        try:
            payload = resolve_tool_result(event, llm[0]) if llm else None
        except (ValueError, TypeError, KeyError, IndexError):
            payload = None
        if payload is None:
            continue
        call_id = event["tool_call_id"]
        events[call_id] = {
            "attempt_id": source_id,
            "tool_call_id": call_id,
            "task_id": result["task_id"],
            "tool": event["tool"],
            "trajectory_file": "acp_trajectory.jsonl" if (attempt / "acp_trajectory.jsonl").is_file()
            else "acp_trajectory.json",
            "arguments": str(event.get("arguments"))[:500],
            "observation": json.dumps(payload, ensure_ascii=False)[:1200],
        }
    if not events:
        return None
    exposure = []
    for event in learning:
        payload = event.get("result", {})
        for item in payload.get("entries", []):
            exposure.append({"kind": "experience", "id": item["id"], "version": item["revision"]})
        if "entry" in payload:
            entry = payload["entry"]
            exposure.append({"kind": "experience", "id": entry["id"], "version": entry["revision"]})
        if "skill_id" in payload:
            exposure.append(
                {"kind": "skill", "id": payload["skill_id"], "version": payload["version"]}
            )
    return {
        "id": source_id,
        "task_id": result["task_id"],
        "task_kind": task["kind"],
        "execution_kind": manifest["config"]["execution"]["kind"],
        "task": next(
            (event["text"][:1800] for event in acp if event["type"] == "user_message"), ""
        ),
        "score": result["score"],
        "success": result["success"],
        "events": events,
        "exposure": exposure,
        "run_fingerprint": manifest["fingerprint"],
        "attempt_directory": result["attempt_directory"],
        "archived": archive is not None,
    }


def text_field(candidate: dict, key: str, limit: int = 450) -> str:
    value = candidate.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Expected non-empty {key} with at most {limit} characters")
    return value.strip()


def identifier(candidate: dict) -> str:
    item_id = text_field(candidate, "id", 64)
    if not ENTRY_ID.fullmatch(item_id) or item_id == "index":
        raise ValueError(f"Invalid knowledge item ID: {item_id}")
    return item_id


def merge_experiences(knowledge: Knowledge, source: dict, suggestions: list[dict]) -> list[dict]:
    decisions = []
    changed = set()
    for candidate in suggestions:
        try:
            entry_id = identifier(candidate)
            if entry_id in changed:
                raise ValueError("An attempt can contribute only once per experience")
            decisions.append(_merge_experience(knowledge, source, candidate, entry_id))
            changed.add(entry_id)
        except (ValueError, TypeError, AttributeError) as exc:
            decisions.append({"status": "rejected", "reason": str(exc)})
    return decisions


def _merge_experience(knowledge: Knowledge, source: dict, candidate: dict, entry_id: str) -> dict:
    operation = candidate.get("operation")
    editable_fields = ("title", "applies_when", "recommendation", "exceptions")
    call_id = text_field(candidate, "tool_call_id", 200)
    if call_id not in source["events"]:
        raise ValueError("Experience must cite a visible tool result from this attempt")
    old = knowledge.entries.get(entry_id)
    reference = {
        **source["events"][call_id],
        "task_kind": source["task_kind"],
        "success": source["success"],
        "score": source["score"],
        "run_fingerprint": source["run_fingerprint"],
        "attempt_directory": source["attempt_directory"],
    }
    if source.get("archived"):
        reference["archived"] = True
    if operation == "add" and old is None:
        if entry_id == "log":
            raise ValueError("Experience ID log is reserved for the Wiki maintenance log")
        scope = candidate.get("scope", "source")
        if scope not in ("source", "portable"):
            raise ValueError("Experience scope must be source or portable")
        tools = [reference["tool"]]
        if scope == "portable":
            tools = candidate.get("required_tools")
            observed = {event["tool"] for event in source["events"].values()}
            if not isinstance(tools, list) or any(
                not isinstance(tool, str) or tool not in observed for tool in tools
            ):
                raise ValueError("Portable experience needs a list of observed required tools")
        reference["knowledge_exposed"] = bool(source["exposure"])
        entry = {
            "id": entry_id,
            "revision": 1,
            "status": "active",
            "scope": scope,
            **{key: source[key] for key in SCOPE_FIELDS},
            **{
                key: text_field(candidate, key)
                for key in editable_fields
            },
            "required_tools": sorted(set(tools)),
            "evidence": [reference],
            "counterexamples": [],
        }
    elif old and operation in {"support", "counterexample", "narrow", "retire", "revise"}:
        if not matches_scope(old, source):
            raise ValueError("Evidence belongs to a different execution scope")
        if old.get("scope") == "portable" and not set(old["required_tools"]).issubset(
            event["tool"] for event in source["events"].values()
        ):
            raise ValueError("Evidence does not exercise the portable experience's required tools")
        exposed = any(
            item["id"] == entry_id
            if item["kind"] == "experience"
            else item["id"] in knowledge.skills
            and entry_id in knowledge.skills[item["id"]]["experience_versions"]
            for item in source["exposure"]
        )
        reference["knowledge_exposed"] = exposed
        if old["status"] != "active" and operation in {"narrow", "retire", "revise"}:
            raise ValueError("Only active experience can be narrowed, retired or revised")
        entry = {**old, "revision": old["revision"] + 1}
        key = "evidence" if operation in {"support", "revise"} else "counterexamples"
        entry[key] = [*old[key], reference]
        if operation == "revise":
            changes = {key: text_field(candidate, key) for key in editable_fields if key in candidate}
            if not changes:
                raise ValueError("A revision must include at least one editable field")
            entry.update(changes)
        elif operation == "narrow":
            entry["exceptions"] = (old["exceptions"] + "\n" + text_field(candidate, "exception"))[
                -900:
            ]
        elif operation == "retire":
            entry["status"] = "retired"
    else:
        raise ValueError("Unknown experience operation or ID conflicts with an existing entry")
    knowledge.entries[entry_id] = entry
    return {
        "id": entry_id,
        "revision": entry["revision"],
        "operation": operation,
        "status": "accepted",
    }
