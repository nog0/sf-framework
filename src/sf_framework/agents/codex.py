"""Run Codex as an ACP agent and serve the episode's tools over MCP-over-ACP."""

from __future__ import annotations

import copy
import json
import os
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import zstandard

from sf_framework.agents.codex_trace import MCP_RESULT_ID, CodexTrace
from sf_framework.agents.trajectory import AgentTrajectory
from sf_framework.config import AgentConfig, tomllib
from sf_framework.core import (
    AgentResult,
    EpisodeCancelled,
    EpisodeSession,
    ToolSession,
    sha256_file,
)
from sf_framework.execution import WorkspaceToolSession
from sf_framework.learning_session import LearningSession, ToolCallBudget, call_tool
from sf_framework.wiki_edit import page_data

MCP_SERVER = "sf"
FRAMEWORK_INFO = {"name": "sf-framework", "version": "0.1.0"}


class AcpClient:
    def __init__(self, command, workspace, env, stderr, stop_event=None):
        self.stop_event = stop_event
        with stderr.open("w", encoding="utf-8") as log:
            self.process = subprocess.Popen(
                command,
                cwd=workspace,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
                encoding="utf-8",
                bufsize=1,
                start_new_session=True,
            )
        self.messages: queue.Queue = queue.Queue()
        self.sequence = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            for line in self.process.stdout:
                self.messages.put(json.loads(line))
        except (OSError, ValueError) as exc:
            self.messages.put(exc)
        finally:
            self.messages.put(EOFError("codex-acp closed stdout. See codex.stderr.log."))

    def send(self, message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def request(self, method, params, deadline, *, handler=None, poll=None):
        self.sequence += 1
        request_id = self.sequence
        self.send({"id": request_id, "method": method, "params": params})
        while True:
            if self.stop_event is not None and self.stop_event.is_set():
                raise EpisodeCancelled("Evaluation interrupted by the coordinator")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex episode deadline exceeded")
            if poll is not None:
                remaining = min(remaining, poll())
            try:
                message = self.messages.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if isinstance(message, Exception):
                raise message
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise RuntimeError(f"codex-acp {method}: {message['error']}")
                return message["result"]
            if handler is not None and handler(message):
                continue
            if "id" in message and "method" in message:
                self.send(
                    {
                        "id": message["id"],
                        "error": {"code": -32601, "message": "Unsupported ACP client request"},
                    }
                )

    def initialize(self, deadline):
        response = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": FRAMEWORK_INFO,
            },
            deadline,
        )
        if response.get("protocolVersion") != 1:
            raise RuntimeError("codex-acp must support ACP protocol version 1")
        return response

    def cancel(self, session_id):
        self.send({"method": "session/cancel", "params": {"sessionId": session_id}})

    def close(self):
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.process.pid, sig)
                except ProcessLookupError:
                    pass
                try:
                    self.process.wait(timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    continue
            self.process.wait()
        finally:
            self.process.stdout.close()


def acp_binary(binary: str) -> str:
    path = Path(binary).expanduser()
    if path.is_absolute() or path.parent != Path(".") or binary.startswith("./"):
        return str(path.resolve())
    return shutil.which(binary) or binary


def command_for(config: AgentConfig) -> tuple[list[str], dict[str, str], str | None]:
    env = os.environ.copy()
    if config.codex_home:
        env["CODEX_HOME"] = config.codex_home
    settings = {
        "features": {
            feature: False
            for feature in (
                "shell_tool",
                "apps",
                "plugins",
                "hooks",
                "memories",
                "multi_agent",
                "multi_agent_v2",
                "skill_search",
                "code_mode",
            )
        },
        "approval_policy": "never",
        "approvals_reviewer": "user",
        "sandbox_mode": "read-only",
        "web_search": "disabled",
        "project_root_markers": [],
    }
    settings["features"]["code_mode_host"] = True
    home = Path(env.get("CODEX_HOME", str(Path.home() / ".codex")))
    config_path = home / "config.toml"
    user_config = (
        tomllib.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    )
    configured_servers = set(user_config.get("mcp_servers", {}))
    managed_path = Path("/etc/codex/config.toml")
    if managed_path.exists():
        managed = tomllib.loads(managed_path.read_text(encoding="utf-8"))
        configured_servers.update(managed.get("mcp_servers", {}))
    settings["mcp_servers"] = {name: {"enabled": False} for name in configured_servers}

    provider = config.provider
    if config.auth == "chatgpt":
        if config.base_url or provider:
            raise ValueError(
                "ChatGPT login uses the OpenAI provider; choose auth=provider for a gateway"
            )
        provider = "openai"
        settings["forced_login_method"] = "chatgpt"
    elif config.auth == "api_key" or config.base_url:
        if not env.get(config.api_key_env):
            raise ValueError(f"Set {config.api_key_env} for API authentication")
        provider = provider or ("sf_api" if config.auth == "api_key" else "sf_custom")
        if provider in {"openai", "ollama", "lmstudio", "amazon-bedrock", "gcp"}:
            raise ValueError("Use a unique provider name for a custom API endpoint")
        settings["model_providers"] = {
            provider: {
                "name": provider,
                "base_url": config.base_url or "https://api.openai.com/v1",
                "env_key": config.api_key_env,
                "wire_api": "responses",
                "requires_openai_auth": False,
            }
        }
    elif config.auth == "provider" and not provider:
        raise ValueError("auth=provider requires provider or base_url")
    provider = provider or user_config.get("model_provider") or "openai"
    # ACP applies its session mode anew to each turn.
    env["INITIAL_AGENT_MODE"] = "read-only"
    env["DISABLE_MCP_CONFIG_FILTERING"] = "true"
    env["MODEL_PROVIDER"] = provider
    settings["model_provider"] = provider
    if config.model:
        settings["model"] = config.model
    if config.reasoning_effort:
        settings["model_reasoning_effort"] = config.reasoning_effort
    env["CODEX_CONFIG"] = json.dumps(settings)
    return [acp_binary(config.codex_acp_binary)], env, provider


def _session_options(started):
    return {option["id"]: option.get("currentValue") for option in started.get("configOptions", [])}


def _stage_skills(session, workspace):
    if not isinstance(session, LearningSession):
        return
    for name, skill in session.available_skills.items():
        _, body = page_data(session.skill_content(name), "skill", expected_index=name)
        folder = workspace / ".agents" / "skills" / name
        folder.mkdir(parents=True)
        description = json.dumps(skill["description"], ensure_ascii=False)
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n{body}",
            encoding="utf-8",
        )


