import json
import sys
import threading
import time

import pytest
import zstandard
from test_core import CounterEnv

from sf_framework.agents.codex import CodexAgent, command_for
from sf_framework.agents.codex_trace import FRAME, CodexTrace
from sf_framework.agents.trajectory import AgentTrajectory, resolve_tool_result
from sf_framework.config import AgentConfig, LearningConfig
from sf_framework.core import EpisodeSession
from sf_framework.evolution import MaintenanceSession
from sf_framework.execution import WorkspaceToolSession
from sf_framework.knowledge import Knowledge, KnowledgeStore, skill_markdown
from sf_framework.learning_session import LearningSession
from sf_framework.tasks.alfworld import ALFWorldEnvironment
from sf_framework.tasks.spreadsheetbench2 import SpreadsheetBench2Session

# Minimal ACP peer used by the driver tests. Callbacks use IDs distinct from
# the client request so the tests exercise bidirectional RPC during a prompt.
ACP_PEER = r"""
import json, os, sys

def send(message):
    print(json.dumps({'jsonrpc': '2.0', **message}), flush=True)

def reply(rid, result):
    send({'id': rid, 'result': result})

def initialize(rid):
    reply(rid, {'protocolVersion': 1, 'agentInfo': {'version': '2.12.1'},
                'agentCapabilities': {'mcpCapabilities': {'acp': True}}})

def new_session(rid, model):
    settings = json.loads(os.environ['CODEX_CONFIG'])
    reply(rid, {'sessionId': 'test-session', 'configOptions': [
        {'id': 'model', 'currentValue': settings.get('model', model)},
        {'id': 'mode', 'currentValue': os.environ['INITIAL_AGENT_MODE']},
        {'id': 'reasoning_effort', 'currentValue': settings.get('model_reasoning_effort')},
    ]})

def mcp(rid, method, **kwargs):
    send({'id': f'mcp-{rid}', 'method': 'mcp/message',
          'params': {'serverId': 'sf', 'requestId': rid, 'method': method, 'params': kwargs}})

def tool(rid, name, **kwargs):
    mcp(rid, 'tools/call', name=name, arguments=kwargs)

def payload(response):
    result = response['result']['result']
    assert result['resultType'] == 'complete'
    assert result['structuredContent'] == json.loads(result['content'][0]['text'])
    return result['structuredContent']
"""


