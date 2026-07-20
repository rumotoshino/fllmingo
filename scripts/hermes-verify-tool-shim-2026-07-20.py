#!/usr/bin/env python3
"""End-to-end live verification of FLLMingo's generic tool-calling shim.

Starts a mock OpenAI-compatible text-only LLM server on :8199, registers
it as a ``supports_tools: false`` provider in config.yaml, waits for
FLLMingo's config hot-reload (mtime polling every 2s), then sends real API
requests through FLLMingo and asserts:
  1. Non-streaming: ``<tool_call>`` marker → tool_calls parsed correctly
  2. Non-streaming: bare JSON in code fence → fallback extraction
  3. Streaming: ``<tool_call>`` marker → proper SSE tool_calls deltas
  4. Streaming: bare JSON fallback → streaming fallback extraction
  5. Streaming: no tools provided → plain text passthrough (regression)

Cleanup restores the original config and kills the mock server.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from typing import Any

import httpx

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

FLLMINGO_URL = "http://127.0.0.1:8100"
MOCK_PORT = 8199
MOCK_URL = f"http://127.0.0.1:{MOCK_PORT}"
CONFIG_PATH = "/home/rumoto/workspace/llm-router/config.yaml"
ENV_PATH = "/home/rumoto/workspace/llm-router/.env"
BACKUP_PATH = CONFIG_PATH + ".bak-tool-shim-verify"

MODEL_ID = "mock_text_only/mock-text-model"
MOCK_PROVIDER_NAME = "mock_text_only"

TOOL_DEF = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}

PASSED = 0
FAILED = 0
TOTAL = 0


def read_auth_token() -> str:
    """Read ROUTER_AUTH_TOKEN from .env."""
    with open(ENV_PATH) as f:
        for line in f:
            if line.startswith("ROUTER_AUTH_TOKEN="):
                return line.strip().split("=", 1)[1]
    return ""


AUTH_TOKEN = read_auth_token()
AUTH_HEADERS = {
    "Authorization": f"Bearer {AUTH_TOKEN}",
    "Content-Type": "application/json",
}


# ---------------------------------------------------------------------------
# Check helper
# ---------------------------------------------------------------------------

def check(num: int, name: str, condition: bool, detail: str = "") -> None:
    global PASSED, FAILED, TOTAL
    TOTAL += 1
    if condition:
        print(f"  ✅ {num}. {name}")
        PASSED += 1
    else:
        print(f"  ❌ {num}. {name}: {detail}")
        FAILED += 1


# ---------------------------------------------------------------------------
# Mock OpenAI-compatible server (pure asyncio, no dependencies)
# ---------------------------------------------------------------------------

MOCK_CHAT_ID = f"chatcmpl-{uuid.uuid4().hex[:24]}"


def _build_nonstream_response(force_marker: bool, force_bare: bool) -> bytes:
    """Build a non-streaming JSON response."""
    if force_marker:
        content = (
            'Here is the data: '
            '<tool_call>{"name":"get_weather","arguments":{"city":"Paris"}}</tool_call>'
        )
    elif force_bare:
        content = (
            '```json\n'
            '{"name":"get_weather","arguments":{"city":"Rome"}}\n'
            '```'
        )
    else:
        content = "The weather is sunny and 22°C."

    resp = {
        "id": MOCK_CHAT_ID,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "mock-text-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": len(content) // 4,
            "total_tokens": 10 + len(content) // 4,
        },
    }
    body = json.dumps(resp, ensure_ascii=False)
    return (
        f"HTTP/1.1 200 OK\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body.encode())}\r\n"
        f"Connection: close\r\n"
        f"\r\n"
        f"{body}"
    ).encode()


def _build_stream_sse_chunks(force_marker: bool, force_bare: bool) -> list[bytes]:
    """Build a list of SSE data chunks for streaming."""
    chunk_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    now = int(time.time())
    chunks: list[bytes] = []

    # First chunk: role
    role_chunk = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": now,
        "model": "mock-text-model",
        "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
    }
    chunks.append(f"data: {json.dumps(role_chunk)}\n\n".encode())

    if force_marker:
        # Piece-by-piece emission across multiple SSE chunks
        pieces = [
            "Here is the data: ",
            "<tool_call>",
            '{"name":"get_weather","arguments":{"city":"Paris"}}',
            "</tool_call>",
            "\n\nMore text after.",
        ]
        for piece in pieces:
            content_chunk = {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": now,
                "model": "mock-text-model",
                "choices": [
                    {"index": 0, "delta": {"content": piece}, "finish_reason": None}
                ],
            }
            chunks.append(f"data: {json.dumps(content_chunk)}\n\n".encode())
    elif force_bare:
        pieces = [
            "Here is the output:\n\n",
            "```json\n",
            '{"name":"get_weather","arguments":',
            '{"city":"Rome"}}\n',
            "```",
        ]
        for piece in pieces:
            content_chunk = {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": now,
                "model": "mock-text-model",
                "choices": [
                    {"index": 0, "delta": {"content": piece}, "finish_reason": None}
                ],
            }
            chunks.append(f"data: {json.dumps(content_chunk)}\n\n".encode())
    else:
        # Normal text — no tools
        pieces = ["Hello! ", "How can I ", "help you today?", "\nThe weather is nice."]
        for piece in pieces:
            content_chunk = {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": now,
                "model": "mock-text-model",
                "choices": [
                    {"index": 0, "delta": {"content": piece}, "finish_reason": None}
                ],
            }
            chunks.append(f"data: {json.dumps(content_chunk)}\n\n".encode())

    # Final chunk with usage
    final = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": now,
        "model": "mock-text-model",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
    }
    chunks.append(f"data: {json.dumps(final)}\n\n".encode())
    chunks.append(b"data: [DONE]\n\n")
    return chunks


def _detect_force(body_json: dict) -> tuple[bool, bool]:
    """Check if the incoming body contains 'force marker' or 'force bare'."""
    messages = body_json.get("messages", [])
    full_text = " ".join(str(m.get("content", "")) for m in messages).lower()
    return "force marker" in full_text, "force bare" in full_text


async def _mock_handler(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Handle a single HTTP connection for the mock server."""
    try:
        raw = await asyncio.wait_for(reader.read(65536), timeout=5.0)
    except TimeoutError:
        writer.close()
        return

    text = raw.decode("utf-8", errors="replace")
    lines = text.split("\r\n")
    request_line = lines[0] if lines else ""
    method = request_line.split(" ")[0] if request_line else ""

    if method == "GET" and "/v1/models" in request_line:
        body = json.dumps({"data": [{"id": "mock-text-model"}]})
        resp = (
            f"HTTP/1.1 200 OK\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body.encode())}\r\n"
            f"Connection: close\r\n"
            f"\r\n"
            f"{body}"
        ).encode()
        writer.write(resp)
        await writer.drain()
        writer.close()
        return

    if method == "POST" and "/v1/chat/completions" in request_line:
        # --- Parse Content-Length to avoid TCP partial-read race ---
        content_length = 0
        for line in lines:
            if line.lower().startswith("content-length:"):
                try:
                    content_length = int(line.split(":")[1].strip())
                except (ValueError, IndexError):
                    pass
                break

        body_start = text.find("\r\n\r\n")
        if body_start == -1:
            writer.close()
            return

        body_bytes = text[body_start + 4:].encode("utf-8")

        # Keep reading until the full body has been received
        while len(body_bytes) < content_length:
            try:
                more = await asyncio.wait_for(reader.read(65536), timeout=5.0)
            except (asyncio.TimeoutError, OSError):
                writer.close()
                return
            if not more:
                break
            body_bytes += more

        try:
            body_json: dict = json.loads(body_bytes.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            writer.close()
            return

        force_marker, force_bare = _detect_force(body_json)
        is_stream = body_json.get("stream", False)

        if is_stream:
            header = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/event-stream\r\n"
                "Cache-Control: no-cache\r\n"
                "Connection: keep-alive\r\n"
                "\r\n"
            ).encode()
            writer.write(header)
            await writer.drain()

            for chunk in _build_stream_sse_chunks(force_marker, force_bare):
                writer.write(chunk)
                await writer.drain()
                await asyncio.sleep(0.01)
            writer.close()
            await writer.wait_closed()
            return
        else:
            resp_bytes = _build_nonstream_response(force_marker, force_bare)
            writer.write(resp_bytes)
            await writer.drain()
            writer.close()
            return

    writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
    await writer.drain()
    writer.close()


