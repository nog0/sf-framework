import json
import threading
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from test_core import CounterEnv

from sf_framework.agents.openai_chat import ChatAgent
from sf_framework.agents.trajectory import resolve_tool_result
from sf_framework.config import AgentConfig, LearningConfig
from sf_framework.core import EpisodeSession
from sf_framework.knowledge import Knowledge, KnowledgeStore
from sf_framework.learning_session import LearningSession
from sf_framework.tasks.spreadsheetbench2 import SpreadsheetBench2Session


@pytest.mark.parametrize("experience", [False, True])
def test_arbitrary_model_tool_call_loop_against_http_endpoint(
    tmp_path,
    monkeypatch,
    experience,
):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request)
            assert self.path == "/v1/chat/completions"
            assert self.headers["Authorization"] == "Bearer local-test-only"
            instructions = request["messages"][0]["content"]
            assert "Continue until done is true." in instructions
            assert "from the latest sf_step result to choose the next action" in instructions
            assert "sf_observe" not in instructions
            assert json.loads(request["messages"][1]["content"]) == {
                "observation": "A public room",
                "available_actions": ["finish", "wait"],
            }
            expected = {"sf_step"}
            if experience:
                assert instructions.startswith("Learning workflow")
                expected.update(("sf_experience_search", "sf_experience_read"))
            assert {tool["function"]["name"] for tool in request["tools"]} == expected
            if experience and len(requests) == 1:
                tool = "sf_experience_search"
                args = {"query": "Finish the task"}
            else:
                tool = "sf_step"
                args = {"action": "finish"}
            response = {
                "id": "chat-test",
                "object": "chat.completion",
                "created": 1,
                "model": "non-gpt-test-model",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": f"call-{len(requests)}",
                                    "type": "function",
                                    "function": {"name": tool, "arguments": json.dumps(args)},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
            }
            body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("SF_TEST_KEY", "local-test-only")
    cfg = AgentConfig(
        kind="openai_chat",
        model="non-gpt-test-model",
        api_key_env="SF_TEST_KEY",
        base_url=f"http://127.0.0.1:{server.server_port}/v1",
    )
    session = EpisodeSession(CounterEnv(), "test", 3, tmp_path)
    if experience:
        learning = LearningConfig(mode="frozen", skills=False)
        session = LearningSession(
            session, learning, KnowledgeStore(learning), Knowledge(), tmp_path
        )
    try:
        result = ChatAgent(cfg).run(session, tmp_path)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    count = 2 if experience else 1
    assert session.success and result.model_calls == count
    assert result.usage["total_tokens"] == 13 * count
    assert all(r["model"] == "non-gpt-test-model" for r in requests)
    if experience:
        assert requests[1]["messages"][-1]["role"] == "tool"
        first_result = json.loads(requests[1]["messages"][-1]["content"])
        assert first_result == {"wiki_revision": Knowledge().id, "entries": []}
        event = json.loads((tmp_path / "learning_events.jsonl").read_text())
        assert event["tool"] == "sf_experience_search" and event["tool_call_id"] == "call-1"
        assert event["result"] == first_result
    compact = (tmp_path / "llm_trajectory.jsonl").read_text()
    assert "local-test-only" not in compact
    llm = json.loads(compact)
    assert llm == {
        "messages": requests[-1]["messages"],
        "final_response": None,
        "calls": [
            {"index": i, "status": "completed", "tool_call_ids": [f"call-{i}"]}
            for i in range(1, count + 1)
        ],
        "tool_results": [
            {
                "tool_call_id": f"call-{count}",
                "llm_call_index": count,
                "model_visible_call_id": f"call-{count}",
                "tool": "sf_step",
                "result": session.public_state(),
            },
        ],
    }
    acp = [
        json.loads(line) for line in (tmp_path / "acp_trajectory.jsonl").read_text().splitlines()
    ]
    tools = [row for row in acp if row["type"] == "tool_call"]
    if experience:
        search = tools[0]
        assert search["result_ref"] == {
            "source": "messages",
            "message_index": len(requests[-1]["messages"]) - 1,
            "content_index": None,
        }
        assert resolve_tool_result(search, llm) == json.loads(
            requests[-1]["messages"][-1]["content"]
        )
    step = tools[-1]
    assert step["result_ref"] == {"source": "tool_results", "tool_call_id": f"call-{count}"}
    assert resolve_tool_result(step, llm) == {"observation": "Done", "done": True}


@pytest.mark.parametrize(
    ("tool", "tool_turn", "reason", "expected_requests"),
    [
        ("submit", 2, "completed", 2),
        ("submit", 4, "completed", 4),
        (None, None, "continuation_limit", 4),
        ("sf_exec", 1, "execution_tool_call_limit", 1),
    ],
)
def test_spreadsheet_chat_agent_continuation_and_tool_limits(
    tmp_path, monkeypatch, tool, tool_turn, reason, expected_requests
):
    import openai

    received = []

    def create(*, messages, **kwargs):
        received.append([m.copy() for m in messages])
        tool_calls = []
        if len(received) == tool_turn:
            args = {"command": "edit workbook"} if tool == "sf_exec" else {}
            tool_calls = [SimpleNamespace(
                id="task-tool", function=SimpleNamespace(name=tool, arguments=json.dumps(args))
            )]
        content = None if tool_calls else "The workbook is done."
        message = SimpleNamespace(
            content=content, tool_calls=tool_calls,
            model_dump=lambda **_: {"role": "assistant", "content": content},
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(openai, "OpenAI", lambda **_: nullcontext(client))
    monkeypatch.setenv("SF_TEST_KEY", "test-key")
    session = SpreadsheetBench2Session(
        "Template/12_01", tmp_path, "Original prompt", "docker", "test",
        60, threading.Event(), "test",
    )
    monkeypatch.setattr(
        session, "execute_command", lambda _: {"exit_code": 0, "stdout": "", "stderr": ""}
    )
    config = AgentConfig(
        model="test", api_key_env="SF_TEST_KEY", max_tool_calls=1, max_total_tool_calls=2,
        max_model_calls=8,
    )
    result = ChatAgent(config).run(session, tmp_path)
    assert result.status == reason and session.done == (reason == "completed")
    assert session.tool_calls == int(tool is not None)
    assert len(received) == expected_requests
    assert received[0][-1] == {"role": "user", "content": "Original prompt"}
    assert "budget" not in received[0][0]["content"].lower()
    for messages in received[1:]:
        assert messages[-1]["role"] == "user"
        assert "call submit with {} now" in messages[-1]["content"]
        assert "budget" not in messages[-1]["content"].lower()