def fake_codex(tmp_path, *, experience=False, skill=False):
    script = tmp_path / "fake-codex-acp"
    script.write_text(
        f"#!{sys.executable}\nEXPERIENCE = {experience!r}\nSKILL = {skill!r}\n"
        + ACP_PEER
        + r"""
from pathlib import Path

if '--version' in sys.argv:
    print('@agentclientprotocol/codex-acp 2.12.1')
    raise SystemExit

for line in sys.stdin:
    d = json.loads(line)
    assert d['jsonrpc'] == '2.0'
    method, rid = d.get('method'), d.get('id')
    if method == 'initialize':
        assert d['params']['protocolVersion'] == 1
        initialize(rid)
    elif method == 'session/new':
        expected = {'sf_step'}
        if EXPERIENCE:
            expected.update(('sf_experience_search', 'sf_experience_read'))
        if SKILL:
            expected.add('sf_skill_read')
            root = Path.cwd() / '.agents' / 'skills'
            catalog = {p.parent.name: p.read_text() for p in root.glob('*/SKILL.md')}
            assert set(catalog) == {'finish-counter', 'elsewhere'}
            assert catalog['finish-counter'].startswith('---\nname: finish-counter\n')
            assert catalog['elsewhere'].startswith('---\nname: elsewhere\n')
            assert 'Read this exact published procedure.' in catalog['finish-counter']
        params = d['params']
        if not params['mcpServers']:
            new_session(rid, 'native-test')
            continue
        assert params['mcpServers'] == [{'type': 'acp', 'name': 'sf', 'serverId': 'sf'}]
        assert params['systemPrompt']['mode'] == 'append'
        instructions = params['systemPrompt']['content'][0]['text']
        assert 'sf_skill_search' not in instructions and 'finish-counter' not in instructions
        startup = rid
        mcp('discover', 'server/discover')
    elif rid == 'mcp-discover':
        assert d['result']['result']['resultType'] == 'complete'
        mcp('list', 'tools/list')
    elif rid == 'mcp-list':
        assert {t['name'] for t in d['result']['result']['tools']} == expected
        new_session(startup, 'native-test')
    elif method == 'session/prompt':
        assert 'Continue until done is true.' in instructions
        assert 'from the latest sf_step result to choose the next action' in instructions
        assert 'sf_observe' not in instructions
        assert json.loads(d['params']['prompt'][0]['text']) == {
            'observation': 'A public room', 'available_actions': ['finish', 'wait']}
        prompt_id = rid
        send({'method': 'session/update', 'params': {'sessionId': 'test-session', 'update': {
            'sessionUpdate': 'tool_call', 'toolCallId': 'registered',
            'rawInput': {'server': 'sf', 'tool': 'sf_step', 'arguments': {'action': 'finish'}},
        }}})
        for tool_id, is_mcp in (('outside', True), ('registered', False), ('registered', True)):
            send({'id': 'approval', 'method': 'session/request_permission', 'params': {
                'sessionId': 'test-session', 'toolCall': {'toolCallId': tool_id},
                '_meta': {'is_mcp_tool_approval': is_mcp},
                'options': [{'optionId': 'once', 'kind': 'allow_once'}],
            }})
            outcome = json.loads(sys.stdin.readline())['result']['outcome']
            expected = (
                {'outcome': 'selected', 'optionId': 'once'} if tool_id == 'registered' and is_mcp
                else {'outcome': 'cancelled'}
            )
            assert outcome == expected
        if EXPERIENCE:
            assert instructions.startswith('Learning workflow')
            tool('1', 'sf_experience_search', query='Finish the task')
        elif SKILL:
            tool('1', 'sf_skill_read', skill_id='finish-counter')
        else:
            tool('1', 'sf_step', action='finish')
    elif rid == 'mcp-1' and (EXPERIENCE or SKILL):
        data = payload(d)
        if EXPERIENCE:
            assert data['entries'] == []
        else:
            assert data['path'] == 'wiki/skills/finish-counter/SKILL.md'
            assert 'Read this exact published procedure.' in data['content']
        tool('2', 'sf_step', action='finish')
    elif rid in ('mcp-1', 'mcp-2'):
        assert payload(d) == {'observation': 'Done', 'done': True}
    elif method == 'session/cancel':
        assert rid is None
        assert d['params']['sessionId'] == 'test-session'
        reply(prompt_id, {'stopReason': 'cancelled', 'usage': {'totalTokens': 12}})
"""
    )
    script.chmod(0o755)
    return str(script)


@pytest.mark.parametrize("phase", ["ingest", "lint", "consolidate", "skill"])
def test_maintenance_codex_starts_in_the_run_knowledge_directory(tmp_path, monkeypatch, phase):
    knowledge = tmp_path / "run" / "knowledge"
    knowledge.mkdir(parents=True)
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    script = tmp_path / "maintenance-codex-acp"
    script.write_text(
        f"#!{sys.executable}\nKNOWLEDGE = {str(knowledge)!r}\n"
        + ACP_PEER
        + r"""
if '--version' in sys.argv:
    print('@agentclientprotocol/codex-acp 2.12.1')
    raise SystemExit

for line in sys.stdin:
    d = json.loads(line)
    method, rid = d.get('method'), d.get('id')
    if method == 'initialize':
        initialize(rid)
    elif method == 'session/new':
        if d['params']['mcpServers']:
            assert os.getcwd() == d['params']['cwd'] == KNOWLEDGE
            assert os.environ['INITIAL_AGENT_MODE'] == 'read-only'
        new_session(rid, 'native-test')
    elif method == 'session/prompt':
        reply(rid, {'stopReason': 'end_turn'})
"""
    )
    script.chmod(0o755)
    session = MaintenanceSession(
        "Review this batch.", "Inspect the Wiki.", threading.Event(), knowledge, Knowledge(),
        phase=phase,
    )
    output = tmp_path / "attempt"
    output.mkdir()
    result = CodexAgent(AgentConfig(
        codex_acp_binary=str(script), auth="chatgpt", timeout_seconds=10,
    )).run(session, output)
    assert result.status == "agent_stopped", result.details