class AcpEpisode:
    def __init__(self, client, session, result, config, trace):
        self.client = client
        self.session = session
        self.result = result
        self.config = config
        self.budget = ToolCallBudget(session, config)
        self.trace = trace
        self.trajectory = AgentTrajectory()
        self.tool_names = {tool["name"] for tool in session.tools}
        self.runtime_ids: dict[str, str] = {}
        self.scoped_runtime_calls: set[str] = set()
        self.session_id = None
        self.message_id = None
        self.message_parts: list[str] = []
        self.final_response = None
        self.cancel_deadline = None
        self.turns = 0
        self.completed_turns = 0

    def start(self, workspace, deadline):
        initialized = self.client.initialize(deadline)
        self.result.details["codex_acp_version"] = initialized.get("agentInfo", {}).get("version")
        capabilities = initialized.get("agentCapabilities", {})
        if not capabilities.get("mcpCapabilities", {}).get("acp"):
            raise RuntimeError("Install codex-acp with MCP-over-ACP support (tested with 2.12.1)")
        params = {
            "cwd": str(workspace),
            "mcpServers": [{"name": MCP_SERVER, "type": "acp", "serverId": MCP_SERVER}],
            "_meta": {"mcpStartupAwaitTimeoutMs": 5000},
        }
        instructions = self.session.instructions
        if isinstance(self.budget.execution, WorkspaceToolSession):
            instructions = (
                "The Codex session's read-only setting applies to its own filesystem. "
                "sf_exec runs in the task environment with separate filesystem permissions. "
                "Use sf_exec to make edits and save deliverables at the task's output paths. "
                "If write access is uncertain, check it with sf_exec in the destination directory "
                "before reporting a permissions issue.\n\n"
                + instructions
            )
        if instructions:
            params["systemPrompt"] = {
                "mode": "append",
                "content": [{"type": "text", "text": instructions}],
            }
        started = self.client.request("session/new", params, deadline, handler=self.handle)
        self.session_id = started["sessionId"]
        self.trace.session_id = self.session_id
        self.result.details["session_id"] = self.session_id
        options = _session_options(started)
        if options.get("mode") != "read-only":
            raise RuntimeError("codex-acp did not start in read-only mode")
        self.result.details["acp_mode"] = options["mode"]
        return options

    def flush_message(self):
        if self.message_parts:
            self.result.message = "".join(self.message_parts)
            self.trajectory.message("agent", self.result.message)
            self.message_parts.clear()

    def handle(self, message):
        method, params = message.get("method"), message.get("params", {})
        if method == "mcp/message" and params.get("serverId") == MCP_SERVER and "id" in message:
            if params.get("sessionId") not in (None, self.session_id):
                return False
            response = self.mcp(params)
            self.client.send({"id": message["id"], "result": response})
            if self.session_id and self.cancel_deadline is None:
                if self.session.done:
                    self.stop("completed")
                elif params["method"] == "tools/call" and (
                    reason := self.budget.stop_reason_after_call()
                ):
                    self.stop(reason)
            return True
        if method == "session/request_permission" and "id" in message:
            outcome = self.permission_outcome(params)
            self.client.send({"id": message["id"], "result": {"outcome": outcome}})
            return True
        if method == "session/update" and params["sessionId"] == self.session_id:
            update = params["update"]
            if update["sessionUpdate"] == "agent_message_chunk":
                if update.get("messageId") != self.message_id:
                    self.flush_message()
                    self.message_id = update.get("messageId")
                content = update["content"]
                if content["type"] == "text":
                    self.message_parts.append(content["text"])
            elif update["sessionUpdate"] == "tool_call":
                tool = update.get("rawInput")
                if (
                    isinstance(tool, dict)
                    and tool.get("server") == MCP_SERVER
                    and tool.get("tool") in self.tool_names
                ):
                    self.scoped_runtime_calls.add(update["toolCallId"])
            elif update["sessionUpdate"] == "tool_call_update":
                self.scoped_runtime_calls.discard(update["toolCallId"])
                raw = update.get("rawOutput") or {}
                if isinstance(raw, dict) and isinstance(raw.get("result"), dict):
                    request_id = (raw["result"].get("_meta") or {}).get(MCP_RESULT_ID)
                    if request_id in self.trajectory.tools:
                        self.runtime_ids[request_id] = update["toolCallId"]
            return True
        return False

    def permission_outcome(self, params):
        # Only allow this invocation of a tool already exposed by ToolSession.
        if (
            params.get("sessionId") == self.session_id
            and (params.get("_meta") or {}).get("is_mcp_tool_approval") is True
            and params["toolCall"]["toolCallId"] in self.scoped_runtime_calls
            and self.cancel_deadline is None
        ):
            for option in params["options"]:
                if option["kind"] == "allow_once":
                    return {"outcome": "selected", "optionId": option["optionId"]}
        return {"outcome": "cancelled"}

    def mcp(self, request):
        method = request["method"]
        if method == "server/discover":
            result = {
                "supportedVersions": ["2026-07-28"],
                "capabilities": {"tools": {}},
                "ttlMs": 0,
                "cacheScope": "private",
                "_meta": {"io.modelcontextprotocol/serverInfo": FRAMEWORK_INFO},
            }
        elif method == "tools/list":
            result = {"tools": self.session.tools, "ttlMs": 0, "cacheScope": "private"}
        elif method == "tools/call" and self.session_id:
            arguments = request.get("params", {})
            name = arguments.get("name")
            if name not in self.tool_names:
                return {"error": {"code": -32602, "message": "Unknown task tool"}}
            call_id = request["requestId"]
            runtime_id = request.get("toolCallId")
            if runtime_id:
                self.runtime_ids[call_id] = runtime_id
            result = self.run_tool(call_id, name, arguments.get("arguments", {}))
        else:
            return {"error": {"code": -32601, "message": "Unsupported MCP method"}}
        return {"result": {"resultType": "complete", **result}}

    def run_tool(self, call_id, name, arguments):
        self.flush_message()
        self.trajectory.start_tool(call_id, name, arguments)
        try:
            if self.session.done or self.cancel_deadline is not None:
                payload = {"error": "Episode already stopped"}
            elif reason := self.budget.stop_reason(name):
                category = "Total" if reason == "tool_call_limit" else "Execution"
                payload = {"error": f"{category} tool-call budget exhausted"}
                self.result.status = reason
            else:
                payload = call_tool(self.session, call_id, name, arguments)
        except Exception:
            self.trajectory.finish_tool(call_id, "failed")
            raise
        text = json.dumps(payload, ensure_ascii=False)
        is_error = "error" in payload
        self.trajectory.record_tool_result(call_id, text)
        self.trajectory.finish_tool(call_id, "failed" if is_error else "completed")
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": payload,
            "isError": is_error,
            "_meta": {MCP_RESULT_ID: call_id},
        }

    def stop(self, status):
        self.result.status = status
        self.client.cancel(self.session_id)
        self.cancel_deadline = time.monotonic() + 5

    def poll(self):
        if self.cancel_deadline is None:
            if self.result.status in {"tool_call_limit", "execution_tool_call_limit"}:
                self.stop(self.result.status)
            elif self.trace.model_calls() >= self.config.max_model_calls:
                self.stop("model_call_limit")
        if self.cancel_deadline is None:
            return 0.25
        remaining = self.cancel_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("codex-acp did not acknowledge session/cancel")
        return min(0.25, remaining)

    def run(self, deadline):
        base = self.budget.execution
        continuation = getattr(base, "continuation_prompt", None)
        max_continuations = getattr(base, "max_continuations", None)
        prompt = self.session.prompt or "Complete the current task using the task tools."
        while True:
            self.result.message = ""
            self.final_response = None
            self.trajectory.message("user", prompt)
            self.turns += 1
            ended = self.client.request(
                "session/prompt",
                {
                    "sessionId": self.session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
                deadline,
                handler=self.handle,
                poll=self.poll,
            )
            self.completed_turns += 1
            self.flush_message()
            stop_reason = ended["stopReason"]
            self.result.details["stop_reason"] = stop_reason
            if ended.get("usage"):
                total = self.result.usage.setdefault("total", {})
                for key, value in ended["usage"].items():
                    if isinstance(value, int):
                        total[key] = total.get(key, 0) + value
            if self.cancel_deadline is not None:
                break
            if stop_reason != "end_turn":
                self.result.status = {"max_turn_requests": "model_call_limit"}.get(
                    stop_reason, stop_reason
                )
                break
            self.final_response = self.result.message or None
            self.result.status = self.session.finished_status
            if self.session.done or (continuation is None and not isinstance(base, EpisodeSession)):
                break
            if max(self.trace.model_calls(), self.turns) >= self.config.max_model_calls:
                self.result.status = "model_call_limit"
                break
            if reason := self.budget.stop_reason():
                self.result.status = reason
                break
            if continuation is not None:
                if max_continuations is not None and self.turns - 1 >= max_continuations:
                    self.result.status = "continuation_limit"
                    break
                prompt = continuation()
                continue
            base.raise_if_cancelled()
            prompt = "Continue the same task from the current environment state. "
            if getattr(base.env, "show_remaining_steps_in_prompt", True):
                remaining_steps = base.max_steps - base.steps
                prompt += f"You have {remaining_steps} environment steps left. "
            state = json.dumps(base.public_state(), ensure_ascii=False)
            prompt += f"Choose and execute the next action with sf_step.\n\n{state}"

    def save(self, output):
        self.flush_message()
        try:
            calls, messages, native_origins, native_ids = self.trace.read()
        except (OSError, ValueError, KeyError, TypeError, zstandard.ZstdError) as exc:
            self.result.details["llm_trajectory_error"] = str(exc)
            calls, messages, native_origins, native_ids = [], None, {}, {}
        self.result.model_calls = len(calls) if calls else self.completed_turns
        if self.trace.usage and (not self.result.usage or self.completed_turns < self.turns):
            self.result.usage = {"total": self.trace.usage}
        if not calls:
            self.result.details["llm_trajectory_status"] = "unavailable"
        elif messages is None:
            self.result.details["llm_trajectory_status"] = "partial"
        origins = {
            call_id: native_origins.get(runtime_id, runtime_id)
            for call_id, runtime_id in (self.runtime_ids | native_ids).items()
        }
        self.trajectory.save(output, calls, messages, self.final_response, origins)


class CodexAgent:
    def __init__(self, config: AgentConfig):
        self.config = config
        self.effective_model = config.model
        self.effective_provider = config.provider
        self.initial_settings = self.metadata()

    def metadata(self):
        home = Path(
            self.config.codex_home or os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))
        )
        paths = [home / "config.toml", home / "AGENTS.md", Path("/etc/codex/config.toml")]
        return {
            "codex_home": str(home.resolve()),
            "configuration_sha256": {
                str(path): sha256_file(path) if path.is_file() else None for path in paths
            },
        }

    def restore_result(self, previous: dict):
        """Pin a resumed run to its recorded effective model and provider."""
        prior = previous.get("agent", {})
        for key in ("model", "provider"):
            value = prior.get(key)
            if value:
                stored = getattr(self, f"effective_{key}")
                if stored and stored != value:
                    raise ValueError(f"Existing episodes contain different Codex {key}s")
                setattr(self, f"effective_{key}", value)

    def for_worker(self):
        worker = type(self)(copy.deepcopy(self.config))
        worker.initial_settings = copy.deepcopy(self.initial_settings)
        worker.effective_model = self.effective_model
        worker.effective_provider = self.effective_provider
        return worker

    def prepare(self, output: Path):
        """Resolve and pin the default model once before dispatching parallel episodes."""
        if self.effective_model:
            return
        command, env, self.effective_provider = command_for(self.config)
        deadline = time.monotonic() + min(self.config.timeout_seconds, 60)
        with tempfile.TemporaryDirectory(prefix="sf-model-resolution-") as workspace:
            client = AcpClient(
                command, Path(workspace), env, output / "model-resolution.stderr.log"
            )
            try:
                client.initialize(deadline)
                started = client.request(
                    "session/new", {"cwd": workspace, "mcpServers": []}, deadline
                )
                self.effective_model = _session_options(started).get("model")
                if not self.effective_model:
                    raise RuntimeError("codex-acp did not report the default model")
            finally:
                client.close()

    def run(self, session: ToolSession, output: Path) -> AgentResult:
        if self.metadata() != self.initial_settings:
            raise ValueError("Codex configuration changed during this evaluation")
        config = copy.copy(self.config)
        config.model = self.effective_model
        command, env, provider = command_for(config)
        if self.effective_provider and self.effective_provider != provider:
            raise ValueError("Codex provider changed during this evaluation")
        deadline = time.monotonic() + config.timeout_seconds
        result = AgentResult(
            "agent_stopped",
            model=config.model,
            provider=provider,
            details={"transport": "acp/mcp", "auth": config.auth},
        )
        with tempfile.TemporaryDirectory(prefix="sf-agent-") as scratch:
            workspace = getattr(session, "agent_cwd", None)
            if workspace is None:
                workspace = Path(scratch) / "workspace"
                workspace.mkdir()
            _stage_skills(session, workspace)
            trace = CodexTrace(Path(scratch) / "rollout-trace")
            env["CODEX_ROLLOUT_TRACE_ROOT"] = str(trace.root)
            client = AcpClient(
                command, workspace, env, output / "codex.stderr.log", session.stop_event
            )
            episode = AcpEpisode(client, session, result, config, trace)
            try:
                options = episode.start(workspace, deadline)
                result.model = options.get("model")
                if not result.model or (config.model and config.model != result.model):
                    raise ValueError("codex-acp did not select the requested model")
                effort = options.get("reasoning_effort")
                if config.reasoning_effort and effort != config.reasoning_effort:
                    raise ValueError("codex-acp did not select the requested reasoning effort")
                result.details["reasoning_effort"] = effort
                self.effective_model, self.effective_provider = result.model, provider
                episode.run(deadline)
            except (EpisodeCancelled, TimeoutError) as exc:
                if result.status not in {
                    "model_call_limit", "tool_call_limit", "execution_tool_call_limit", "completed",
                }:
                    result.status = (
                        "interrupted" if isinstance(exc, EpisodeCancelled) else "timeout"
                    )
                    result.details["error"] = str(exc)
                if episode.session_id and episode.cancel_deadline is None:
                    try:
                        client.cancel(episode.session_id)
                    except BrokenPipeError:
                        pass
            except Exception as exc:
                result.status = "error"
                result.details["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                client.close()
                episode.save(output)
            if session.done:
                result.status = "completed"
        return result
