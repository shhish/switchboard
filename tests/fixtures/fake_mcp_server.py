"""A tiny stdio MCP server. Its tool list comes from the JSON file in argv[1]."""

import json
import os
import sys

print("banner on stdout, as some servers do", flush=True)


def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


for line in sys.stdin:
    message = json.loads(line)
    method, params = message.get("method"), message.get("params", {})
    if "id" not in message or method is None:
        continue
    if method == "initialize":
        result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}}}
        # A server may ask its client for things. Switchboard must decline and carry on.
        send({"id": "ask-1", "method": "sampling/createMessage", "params": {}})
    elif method == "tools/list":
        with open(sys.argv[1]) as file:
            tools = json.load(file)
        start = int(params.get("cursor", 0))
        result = {"tools": tools[start : start + 2]}
        if start + 2 < len(tools):
            result["nextCursor"] = str(start + 2)
    elif params["name"] == "crash":
        sys.exit(1)
    elif params["name"] == "hang":
        continue
    elif params["name"] == "environment":
        result = {"content": [{"type": "text", "text": json.dumps(dict(os.environ))}]}
    elif params["name"] == "picture":
        result = {"content": [{"type": "image", "data": "aGk=", "mimeType": "image/png"}]}
    elif params["name"] == "fail":
        result = {"content": [{"type": "text", "text": "no such issue"}], "isError": True}
    else:
        value = {"tool": params["name"], "arguments": params["arguments"]}
        result = {
            "content": [{"type": "text", "text": json.dumps(value)}],
            "structuredContent": value,
        }
    send({"id": message["id"], "result": result})