@pytest.mark.parametrize("experience,skill", [(False, False), (True, False), (False, True)])
def test_native_agent_process_tool_round_trip(tmp_path, monkeypatch, experience, skill):
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    config = AgentConfig(
        codex_acp_binary=fake_codex(tmp_path, experience=experience, skill=skill),
        auth="chatgpt",
        timeout_seconds=10,
    )
    output = tmp_path / "episode"
    session = EpisodeSession(CounterEnv(), "one", 2, output)
    if experience or skill:
        learning = LearningConfig(mode="frozen", experience=experience, skills=skill)
        knowledge = Knowledge()
        scope = {"task_kind": "counter", "execution_kind": "step"}
        if skill:
            published = {
                **scope, "id": "finish-counter", "description": "Finish a ready counter.",
                "version": 1, "required_tools": ["sf_step"],
                "experience_versions": {}, "applies_when": "The counter is ready.",
                "inputs": "A ready counter.", "steps": ["Send finish."],
                "verification": "Check completion.", "fallback": "Inspect the counter.",
            }
            knowledge.skills = {
                "finish-counter": published,
                "elsewhere": {**published, "id": "elsewhere", "task_kind": "other", "execution_kind": "workspace"},
                "needs-file-tools": {**published, "required_tools": ["sf_exec"]},
            }
            content = skill_markdown(published).replace('name: "finish-counter"\n', "")
            knowledge.pages["skills/finish-counter/SKILL.md"] = (
                content + "\nRead this exact published procedure.\n"
            )
        session = LearningSession(
            session, learning, KnowledgeStore(learning), knowledge, output
        )
    result = CodexAgent(config).run(session, output)
    assert session.success and result.model == "native-test"
    assert result.status == "completed" and result.usage["total"]["totalTokens"] == 12
    compact = json.loads((output / "llm_trajectory.jsonl").read_text())
    assert compact["messages"] is None
    assert compact["final_response"] is None
    assert compact["calls"] == []
    ids = ["1", "2"] if experience or skill else ["1"]
    assert [row["tool_call_id"] for row in compact["tool_results"]] == ids
    assert compact["tool_results"][-1] == {
        "tool_call_id": ids[-1],
        "llm_call_index": None,
        "model_visible_call_id": None,
        "tool": "sf_step",
        "result": session.public_state(),
    }
    rows = [json.loads(line) for line in (output / "acp_trajectory.jsonl").read_text().splitlines()]
    tools = [row for row in rows if row["type"] == "tool_call"]
    assert [tool["tool_call_id"] for tool in tools] == ids
    assert all(tool["kind"] == "execute" for tool in tools)
    assert all(tool["reasoning_since_previous_tool"] is None for tool in tools)
    assert "content" not in tools[-1]
    assert json.loads(tools[-1]["tool_result_preview"]) == session.public_state()
    assert tools[-1]["result_ref"] == {"source": "tool_results", "tool_call_id": ids[-1]}
    assert resolve_tool_result(tools[-1], compact) == session.public_state()
    if experience or skill:
        event = json.loads((output / "learning_events.jsonl").read_text())
        assert event["tool"] == ("sf_experience_search" if experience else "sf_skill_read")
        assert event["tool_call_id"] == tools[0]["tool_call_id"]
        assert event["result"] == resolve_tool_result(tools[0], compact)
    assert not (output / "trajectory.jsonl").exists()


