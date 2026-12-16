"""Read-only MCP over newline-delimited JSON-RPC on stdin/stdout."""

import argparse
import json
import math
import re
import sys
from collections.abc import Callable
from contextlib import redirect_stdout

PROTOCOL = "2025-06-18"
MAX_LINE = 65536
MAX_TEXT = 2048
ENGINES = ("gecko", "blink", "chromium", "webkit")
MODES = (
    "search",
    "find",
    "defs",
    "flag",
    "idl",
    "spec",
    "wpt",
    "news",
    "history",
    "brief",
    "owners",
    "diff",
    "perf",
    "interop",
    "bugs",
    "timeline",
)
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


def _tool(name: str) -> dict:
    source = {"type": "string", "enum": ["local", "remote"]}
    text = {"type": "string", "minLength": 1, "maxLength": MAX_TEXT}
    engine = {"type": "string", "enum": list(ENGINES)}
    if name == "doctor":
        properties = {"source": {"type": "string", "enum": ["remote"]}}
        required = ["source"]
    elif name == "read_file":
        properties = {"source": source, "engine": engine, "path": text}
        required = list(properties)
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
        if name == "compare":
            properties["mode"] = {"type": "string", "enum": list(MODES)}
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


def _validate(name, arguments):
    _require(isinstance(name, str) and name in TOOLS, "Unknown tool")
    schema = TOOLS[name]["inputSchema"]
    _require(
        isinstance(arguments, dict)
        and set(schema["required"]) <= arguments.keys() <= schema["properties"].keys()
    )
    for key, value in arguments.items():
        spec = schema["properties"][key]
        if key == "limit":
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


def _call(params, execute):
    _require(params.keys() <= {"name", "arguments", "_meta"})
    name = params.get("name")
    args = params.get("arguments")
    _validate(name, args)
    try:
        # Even accidental prints from a backend must stay off the protocol stream.
        with redirect_stdout(sys.stderr):
            data = execute(name, args)
        if not isinstance(data, dict):
            raise ValueError("expected a structured tool result")
        text = json.dumps(data, allow_nan=False)
    except (Exception, SystemExit):
        # Do not leak local paths, credentials or traceback details to clients.
        return {
            "isError": True,
            "content": [{"type": "text", "text": "Tool execution failed"}],
        }
    return {"content": [{"type": "text", "text": text}], "structuredContent": data}


class _Session:
    def __init__(self, execute: Execute):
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
                "serverInfo": {"name": "cross-engine", "version": "0.3.0"},
            }
        if self.state != "ready":
            raise _RPCError(-32002, "Server not initialized")
        if method == "tools/list":
            _require(params.keys() <= {"_meta"})
            return {"tools": list(TOOLS.values())}
        if method == "tools/call":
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


def cmd_mcp(argv: list[str], execute: Execute) -> int:
    parser = argparse.ArgumentParser(prog="cross-engine mcp", description=__doc__)
    parser.parse_args(argv)
    session = _Session(execute)
    stream = getattr(sys.stdin, "buffer", sys.stdin)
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
        print(json.dumps(reply, allow_nan=False), flush=True)
    return 0
