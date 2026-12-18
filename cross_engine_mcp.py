"""Read-only MCP over newline-delimited JSON-RPC on stdin/stdout."""

import argparse
import json
import math
import multiprocessing
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout

from cross_engine_common import ENGINES, ONLINE_ONLY, VERSION, PublicNote
from cross_engine_common import MODES as COMPARE_MODES

PROTOCOL = "2025-06-18"
MAX_LINE = 65536
MAX_TEXT = 2048
MODES = ("search", *COMPARE_MODES)
MAX_REPLY = 3 * 1024 * 1024
MAX_EXCERPT = 600
EOF_GRACE = 1.0
PUBLIC_ERROR = "Engine unavailable or request unsupported"
DESCRIPTIONS = {
    "compare": "Compare engine evidence in the selected mode (default search).",
    "search": "Search browser engine source code.",
    "read_file": "Read one repository-relative source file.",
    "perf": "Find performance tests, instrumentation and implementation evidence.",
    "interop": "Compare aligned wpt.fyi runs for a test or directory (remote only).",
    "timeline": "Research commit mentions and browser support dates (remote only).",
    "owners": "Find review and ownership evidence for a feature or path.",
    "bugs": "Find public bugs or issue references (remote only).",
    "doctor": "Probe public backend availability (remote only).",
}
Execute = Callable[[str, dict], dict]


def _tool(name: str, local_only=False) -> dict:
    sources = (
        ["local"]
        if local_only
        else ["remote"]
        if name in ONLINE_ONLY
        else ["local", "remote"]
    )
    source = {"type": "string", "enum": sources}
    text = {"type": "string", "minLength": 1, "maxLength": MAX_TEXT}
    engine = {"type": "string", "enum": list(ENGINES)}
    if name == "doctor":
        properties = {"source": {"type": "string", "enum": ["remote"]}}
        required = ["source"]
    elif name == "read_file":
        properties = {"source": source, "engine": engine, "path": text}
        required = list(properties)
        properties["start_line"] = {"type": "integer", "minimum": 1}
        properties["end_line"] = {"type": "integer", "minimum": 1}
        if not local_only:
            properties["ref"] = text
    else:
        properties = {
            "source": source,
            "query": text,
            "engines": {
                "type": "array",
                "minItems": 1,
                "maxItems": len(ENGINES),
                "uniqueItems": True,
                "items": engine,
            },
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        }
        if name in ("compare", "search", "perf", "owners"):
            properties["paths"] = {
                "type": "object",
                "properties": dict.fromkeys(ENGINES, text),
                "additionalProperties": False,
            }
        if name in ("compare", "search"):
            properties["include_vendored"] = {"type": "boolean"}
        if name in ("compare", "interop") and not local_only:
            properties["run_ids"] = {
                "type": "array",
                "minItems": 3,
                "maxItems": 3,
                "uniqueItems": True,
                "items": {"type": "integer", "minimum": 1},
            }
        if name in ("compare", "bugs"):
            properties["since"] = text
        if name == "compare":
            properties["mode"] = {
                "type": "string",
                "enum": [m for m in MODES if not local_only or m not in ONLINE_ONLY],
            }
        required = ["query", "source"]
    return {
        "name": name,
        "description": DESCRIPTIONS[name],
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    }


TOOLS = {name: _tool(name) for name in DESCRIPTIONS}


class _RPCError(Exception):
    def __init__(self, code: int, message: str):
        self.error = {"code": code, "message": message}


def _require(condition, message="Invalid parameters"):
    if not condition:
        raise _RPCError(-32602, message)


def _text(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_TEXT
        and value.strip()
        and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", value)
    )


