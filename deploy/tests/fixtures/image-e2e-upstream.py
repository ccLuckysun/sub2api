#!/usr/bin/env python3
"""Offline Anthropic and OpenAI fixture for image-e2e-forward-smoke.py."""

import hashlib
import json
import os
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TEXT = "image-e2e-ok"
MODELS = {"claude-sonnet-4-20250514", "gpt-5.4-mini"}
PATHS = {"/v1/messages", "/v1/responses", "/v1/chat/completions"}
REQUESTS = []
LOCK = threading.Lock()


def fingerprint(value):
    # The smoke runner needs equality only. Never return raw keys or headers.
    if isinstance(value, str) and value.strip():
        return hashlib.sha256(value.encode()).hexdigest()
    return None


def message(model, uid, stream):
    result = {
        "id": "msg_" + uid,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": TEXT}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 11, "output_tokens": 7},
    }
    if not stream:
        return result
    start = dict(result, content=[], stop_reason=None, usage={"input_tokens": 11, "output_tokens": 0})
    return [
        {"type": "message_start", "message": start},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": TEXT}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 7},
        },
        {"type": "message_stop"},
    ]


def responses(model, uid, stream):
    info = {"id": "resp_" + uid, "object": "response", "model": model}
    part = {"type": "output_text", "text": TEXT, "annotations": []}
    item = {
        "type": "message",
        "id": "msg_" + uid,
        "role": "assistant",
        "status": "completed",
        "content": [part],
    }
    result = dict(
        **info,
        status="completed",
        output=[item],
        usage={"input_tokens": 13, "output_tokens": 9, "total_tokens": 22},
    )
    if not stream:
        return result
    return [
        {
            "type": "response.created",
            "sequence_number": 0,
            "response": dict(**info, status="in_progress", output=[]),
        },
        {
            "type": "response.output_text.delta",
            "sequence_number": 1,
            "item_id": item["id"],
            "output_index": 0,
            "content_index": 0,
            "delta": TEXT,
        },
        {"type": "response.completed", "sequence_number": 2, "response": result},
    ]


def chat(model, uid, stream):
    info = {"id": "chatcmpl-" + uid, "model": model}
    usage = {"prompt_tokens": 13, "completion_tokens": 9, "total_tokens": 22}
    if not stream:
        choice = {"index": 0, "message": {"role": "assistant", "content": TEXT}, "finish_reason": "stop"}
        return dict(**info, object="chat.completion", choices=[choice], usage=usage)
    return [
        dict(
            **info,
            object="chat.completion.chunk",
            choices=[{"index": 0, "delta": {"role": "assistant", "content": TEXT}, "finish_reason": None}],
        ),
        dict(
            **info,
            object="chat.completion.chunk",
            usage=usage,
            choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}],
        ),
    ]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log request lines, headers or bodies.

    def reply(self, status, data, uid=None):
        sse = isinstance(data, bytes)
        raw = data if sse else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if sse else "application/json")
        self.send_header("Content-Length", str(len(raw)))
        if uid:
            self.send_header("request-id", uid)
            self.send_header("x-request-id", uid)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, {"ok": True})
        elif self.path == "/requests":
            with LOCK:
                records = REQUESTS.copy()
            self.reply(200, records)
        else:
            # /pricing and /pricing.sha256 must fall back to the bundled price list.
            self.reply(404, {})

    def do_POST(self):
        path = self.path.partition("?")[0]
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 2**20:
                raise ValueError()
            body = json.loads(self.rfile.read(size))
            model = body["model"]
            stream = body.get("stream", False)
            if not isinstance(stream, bool) or model not in MODELS:
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            return self.reply(400, {})
        api_keys = self.headers.get_all("x-api-key", [])
        auth = self.headers.get_all("authorization", [])
        record = {
            "path": path if path in PATHS else "unknown",
            "model": model,
            "stream": stream,
            "api_key_present": bool(api_keys),
            "authorization_present": bool(auth),
        }
        if path == "/v1/responses":
            sessions = self.headers.get_all("session_id", [])
            items = body.get("input")
            record["cache"] = {
                "prompt_cache_key": fingerprint(body.get("prompt_cache_key")),
                "session_id": fingerprint(sessions[0]) if len(sessions) == 1 else None,
                "user_turns": sum(isinstance(i, dict) and i.get("role") == "user" for i in items)
                if isinstance(items, list) else 0,
            }
        with LOCK:
            REQUESTS.append(record)
        if path not in PATHS:
            return self.reply(404, {})
        # Require exactly the provisioned upstream credential. Reject duplicates,
        # the other protocol's header and any forwarded client key.
        if path == "/v1/messages":
            valid = api_keys == [os.environ["MOCK_ANTHROPIC_KEY"]] and not auth
        else:
            valid = auth == ["Bearer " + os.environ["MOCK_OPENAI_KEY"]] and not api_keys
        if not valid:
            return self.reply(401, {"error": "incorrect upstream authentication"})

        uid = secrets.token_hex(12)
        handler = {"/v1/messages": message, "/v1/responses": responses, "/v1/chat/completions": chat}[path]
        data = handler(model, uid, stream)
        if stream:
            frames = []
            for event in data:
                if "type" in event:
                    frames.append("event: " + event["type"] + "\n")
                frames.append("data: " + json.dumps(event) + "\n\n")
            if path != "/v1/messages":
                frames.append("data: [DONE]\n\n")
            data = "".join(frames).encode()
        self.reply(200, data, uid)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