@pytest.mark.parametrize(
    ("actions", "max_steps", "max_model_calls", "max_tool_calls", "reason", "executed", "alfworld"),
    [
        (["wait", "wait", "finish"], 4, 5, 5, "terminal", ["wait", "wait", "finish"], False),
        (["wait", "wait"], 2, 5, 5, "step_limit", ["wait", "wait"], False),
        pytest.param(["wait", "wait"], 2, 5, 5, "step_limit", ["wait", "wait"], True, id="alfworld"),
        ([None, None], 4, 2, 5, "model_call_limit", [], False),
        (["wait"], 4, 5, 1, "tool_call_limit", ["wait"], False),
        (["failed"], 4, 5, 5, "error", [], False),
        ([None], None, 5, 5, "agent_finished", [], False),
    ],
)
def test_native_continues_unfinished_step_episodes(
    tmp_path, monkeypatch, actions, max_steps, max_model_calls, max_tool_calls, reason, executed,
    alfworld,
):
    script = tmp_path / "continuing-codex"
    script.write_text(
        f"#!{sys.executable}\n"
        + f"ACTIONS = {actions!r}\nMAX_STEPS = {max_steps!r}\nALFWORLD = {alfworld!r}\n"
        + ACP_PEER
        + r"""
turns = 0
state = None
for line in sys.stdin:
    request = json.loads(line)
    method, rid = request.get('method'), request.get('id')
    if method == 'initialize':
        initialize(rid)
    elif method == 'session/new':
        instructions = request['params']['systemPrompt']['content'][0]['text']
        assert ('sf_exec runs in the task environment' in instructions) == (MAX_STEPS is None)
        new_session(rid, 'fake')
    elif method == 'session/prompt':
        params = request['params']
        assert params['sessionId'] == 'test-session'
        assert json.loads(os.environ['CODEX_CONFIG'])['model_reasoning_effort'] == 'medium'
        text = params['prompt'][0]['text']
        if turns:
            instructions, public_state = text.split('\n\n', 1)
            if ALFWORLD:
                assert instructions == (
                    'Continue the same task from the current environment state. '
                    'Choose and execute the next action with sf_step.'
                )
            else:
                remaining = MAX_STEPS - sum(x == 'wait' for x in ACTIONS[:turns])
                assert f'{remaining} environment steps' in instructions
            assert json.loads(public_state) == (
                state or {'observation': 'A public room', 'available_actions': ['finish', 'wait'],
                          'done': False}
            )
        action = ACTIONS[turns]
        turns += 1
        prompt_id = rid
        if action not in (None, 'failed'):
            tool(f'action-{turns}', 'sf_step', action=action)
        elif action == 'failed':
            send({'id': prompt_id, 'error': {'code': -32603, 'message': 'Synthetic failure'}})
        else:
            reply(prompt_id, {'stopReason': 'end_turn'})
    elif method == 'session/cancel':
        reply(prompt_id, {'stopReason': 'cancelled'})
    elif rid and rid.startswith('mcp-action-'):
        state = payload(request)
        if not state['done']:
            reply(prompt_id, {'stopReason': 'end_turn'})
"""
    )
    script.chmod(0o755)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    config = AgentConfig(
        codex_acp_binary=str(script),
        reasoning_effort="medium",
        max_model_calls=max_model_calls,
        max_tool_calls=max_tool_calls,
        timeout_seconds=10,
    )
    environment = CounterEnv()
    if max_steps is None:
        session = WorkspaceToolSession("one", "Workspace task", threading.Event(), "one")
    else:
        adapter = environment
        if alfworld:
            adapter = ALFWorldEnvironment(None)
            monkeypatch.setattr(adapter, "reset", environment.reset)
            monkeypatch.setattr(adapter, "step", environment.step)
        session = EpisodeSession(adapter, "one", max_steps, tmp_path)
        if reason == "terminal":
            learning = LearningConfig(mode="frozen", experience=False, skills=False)
            session = LearningSession(
                session, learning, KnowledgeStore(learning), Knowledge(), tmp_path
            )
    result = CodexAgent(config).run(session, tmp_path)
    assert session.execution_result(result)["stopped_reason"] == reason
    assert environment.executed == executed
    rows = (tmp_path / "acp_trajectory.jsonl").read_text().splitlines()
    assert sum(json.loads(line)["type"] == "user_message" for line in rows) == len(actions)