async def start_mock_server() -> asyncio.Server:
    """Start the mock OpenAI server on MOCK_PORT."""
    server = await asyncio.start_server(_mock_handler, "127.0.0.1", MOCK_PORT)
    print(f"  Mock server listening on :{MOCK_PORT}")
    return server


# ---------------------------------------------------------------------------
# Config management
# ---------------------------------------------------------------------------

MOCK_PROVIDER_DEF = {
    MOCK_PROVIDER_NAME: {
        "endpoint": f"{MOCK_URL}/v1",
        "type": "openai",
        "timeout": 10,
        "max_retries": 1,
        "models": {
            "mock-text-model": {
                "cost_per_1k_input": 0,
                "cost_per_1k_output": 0,
                "supports_tools": False,
            }
        },
    }
}


def backup_config() -> None:
    """Backup the current config.yaml."""
    shutil.copy2(CONFIG_PATH, BACKUP_PATH)
    print(f"  Backed up config to {BACKUP_PATH}")


def modify_config_add_provider() -> None:
    """Add mock_text_only provider and passthrough entry to config.yaml.

    Uses PyYAML for clean insertion; falls back to plain-text manipulation.
    """
    try:
        import yaml  # noqa: PLC0415

        with open(CONFIG_PATH) as f:
            cfg = yaml.safe_load(f)

        cfg.setdefault("providers", {})[MOCK_PROVIDER_NAME] = MOCK_PROVIDER_DEF[
            MOCK_PROVIDER_NAME
        ]
        pt = cfg.setdefault("passthrough", {})
        pt.setdefault("enabled", True)
        pt_providers: list = pt.setdefault("providers", [])
        if MOCK_PROVIDER_NAME not in pt_providers:
            pt_providers.append(MOCK_PROVIDER_NAME)

        with open(CONFIG_PATH, "w") as f:
            yaml.safe_dump(
                cfg, f, default_flow_style=False, allow_unicode=True, sort_keys=False
            )
    except ImportError:
        _modify_config_plain()
    print("  Added mock_text_only provider + passthrough entry to config.yaml")


