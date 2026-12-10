"""Read Codex rollout trace v3 and join native MCP calls to model-visible tool calls."""

from __future__ import annotations

import io
import json
import struct
from collections import defaultdict
from pathlib import Path

import zstandard

from sf_framework.agents.trajectory import ModelCall

# Each decompressed shard frame has an ID length (u16), JSON length (u64),
# UTF-8 payload ID, and JSON bytes, using little-endian lengths.
FRAME = struct.Struct("<HQ")
MCP_RESULT_ID = "sf-framework/toolCallId"
USAGE_FIELDS = {
    "input_tokens": "inputTokens",
    "cached_input_tokens": "cachedReadTokens",
    "cache_write_input_tokens": "cachedWriteTokens",
    "output_tokens": "outputTokens",
    "reasoning_output_tokens": "thoughtTokens",
    "total_tokens": "totalTokens",
}


class Payloads:
    def __init__(self, bundle: Path, references: list[dict]):
        self.data = {}
        requested = defaultdict(set)
        for ref in references:
            requested[ref["shard"]].add(ref["raw_payload_id"])
        for number, ids in requested.items():
            path = bundle / "payloads" / f"{number:06d}.zst"
            if not path.is_file():
                continue
            with (
                path.open("rb") as file,
                zstandard.ZstdDecompressor().stream_reader(file) as decompressed,
                io.BufferedReader(decompressed) as stream,
            ):
                while header := stream.read(FRAME.size):
                    if len(header) < FRAME.size:
                        break
                    id_size, data_size = FRAME.unpack(header)
                    key = stream.read(id_size).decode()
                    data = stream.read(data_size)
                    if len(data) < data_size:
                        break
                    if key in ids:
                        self.data[key] = json.loads(data)

    def get(self, reference: dict | None) -> dict:
        if not reference:
            return {}
        payload = self.data.get(reference["raw_payload_id"])
        if isinstance(payload, list):
            # Codex can omit JSON values and store the fragments surrounding them.
            try:
                payload = json.loads("null".join(payload))
            except (TypeError, json.JSONDecodeError):
                return {}
        return payload if isinstance(payload, dict) else {}


class CodexTrace:
    def __init__(self, root: Path, session_id: str | None = None):
        self.root = root
        self.session_id = session_id
        self.log: Path | None = None
        self.offset = 0
        self.events: list[dict] = []
        self.completed: set[str] = set()
        self.usage: dict[str, int] = {}

    def _update(self):
        if not self.session_id:
            return
        if self.log is None:
            # Codex can also write traces for internal helper threads in this root.
            self.log = next(self.root.glob(f"trace-*-{self.session_id}/trace.jsonl"), None)
        if self.log is None:
            return
        with self.log.open("rb") as stream:
            stream.seek(self.offset)
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                event = json.loads(line)["payload"]
                self.events.append(event)
                if event["type"] in {
                    "inference_completed",
                    "inference_failed",
                    "inference_cancelled",
                }:
                    self.completed.add(event["inference_call_id"])

    def model_calls(self):
        self._update()
        return len(self.completed)

    def read(self):
        self._update()
        if self.log is None:
            return [], None, {}, {}
        self.usage.clear()
        calls: dict[str, ModelCall] = {}
        prompt_items = []
        cells: dict[str, str] = {}
        origins: dict[str, str] = {}
        runtime_ids: dict[str, str] = {}
        endings = {}
        tool_outputs = {}
        for event in self.events:
            kind = event["type"]
            if kind == "inference_started":
                call_id = event["inference_call_id"]
                calls[call_id] = ModelCall()
                prompt_items = (event.get("prepared_prompt_payload") or {}).get("parts", [])
            elif kind in {"inference_completed", "inference_failed", "inference_cancelled"}:
                call_id = event["inference_call_id"]
                endings[call_id] = event
            elif kind == "code_cell_started" and event.get("model_visible_call_id"):
                cells[event["runtime_cell_id"]] = event["model_visible_call_id"]
            elif kind == "tool_call_started":
                requester = event.get("requester") or {}
                model_id = event.get("model_visible_call_id") or cells.get(
                    requester.get("runtime_cell_id")
                )
                if model_id:
                    origins[event["tool_call_id"]] = model_id
            elif kind == "tool_call_runtime_ended" and event.get("runtime_payload"):
                tool_outputs[event["tool_call_id"]] = event["runtime_payload"]

        response_refs = {
            call_id: event.get("response_payload") or event.get("partial_response_payload")
            for call_id, event in endings.items()
        }
        references = [*prompt_items, *response_refs.values(), *tool_outputs.values()]
        payloads = Payloads(self.log.parent, [ref for ref in references if ref])
        for call_id, call in calls.items():
            if call_id in endings:
                call.status = endings[call_id]["type"].removeprefix("inference_")
                response = payloads.get(response_refs[call_id])
                call.items = response.get("output_items")
                usage = response.get("token_usage") or {}
                call.reasoning_tokens = usage.get("reasoning_output_tokens")
                for native, acp in USAGE_FIELDS.items():
                    value = usage.get(native)
                    if not isinstance(value, int):
                        continue
                    if native == "input_tokens":
                        cached = usage.get("cached_input_tokens", 0)
                        cache_write = usage.get("cache_write_input_tokens", 0)
                        value = max(0, value - cached - cache_write)
                    self.usage[acp] = self.usage.get(acp, 0) + value
        for runtime_id, ref in tool_outputs.items():
            result = payloads.get(ref).get("result", {})
            meta = (result.get("Ok") or {}).get("_meta") or {}
            if call_id := meta.get(MCP_RESULT_ID):
                runtime_ids[call_id] = runtime_id
        # The prepared prompt includes the full input even when the wire request
        # sent only the new items with a previous_response_id.
        messages = [payloads.get(ref) for ref in prompt_items]
        return (
            list(calls.values()),
            messages if messages and all(messages) else None,
            origins,
            runtime_ids,
        )