@pytest.mark.parametrize(
    ("execution_cap", "total_cap", "submit_on", "reason", "user_turns"),
    [
        (2, 5, 2, "completed", 2),
        (2, 3, None, "tool_call_limit", 1),
        (1, 5, None, "execution_tool_call_limit", 1),
        (2, 5, None, "continuation_limit", 4),
        (2, 5, 4, "completed", 4),
    ],
)
def test_spreadsheet_acp_continuation_and_tool_budgets(
    tmp_path, monkeypatch, execution_cap, total_cap, submit_on, reason, user_turns
):
    script = tmp_path / "spreadsheet-acp"
    hit_tool_limit = reason in {"tool_call_limit", "execution_tool_call_limit"}
    script.write_text(
        f"#!{sys.executable}\nSUBMIT_ON = {submit_on!r}\nHIT_TOOL_LIMIT = {hit_tool_limit!r}\n"
        + ACP_PEER
        + r"""
turns = 0
for line in sys.stdin:
    request = json.loads(line)
    method, rid = request.get('method'), request.get('id')
    if method == 'initialize':
        initialize(rid)
    elif method == 'session/new':
        instructions = request['params']['systemPrompt']['content'][0]['text']
        assert instructions.count("The Codex session's read-only setting") == 1
        assert 'check it with sf_exec in the destination directory' in instructions
        assert 'Learning workflow' in instructions
        assert 'Make exactly one tool call per step' in instructions
        assert 'budget' not in instructions.lower()
        new_session(rid, 'native-test')
    elif method == 'session/prompt':
        prompt_id = rid
        turns += 1
        params = request['params']
        assert params['sessionId'] == 'test-session'
        text = params['prompt'][0]['text']
        if turns == 1:
            assert text == 'Original benchmark prompt'
            tool('recall', 'sf_memory_read')
            assert 'goal' in payload(json.loads(sys.stdin.readline()))
            tool('remember', 'sf_memory_update', goal='Fix workbook', subgoal='Submit workbook')
            assert 'error' not in payload(json.loads(sys.stdin.readline()))
            tool('edit', 'sf_exec', command='edit workbook')
            assert payload(json.loads(sys.stdin.readline()))['exit_code'] == 0
            if not HIT_TOOL_LIMIT:
                reply(prompt_id, {'stopReason': 'end_turn'})
        else:
            assert text.startswith('Continue the same task using the existing workbook.')
            assert 'call submit with {} now' in text
            assert 'exactly one tool call per step' in text
            assert 'budget' not in text.lower()
            if turns == SUBMIT_ON:
                tool('final', 'submit')
                assert payload(json.loads(sys.stdin.readline())) == {'submitted': True, 'done': True}
            else:
                reply(prompt_id, {'stopReason': 'end_turn'})
    elif method == 'session/cancel':
        reply(prompt_id, {'stopReason': 'cancelled'})
"""
    )
    script.chmod(0o755)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    calls = []
    session = SpreadsheetBench2Session(
        "Template/12_01", tmp_path, "Original benchmark prompt", "docker", "test",
        60, threading.Event(), "test",
    )

    def execute(command):
        calls.append(command)
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(session, "execute_command", execute)
    learning = LearningConfig(mode="frozen", working_memory=True, experience=False, skills=False)
    wrapped = LearningSession(
        session, learning, KnowledgeStore(learning), Knowledge(), tmp_path
    )
    config = AgentConfig(
        codex_acp_binary=str(script), max_tool_calls=execution_cap,
        max_total_tool_calls=total_cap, timeout_seconds=10,
    )

    result = CodexAgent(config).run(wrapped, tmp_path)
    assert result.status == reason
    assert calls == ["edit workbook"]
    assert session.done == (reason == "completed")
    assert wrapped.extra_calls == 2
    assert session.tool_calls == (2 if session.done else 1)
    assert wrapped.tool_calls == session.tool_calls + 2
    assert session.execution_result(result)["truncated"] == (reason != "completed")
    rows = [
        json.loads(line) for line in (tmp_path / "acp_trajectory.jsonl").read_text().splitlines()
    ]
    assert sum(row["type"] == "user_message" for row in rows) == user_turns


