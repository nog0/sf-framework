from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
from pathlib import Path
from threading import Event
from time import monotonic

from sf_framework.core import EpisodeCancelled

QUERY_TIMEOUT = 120
MCP_MAX_TYPED_QUERIES = 10


class QmdQueryError(ValueError):
    pass


class QmdTransportError(RuntimeError):
    pass


def query_arguments(query: str) -> dict:
    arguments = {"collections": ["experience"], "limit": 500, "minScore": 0, "rerank": True}
    lines = [(number, line.strip()) for number, line in enumerate(query.split("\n"), 1) if line.strip()]
    searches = []
    for number, line in lines:
        prefix, separator, text = line.partition(":")
        kind = prefix.lower()
        if not separator or kind not in {"lex", "vec", "hyde", "intent", "expand"}:
            if len(lines) == 1:
                return {**arguments, "query": query}
            raise QmdQueryError(f"Line {number} needs a lex:, vec:, hyde:, or intent: prefix")
        text = text.strip()
        if not text:
            raise QmdQueryError(f"Line {number} ({kind}:) must include text")
        if kind == "expand":
            if len(lines) != 1:
                raise QmdQueryError("expand: must be used as a standalone query")
            return {**arguments, "query": query}
        if kind == "intent":
            if "intent" in arguments:
                raise QmdQueryError("Provide at most one intent: line")
            arguments["intent"] = text
        else:
            searches.append({"type": kind, "query": text})
    if not searches:
        raise QmdQueryError("Provide at least one lex:, vec:, or hyde: line with intent:")
    return {**arguments, "searches": searches}


def check_cancelled(stop_event: Event | None) -> None:
    if stop_event is not None and stop_event.is_set():
        raise EpisodeCancelled("Evaluation interrupted by the coordinator")


class QmdMcp:
    """A single stdio session. Its owner serializes requests and index updates."""

    def __init__(self, binary: str, directory: Path, deadline: float, stop_event: Event | None):
        self._stderr = directory / "qmd-mcp.stderr.log"
        self._sequence = 0
        self._buffer = b""
        with self._stderr.open("wb") as stderr:
            self._process = subprocess.Popen(
                [binary, "mcp"],
                cwd=directory,
                env={**os.environ, "PWD": str(directory)},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                start_new_session=True,
            )
        try:
            self._request(
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "sf-framework", "version": "1"},
                },
                deadline,
                stop_event,
            )
            self._send({"method": "notifications/initialized"})
        except BaseException:
            self.close()
            raise

    def _unexpected_exit(self) -> QmdTransportError:
        with self._stderr.open("rb") as log:
            log.seek(max(0, self._stderr.stat().st_size - 4096))
            detail = log.read().decode("utf-8", errors="replace").strip()
        return QmdTransportError(f"QMD MCP process disconnected{': ' + detail if detail else ''}")

    def _send(self, message: dict) -> None:
        if self._process.poll() is not None:
            raise self._unexpected_exit()
        data = json.dumps({"jsonrpc": "2.0", **message}) + "\n"
        try:
            self._process.stdin.write(data.encode("utf-8"))
            self._process.stdin.flush()
        except BrokenPipeError as exc:
            raise self._unexpected_exit() from exc

    def _receive(self, deadline: float, stop_event: Event | None) -> dict:
        stream = self._process.stdout
        with selectors.DefaultSelector() as selector:
            selector.register(stream, selectors.EVENT_READ)
            while b"\n" not in self._buffer:
                check_cancelled(stop_event)
                if self._process.poll() is not None:
                    raise self._unexpected_exit()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("QMD MCP request timed out")
                if selector.select(min(remaining, 0.25)):
                    chunk = os.read(stream.fileno(), 65536)
                    if not chunk:
                        raise self._unexpected_exit()
                    self._buffer += chunk
        line, self._buffer = self._buffer.split(b"\n", 1)
        try:
            response = json.loads(line)
        except ValueError as exc:
            raise QmdTransportError("QMD MCP returned invalid JSON") from exc
        if not isinstance(response, dict):
            raise QmdTransportError("QMD MCP returned an invalid message")
        return response

    def _request(self, method: str, params: dict, deadline: float, stop_event: Event | None) -> dict:
        self._sequence += 1
        self._send({"id": self._sequence, "method": method, "params": params})
        while True:
            message = self._receive(deadline, stop_event)
            if message.get("id") != self._sequence or "method" in message:
                continue
            if "error" in message or not isinstance(message.get("result"), dict):
                raise QmdTransportError(f"QMD MCP {method} returned an error: {message.get('error')}")
            return message["result"]

    def search(self, arguments: dict, deadline: float, stop_event: Event | None) -> list[dict]:
        result = self._request("tools/call", {"name": "query", "arguments": arguments}, deadline, stop_event)
        if result.get("isError"):
            content = result.get("content") or [{}]
            raise QmdQueryError(content[0].get("text", "QMD rejected the query"))
        payload = result.get("structuredContent")
        rows = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("file"), str) for row in rows
        ):
            raise QmdTransportError("QMD MCP query returned invalid results")
        return rows

    def close(self) -> None:
        process = self._process
        try:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
            if process.poll() is not None:
                # The QMD launcher can exit while its Node child still owns the pipes.
                self._signal_group(signal.SIGTERM)
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    process.wait(timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    self._signal_group(sig)
            process.wait()
        finally:
            process.stdout.close()

    def _signal_group(self, sig: int) -> None:
        try:
            os.killpg(self._process.pid, sig)
        except ProcessLookupError:
            pass