def _modify_config_plain() -> None:
    """Fallback plain-text config modification (no PyYAML)."""
    with open(CONFIG_PATH) as f:
        text = f.read()

    provider_block = f"""  {MOCK_PROVIDER_NAME}:
    endpoint: {MOCK_URL}/v1
    type: openai
    timeout: 10
    max_retries: 1
    models:
      mock-text-model:
        cost_per_1k_input: 0
        cost_per_1k_output: 0
        supports_tools: false
"""
    if "tiers:" in text:
        text = text.replace("tiers:", provider_block + "tiers:", 1)
    else:
        text += "\n" + provider_block

    # Add to passthrough.providers
    passthrough_marker = "passthrough:\n  enabled: true\n  providers:"
    if passthrough_marker in text:
        idx = text.index(passthrough_marker)
        after_pt = text[idx:]
        lines = after_pt.split("\n")
        insert_line = f"  - {MOCK_PROVIDER_NAME}"
        new_lines = []
        inserted = False
        for line in lines:
            if not inserted and (
                line.startswith("circuit_breaker:")
                or line.startswith("rate_limit:")
                or line.startswith("webhook:")
                or line.startswith("budget:")
                or line.startswith("health_probe:")
                or line.startswith("prompt_templates:")
                or line.startswith("api_keys:")
            ):
                new_lines.append(insert_line)
                inserted = True
            new_lines.append(line)
        if not inserted:
            new_lines.append(insert_line)
        text = text[:idx] + "\n".join(new_lines)

    with open(CONFIG_PATH, "w") as f:
        f.write(text)
    print("  Added mock_text_only provider + passthrough entry (plain-text fallback)")


def restore_config() -> None:
    """Restore config from backup."""
    if os.path.exists(BACKUP_PATH):
        shutil.move(BACKUP_PATH, CONFIG_PATH)
        print("  Restored original config.yaml")
    else:
        print("  No backup found — skipping restore")


# ---------------------------------------------------------------------------
# Test helpers using httpx
# ---------------------------------------------------------------------------

async def _post_chat(
    client: httpx.AsyncClient,
    messages: list[dict],
    *,
    stream: bool = False,
    tools: list[dict] | None = None,
    timeout: float = 60.0,
) -> Any:
    """POST to FLLMingo /v1/chat/completions. Returns JSON or list of SSE chunks."""
    body: dict[str, Any] = {
        "model": MODEL_ID,
        "messages": messages,
        "stream": stream,
        "max_tokens": 200,
    }
    if tools is not None:
        body["tools"] = tools

    if stream:
        chunks: list[dict] = []
        async with client.stream(
            "POST",
            f"{FLLMINGO_URL}/v1/chat/completions",
            json=body,
            headers=AUTH_HEADERS,
            timeout=httpx.Timeout(timeout),
        ) as resp:
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str == "[DONE]":
                    chunks.append({"_done": True})
                    continue
                try:
                    chunks.append(json.loads(data_str))
                except json.JSONDecodeError:
                    pass
        return chunks
    else:
        resp = await client.post(
            f"{FLLMINGO_URL}/v1/chat/completions",
            json=body,
            headers=AUTH_HEADERS,
            timeout=httpx.Timeout(timeout),
        )
        resp.raise_for_status()
        return resp.json()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

