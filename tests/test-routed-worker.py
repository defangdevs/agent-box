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
mode = (Path(environ["HOME"]) / "mode").read_text().strip() if (Path(environ["HOME"]) / "mode").exists() else ""
if mode == "stall":
    sys.stdout.write("{")
    sys.stdout.flush()
    import time
    time.sleep(60)
if mode == "string-result":
    print(json.dumps({"event": "result", "result": "failed"}))
    sys.exit(0)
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
        self.env = {"HOME": str(self.home), "ROUTED_AGY_BIN": str(agy),
                    "ROUTED_AGY_MODEL": "gemini-4-hydrogen-low",
                    "ROUTED_AGY_EFFORT": "low"}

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

    def failed_turn(self, source):
        """Run the worker until SOURCE's turn finishes with an error; the worker must survive it."""
        process = subprocess.Popen([sys.executable, str(self.worker), "run", ROUTE],
                                   env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                rows = [row for row in self.poll(source) if row["status"] == "ready"]
                if rows:
                    self.assertEqual(rows[0]["error"], "turn_failed")
                    self.assertIsNone(process.poll(), "the worker exited on a bad turn")
                    self.call("confirm", source, str(rows[0]["seq"]), "--delivered")
                    return
                time.sleep(0.05)
            self.fail("the failed turn was never reported")
        finally:
            process.terminate()
            process.communicate(timeout=5)

    def test_stalled_cli_times_out_and_keeps_its_conversation(self):
        (self.home / "mode").write_text("stall")
        self.env["ROUTED_AGY_TURN_SECONDS"] = "2"
        self.submit("adapter-a", "Hang")
        self.failed_turn("adapter-a")
        # The conversation opened before the turn failed, so the next turn resumes it.
        (self.home / "mode").write_text("")
        self.submit("adapter-b", "After the stall")
        self.assertEqual(self.run_turn("adapter-b")["reply"], "After the stall")
        calls = [json.loads(line) for line in (self.home / "agy-calls.jsonl").read_text().splitlines()]
        self.assertIn("--conversation=" + NATIVE, calls[-1]["argv"])

    def test_result_that_is_not_an_object_fails_only_that_turn(self):
        (self.home / "mode").write_text("string-result")
        self.submit("adapter-a", "Bad result")
        self.failed_turn("adapter-a")

    def test_executable_name_is_free_but_must_be_absolute(self):
        renamed = self.home / "antigravity-wrapper"
        (self.home / "agy").rename(renamed)
        self.env["ROUTED_AGY_BIN"] = str(renamed)
        self.submit("adapter-a", "Renamed")
        self.assertEqual(self.run_turn("adapter-a")["reply"], "Renamed")
        self.env["ROUTED_AGY_BIN"] = "agy"
        result = subprocess.run([sys.executable, str(self.worker), "run", ROUTE], env=self.env,
                                text=True, capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)

    def test_escaped_prompt_larger_than_two_million_characters_is_accepted(self):
        prompt = "\U0001F600" * 166_667  # 2,000,000+ characters once JSON-escaped
        data = json.dumps({"message_id": "big", "prompt": prompt})
        self.assertGreater(len(data), 2_000_000)
        self.call("submit", ROUTE, "adapter-a", data=data)
        import sqlite3
        db = sqlite3.connect(self.home / ".local/state/agent-box/routed-worker/queue.sqlite3")
        self.assertEqual(db.execute("SELECT length(prompt) FROM turns").fetchone()[0], 166_667)
        db.close()


if __name__ == "__main__":
    unittest.main()