@pytest.mark.parametrize("reasoning_in_response", [True, False])
def test_native_trace_links_nested_calls_and_uses_encrypted_reasoning_evidence(
    tmp_path, reasoning_in_response
):
    root = tmp_path / "traces"
    bundle = root / "trace-1-thread"
    bundle.mkdir(parents=True)
    events = []

    def event(kind, **fields):
        events.append({"thread_id": "thread", "payload": {"type": kind, **fields}})

    frames = bytearray()

    def payload_id(key, payload):
        raw_id = key.encode()
        data = json.dumps(payload).encode()
        frames.extend(FRAME.pack(len(raw_id), len(data)) + raw_id + data)
        return {"shard": 1, "raw_payload_id": key}

    def record(index, prompt, output, *, reasoning_tokens):
        parts = [payload_id(f"prompt-{index}-{i}", item) for i, item in enumerate(prompt)]
        response_ref = payload_id(
            f"response-{index}",
            {"output_items": output, "token_usage": {"reasoning_output_tokens": reasoning_tokens}},
        )
        event("inference_started", inference_call_id=index, prepared_prompt_payload={"parts": parts})
        event(
            "inference_completed", inference_call_id=index,
            response_id=f"response-{index}", response_payload=response_ref,
        )

    initial = {"type": "message", "role": "user", "content": "task"}
    first_tool = {"type": "custom_tool_call", "call_id": "exec-1"}
    second_tool = {"type": "custom_tool_call", "call_id": "exec-2"}
    hidden = {"type": "reasoning", "summary": [], "encrypted_content": "opaque"}
    printed = {"observation": "full result", "done": False}
    hidden_result = {"observation": "not printed by exec", "done": False}
    terminal = {"observation": "terminal result", "done": True}
    first_result = {
        "type": "custom_tool_call_output",
        "call_id": "exec-1",
        "output": [
            {"type": "input_text", "text": "Script completed"},
            {"type": "input_text", "text": json.dumps({
                "content": [{"type": "text", "text": json.dumps(printed)}],
                "structuredContent": printed,
                "isError": False,
            })},
        ],
    }
    second_result = {"type": "custom_tool_call_output", "call_id": "exec-2", "output": "result"}

    record("1", [initial], [first_tool], reasoning_tokens=0)
    event("code_cell_started", runtime_cell_id="cell-1", model_visible_call_id="exec-1")
    event("tool_call_started", tool_call_id="tool-1", requester={"runtime_cell_id": "cell-1"})
    event(
        "tool_call_runtime_ended", tool_call_id="tool-1",
        runtime_payload=payload_id(
            "fragmented-runtime-result",
            [
                '{"result":{"Ok":{"content":[{"type":"text","text":',
                '}],"structuredContent":{"stdout":',
                '},"_meta":{"sf-framework/toolCallId":"mcp-1"}}}}',
            ],
        ),
    )
    event("tool_call_started", tool_call_id="tool-2", requester={"runtime_cell_id": "cell-1"})
    record(
        "2",
        [initial, first_tool, first_result],
        [hidden, second_tool] if reasoning_in_response else [second_tool],
        reasoning_tokens=42,
    )
    event("code_cell_started", runtime_cell_id="cell-2", model_visible_call_id="exec-2")
    event("tool_call_started", tool_call_id="tool-3", requester={"runtime_cell_id": "cell-2"})
    last_messages = [initial, first_tool, first_result, hidden, second_tool, second_result]
    event(
        "tool_call_runtime_ended", tool_call_id="tool-3",
        runtime_payload=payload_id(
            "runtime-result", {"result": {"Ok": {"_meta": {"sf-framework/toolCallId": "mcp-3"}}}},
        ),
    )
    record("3", last_messages, [{"type": "message", "role": "assistant"}], reasoning_tokens=0)
    (bundle / "trace.jsonl").write_text("".join(json.dumps(row) + "\n" for row in events))

    (bundle / "payloads").mkdir()
    (bundle / "payloads/000001.zst").write_bytes(zstandard.compress(frames))
    trace = CodexTrace(root, "thread")
    assert trace.model_calls() == 3
    calls, messages, origins, runtime_ids = trace.read()
    assert runtime_ids == {"mcp-1": "tool-1", "mcp-3": "tool-3"}
    trajectory = AgentTrajectory()
    for call_id, payload in zip(("tool-1", "tool-2", "tool-3"), (printed, hidden_result, terminal)):
        trajectory.start_tool(call_id, "sf_step", {"action": "look"})
        trajectory.record_tool_result(call_id, json.dumps(payload))
        trajectory.finish_tool(call_id, "completed")
    trajectory.save(tmp_path, calls, messages, "done", origins)
    rows = [
        json.loads(line) for line in (tmp_path / "acp_trajectory.jsonl").read_text().splitlines()
    ]
    assert [row["llm_call_index"] for row in rows] == [1, 1, 2]
    assert [row["reasoning_since_previous_tool"] for row in rows] == [None, False, True]
    assert "opaque" not in (tmp_path / "acp_trajectory.jsonl").read_text()
    compact = json.loads((tmp_path / "llm_trajectory.jsonl").read_text())
    assert rows[0]["result_ref"] == {
        "source": "messages",
        "message_index": 2,
        "content_index": 1,
    }
    assert [resolve_tool_result(row, compact) for row in rows] == [printed, hidden_result, terminal]
    assert compact == {
        "messages": last_messages,
        "final_response": "done",
        "calls": [
            {"index": 1, "status": "completed", "tool_call_ids": ["tool-1", "tool-2"]},
            {"index": 2, "status": "completed", "tool_call_ids": ["tool-3"]},
            {"index": 3, "status": "completed", "tool_call_ids": []},
        ],
        "tool_results": [
            {
                "tool_call_id": "tool-2",
                "llm_call_index": 1,
                "model_visible_call_id": "exec-1",
                "tool": "sf_step",
                "result": hidden_result,
            },
            {
                "tool_call_id": "tool-3",
                "llm_call_index": 2,
                "model_visible_call_id": "exec-2",
                "tool": "sf_step",
                "result": terminal,
            },
        ],
    }


