"""Run a routed worker and expose its inbox and outbox to source adapters."""

import argparse
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
from uuid import UUID


def agy_command():
    # The supervisor supplies the resolved executable and profile settings
    # after env-exec applies the profile environment. Request data cannot
    # name executables, add options, or change the CLI's permission mode.
    executable = Path(os.environ["AGENT_BOX_ROUTED_AGY_BIN"])
    if not executable.is_absolute() or executable.name != "agy":
        raise ValueError("expected the supervisor's Antigravity executable")
    command = [str(executable), "--input-format", "stream-json", "--output-format", "stream-json",
               "--disable-slash-commands"]
    model = os.environ.get("AGENT_BOX_ROUTED_AGY_MODEL", "")
    if model:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._/:-]{0,199}", model):
            raise ValueError("invalid Antigravity model")
        command.append("--model=" + model)
    effort = os.environ.get("AGENT_BOX_ROUTED_AGY_EFFORT", "")
    if effort:
        if effort not in ("low", "medium", "high", "xhigh", "max"):
            raise ValueError("invalid Antigravity effort")
        command.append("--effort=" + effort)
    if os.environ.get("AGENT_BOX_ROUTED_AGY_SKIP") == "true":
        command.append("--dangerously-skip-permissions")
    return command


def agy_turn(thread, prompt):
    command = agy_command()
    if thread:
        # The native CLI's only data-derived argument is a canonical UUID
        # attached to its option with '=', never an independent token.
        command.append("--conversation=" + str(UUID(thread)))
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, encoding="utf-8") as process:
        try:
            if not select.select([process.stdout], [], [], 60)[0]:
                raise RuntimeError("Antigravity timed out during startup")
            init = json.loads(process.stdout.readline())
            if init.get("event") != "init" or not isinstance(init.get("conversation_id"), str):
                raise RuntimeError("Antigravity did not initialize a conversation")
            native_id = str(UUID(init["conversation_id"]))
            if thread and thread != native_id:
                raise RuntimeError("Antigravity did not open the requested conversation")
            process.stdin.write(json.dumps({"event": "user", "message": {"content": prompt}}) + "\n")
            process.stdin.close()
            result = None
            for line in process.stdout:
                event = json.loads(line)
                if event.get("event") == "result":
                    result = event.get("result")
            code = process.wait()
        finally:
            if process.poll() is None:
                process.kill()
    if code or not result or result.get("status") != "SUCCESS":
        detail = (result or {}).get("error") or "no successful result"
        raise RuntimeError("Antigravity: %s" % str(detail)[:250])
    reply = result.get("response")
    if not isinstance(reply, str) or not reply.strip():
        raise RuntimeError("Antigravity returned an empty response")
    return native_id, reply.strip()


def run_next(queue, route):
    job = queue.next_turn(route)
    if job is None:
        return False
    print("Starting routed turn %d" % job["seq"], flush=True)
    try:
        native_id, reply = agy_turn(queue.conversation(route), job["prompt"])
    except (OSError, ValueError, RuntimeError) as error:
        print("Antigravity turn failed: %r" % str(error), file=sys.stderr, flush=True)
        queue.finish(route, job["seq"], error="turn_failed")
    else:
        queue.finish(route, job["seq"], native_id=native_id, reply=reply)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("run", help="run the supervised Antigravity worker").add_argument("route")
    submit = verbs.add_parser("submit", help="queue a JSON message_id and prompt from stdin")
    submit.add_argument("route")
    submit.add_argument("source")
    verbs.add_parser("poll", help="read unconfirmed events for a source").add_argument("source")
    confirm = verbs.add_parser("confirm", help="confirm an event after adapter delivery")
    confirm.add_argument("source")
    confirm.add_argument("seq", type=int)
    confirm.add_argument("--delivered", action="store_true")
    verbs.add_parser("discard", help="remove a source's queued turns and results").add_argument("source")
    args = parser.parse_args()
    with RoutedQueue(Path.home()) as queue:
        if args.verb == "run":
            agy_command()  # Fail at startup if launched without supervisor settings.
            with queue.lock(args.route):
                while True:
                    if not run_next(queue, args.route):
                        time.sleep(1)
        elif args.verb == "submit":
            request = json.loads(sys.stdin.read(2_000_000))
            queue.submit(args.route, args.source, request["message_id"], request["prompt"])
        elif args.verb == "poll":
            print(json.dumps(queue.poll(args.source)))
        elif args.verb == "confirm":
            queue.confirm(args.source, args.seq, delivered=args.delivered)
        elif args.verb == "discard":
            queue.discard(args.source)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        sys.exit("agent-box-routed-worker: %s" % error)
