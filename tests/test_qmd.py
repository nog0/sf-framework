import json
import shlex
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from sf_framework.config import LearningConfig
from sf_framework.knowledge import Knowledge, KnowledgeStore
from sf_framework.qmd import QmdQueryError, query_arguments


def test_qmd_query_arguments_preserve_typed_searches_and_plain_queries():
    args = query_arguments('intent: object placement\nlex: "object search"\nVec: find an item')
    assert args == {
        "collections": ["experience"],
        "limit": 500,
        "minScore": 0,
        "rerank": True,
        "intent": "object placement",
        "searches": [
            {"type": "lex", "query": '"object search"'},
            {"type": "vec", "query": "find an item"},
        ],
    }
    assert query_arguments("find an item")["query"] == "find an item"
    with pytest.raises(QmdQueryError, match="prefix"):
        query_arguments("vec: find an item\nfoo")


def test_qmd_reuses_the_process_and_updates_the_same_index(tmp_path, monkeypatch):
    requests = tmp_path / "requests.jsonl"
    executable = tmp_path / "qmd"
    script = tmp_path / "server.py"
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "assert sys.argv[1:] == ['mcp']\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        f"    with open({str(requests)!r}, 'a') as log:\n"
        "        print(json.dumps([os.getpid(), request]), file=log)\n"
        "    if 'id' not in request:\n"
        "        continue\n"
        "    result = {'protocolVersion': '2025-11-25'}\n"
        "    if request['method'] == 'tools/call':\n"
        "        files = sorted(Path('search').glob('*.md'))\n"
        "        result = {'structuredContent': {'results': [{'file': str(path)} for path in files]}}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )
    executable.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n',
        encoding="utf-8",
    )
    executable.chmod(0o755)
    commands = []

    def qmd(_, directory, *arguments):
        commands.append((directory, arguments[0]))
        if arguments[0] == "query":
            return '[{"file": "qmd://experience/inspect-room.md"}]'
        return "qmd 2.8.3"

    monkeypatch.setattr(KnowledgeStore, "_qmd", qmd)
    config = LearningConfig(mode="evolve", root=str(tmp_path), qmd_binary=str(executable))
    entry = {
        "status": "active",
        "title": "Find an object",
        "applies_when": "The object is missing",
        "recommendation": "Check the room",
        "exceptions": "",
        "required_tools": [],
        "keywords": "object search",
    }
    initial = Knowledge(entries={"find-object": entry, "find-lamp": entry})
    revision = replace(initial, journal=[{"summary": "Updated the log."}])
    keyword_query = 'lex: "object search"\nvec: find an item'
    with closing(KnowledgeStore(config)) as store:
        assert store.search(initial, keyword_query, {"find-object"}) == ["find-object"]
        process = store._qmd_server._process
        directory = Path(store._index.name)
        assert store.search(revision, "vec: find an item", {"find-lamp"}) == ["find-lamp"]
        assert [command for _, command in commands] == ["--version", "init", "collection", "update", "embed"]
        assert store.retrieval_metadata(initial) is None
        assert store.retrieval_metadata(revision)["transport"] == "mcp-stdio"

        next_wiki = Knowledge(entries={
            "find-object": {**entry, "status": "retired"},
            "inspect-room": {**entry, "recommendation": "Inspect visited and unvisited locations"},
        })
        with ThreadPoolExecutor(2) as pool:
            futures = [
                pool.submit(store.search, next_wiki, query, {"find-object", "inspect-room"})
                for query in (keyword_query, "vec: inspect a room")
            ]
            assert [future.result() for future in futures] == [["inspect-room"], ["inspect-room"]]
        assert store._qmd_server._process is process
        assert [command for _, command in commands[-2:]] == ["update", "embed"]
        assert {location for location, _ in commands} == {directory}
        assert {path.stem for path in (directory / "search").glob("*.md")} == {"inspect-room"}

        long_query = "\n".join(f"vec: search variant {number}" for number in range(11))
        assert store.search(next_wiki, long_query, {"inspect-room"}) == ["inspect-room"]
        assert commands[-1] == (directory, "query")
        assert store._qmd_server._process is process

        process.kill()
        process.wait()
        assert store.search(next_wiki, keyword_query, {"inspect-room"}) == ["inspect-room"]
        replacement = store._qmd_server._process
        assert replacement is not process

    messages = [json.loads(line) for line in requests.read_text().splitlines()]
    assert [pid for pid, request in messages if request["method"] == "initialize"] == [
        process.pid, replacement.pid,
    ]
    assert len([request for _, request in messages if request["method"] == "tools/call"]) == 5
    assert replacement.poll() is not None
    assert not directory.exists()
