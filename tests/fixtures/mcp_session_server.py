"""Small stdio server for workflow, relaunch-race, and EOF shutdown tests."""

import json
import signal
import sys
from pathlib import Path

counter = Path(sys.argv[1])
starts = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(starts))
elicitation = "--elicit" in sys.argv
relaunch_failure = "--fail-relaunch" in sys.argv and starts > 1
pending = None


def send(value):
    print(json.dumps({"jsonrpc": "2.0", **value}), flush=True)


def reply(request):
    name = request["params"]["name"]
    if relaunch_failure or name == "fail":
        result = {
            "isError": True,
            "content": [{"type": "text", "text": "NSOSStatusErrorDomain Code=-600 procNotFound"}],
        }
    else:
        result = {"content": [{"type": "text", "text": name}]}
    send({"id": request["id"], "result": result})


for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method == "initialize":
        send({"id": message["id"], "result": {"protocolVersion": "2024-11-05"}})
    elif method == "tools/list":
        send({"id": message["id"], "result": {"tools": []}})
    elif method == "tools/call":
        if elicitation:
            pending = message
            elicitation = False
            send({"id": 3, "method": "elicitation/create", "params": {}})
        else:
            reply(message)
    elif pending and "result" in message:
        if message["result"].get("action") != "accept":
            raise RuntimeError("elicitation was not accepted")
        reply(pending)
        pending = None

counter.with_suffix(".eof").write_text("closed")
if "--ignore-eof" in sys.argv:
    signal.pause()
