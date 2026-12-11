#!/usr/bin/env python3
"""A second source can submit to and receive from the same native session."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


SRC = Path(__file__).resolve().parent.parent / "modules/src"
ROUTE = "a" * 32
NATIVE = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
STUB = """
import json
import sys
from pathlib import Path
from os import environ

log = Path(environ["HOME"]) / "agy-calls.jsonl"
thread = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
print(json.dumps({"event": "init", "conversation_id": thread}), flush=True)
message = json.loads(sys.stdin.readline())["message"]["content"]
with log.open("a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "prompt": message}) + "\\n")
response = {"status": "SUCCESS", "response": message}
print(json.dumps({"event": "result", "result": response}))
"""


class RoutedWorkerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.worker = self.home / "worker.py"
        self.worker.write_text((SRC / "lib/routed-worker.py").read_text() + "\n\n"
                               + (SRC / "routed-worker-cli.py").read_text())
        agy = self.home / "agy"
        agy.write_text("#!" + sys.executable + "\n" + STUB)
        agy.chmod(0o700)
        self.env = {"HOME": str(self.home), "AGENT_BOX_ROUTED_AGY_BIN": str(agy),
                    "AGENT_BOX_ROUTED_AGY_MODEL": "gemini-4-hydrogen-low",
                    "AGENT_BOX_ROUTED_AGY_EFFORT": "low"}

    def call(self, *args, data=None):
        return subprocess.run([sys.executable, str(self.worker), *args], env=self.env,
                              text=True, input=data, capture_output=True, check=True, timeout=10)

    def submit(self, source, text):
        self.call("submit", ROUTE, source, data=json.dumps({"message_id": "same-id", "prompt": text}))

    def poll(self, source):
        return json.loads(self.call("poll", source).stdout)

    def ready(self, source):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            results = [row for row in self.poll(source) if row["status"] == "ready"]
            if results:
                return results[0]
            time.sleep(0.05)
        self.fail("worker never returned a result for " + source)

    def run_turn(self, source):
        process = subprocess.Popen([sys.executable, str(self.worker), "run", ROUTE],
                                   env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            return self.ready(source)
        finally:
            process.terminate()
            _, error = process.communicate(timeout=5)
            self.assertEqual(error, b"")

    def test_two_sources_share_native_session_and_retry_their_own_replies(self):
        self.submit("adapter-a", "First message")
        self.submit("adapter-a", "Duplicate")
        first = self.run_turn("adapter-a")
        self.assertEqual(first["reply"], "First message")
        self.assertEqual(self.poll("adapter-b"), [])

        # Leave the first reply unconfirmed. It stays available even after a
        # worker restart, while another adapter can send the next turn.
        followup = "Second message\n/quit"
        self.submit("adapter-b", followup)
        second = self.run_turn("adapter-b")
        self.assertEqual(second["reply"], followup)
        self.assertEqual(second["message_id"], first["message_id"])
        self.assertEqual(self.poll("adapter-a"), [first])
        self.call("confirm", "adapter-b", str(first["seq"]), "--delivered")
        self.assertEqual(self.poll("adapter-a"), [first])

        self.call("discard", "adapter-a")
        self.assertEqual(self.poll("adapter-a"), [])
        self.assertEqual(self.poll("adapter-b"), [second])
        self.call("confirm", "adapter-b", str(second["seq"]), "--delivered")
        self.submit("adapter-b", "Duplicate after delivery")
        self.assertEqual(self.poll("adapter-b"), [])

        calls = [json.loads(line) for line in (self.home / "agy-calls.jsonl").read_text().splitlines()]
        self.assertEqual([call["prompt"] for call in calls], ["First message", followup])
        expected_options = ["--input-format", "stream-json", "--output-format", "stream-json",
                            "--disable-slash-commands", "--model=gemini-4-hydrogen-low", "--effort=low"]
        self.assertEqual(calls[0]["argv"], expected_options)
        self.assertEqual(calls[1]["argv"], expected_options + ["--conversation=" + NATIVE])


if __name__ == "__main__":
    unittest.main()
