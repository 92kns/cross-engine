"""Exercise real stdio, spawned workers and their local subprocesses."""

import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_mcp import INIT, READY, call, request

import cross_engine as cli


def cancel(ident):
    return {
        "jsonrpc": "2.0",
        "method": "notifications/cancelled",
        "params": {"requestId": ident},
    }


@unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
class StdioProcesses(unittest.TestCase):
    def start(self, timeout=30):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "dom").mkdir()
        # Stand-ins block deterministically after recording their worker and
        # subprocess IDs. Never depend on the size or speed of a real checkout.
        for name in ("git", "rg"):
            script = self.root / name
            script.write_text(
                '#!/bin/sh\necho "$PPID $$" > "$PROBE_DIR/${0##*/}.$$"\nexec sleep 30\n'
            )
            script.chmod(0o700)
        self.server = subprocess.Popen(
            [
                sys.executable,
                "-B",
                cli.__file__,
                "mcp",
                "--local-only",
                "--gecko-root",
                str(self.root),
                "--timeout",
                str(timeout),
            ],
            env={
                **os.environ,
                "PATH": f"{self.root}:{os.environ['PATH']}",
                "PROBE_DIR": str(self.root),
            },
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self.addCleanup(self.cleanup)
        self.send(INIT, READY)
        self.assertEqual(self.receive()["id"], 1)

    def cleanup(self):
        if self.server.poll() is None:
            self.server.stdin.close()
            try:
                self.server.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait()
        for stream in (self.server.stdin, self.server.stdout, self.server.stderr):
            stream.close()

    def send(self, *messages):
        for msg in messages:
            self.server.stdin.write((json.dumps(msg) + "\n").encode())

    def receive(self):
        self.assertTrue(select.select([self.server.stdout], [], [], 6)[0])
        reply = json.loads(self.server.stdout.readline())
        self.assertEqual(reply["jsonrpc"], "2.0")
        return reply

    def search(self, ident):
        self.send(
            dict(call("search", source="local", engines=["gecko"], query="X"), id=ident)
        )

    def started(self, pattern, count):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            pids = [
                int(i) for p in self.root.glob(pattern) for i in p.read_text().split()
            ]
            if len(pids) == count * 2:
                return pids
            time.sleep(0.02)
        self.fail(f"expected {count} {pattern} subprocesses")

    def finish(self, pids):
        self.server.stdin.close()
        self.assertEqual(self.server.wait(timeout=4), 0)
        self.assertEqual(self.server.stdout.read(), b"")
        self.assertEqual(self.server.stderr.read(), b"")
        deadline = time.monotonic() + 2
        for pid in pids:
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                if time.monotonic() > deadline:
                    self.fail(f"process {pid} still present")
                time.sleep(0.02)

    def test_disconnect_during_search(self):
        self.start()
        self.search(2)
        self.finish(self.started("rg.*", 1))

    def test_cancel_queued_and_running(self):
        self.start()
        self.search(2)
        self.search(3)
        pids = self.started("rg.*", 2)
        self.search(4)
        self.send(cancel(4), cancel(2), cancel(3), request("ping", ident=5))
        self.assertEqual(self.receive()["id"], 5)
        self.finish(pids)
        self.assertEqual(len(list(self.root.glob("rg.*"))), 2)

    def test_timeout_during_git_and_ripgrep(self):
        self.start(timeout=2)
        (self.root / ".git").mkdir()
        self.search(2)
        self.send(
            dict(
                call(
                    "compare",
                    source="local",
                    mode="news",
                    query="X",
                    paths={"gecko": "dom"},
                    engines=["gecko"],
                ),
                id=3,
            )
        )
        pids = self.started("rg.*", 1) + self.started("git.*", 1)
        replies = [self.receive(), self.receive()]
        self.assertEqual({r["id"] for r in replies}, {2, 3})
        for reply in replies:
            self.assertTrue(reply["result"]["isError"])
            self.assertIn("timed out", reply["result"]["content"][0]["text"])
        self.send(request("ping", ident=4))
        self.assertEqual(self.receive()["id"], 4)
        self.finish(pids)