def _validate(name, arguments, tools=TOOLS):
    _require(isinstance(name, str) and name in tools, "Unknown tool")
    schema = tools[name]["inputSchema"]
    _require(
        isinstance(arguments, dict)
        and set(schema["required"]) <= arguments.keys() <= schema["properties"].keys()
    )
    for key, value in arguments.items():
        spec = schema["properties"][key]
        if key == "run_ids":
            _require(
                isinstance(value, list)
                and len(value) == 3
                and all(type(i) is int and i > 0 for i in value)
                and len(set(value)) == 3
                and arguments.get("mode", name) == "interop"
            )
        elif key == "paths":
            _require(isinstance(value, dict) and value.keys() <= set(ENGINES))
            for path in value.values():
                _require(
                    _text(path)
                    and not re.search(r"[:\\%]", path)
                    and not {"", ".", "..", ".git", ".hg", ".svn"}.intersection(
                        path.lower().split("/")
                    )
                )
        elif key == "include_vendored":
            _require(type(value) is bool)
        elif key in ("start_line", "end_line"):
            _require(type(value) is int and value >= 1)
        elif key in ("ref", "since"):
            _require(_text(value) and not value.startswith("-"))
        elif key == "limit":
            _require(type(value) is int and 1 <= value <= 50)
        elif key == "engines":
            _require(
                isinstance(value, list)
                and 1 <= len(value) <= len(ENGINES)
                and all(e in ENGINES for e in value)
                and len(set(value)) == len(value)
            )
        elif key in ("query", "path"):
            _require(_text(value) and not value.strip().startswith("-"))
            if key == "path":
                _require(
                    not re.search(r"[:\\%]", value)
                    and not {"", ".", "..", ".git", ".hg", ".svn"}.intersection(
                        value.lower().split("/")
                    ),
                    "Expected a repository-relative file path",
                )
        else:
            _require(value in spec["enum"])

    mode = arguments.get("mode", name)
    if "since" in arguments:
        _require(mode in ("bugs", "news"))
    if "paths" in arguments:
        _require(arguments["paths"].keys() <= set(arguments.get("engines", ENGINES)))
        _require(
            mode
            in (
                "compare",
                "search",
                "defs",
                "find",
                "spec",
                "perf",
                "news",
                "owners",
                "idl",
                "diff",
                "brief",
            )
        )
    if "ref" in arguments:
        _require(
            arguments["source"] == "remote"
            and re.fullmatch(r"[\w./-]+", arguments["ref"])
            and ".." not in arguments["ref"]
        )
    _require(arguments.get("end_line", sys.maxsize) >= arguments.get("start_line", 1))


def _public_notes(notes):
    return list(
        dict.fromkeys(
            n.value if isinstance(n, PublicNote) else "Additional diagnostics omitted"
            for n in notes
        )
    )


def _public(data):
    """Redact service diagnostics after nested jobs have converted errors to data."""
    if isinstance(data, list):
        return [_public(v) for v in data]
    if not isinstance(data, dict):
        return data
    out = {}
    for k, v in data.items():
        if k == "members" and isinstance(v, dict) and "different" in data:
            # IDL members can themselves be named "notes" or "errors".
            out[k] = {member: _public(cells) for member, cells in v.items()}
        elif k == "errors" and isinstance(v, dict):
            out[k] = dict.fromkeys(v, PUBLIC_ERROR)
        elif k == "error" and isinstance(v, str) and v:
            out[k] = PUBLIC_ERROR
        elif k == "notes" and isinstance(v, list):
            out[k] = _public_notes(v)
        elif k == "notes" and isinstance(v, dict):
            out[k] = {engine: _public_notes(notes) for engine, notes in v.items()}
        elif (
            k == "text"
            and "path" in data
            and isinstance(v, str)
            and len(v) > MAX_EXCERPT
        ):
            out[k] = v[:MAX_EXCERPT] + "…"
            out["truncated"] = True
        else:
            out[k] = _public(v)
    return out


def _failure(message):
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def _call(params, execute):
    _require(params.keys() <= {"name", "arguments", "_meta"})
    name = params.get("name")
    args = params.get("arguments")
    _validate(name, args)
    try:
        # Even accidental prints from a backend must stay off the protocol stream.
        with redirect_stdout(sys.stderr):
            data = _public(execute(name, args))
        if not isinstance(data, dict):
            raise ValueError("expected a structured tool result")
        text = json.dumps(data, allow_nan=False)
    except (Exception, SystemExit):
        # Do not leak local paths, credentials or traceback details to clients.
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Tool execution failed"}],
        }
    reply = {"content": [{"type": "text", "text": text}], "structuredContent": data}
    if len(json.dumps(reply)) > MAX_REPLY:
        return _failure("Response too large. Narrow the query or request fewer lines.")
    if data.get("errors") and not data.get("results"):
        reply["isError"] = True
    return reply


class _Session:
    def __init__(self, execute: Execute, local_only=False, worker=None):
        self.tools = (
            {n: _tool(n, True) for n in TOOLS if n not in ONLINE_ONLY | {"doctor"}}
            if local_only
            else TOOLS
        )
        self.worker = worker
        self.execute = execute
        self.state = "new"

    def handle(self, message):
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or not _text(message.get("method"))
            or message.keys() - {"jsonrpc", "method", "params", "id"}
            or (
                "id" in message
                and type(message["id"]) is not int
                and not _text(message["id"])
            )
        ):
            raise _RPCError(-32600, "Invalid request")
        method = message["method"]
        params = message.get("params", {})
        if "id" not in message:
            if (
                method == "notifications/initialized"
                and self.state == "starting"
                and isinstance(params, dict)
                and params.keys() <= {"_meta"}
                and isinstance(params.get("_meta", {}), dict)
            ):
                self.state = "ready"
            if (
                method == "notifications/cancelled"
                and self.worker
                and isinstance(params, dict)
            ):
                self.worker.cancel(params.get("requestId"))
            return None
        _require(isinstance(params, dict) and isinstance(params.get("_meta", {}), dict))
        if method == "ping":
            _require(params.keys() <= {"_meta"})
            return {}
        if method == "initialize":
            if self.state != "new":
                raise _RPCError(-32600, "Already initialized")
            info = params.get("clientInfo")
            _require(
                params.keys()
                <= {"_meta", "protocolVersion", "clientInfo", "capabilities"}
                and _text(params.get("protocolVersion"))
                and isinstance(params.get("capabilities"), dict)
                and isinstance(info, dict)
                and _text(info.get("name"))
                and _text(info.get("version"))
            )
            self.state = "starting"
            return {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "cross-engine", "version": VERSION},
            }
        if self.state != "ready":
            raise _RPCError(-32002, "Server not initialized")
        if method == "tools/list":
            _require(params.keys() <= {"_meta"})
            return {"tools": list(self.tools.values())}
        if method == "tools/call":
            _require(params.keys() <= {"name", "arguments", "_meta"})
            _validate(params.get("name"), params.get("arguments"), self.tools)
            if self.worker:
                self.worker.submit(message["id"], params)
                return None
            return _call(params, self.execute)
        raise _RPCError(-32601, "Method not found")


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _child(pipe, execute, params):
    if os.name == "posix":
        os.setsid()
    # redirect_stdout alone cannot intercept subprocesses or native writes.
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    with pipe:
        pipe.send(_call(params, execute))