@pytest.mark.parametrize(
    ("runtime_values", "printed_values", "content_indices"),
    [
        ([1, 2], [2, 1], [2, 1]),
        ([1, 1], [1], [None, None]),
        ([1], [1, 1], [None]),
    ],
)
def test_result_references_for_tools_in_one_exec(
    tmp_path, runtime_values, printed_values, content_indices
):
    # Historical trajectories can still contain sf_observe calls.
    trajectory = AgentTrajectory()
    origins = {}
    for i, value in enumerate(runtime_values):
        call_id = f"tool-{i}"
        origins[call_id] = "exec-1"
        trajectory.start_tool(call_id, "sf_observe", {})
        trajectory.record_tool_result(call_id, json.dumps({"value": value}))
        trajectory.finish_tool(call_id, "completed")
    trajectory.start_tool("no-result", "sf_observe", {})
    messages = [
        {
            "type": "custom_tool_call_output",
            "call_id": "exec-1",
            "output": [
                {"type": "input_text", "text": "Script completed"},
                *[
                    {"type": "input_text", "text": json.dumps({"value": value})}
                    for value in printed_values
                ],
            ],
        }
    ]
    trajectory.save(tmp_path, [], messages, None, origins)
    rows = [
        json.loads(line) for line in (tmp_path / "acp_trajectory.jsonl").read_text().splitlines()
    ]
    compact = json.loads((tmp_path / "llm_trajectory.jsonl").read_text())
    assert compact["messages"] == messages
    for row, value, index in zip(rows[:-1], runtime_values, content_indices):
        assert row["result_ref"] == (
            {"source": "tool_results", "tool_call_id": row["tool_call_id"]}
            if index is None
            else {"source": "messages", "message_index": 0, "content_index": index}
        )
        assert resolve_tool_result(row, compact) == {"value": value}
    assert rows[-1]["result_ref"] is None
    assert rows[-1]["tool_result_preview"] is None
    assert resolve_tool_result(rows[-1], compact) is None
    assert resolve_tool_result({"tool_call_id": "old-run"}, compact) is None


