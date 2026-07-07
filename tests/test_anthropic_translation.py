"""Task 2: unit tests for the Anthropic request/response translators."""
import json

from app.anthropic import translate_request, translate_response, translate_stream_chunk


def test_translate_request_string_system():
    body = {
        "model": "deepseek/deepseek-v4-pro",
        "system": "you are helpful",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 16,
    }
    cc = translate_request(body)
    assert cc["model"] == "deepseek/deepseek-v4-pro"
    assert cc["max_tokens"] == 16
    assert cc["stream"] is False
    assert cc["messages"][0] == {"role": "system", "content": "you are helpful"}
    assert cc["messages"][1] == {"role": "user", "content": "hello"}


def test_translate_request_blocks_content():
    body = {
        "model": "m",
        "system": [{"type": "text", "text": "be concise"}],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hi "},
                    {"type": "text", "text": "there"},
                ],
            }
        ],
    }
    cc = translate_request(body)
    assert cc["messages"][0] == {"role": "system", "content": "be concise"}
    assert cc["messages"][1]["content"] == "hi there"


def test_translate_request_passthrough_params():
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "x"}],
        "temperature": 0.2,
        "top_p": 0.9,
        "stop": ["END"],
        "max_tokens": 32,
    }
    cc = translate_request(body)
    assert cc["temperature"] == 0.2
    assert cc["top_p"] == 0.9
    assert cc["stop"] == ["END"]
    assert cc["max_tokens"] == 32


def test_translate_request_default_max_tokens():
    body = {"model": "m", "messages": [{"role": "user", "content": "x"}]}
    cc = translate_request(body)
    assert cc["max_tokens"] == 1024  # default safe ceiling


def test_translate_request_stream_flag():
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "x"}],
        "stream": True,
    }
    cc = translate_request(body)
    assert cc["stream"] is True


def test_translate_response_text_content():
    cc_response = {
        "id": "chatcmpl-abc",
        "model": "vsllm/MiniMax-M3",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "hello!"},
            }
        ],
        "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
    }
    out = translate_response(cc_response)
    assert out["type"] == "message"
    assert out["role"] == "assistant"
    assert out["stop_reason"] == "end_turn"
    assert out["content"] == [{"type": "text", "text": "hello!"}]
    assert out["usage"] == {"input_tokens": 8, "output_tokens": 2}


def test_translate_response_length_stop():
    cc_response = {
        "choices": [
            {"finish_reason": "length", "message": {"content": "cut…"}}
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 4, "total_tokens": 5},
    }
    out = translate_response(cc_response)
    assert out["stop_reason"] == "max_tokens"
    assert out["usage"]["output_tokens"] == 4


def test_translate_response_tool_use_finish():
    cc_response = {
        "choices": [
            {"finish_reason": "tool_calls", "message": {"content": ""}}
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    out = translate_response(cc_response)
    assert out["stop_reason"] == "tool_use"


def test_translate_response_input_output_aliases():
    cc_response = {
        "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
        "usage": {"input_tokens": 12, "output_tokens": 3},
    }
    out = translate_response(cc_response)
    assert out["usage"] == {"input_tokens": 12, "output_tokens": 3}


def test_translate_stream_chunk_basic():
    raw = (
        'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":" there"},"finish_reason":"stop"}],'
        '"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n'
        "data: [DONE]\n\n"
    )
    events = translate_stream_chunk(raw)
    # Expect: content_block_delta (x2), message_delta (usage), message_stop
    parsed = [json.loads(e[len("data: "):]) for e in events if e.startswith("data: ")]
    types = [e["type"] for e in parsed]
    assert types[0] == "content_block_delta"
    assert parsed[0]["delta"]["text"] == "hello"
    assert types[1] == "content_block_delta"
    assert parsed[1]["delta"]["text"] == " there"
    assert types[-2] == "message_delta"
    assert parsed[-2]["delta"]["usage"]["input_tokens"] == 5
    assert types[-1] == "message_stop"


def test_translate_stream_chunk_ignores_done():
    raw = "data: [DONE]\n\n"
    assert translate_stream_chunk(raw) == []