class _Workers:
    """Bound outstanding work and isolate blocking provider calls from stdin."""

    def __init__(self, execute, timeout):
        self.execute = execute
        self.timeout = timeout
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.pending = {}
        self.lock = threading.Condition()

    def shutdown(self):
        # Short piped calls can finish after stdin closes. Don't wait for a
        # full provider deadline when a client disconnects mid-search.
        with self.lock:
            if not self.lock.wait_for(lambda: not self.pending, timeout=EOF_GRACE):
                for event in self.pending.values():
                    event.set()
        self.pool.shutdown(cancel_futures=True)

    def cancel(self, ident):
        if type(ident) in (str, int):
            with self.lock:
                if event := self.pending.get(ident):
                    event.set()

    def submit(self, ident, params):
        with self.lock:
            if ident in self.pending or len(self.pending) >= 8:
                raise _RPCError(-32000, "Server busy or duplicate request")
            event = threading.Event()
            self.pending[ident] = event
        self.pool.submit(
            self.run, ident, params, event, time.monotonic() + self.timeout
        )

    def run(self, ident, params, event, deadline):
        result = _failure("Tool execution failed")
        try:
            if event.is_set() or time.monotonic() >= deadline:
                result = _failure("Cancelled or timed out")
                return
            ctx = multiprocessing.get_context("spawn")
            reader, writer = ctx.Pipe(duplex=False)
            with reader, writer:
                proc = ctx.Process(target=_child, args=(writer, self.execute, params))
                proc.start()
                writer.close()
                try:
                    while True:
                        if event.is_set() or time.monotonic() >= deadline:
                            result = _failure("Cancelled or timed out")
                            break
                        if reader.poll(0.05):
                            result = reader.recv()
                            break
                finally:
                    proc.join(0.1)
                    if proc.is_alive():
                        if os.name == "posix" and os.getpgid(proc.pid) == proc.pid:
                            os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            proc.kill()
                        proc.join()
                    proc.close()
        except (EOFError, OSError, ValueError):
            pass
        finally:
            with self.lock:
                self.pending.pop(ident, None)
                self.lock.notify_all()
                if not event.is_set():
                    _emit({"jsonrpc": "2.0", "id": ident, "result": result})


_write_lock = threading.Lock()


def _emit(reply):
    with _write_lock:
        print(json.dumps(reply, allow_nan=False), flush=True)


def cmd_mcp(argv: list[str], execute: Execute, *, local_only=False, timeout=120) -> int:
    parser = argparse.ArgumentParser(prog="cross-engine mcp", description=__doc__)
    parser.parse_args(argv)
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    worker = _Workers(execute, timeout) if stream is not sys.stdin else None
    try:
        return _serve(stream, _Session(execute, local_only, worker))
    finally:
        if worker:
            worker.shutdown()


def _serve(stream, session):
    while line := stream.readline(MAX_LINE + 1):
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            if len(line) > MAX_LINE:
                newline = b"\n" if isinstance(line, bytes) else "\n"
                while line and not line.endswith(newline):
                    line = stream.readline(MAX_LINE + 1)
                raise _RPCError(-32600, "Request too large")
            if isinstance(line, bytes):
                line = line.decode("utf-8")
            message = json.loads(
                line,
                object_pairs_hook=_object,
                parse_constant=_number,
                parse_float=_number,
            )
            if isinstance(message, dict):
                ident = message.get("id")
                if type(ident) is int or _text(ident):
                    reply["id"] = ident
            result = session.handle(message)
            if result is None:
                continue
            reply["result"] = result
        except (ValueError, RecursionError):
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except _RPCError as exc:
            reply["error"] = exc.error
        _emit(reply)
    return 0