def test_long_tool_result_preview_keeps_both_ends_and_full_reference(tmp_path):
    trajectory = AgentTrajectory()
    payload = {"output": "开始" + "甲" * 650 + "省略的中段" + "乙" * 650 + "结尾"}
    text = json.dumps(payload, ensure_ascii=False)
    trajectory.start_tool("call-1", "sf_exec", {})
    trajectory.record_tool_result("call-1", text)
    trajectory.finish_tool("call-1", "completed")
    messages = [{"role": "tool", "tool_call_id": "call-1", "content": text}]
    trajectory.save(tmp_path, [], messages, None)

    event = json.loads((tmp_path / "acp_trajectory.jsonl").read_text())
    llm = json.loads((tmp_path / "llm_trajectory.jsonl").read_text())
    assert event["tool_result_preview"] == text[:599] + "…" + text[-600:]
    assert event["result_ref"]["source"] == "messages"
    assert resolve_tool_result(event, llm) == payload


def test_api_key_is_never_put_in_process_arguments(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("TEST_MODEL_KEY", "secret-test-value")
    cmd, env, provider = command_for(AgentConfig(auth="api_key", api_key_env="TEST_MODEL_KEY"))
    assert "secret-test-value" not in " ".join(cmd)
    assert env["TEST_MODEL_KEY"] == "secret-test-value"
    assert provider == "sf_api"
    assert cmd == ["codex-acp"]
    assert json.loads(env["CODEX_CONFIG"])["model_providers"][provider]["wire_api"] == "responses"


def test_configured_mcp_servers_are_disabled_per_invocation(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('[mcp_servers."some-server"]\ncommand="irrelevant"\n')
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _, env, _ = command_for(AgentConfig())
    assert json.loads(env["CODEX_CONFIG"])["mcp_servers"] == {"some-server": {"enabled": False}}


def test_missing_key_and_incompatible_login_fail_clearly(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("MISSING_KEY_FOR_TEST", raising=False)
    with pytest.raises(ValueError, match="MISSING_KEY_FOR_TEST"):
        command_for(AgentConfig(auth="api_key", api_key_env="MISSING_KEY_FOR_TEST"))
    with pytest.raises(ValueError, match="ChatGPT login"):
        command_for(AgentConfig(auth="chatgpt", base_url="http://localhost/v1"))


def test_resumed_default_model_is_pinned_and_mixed_models_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    driver = CodexAgent(AgentConfig())
    driver.restore_result({"agent": {"model": "first-model", "provider": "openai"}})
    assert driver.effective_model == "first-model"
    with pytest.raises(ValueError, match="different Codex models"):
        driver.restore_result({"agent": {"model": "other-model"}})


def test_codex_user_settings_are_fingerprinted_without_storing_contents(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    path.write_text('model="first-model"\n')
    driver = CodexAgent(AgentConfig())
    old = driver.metadata()
    assert "first-model" not in json.dumps(old)
    path.write_text('model="other-model"\n')
    assert driver.metadata() != old


def test_native_cancel_interrupts_a_blocked_protocol_read(tmp_path, monkeypatch):
    script = tmp_path / "waiting-codex"
    script.write_text(
        f"#!{sys.executable}\n"
        + ACP_PEER
        + """
for line in sys.stdin:
    d = json.loads(line)
    if d.get('method') == 'initialize':
        initialize(d['id'])
    elif d.get('method') == 'session/new':
        new_session(d['id'], 'fake')
"""
    )
    script.chmod(0o755)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    stop = threading.Event()
    session = EpisodeSession(CounterEnv(), "one", 3, tmp_path, stop_event=stop)
    config = AgentConfig(codex_acp_binary=str(script), timeout_seconds=30)
    timer = threading.Timer(0.3, stop.set)
    started = time.monotonic()
    timer.start()
    try:
        result = CodexAgent(config).run(session, tmp_path)
    finally:
        timer.cancel()
    assert result.status == "interrupted" and session.steps == 0
    assert time.monotonic() - started < 3
