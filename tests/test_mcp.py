"""Protocol and tool-boundary tests with no real backends."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from cross_engine_common import PublicNote
from cross_engine_mcp import MAX_LINE, PROTOCOL, cmd_mcp


def request(method, params=None, ident=1):
    msg = {"jsonrpc": "2.0", "method": method, "id": ident}
    if params is not None:
        msg["params"] = params
    return msg


def call(name, **arguments):
    return request("tools/call", {"name": name, "arguments": arguments})


INIT = request(
    "initialize",
    {
        "protocolVersion": PROTOCOL,
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
)
READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.execute = Mock(return_value={"schema_version": 1, "results": []})

    def session(self, *messages):
        text = "".join(
            (msg if isinstance(msg, str) else json.dumps(msg)) + "\n"
            for msg in messages
        )
        with (
            patch("sys.stdin", io.StringIO(text)),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cmd_mcp([], self.execute), 0)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_lifecycle(self):
        init, ping, listing = self.session(
            INIT, request("ping", ident="ping"), READY, request("tools/list")
        )
        self.assertEqual(init["result"]["protocolVersion"], PROTOCOL)
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": "ping", "result": {}})
        tools = listing["result"]["tools"]
        self.assertEqual(
            {tool["name"] for tool in tools},
            {
                "search",
                "compare",
                "perf",
                "interop",
                "read_file",
                "owners",
                "timeline",
                "bugs",
                "doctor",
            },
        )
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
            self.assertIn("source", tool["inputSchema"]["required"])

    def test_structured_content_and_stdout(self):
        def execute(name, args):
            print("backend logging")
            return {"schema_version": 1, "name": name, "arguments": args}

        self.execute.side_effect = execute
        args = dict(
            source="local", engines=["gecko"], limit=50, mode="defs", query="Observer"
        )
        _, compare, read, doctor = self.session(
            INIT,
            READY,
            call("compare", **args),
            call("read_file", engine="blink", source="local", path="a/file.cc"),
            call("doctor", source="remote"),
        )
        self.execute.assert_any_call("compare", args)
        for reply in compare, read, doctor:
            result = reply["result"]
            self.assertEqual(
                result["structuredContent"], json.loads(result["content"][0]["text"])
            )

    def test_no_side_effects_before_initialization_or_from_notifications(self):
        tool = call("doctor", source="remote")
        notification = tool.copy()
        del notification["id"]
        before, _, pending, repeated, unknown = self.session(
            tool, INIT, tool, READY, notification, INIT, request("resources/write")
        )
        self.assertEqual(before["error"]["code"], -32002)
        self.assertEqual(pending["error"]["code"], -32002)
        self.assertEqual(repeated["error"]["code"], -32600)
        self.assertEqual(unknown["error"]["code"], -32601)
        self.execute.assert_not_called()

    def test_invalid_arguments(self):
        bad = [
            call("unknown"),
            call("doctor"),
            call("doctor", source="local"),
            call("compare", source="remote", query="x", mode="exec"),
            call("search", query="no source"),
        ]
        for extra in (
            {"engines": []},
            {"engines": ["gecko", "gecko"]},
            {"engines": ["unknown"]},
            {"limit": False},
            {"limit": 51},
            {"limit": 0},
            {"limit": 1.5},
            {"mode": "search"},
            {"root": "/tmp"},
            {"url": "https://example.com"},
            {"_meta": {"root": "/tmp"}},
        ):
            bad.append(call("search", source="remote", query="q", **extra))
        for query in ("", "  ", "a\x00", "a\n", "--root", "x" * 2049):
            bad.append(call("search", source="local", query=query))
        for path in (
            "../foo",
            "a/../foo",
            "/tmp/foo",
            ".git/config",
            "x\\y",
            "https://host/file",
            "a/%2e%2e/x",
        ):
            bad.append(call("read_file", engine="webkit", source="local", path=path))
        for reply in self.session(INIT, READY, *bad)[1:]:
            self.assertEqual(reply["error"]["code"], -32602)
        self.execute.assert_not_called()

    def test_bad_input_recovery(self):
        responses = self.session(
            "x" * MAX_LINE,
            "{",
            [],
            request("ping", ident=True),
            '{"id":1,"id":2}',
            '{"number":NaN}',
            '{"number":1e999}',
            request("ping"),
        )
        self.assertEqual(
            [r["error"]["code"] for r in responses[:-1]],
            [-32600, -32700, -32600, -32600, -32700, -32700, -32700],
        )
        self.assertIn("result", responses[-1])

    def test_exit_from_backend_is_a_tool_error(self):
        self.execute.side_effect = SystemExit(2)
        _, failure, ping = self.session(
            INIT, READY, call("doctor", source="remote"), request("ping")
        )
        self.assertTrue(failure["result"]["isError"])
        self.assertIn("result", ping)

    def test_failure_does_not_leak_or_stop(self):
        self.execute.side_effect = RuntimeError("private path")
        _, failure, ping = self.session(
            INIT, READY, call("doctor", source="remote"), request("ping")
        )
        self.assertTrue(failure["result"]["isError"])
        self.assertNotIn("private path", str(failure))
        self.assertIn("result", ping)

    def test_only_public_diagnostics_cross_the_boundary(self):
        secret = "lookup('/private/secret')"
        self.execute.return_value = {
            "notes": {"gecko": [PublicNote.IDL_SEARCH, secret]},
            "engines": {"gecko": {"idl": {"notes": [secret], "error": secret}}},
            "checks": [{"notes": [secret], "errors": {"webkit": secret}}],
            "diff": {"different": [], "members": {"notes": {"gecko": "present"}}},
        }
        _, reply = self.session(INIT, READY, call("doctor", source="remote"))
        self.assertNotIn("secret", str(reply))
        data = reply["result"]["structuredContent"]
        self.assertIn(PublicNote.IDL_SEARCH, data["notes"]["gecko"])
        self.assertEqual(data["diff"], self.execute.return_value["diff"])
        self.assertEqual(data, json.loads(reply["result"]["content"][0]["text"]))


class ServerIntegration(unittest.TestCase):
    def test_startup_root_and_cli_parity(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        import cross_engine as cli

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "demo.cpp").write_text("class Example {};")
            (root / "outside").symlink_to(Path(tmp))
            (Path(tmp) / "file").write_text("outside repo")
            local = dict(source="local", engine="gecko")
            messages = [
                INIT,
                READY,
                call("read_file", **local, path="demo.cpp"),
                call("read_file", **local, path="outside/file"),
                call("read_file", **local, path="demo.cpp", root=tmp),
                call("search", source="local", query="Example", engines=["gecko"]),
                call(
                    "compare",
                    source="local",
                    query="Example",
                    engines=["gecko"],
                    mode="timeline",
                ),
                call("read_file", source="local", engine="webkit", path="demo.cpp"),
            ]
            stream = io.StringIO("".join(json.dumps(m) + "\n" for m in messages))
            with (
                patch("sys.stdin", stream),
                patch.dict("os.environ", {}, clear=True),
                patch("urllib.request.urlopen", side_effect=AssertionError("offline")),
                redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(cli.main(["mcp", "--gecko-root", str(root)]), 0)
            _, read, blocked, invalid, search, unsupported, missing = [
                json.loads(line) for line in out.getvalue().splitlines()
            ]
            self.assertEqual(
                read["result"]["structuredContent"]["content"], "class Example {};"
            )
            self.assertTrue(blocked["result"]["isError"])
            self.assertTrue(missing["result"]["isError"])
            self.assertEqual(invalid["error"]["code"], -32602)
            self.assertIn("gecko", unsupported["result"]["structuredContent"]["errors"])
            self.assertNotIn("outside repo", out.getvalue())
            self.assertNotIn(tmp, str(search))
            with redirect_stdout(io.StringIO()) as cli_out:
                cli.main(
                    [
                        "compare",
                        "--local",
                        "--gecko-root",
                        str(root),
                        "--engines",
                        "gecko",
                        "--json",
                        "Example",
                    ]
                )
            self.assertEqual(
                search["result"]["structuredContent"], json.loads(cli_out.getvalue())
            )

    def test_modes_match(self):
        import cross_engine as cli
        import cross_engine_mcp as mcp

        self.assertEqual(set(mcp.MODES), {"search", *cli.MODES})
