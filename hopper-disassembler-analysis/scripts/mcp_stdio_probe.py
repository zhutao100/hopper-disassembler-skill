#!/usr/bin/env python3
"""Probe a JSON-lines stdio MCP process with an optional ordered tool workflow."""

import argparse
import json
import os
import selectors
import subprocess
import time
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("command")
    parser.add_argument("--args", type=json.loads, default=[])
    parser.add_argument("--cwd")
    parser.add_argument("--protocol-version", default="2024-11-05")
    parser.add_argument("--output", required=True)
    parser.add_argument("--timeout", type=float, default=15)
    parser.add_argument("--call")
    parser.add_argument("--params", type=json.loads, default={})
    parser.add_argument("--then-call")
    parser.add_argument("--then-params", type=json.loads, default={})
    parser.add_argument(
        "--calls-file", type=Path, help="JSON array of tools/call params to run in one session"
    )
    parser.add_argument("--accept-elicitation", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    if not isinstance(args.args, list) or not all(isinstance(a, str) for a in args.args):
        parser.error("--args must be a JSON array of strings")
    if args.then_call and not args.call:
        parser.error("--then-call requires --call")
    if args.calls_file and (args.call or args.then_call):
        parser.error("--calls-file cannot be combined with --call/--then-call")
    if args.calls_file:
        try:
            calls = json.loads(args.calls_file.read_text())
        except (OSError, ValueError) as error:
            parser.error(str(error))
        if (
            not isinstance(calls, list)
            or not calls
            or any(
                not isinstance(call, dict)
                or not isinstance(call.get("name"), str)
                or not call["name"]
                or not isinstance(call.get("arguments", {}), dict)
                for call in calls
            )
        ):
            parser.error("--calls-file must contain a nonempty array of tool names and arguments")
    else:
        calls = [{"name": args.call, "arguments": args.params}] if args.call else []
        if args.then_call:
            calls.append({"name": args.then_call, "arguments": args.then_params})
    initialization = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": args.protocol_version,
            "capabilities": {"elicitation": {}} if args.accept_elicitation else {},
            "clientInfo": {"name": "stdio-operation-probe", "version": "1.0"},
        },
    }
    records = []
    response = None
    process = subprocess.Popen(
        [args.command, *args.args],
        cwd=args.cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    selector = selectors.DefaultSelector()
    buffers = {}
    for label, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
        selector.register(stream, selectors.EVENT_READ, label)
        buffers[label] = b""
    started = time.monotonic()
    next_call = 0

    def send(request):
        records.append({"direction": "in", "message": request})
        process.stdin.write(json.dumps(request).encode() + b"\n")
        process.stdin.flush()

    try:
        try:
            send(initialization)
        except BrokenPipeError:
            records.append(
                {"direction": "probe", "message": "client closed stdin before initialization"}
            )
        while response is None and selector.get_map() and time.monotonic() - started < args.timeout:
            for key, _ in selector.select(timeout=0.2):
                data = os.read(key.fd, 65536)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                label = key.data
                buffers[label] += data
                while b"\n" in buffers[label]:
                    line, buffers[label] = buffers[label].split(b"\n", 1)
                    text = line.decode(errors="replace")
                    try:
                        message = json.loads(text)
                    except ValueError:
                        message = text
                    records.append({"direction": label, "message": message})
                    if label == "stdout" and isinstance(message, dict):
                        if (
                            message.get("method") == "elicitation/create"
                            and args.accept_elicitation
                        ):
                            send(
                                {
                                    "jsonrpc": "2.0",
                                    "id": message["id"],
                                    "result": {"action": "accept", "content": {}},
                                }
                            )
                        # Server requests have an independent ID namespace, including elicitation.
                        if "method" in message:
                            continue
                        if message.get("id") == 1 and "result" in message:
                            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                        elif message.get("id") == 1 and "error" in message:
                            response = message
                        if message.get("id") == 2:
                            if calls and "result" in message:
                                send(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": 3,
                                        "method": "tools/call",
                                        "params": calls[0],
                                    }
                                )
                            else:
                                response = message
                        if calls and message.get("id") == next_call + 3:
                            if (
                                next_call + 1 < len(calls)
                                and "result" in message
                                and not message["result"].get("isError", False)
                            ):
                                next_call += 1
                                send(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": next_call + 3,
                                        "method": "tools/call",
                                        "params": calls[next_call],
                                    }
                                )
                            else:
                                response = message
    finally:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        process.stdin = None
        remaining = (b"", b"")
        for action in (None, process.terminate, process.kill):
            if action and process.poll() is None:
                action()
            try:
                remaining = process.communicate(timeout=3)
                break
            except subprocess.TimeoutExpired as error:
                remaining = (error.output or b"", error.stderr or b"")
        else:
            # A detached descendant can retain the pipes even after the client has exited.
            process.stdout.close()
            process.stderr.close()
            process.wait(timeout=3)
        for label, data in zip(("stdout", "stderr"), remaining):
            buffers[label] += data
        for label, data in buffers.items():
            for line in data.decode(errors="replace").splitlines():
                try:
                    message = json.loads(line)
                except ValueError:
                    message = line
                records.append({"direction": label, "message": message})
        passed = (
            response is not None
            and "result" in response
            and not response["result"].get("isError", False)
        )
        result = {
            "passed": passed,
            "pid": process.pid,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "exit_code": process.returncode,
            "records": records,
        }
        Path(args.output).write_text(json.dumps(result, indent=2) + "\n")
        for record in [] if args.quiet else records:
            message = record["message"]
            if isinstance(message, dict) and isinstance(
                message.get("result", {}).get("tools"), list
            ):
                message = {
                    "id": message.get("id"),
                    "tools": [tool["name"] for tool in message["result"]["tools"]],
                }
            elif isinstance(message, dict):
                message = json.loads(json.dumps(message))
                for item in message.get("result", {}).get("content", []):
                    if item.get("type") == "image" and "data" in item:
                        item["data"] = f"<{len(item['data'])} base64 characters>"
            print(record["direction"], json.dumps(message)[:3500])
        print(
            json.dumps(
                {
                    "passed": passed,
                    "call": args.call,
                    "then_call": args.then_call,
                    "elapsed_seconds": result["elapsed_seconds"],
                    "client_exit_code": result["exit_code"],
                }
            )
        )
        selector.close()
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
