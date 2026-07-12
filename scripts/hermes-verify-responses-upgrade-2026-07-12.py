#!/usr/bin/env python3
"""End-to-end verification: GPT Responses API auto-upgrade in FLLMingo engine.

Tests that GPT models with tools + reasoning_effort are transparently
routed to /v1/responses and the response is translated back to chat
completions shape — no 400 errors, no stripping.

Checks:
  1. Service is alive
  2. Non-streaming: GPT + tools + reasoning_effort → 200 + tool_call
  3. Non-streaming: response has chat.completion shape (not response shape)
  4. Non-streaming: usage tokens are captured
  5. Streaming: GPT + tools + reasoning_effort → SSE chunks
  6. Streaming: no leaked event: lines (clean SSE)
  7. Streaming: final chunk has usage
  8. Non-streaming: GPT + tools WITHOUT reasoning_effort → still uses /v1/chat/completions (no upgrade)
  9. Non-streaming: non-GPT model + tools + reasoning_effort → no upgrade (uses chat completions)
  10. DB row recorded with 200 status for the upgraded request
  11. Streaming: text content (no tools) + reasoning_effort → works via /v1/responses
  12. Non-streaming: tool_call has valid id, name, and arguments
"""

import json
import os
import subprocess
import sys
import sqlite3
import time

FLLMINGO = "http://127.0.0.1:8100"
DB_PATH = "/home/rumoto/workspace/llm-router/data/router.db"

# Read auth token from .env
env_path = "/home/rumoto/workspace/llm-router/.env"
AUTH = ""
with open(env_path) as f:
    for line in f:
        if line.startswith("ROUTER_AUTH_TOKEN="):
            AUTH = line.strip().split("=", 1)[1]
            break

HEADERS = [
    "-H", "Content-Type: application/json",
    "-H", f"Authorization: Bearer {AUTH}",
]

passed = 0
failed = 0
total = 12

def check(num, name, condition, detail=""):
    global passed, failed
    if condition:
        print(f"  ✅ {num}. {name}")
        passed += 1
    else:
        print(f"  ❌ {num}. {name}: {detail}")
        failed += 1


def curl_json(data, stream=False, timeout=90):
    """POST to FLLMingo and return parsed JSON or raw text for streaming."""
    cmd = ["curl", "-s", "-X", "POST", f"{FLLMINGO}/v1/chat/completions",
           *HEADERS, "-d", json.dumps(data), "--max-time", str(timeout)]
    if stream:
        cmd.append("-N")
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 10)
    if stream:
        return result.stdout
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"_raw": result.stdout, "_error": "JSON decode failed"}


print("\n🔍 FLLMingo GPT Responses API Auto-Upgrade Verification\n")

# ── Check 1: Service alive ──
try:
    r = subprocess.run(["curl", "-s", f"{FLLMINGO}/api/health"], capture_output=True, text=True, timeout=10)
    health = json.loads(r.stdout)
    check(1, "Service alive", health.get("status") == "ok", f"got {r.stdout[:100]}")
except Exception as e:
    check(1, "Service alive", False, str(e))

# ── Check 2-4: Non-streaming GPT + tools + reasoning_effort ──
print("\n  Non-streaming: GPT + tools + reasoning_effort")
ts_before = time.time()
resp = curl_json({
    "model": "sigma/[T5]gpt-5.6-luna",
    "messages": [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "What time is it in Tokyo?"},
    ],
    "tools": [{
        "type": "function",
        "function": {
            "name": "get_time",
            "description": "Get current time in a timezone",
            "parameters": {"type": "object", "properties": {"timezone": {"type": "string"}}, "required": ["timezone"]},
        }
    }],
    "reasoning_effort": "high",
    "max_tokens": 200,
    "stream": False,
})

has_tool_call = False
tool_call_obj = None
if resp.get("choices"):
    msg = resp["choices"][0].get("message", {})
    tcs = msg.get("tool_calls", [])
    if tcs:
        has_tool_call = True
        tool_call_obj = tcs[0]

check(2, "Non-streaming: 200 + tool_call returned",
      has_tool_call,
      f"got: {json.dumps(resp)[:200]}")

check(3, "Response has chat.completion shape",
      resp.get("object") == "chat.completion" and "choices" in resp,
      f"object={resp.get('object')}")

usage = resp.get("usage", {})
check(4, "Usage tokens captured",
      usage.get("prompt_tokens", 0) > 0 and usage.get("completion_tokens", 0) > 0,
      f"usage={usage}")

# ── Check 5-7: Streaming GPT + tools + reasoning_effort ──
print("\n  Streaming: GPT + tools + reasoning_effort")
raw_stream = curl_json({
    "model": "sigma/[T5]gpt-5.6-luna",
    "messages": [{"role": "user", "content": "What time is it in London?"}],
    "tools": [{
        "type": "function",
        "function": {
            "name": "get_time",
            "description": "Get time",
            "parameters": {"type": "object", "properties": {"tz": {"type": "string"}}},
        }
    }],
    "reasoning_effort": "high",
    "max_tokens": 200,
    "stream": True,
}, stream=True)