async def run_tests() -> None:
    """Run all five verification tests."""
    async with httpx.AsyncClient() as client:

        # ────────────────────────────────────────────────────────────
        # Test 1: Non-streaming "force marker" → tool_calls parsed
        # ────────────────────────────────────────────────────────────
        print("\n  Test 1: Non-streaming — force marker (marker-based extraction)")
        try:
            resp = await _post_chat(
                client,
                [{"role": "user", "content": "force marker: what is the weather?"}],
                stream=False,
                tools=[TOOL_DEF],
            )
            msg = resp.get("choices", [{}])[0].get("message", {})
            tool_calls = msg.get("tool_calls") or []
            finish = resp.get("choices", [{}])[0].get("finish_reason", "")

            check(
                1, "Response has choices",
                bool(resp.get("choices")),
                str(resp)[:200],
            )
            check(
                2, "tool_calls populated (non-empty)",
                len(tool_calls) > 0,
                f"tool_calls={tool_calls}",
            )
            if tool_calls:
                tc = tool_calls[0]
                check(
                    3, "tool_calls[0].function.name is get_weather",
                    tc.get("function", {}).get("name") == "get_weather",
                    f"name={tc.get('function', {}).get('name')}",
                )
                check(
                    4, "tool_calls[0].id is present",
                    bool(tc.get("id")),
                    f"id={tc.get('id')}",
                )
                args_raw = tc.get("function", {}).get("arguments", "")
                args = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
                check(
                    5, "Arguments contain city=Paris",
                    args.get("city") == "Paris",
                    f"args={args}",
                )
            check(
                6, "finish_reason is tool_calls",
                finish == "tool_calls",
                f"finish_reason={finish}",
            )
            check(
                7, "Content is stripped of markers",
                msg.get("content") is None
                or "<tool_call>" not in str(msg.get("content", "")),
                f"content={msg.get('content')}",
            )
        except Exception as e:
            import traceback; traceback.print_exc()
            check(1, "Response has choices", False, str(e)[:150])
            check(2, "tool_calls populated", False, str(e)[:150])
            check(3, "tool name get_weather", False, "exception")
            check(4, "tool id present", False, "exception")
            check(5, "Arguments contain city=Paris", False, "exception")
            check(6, "finish_reason is tool_calls", False, "exception")
            check(7, "Content stripped of markers", False, "exception")

        # ────────────────────────────────────────────────────────────
        # Test 2: Non-streaming "force bare" → fallback extraction
        # ────────────────────────────────────────────────────────────
        print("\n  Test 2: Non-streaming — force bare (fallback regex extraction)")
        try:
            resp = await _post_chat(
                client,
                [{"role": "user", "content": "force bare: what is the weather?"}],
                stream=False,
                tools=[TOOL_DEF],
            )
            msg = resp.get("choices", [{}])[0].get("message", {})
            tool_calls = msg.get("tool_calls") or []
            finish = resp.get("choices", [{}])[0].get("finish_reason", "")

            check(
                8, "tool_calls populated via fallback",
                len(tool_calls) > 0,
                f"tool_calls={tool_calls}",
            )
            if tool_calls:
                tc = tool_calls[0]
                check(
                    9, "Fallback: name is get_weather",
                    tc.get("function", {}).get("name") == "get_weather",
                    f"name={tc.get('function', {}).get('name')}",
                )
                args = json.loads(
                    tc.get("function", {}).get("arguments", "{}")
                )
                check(
                    10, "Fallback: args contain city=Rome",
                    args.get("city") == "Rome",
                    f"args={args}",
                )
            check(
                11, "Finish reason is tool_calls",
                finish == "tool_calls",
                f"finish_reason={finish}",
            )
        except Exception as e:
            import traceback; traceback.print_exc()
            check(8, "tool_calls populated via fallback", False, str(e)[:150])
            check(9, "Fallback: name is get_weather", False, "exception")
            check(10, "Fallback: args contain city=Rome", False, "exception")
            check(11, "Finish reason is tool_calls", False, "exception")

        # ────────────────────────────────────────────────────────────
        # Test 3: Streaming "force marker" → proper SSE tool_calls deltas
        # ────────────────────────────────────────────────────────────
        print("\n  Test 3: Streaming — force marker (SSE tool_calls deltas)")
        try:
            chunks = await _post_chat(
                client,
                [{"role": "user", "content": "force marker: what is the weather?"}],
                stream=True,
                tools=[TOOL_DEF],
            )

            tool_call_chunks: list[dict] = []
            content_parts: list[str] = []
            done_chunk = None

            for ch in chunks:
                if ch.get("_done"):
                    continue
                choices = ch.get("choices", [])
                if not choices:
                    continue
                delta = choices[0].get("delta", {})
                tc_delta = delta.get("tool_calls")
                content = delta.get("content")
                finish = choices[0].get("finish_reason")

                if tc_delta:
                    tool_call_chunks.append(ch)
                if content:
                    content_parts.append(str(content))
                if finish:
                    done_chunk = ch

            check(
                12, "Received SSE chunks",
                len(chunks) >= 2,
                f"got {len(chunks)} chunks",
            )
            check(
                13, "Received tool_calls delta chunks",
                len(tool_call_chunks) > 0,
                f"got {len(tool_call_chunks)} tool_call chunks",
            )
            if tool_call_chunks:
                first_tc = tool_call_chunks[0]["choices"][0]["delta"]["tool_calls"][0]
                check(
                    14, "Tool call delta has index 0",
                    first_tc.get("index") == 0,
                    f"index={first_tc.get('index')}",
                )
                check(
                    15, "Tool call delta has id",
                    bool(first_tc.get("id")),
                    f"id={first_tc.get('id')}",
                )
                check(
                    16, "Tool call delta has function.name=get_weather",
                    first_tc.get("function", {}).get("name") == "get_weather",
                    f"name={first_tc.get('function', {}).get('name')}",
                )
            check(
                17, "Final chunk has finish_reason=tool_calls",
                done_chunk is not None
                and done_chunk.get("choices", [{}])[0].get("finish_reason")
                == "tool_calls",
                f"done_chunk={done_chunk}",
            )
            raw_text = "".join(content_parts)
            check(
                18, "Content does not contain <tool_call> markers",
                "<tool_call>" not in raw_text,
                f"content={raw_text[:100]}",
            )
        except Exception as e:
            import traceback; traceback.print_exc()
            check(12, "Received SSE chunks", False, str(e)[:150])
            check(13, "Received tool_calls delta chunks", False, "exception")
            check(14, "Tool call delta index 0", False, "exception")
            check(15, "Tool call delta id", False, "exception")
            check(16, "Tool call delta name", False, "exception")
            check(17, "Final chunk finish_reason", False, "exception")
            check(18, "Content no markers", False, "exception")

        # ────────────────────────────────────────────────────────────
        # Test 4: Streaming "force bare" → streaming fallback extraction
        # ────────────────────────────────────────────────────────────
        print("\n  Test 4: Streaming — force bare (streaming fallback)")
        try:
            chunks = await _post_chat(
                client,
                [{"role": "user", "content": "force bare: what is the weather?"}],
                stream=True,
                tools=[TOOL_DEF],
            )

            tool_call_chunks: list[dict] = []
            done_chunk = None

            for ch in chunks:
                if ch.get("_done"):
                    continue
                choices = ch.get("choices", [])
                if not choices:
                    continue
                delta = choices[0].get("delta", {})
                tc_delta = delta.get("tool_calls")
                finish = choices[0].get("finish_reason")

                if tc_delta:
                    tool_call_chunks.append(ch)
                if finish:
                    done_chunk = ch

            check(
                19, "Streaming fallback: tool_calls delta found",
                len(tool_call_chunks) > 0,
                f"got {len(tool_call_chunks)} tool_call chunks",
            )
            if tool_call_chunks:
                first_tc = tool_call_chunks[0]["choices"][0]["delta"]["tool_calls"][0]
                check(
                    20, "Fallback: function.name=get_weather",
                    first_tc.get("function", {}).get("name") == "get_weather",
                    f"name={first_tc.get('function', {}).get('name')}",
                )
            check(
                21, "Fallback: finish_reason=tool_calls",
                done_chunk is not None
                and done_chunk.get("choices", [{}])[0].get("finish_reason")
                == "tool_calls",
                f"done_chunk={done_chunk}",
            )
        except Exception as e:
            import traceback; traceback.print_exc()
            check(19, "tool_calls delta found", False, str(e)[:150])
            check(20, "function.name=get_weather", False, "exception")
            check(21, "finish_reason=tool_calls", False, "exception")

        # ────────────────────────────────────────────────────────────
        # Test 5: Streaming no tools → plain text passthrough (regression)
        # ────────────────────────────────────────────────────────────
        print("\n  Test 5: Streaming — no tools (regression: plain text passthrough)")
        try:
            chunks = await _post_chat(
                client,
                [{"role": "user", "content": "Say hello in a friendly way."}],
                stream=True,
                tools=None,  # No tools!
            )

            tool_call_chunks: list[dict] = []
            content_parts: list[str] = []
            done_chunk = None

            for ch in chunks:
                if ch.get("_done"):
                    continue
                choices = ch.get("choices", [])
                if not choices:
                    continue
                delta = choices[0].get("delta", {})
                tc_delta = delta.get("tool_calls")
                content = delta.get("content")
                finish = choices[0].get("finish_reason")

                if tc_delta:
                    tool_call_chunks.append(ch)
                if content:
                    content_parts.append(str(content))
                if finish:
                    done_chunk = ch

            full_content = "".join(content_parts)
            check(
                22, "No tool_calls deltas (no tools requested)",
                len(tool_call_chunks) == 0,
                f"got {len(tool_call_chunks)} tool_call chunks",
            )
            check(
                23, "Content deltas received",
                len(content_parts) > 0,
                f"got {len(content_parts)} content parts",
            )
            check(
                24, "Content contains text (no markers)",
                len(full_content.strip()) > 0
                and "<tool_call>" not in full_content,
                f"full_content={full_content[:100]}",
            )
            check(
                25, "finish_reason=stop (not tool_calls)",
                done_chunk is not None
                and done_chunk.get("choices", [{}])[0].get("finish_reason") == "stop",
                f"done_chunk={done_chunk}",
            )
        except Exception as e:
            import traceback; traceback.print_exc()
            check(22, "No tool_calls deltas", False, str(e)[:150])
            check(23, "Content deltas received", False, "exception")
            check(24, "Content text no markers", False, "exception")
            check(25, "finish_reason=stop", False, "exception")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def main() -> int:
    global FAILED

    print("🔍 FLLMingo Tool-Shim End-to-End Verification\n")

    # 1. Start mock server
    print("--- Phase 1: Start mock server ---")
    server = await start_mock_server()

    # 2. Backup config + add provider (hot-reload will pick it up)
    print("\n--- Phase 2: Config management ---")
    backup_config()
    modify_config_add_provider()

    # Wait for FLLMingo's config hot-reload (mtime poll every 2s)
    print("  Waiting 3s for config hot-reload...")
    await asyncio.sleep(3)

    # Verify FLLMingo is reachable
    try:
        async with httpx.AsyncClient() as c:
            r = await c.get(f"{FLLMINGO_URL}/api/health", timeout=10.0)
            health_ok = r.status_code == 200 and "ok" in r.text.lower()
    except Exception:
        health_ok = False

    check(0, "FLLMingo service reachable", health_ok, "health check failed")
    if not health_ok:
        print("  ⚠ FLLMingo is not reachable — aborting tests")
        restore_config()
        server.close()
        await server.wait_closed()
        return 1

    # 3. Run tests
    print("\n--- Phase 3: Run end-to-end tests ---")
    await run_tests()

    # 4. Cleanup
    print("\n--- Phase 4: Cleanup ---")

    # Restore config
    restore_config()

    # Wait for hot-reload to restore original config
    print("  Waiting 3s for config hot-reload (restore)...")
    await asyncio.sleep(3)

    # Kill mock server
    server.close()
    await server.wait_closed()
    print("  Mock server stopped")

    # Summary
    global PASSED, TOTAL
    print(f"\n{'=' * 50}")
    if FAILED == 0:
        print(f"  ✅ ALL {PASSED}/{TOTAL} checks passed")
    else:
        print(f"  ❌ {PASSED}/{TOTAL} checks passed, {FAILED} FAILED")
    print(f"{'=' * 50}\n")

    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted")
        # Best-effort cleanup
        if os.path.exists(BACKUP_PATH):
            shutil.move(BACKUP_PATH, CONFIG_PATH)
        rc = 1
    sys.exit(rc)