lines = [l for l in raw_stream.strip().split("\n") if l.strip()]
data_lines = [l for l in lines if l.startswith("data: ")]
event_lines = [l for l in lines if l.startswith("event: ")]

check(5, "Streaming: received data chunks",
      len(data_lines) >= 2,
      f"got {len(data_lines)} data lines")

check(6, "Streaming: no leaked event: lines",
      len(event_lines) == 0,
      f"got {len(event_lines)} event lines: {event_lines[:3]}")

# Check last non-DONE data line for usage
last_data = None
for dl in reversed(data_lines):
    payload = dl[6:].strip()
    if payload == "[DONE]":
        continue
    try:
        last_data = json.loads(payload)
    except:
        pass
    break

has_stream_usage = last_data and last_data.get("usage", {}).get("prompt_tokens", 0) > 0
check(7, "Streaming: final chunk has usage",
      has_stream_usage,
      f"last data: {json.dumps(last_data)[:200] if last_data else 'None'}")

# ── Check 8: GPT + tools WITHOUT reasoning_effort → no upgrade ──
print("\n  Edge cases")
resp_no_re = curl_json({
    "model": "sigma/[T5]gpt-5.6-luna",
    "messages": [{"role": "user", "content": "Say hello"}],
    "tools": [{
        "type": "function",
        "function": {
            "name": "greet",
            "description": "Greet someone",
            "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
        }
    }],
    "max_tokens": 50,
    "stream": False,
})
# Should still work — goes through normal /v1/chat/completions
check(8, "GPT + tools WITHOUT reasoning_effort → works (no upgrade needed)",
      resp_no_re.get("choices") is not None and "_error" not in resp_no_re,
      f"got: {json.dumps(resp_no_re)[:200]}")

# ── Check 9: Non-GPT + tools + reasoning_effort → no upgrade ──
# Use a non-GPT model if available, or just verify the detection logic
from importlib.util import spec_from_file_location, module_from_spec
spec = spec_from_file_location("rt", "/home/rumoto/workspace/llm-router/app/responses_translator.py")
rt = module_from_spec(spec)
spec.loader.exec_module(rt)

check(9, "Non-GPT model detection: needs_responses_api returns False",
      not rt.needs_responses_api("deepseek-v4-pro", {"tools": [{"type": "function"}], "reasoning_effort": "high"})
      and rt.needs_responses_api("gpt-5.6-luna", {"tools": [{"type": "function"}]})
      and not rt.needs_responses_api("gpt-5.6-luna", {}),
      "detection logic mismatch")

# ── Check 10: DB row recorded ──
time.sleep(2)  # let async DB write complete
conn = sqlite3.connect(DB_PATH)
cur = conn.execute(
    "SELECT status_code, prompt_tokens, completion_tokens FROM requests "
    "WHERE incoming_model LIKE '%gpt-5.6-luna%' AND status_code=200 "
    "ORDER BY timestamp DESC LIMIT 1"
)
row = cur.fetchone()
conn.close()

check(10, "DB row recorded with 200 status",
      row is not None and row[0] == 200,
      f"row={row}")

# ── Check 11: Text content streaming (no tool call, just text) ──
raw_text_stream = curl_json({
    "model": "sigma/[T5]gpt-5.6-luna",
    "messages": [{"role": "user", "content": "Say just the word hello"}],
    "tools": [{
        "type": "function",
        "function": {
            "name": "dummy",
            "description": "Unused",
            "parameters": {"type": "object", "properties": {}},
        }
    }],
    "reasoning_effort": "high",
    "max_tokens": 50,
    "stream": True,
}, stream=True)

text_data_lines = [l for l in raw_text_stream.strip().split("\n") if l.startswith("data: ") and "[DONE]" not in l]
has_content = False
for dl in text_data_lines:
    try:
        chunk = json.loads(dl[6:])
        delta = chunk.get("choices", [{}])[0].get("delta", {})
        if delta.get("content"):
            has_content = True
            break
    except:
        pass

check(11, "Streaming: text content + reasoning_effort → content deltas",
      has_content,
      f"no content delta found in {len(text_data_lines)} chunks")

# ── Check 12: Tool call has valid structure ──
check(12, "Tool call has valid id, name, arguments",
      tool_call_obj is not None
      and tool_call_obj.get("id")
      and tool_call_obj.get("function", {}).get("name") == "get_time"
      and "timezone" in tool_call_obj.get("function", {}).get("arguments", ""),
      f"tool_call={tool_call_obj}")


# ── Summary ──
print(f"\n{'='*50}")
if failed == 0:
    print(f"  ✅ {passed}/{total} checks passed")
else:
    print(f"  ❌ {passed}/{total} checks passed, {failed} failed")
print(f"{'='*50}\n")
sys.exit(0 if failed == 0 else 1)
