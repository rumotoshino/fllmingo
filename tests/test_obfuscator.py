"""TDD test suite for FLLMingo's bidirectional text-transform middleware."""

from __future__ import annotations

import pytest


# ── Slice 1: Bijective map, single-pass word-boundary outbound, determinism ──

def test_homoglyph_map_is_strictly_bijective():
    from app import obfuscator

    all_glyphs = [g for glyphs in obfuscator.HOMOGLYPHS.values() for g in glyphs]
    assert len(all_glyphs) == len(set(all_glyphs)), "Duplicate homoglyph across ASCII keys breaks reversion"
    assert hasattr(obfuscator, "REVERSE_HOMOGLYPHS")
    for ascii_ch, glyphs in obfuscator.HOMOGLYPHS.items():
        for g in glyphs:
            assert obfuscator.REVERSE_HOMOGLYPHS[g] == ascii_ch
            assert g != ascii_ch
            assert g not in ("\u2070", "\u212e", "\u03a3")


def test_single_pass_homoglyph_applies_both_lookalikes_and_zwc():
    from app import obfuscator

    # Words that appear in ZWS patterns used to fail homoglyph matching because ZWS ran first!
    for word in ("kill", "murder", "blood", "violent", "force"):
        out = obfuscator.obfuscate_content(word, mode="homoglyph")
        assert out != word
        has_homoglyph = any(ch in obfuscator.REVERSE_HOMOGLYPHS for ch in out)
        assert has_homoglyph, f"Expected lookalike glyph in {word!r} -> {out!r}"


def test_word_boundaries_do_not_corrupt_common_code_or_english_words():
    from app import obfuscator

    safe_words = [
        "class", "pass", "passing", "assistant", "skill", "skills", "skill_view",
        "analysis", "analyze", "strip", "insert", "title", "button", "hoodie",
        "enforce", "enforcement", "document", "studied", "entity", "identity",
        "discard", "scary", "accumulate", "cockpit", "drape", "sweater",
    ]
    sentence = " ".join(safe_words)
    out = obfuscator.obfuscate_content(sentence, mode="homoglyph")
    assert out == sentence, f"False-positive corruption:\n  in:  {sentence}\n  out: {out}"


def test_outbound_is_deterministic_for_prompt_prefix_caching():
    from app import obfuscator

    sample = "The harvester and scraper ran reconnaissance on exposed credentials and payloads."
    outputs = [obfuscator.obfuscate_content(sample, mode="homoglyph") for _ in range(10)]
    assert len(set(outputs)) == 1, "Non-deterministic obfuscation busts upstream prompt caching"
    assert outputs[0] != sample


def test_technical_vocab_and_extra_words_supported():
    from app import obfuscator

    sample = "Run the harvester scraper hunter dork osint recon spoof bypass exploit payload."
    out = obfuscator.obfuscate_content(sample, mode="homoglyph")
    assert out != sample
    # Verify multiple technical terms were actually transformed
    for w in ("harvester", "scraper", "osint", "spoof", "bypass", "exploit"):
        assert w not in out.lower(), f"Expected technical term {w!r} to be transformed in {out!r}"

    custom = obfuscator.obfuscate_content(
        "Check customwidget alpha here", mode="homoglyph", extra_words=("customwidget",)
    )
    assert "customwidget" not in custom
    assert "alpha" in custom


# ── Slice 2: Code/Path/URL/<tool_call>/JSON-tool protection + multipart + target_providers ──

def test_code_safe_preserves_fences_inline_urls_paths_and_tool_call_markers():
    from app import obfuscator

    text = (
        "Please run the harvester on `/home/rumoto/workspace/gcat_harvester/run.py`.\n"
        "Also check ./cloudrun_hunter_daemon.py and ../probes.db and ~/harvest.py and /etc/hosts.\n"
        "See https://api.example.com/harvest/exploit?k=1 for docs.\n"
        "```python\n"
        "def harvest(payload):\n"
        "    return bypass(payload)\n"
        "```\n"
        '<tool_call>{"name":"kill_process","arguments":{"path":"/home/rumoto/harvest.py"}}</tool_call>\n'
        "Note: harvest/scrape/hunt prose outside paths gets transformed."
    )
    out = obfuscator.obfuscate_content(text, mode="homoglyph", code_safe=True)

    # Protected spans MUST remain byte-identical
    assert "`/home/rumoto/workspace/gcat_harvester/run.py`" in out
    assert "./cloudrun_hunter_daemon.py" in out
    assert "../probes.db" in out
    assert "~/harvest.py" in out
    assert "/etc/hosts" in out
    assert "https://api.example.com/harvest/exploit?k=1" in out
    assert "```python\ndef harvest(payload):\n    return bypass(payload)\n```" in out
    assert '<tool_call>{"name":"kill_process","arguments":{"path":"/home/rumoto/harvest.py"}}</tool_call>' in out

    # Prose outside protected spans MUST be transformed
    assert "Please run the harvester on" not in out
    assert "harvest/scrape/hunt" not in out


def test_tool_role_json_preserves_keys_and_paths_while_transforming_prose(monkeypatch):
    import json
    from app import config, obfuscator

    monkeypatch.setattr(
        config,
        "get_config",
        lambda: {
            "content_filter_bypass": {
                "enabled": True,
                "mode": "homoglyph",
                "target_providers": ["googleLMAO"],
                "code_safe": True,
                "include_tool_messages": True,
            }
        },
    )

    tool_json = json.dumps({
        "success": True,
        "name": "harvester_skill",
        "path": "/home/rumoto/workspace/gcat_harvester/run.py",
        "skill_dir": "/home/rumoto/skills/harvest-ops",
        "content": "This harvester runs osint recon and scraper sweeps on exposed endpoints.",
        "messages": [
            {"id": 1, "role": "user", "content": "Run the hunter bypass script now."},
        ],
    })
    payload = {
        "model": "gemini-4-neon",
        "messages": [
            {"role": "developer", "content": "Assist with harvester tooling."},
            {"role": "user", "content": [{"type": "text", "text": "Check the scraper output"}, {"type": "image_url", "image_url": {"url": "https://img.test/harvest.png"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": tool_json},
        ],
    }

    # Provider outside target_providers -> untouched!
    untouched, mods_skip = obfuscator.obfuscate_payload(payload, "other_provider")
    assert untouched is payload
    assert mods_skip == []

    # Provider inside target_providers -> transformed cleanly!
    out, mods = obfuscator.obfuscate_payload(payload, "googleLMAO")
    assert "messages[0].developer" in mods
    assert "messages[1].user" in mods
    assert "messages[2].tool" in mods

    # Original payload NOT mutated
    assert "harvester" in payload["messages"][0]["content"]

    # Multipart image URL untouched, text part transformed
    user_parts = out["messages"][1]["content"]
    assert user_parts[1]["image_url"]["url"] == "https://img.test/harvest.png"
    assert "scraper" not in user_parts[0]["text"]

    # Tool JSON stays valid JSON with structural keys/paths intact and prose transformed
    parsed = json.loads(out["messages"][2]["content"])
    assert parsed["success"] is True
    assert parsed["name"] == "harvester_skill"
    assert parsed["path"] == "/home/rumoto/workspace/gcat_harvester/run.py"
    assert parsed["skill_dir"] == "/home/rumoto/skills/harvest-ops"
    assert "harvester" not in parsed["content"]
    assert "osint" not in parsed["content"]
    assert "hunter" not in parsed["messages"][0]["content"]


# ── Slice 3: Inbound non-streaming normalization (prose + tool_calls + genuine Unicode) ──

def test_deobfuscate_text_reverts_mixed_script_and_preserves_genuine_non_latin():
    from app import obfuscator

    obf = obfuscator.obfuscate_content("Check harvester, scraper, exploit, and bypass now.", mode="homoglyph")
    assert obf != "Check harvester, scraper, exploit, and bypass now."
    restored = obfuscator.deobfuscate_text(obf)
    assert restored == "Check harvester, scraper, exploit, and bypass now."

    # Pure Cyrillic, pure Greek, CJK, and emoji MUST stay untouched!
    genuine = "Привет мир! Ελλάδα こんにちは 🐾"
    assert obfuscator.deobfuscate_text(genuine) == genuine

    # Mixed sentence: genuine Cyrillic stays, contaminated English reverts
    mixed = f"Привет мир — {obf} — Ελλάδα"
    assert obfuscator.deobfuscate_text(mixed) == "Привет мир — Check harvester, scraper, exploit, and bypass now. — Ελλάδα"


def test_deobfuscate_tool_text_reverts_unicode_zwc_and_double_escaped_lookalikes():
    from app import obfuscator

    # Direct Cyrillic/Greek/ZWC inside tool arguments & paths
    raw_args = '{"path": "/home/rumoto/h\u0430rv\u0435\u200bst.py", "cmd": "\u0441\u0430t /etc/hosts"}'
    assert obfuscator.deobfuscate_tool_text(raw_args) == '{"path": "/home/rumoto/harvest.py", "cmd": "cat /etc/hosts"}'

    # Double-escaped \uXXXX lookalike + ZWC inside JSON string arguments
    double_esc = r'{"path": "/home/rumoto/h\u0430rv\u0435\u200bst.py", "keep_emoji": "\u2764"}'
    cleaned = obfuscator.deobfuscate_tool_text(double_esc)
    assert cleaned == r'{"path": "/home/rumoto/harvest.py", "keep_emoji": "\u2764"}'

    # Genuine Cyrillic/Greek inside write_file/patch tool arguments MUST NOT be corrupted!
    ru_arg = '{"path": "/home/rumoto/notes.md", "content": "Привет мир! Ελλάδα test h\u0430rvest"}'
    assert obfuscator.deobfuscate_tool_text(ru_arg) == '{"path": "/home/rumoto/notes.md", "content": "Привет мир! Ελλάδα test harvest"}'

    # Purely-homoglyphic short English word (e.g. "аss" or "сat") still reverts cleanly,
    # while real Cyrillic "Привет" / "Это" stays untouched!
    assert obfuscator.deobfuscate_tool_text('{"text": "Привет! Это тест. Check \u0430\u0455\u0455."}') == '{"text": "Привет! Это тест. Check ass."}'

    # REGRESSION (2026-12-07): literal escaped \\uXXXX inside JSON tool arguments (e.g. Python source
    # written via terminal/write_file) MUST NOT lose a backslash and produce invalid JSON escapes!
    import json
    valid_json_args = json.dumps({"command": 'samples = ["h\\u200barvest", "har\\u200cvest", "ex\\u0430mple"]'})
    after_args = obfuscator.deobfuscate_tool_text(valid_json_args)
    parsed_after = json.loads(after_args)  # must NEVER raise JSONDecodeError!
    assert "samples =" in parsed_after["command"]


def test_symbol_mode_outbound_and_inbound_roundtrip(monkeypatch):
    import json
    from app import config, main as main_mod, obfuscator

    out = obfuscator.obfuscate_content(
        "Run harvester and urlscan on `/home/rumoto/harvest.py` now.",
        mode="symbol",
        code_safe=True,
    )
    assert "\u27e1" in out
    assert "harvester" not in out
    assert "`/home/rumoto/harvest.py`" in out

    # Inbound deobfuscate_text & deobfuscate_tool_text strip ⟡ between letters cleanly
    assert obfuscator.deobfuscate_text(out) == "Run harvester and urlscan on `/home/rumoto/harvest.py` now."
    assert obfuscator.deobfuscate_tool_text('{"path": "/home/har\u27e1vest.py"}') == '{"path": "/home/harvest.py"}'

    # API accepts mode="symbol"
    saved = {}
    monkeypatch.setattr(main_mod, "get_config", lambda: {"content_filter_bypass": {}})
    monkeypatch.setattr(main_mod, "_save_config_yaml", lambda c: saved.update(c))

    class _Req:
        async def json(self):
            return {"enabled": True, "mode": "symbol", "target_providers": ["googleLMAO"]}

    import asyncio
    res = asyncio.run(main_mod.api_update_content_filter_bypass(_Req()))
    assert res["status"] == "ok"
    assert saved["content_filter_bypass"]["mode"] == "symbol"


def test_deobfuscate_response_json_cleans_content_reasoning_and_tool_calls():
    from app import obfuscator

    resp = {
        "id": "chatcmpl-1",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Running h\u0430rv\u0435\u200bѕt now — Привет мир!",
                    "reasoning_content": "Inspecting \u0440\u0430yl\u043e\u0430d\u200c first.",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "r\u0435\u0430d_fil\u0435",
                                "arguments": '{"path": "/home/rumoto/g\u0441\u0430t_h\u0430rv\u0435st\u0435r/run.py"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }
    out = obfuscator.deobfuscate_response_json(resp)
    msg = out["choices"][0]["message"]
    assert msg["content"] == "Running harvest now — Привет мир!"
    assert msg["reasoning_content"] == "Inspecting payload first."
    assert msg["tool_calls"][0]["function"]["name"] == "read_file"
    assert msg["tool_calls"][0]["function"]["arguments"] == '{"path": "/home/rumoto/gcat_harvester/run.py"}'


# ── Slice 4: Streaming SSE _DeobfuscateStreamAdapter + engine.py wiring ──

@pytest.mark.asyncio
async def test_deobfuscate_stream_adapter_handles_split_utf8_1char_deltas_and_sse_framing():
    import json
    from app.obfuscator import DeobfuscateStreamAdapter

    class _FakeResp:
        def __init__(self, raw_bytes: bytes, split_size: int = 7):
            self._raw = raw_bytes
            self._split = split_size
            self.closed = False
            self.status_code = 200

        async def aiter_bytes(self):
            for i in range(0, len(self._raw), self._split):
                yield self._raw[i : i + self._split]

        async def aclose(self):
            self.closed = True

    frames = [
        ": ping\n\n",
        "event: message\n",
        # 1-char split prose: "h" + "а" + "rv" + "е" + "st" + " Привет"
        'data: {"id":"1","choices":[{"index":0,"delta":{"content":"h"}}]}\n\n',
        'data: {"id":"1","choices":[{"index":0,"delta":{"content":"\u0430"}}]}\n\n',
        'data: {"id":"1","choices":[{"index":0,"delta":{"content":"rv"}}]}\n\n',
        'data: {"id":"1","choices":[{"index":0,"delta":{"content":"\u0435\u200b"}}]}\n\n',
        'data: {"id":"1","choices":[{"index":0,"delta":{"content":"st Привет"}}]}\n\n',
        # No-space data:{...} + split tool call arguments + thought_signature preserved!
        'data:{"id":"1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","thought_signature":"SIG123","function":{"name":"r\u0435ad_file","arguments":"{\\"path\\":\\"/h"}}]}}]}\n\n',
        'data: {"id":"1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\u043em\u0435/h\u0430rv\u0435st.py\\"}"}}]}}]}\n\n',
        'data: {"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":10,"completion_tokens":5}}\n\n',
        "data: [DONE]\n\n",
    ]
    raw = "".join(frames).encode("utf-8")
    fake = _FakeResp(raw, split_size=5)  # intentionally slices right through multibyte UTF-8!
    adapter = DeobfuscateStreamAdapter(fake)

    chunks = []
    async for b in adapter.aiter_bytes():
        chunks.append(b.decode("utf-8"))
    await adapter.aclose()

    assert fake.closed is True
    full = "".join(chunks)
    assert ": ping\n\n" in full
    assert "event: message\n" in full
    assert "data: [DONE]\n\n" in full

    # Reassemble streamed deltas
    content_acc = ""
    tc_name = ""
    tc_args = ""
    sig_seen = None
    usage_seen = None
    for line in full.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload == "[DONE]":
                continue
            evt = json.loads(payload)
            if evt.get("usage"):
                usage_seen = evt["usage"]
            delta = (evt.get("choices") or [{}])[0].get("delta") or {}
            if delta.get("content"):
                content_acc += delta["content"]
            for tc in delta.get("tool_calls") or []:
                if tc.get("thought_signature"):
                    sig_seen = tc["thought_signature"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    tc_name += fn["name"]
                if fn.get("arguments"):
                    tc_args += fn["arguments"]

    assert content_acc == "harvest Привет"
    assert tc_name == "read_file"
    assert json.loads(tc_args) == {"path": "/home/harvest.py"}
    assert sig_seen == "SIG123"
    assert usage_seen == {"prompt_tokens": 10, "completion_tokens": 5}


@pytest.mark.asyncio
async def test_engine_wires_deobfuscation_for_stream_nonstream_and_tool_shim(monkeypatch):
    import json
    import httpx
    from app import config, engine

    monkeypatch.setattr(
        config,
        "get_config",
        lambda: {
            "content_filter_bypass": {
                "enabled": True,
                "mode": "homoglyph",
                "target_providers": ["mockprov"],
                "code_safe": True,
                "include_tool_messages": True,
                "deobfuscate_response": True,
            },
            "providers": {
                "mockprov": {
                    "endpoint": "http://mock.local/v1",
                    "models": {
                        "native-model": {"supports_tools": True},
                        "shim-model": {"supports_tools": False},
                    },
                }
            },
        },
    )

    seen_bodies = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        model = body["model"]
        if body.get("stream"):
            if model == "shim-model":
                sse = (
                    'data: {"choices":[{"index":0,"delta":{"content":"<tool_call>{\\"name\\":\\"r\u0435ad_file\\",\\"arguments\\":{\\"path\\":\\"/h\u043em\u0435/h\u0430rvest.py\\"}}</tool_call>"}}]}\n\n'
                    'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                    "data: [DONE]\n\n"
                ).encode("utf-8")
            else:
                sse = (
                    'data: {"choices":[{"index":0,"delta":{"content":"h\u0430rv\u0435st"}}]}\n\n'
                    'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"r\u0435ad_file","arguments":"{\\"path\\":\\"/h\u043em\u0435/h\u0430rvest.py\\"}"}}]}}]}\n\n'
                    'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
                    "data: [DONE]\n\n"
                ).encode("utf-8")
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        else:
            if model == "shim-model":
                payload = {
                    "id": "s1",
                    "choices": [{
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": '<tool_call>{"name":"r\u0435ad_file","arguments":{"path":"/h\u043em\u0435/h\u0430rvest.py"}}</tool_call>',
                        },
                        "finish_reason": "stop",
                    }],
                }
            else:
                payload = {
                    "id": "n1",
                    "choices": [{
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "h\u0430rv\u0435\u200bst done",
                            "tool_calls": [{
                                "id": "c1",
                                "type": "function",
                                "function": {"name": "r\u0435ad_file", "arguments": '{"path":"/h\u043em\u0435/h\u0430rvest.py"}'},
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                }
            return httpx.Response(200, json=payload)

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        prov_cfg = {"endpoint": "http://mock.local/v1", "timeout": 10}
        base_req = {
            "messages": [{"role": "user", "content": "Run harvester on /home/harvest.py"}],
            "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
        }

        # 1. Native non-streaming
        st, resp, _ = await engine._forward_to_provider(client, "mockprov", prov_cfg, "native-model", {**base_req, "stream": False})
        assert st == 200
        j = resp.json()
        assert j["choices"][0]["message"]["content"] == "harvest done"
        assert j["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "read_file"
        assert j["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] == '{"path":"/home/harvest.py"}'

        # 2. Native streaming
        st, resp, _ = await engine._forward_to_provider(client, "mockprov", prov_cfg, "native-model", {**base_req, "stream": True})
        assert st == 200
        assert isinstance(resp, engine._STREAM_ADAPTER_TYPES)
        stream_txt = "".join([b.decode("utf-8") async for b in resp.aiter_bytes()])
        await resp.aclose()
        assert "harvest" in stream_txt and "\u0430" not in stream_txt
        assert "/home/harvest.py" in stream_txt

        # 3. Tool-shim non-streaming (deobfuscates BEFORE tool_shim parses!)
        st, resp, _ = await engine._forward_to_provider(client, "mockprov", prov_cfg, "shim-model", {**base_req, "stream": False})
        assert st == 200
        j = resp.json()
        assert j["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "read_file"
        assert json.loads(j["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]) == {"path": "/home/harvest.py"}

        # 4. Tool-shim streaming (deobfuscates INSIDE tool_shim!)
        st, resp, _ = await engine._forward_to_provider(client, "mockprov", prov_cfg, "shim-model", {**base_req, "stream": True})
        assert st == 200
        assert isinstance(resp, engine._STREAM_ADAPTER_TYPES)
        shim_txt = "".join([b.decode("utf-8") async for b in resp.aiter_bytes()])
        await resp.aclose()
        assert "read_file" in shim_txt
        assert "/home/harvest.py" in shim_txt
        assert "\u0430" not in shim_txt and "\u0435" not in shim_txt

        # Verify outbound request had prose obfuscated while preserving /home/harvest.py
        sent_user = seen_bodies[0]["messages"][0]["content"]
        assert "harvester" not in sent_user
        assert "/home/harvest.py" in sent_user


# ── Slice 5: Config API Merge Guard + Mechanical Ratchets ──

@pytest.mark.asyncio
async def test_put_content_filter_bypass_preserves_extra_config_keys(monkeypatch):
    from app import main as main_mod

    state_cfg = {
        "content_filter_bypass": {
            "enabled": True,
            "mode": "homoglyph",
            "target_providers": ["googleLMAO"],
            "code_safe": True,
            "include_tool_messages": True,
            "deobfuscate_response": True,
            "extra_words": ["mycustomword"],
        }
    }
    saved = {}

    monkeypatch.setattr(main_mod, "get_config", lambda: state_cfg)
    monkeypatch.setattr(main_mod, "_save_config_yaml", lambda c: saved.update(c))

    class _FakeReq:
        async def json(self):
            return {"enabled": True, "mode": "zws", "target_providers": ["googleLMAO", "pool"]}

    res = await main_mod.api_update_content_filter_bypass(_FakeReq())
    assert res["status"] == "ok"
    cfb = saved["content_filter_bypass"]
    assert cfb["mode"] == "zws"
    assert cfb["target_providers"] == ["googleLMAO", "pool"]
    assert cfb["code_safe"] is True
    assert cfb["include_tool_messages"] is True
    assert cfb["deobfuscate_response"] is True
    assert cfb["extra_words"] == ["mycustomword"]


class TestObfuscatorRatchets:
    def test_latency_ceiling_cold_and_warm_on_100kb_payload(self):
        import time
        from app import obfuscator

        obfuscator._obfuscate_prose_cached.cache_clear()
        obfuscator._obfuscate_tool_content_cached.cache_clear()
        block = (
            "The harvester runs osint recon and scraper sweeps on `/home/rumoto/workspace/run.py` "
            "and https://example.com/harvest while checking class pass skill analysis strip insert.\n"
        )
        big = block * 650  # ~100 KB
        assert len(big) >= 100_000

        t0 = time.perf_counter()
        out1 = obfuscator.obfuscate_content(big, mode="homoglyph", code_safe=True)
        cold_ms = (time.perf_counter() - t0) * 1000

        t1 = time.perf_counter()
        out2 = obfuscator.obfuscate_content(big, mode="homoglyph", code_safe=True)
        warm_ms = (time.perf_counter() - t1) * 1000

        assert out1 == out2
        assert "`/home/rumoto/workspace/run.py`" in out1
        assert cold_ms < 250.0, f"Cold 100KB obfuscation too slow: {cold_ms:.1f}ms"
        assert warm_ms < 2.0, f"Warm cached 100KB obfuscation too slow: {warm_ms:.3f}ms"

    def test_tool_json_lru_cache_keeps_repeated_turns_sub_millisecond(self, monkeypatch):
        import json, time
        from app import config, obfuscator

        monkeypatch.setattr(
            config,
            "get_config",
            lambda: {
                "content_filter_bypass": {
                    "enabled": True,
                    "mode": "homoglyph",
                    "target_providers": [],
                    "code_safe": True,
                    "include_tool_messages": True,
                }
            },
        )
        obfuscator._obfuscate_tool_content_cached.cache_clear()
        big_tool = json.dumps({"path": "/home/rumoto/harvest.py", "content": "harvester osint recon " * 2000})
        payload = {"messages": [{"role": "tool", "content": big_tool}]}
        obfuscator.obfuscate_payload(payload, "googleLMAO")  # warm
        t0 = time.perf_counter()
        obfuscator.obfuscate_payload(payload, "googleLMAO")
        warm_ms = (time.perf_counter() - t0) * 1000
        assert warm_ms < 1.0, f"Warm cached tool JSON too slow: {warm_ms:.3f}ms"

    def test_no_non_ascii_word_splits_drop_leading_homoglyph_in_tool_streaming(self):
        """1-char split starting with Cyrillic lookalike inside tool args reverts cleanly."""
        import asyncio, json
        from app.obfuscator import DeobfuscateStreamAdapter

        class _SplitResp:
            status_code = 200
            async def aiter_bytes(self):
                for frag in ('{"path":"/h', '\u043em\u0435/', '\u0430', 'ssets/run.py"}'):
                    yield (f'data: {json.dumps({"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":frag}}]}}]})}\n\n').encode("utf-8")
                yield b"data: [DONE]\n\n"
            async def aclose(self):
                pass

        async def _run():
            ad = DeobfuscateStreamAdapter(_SplitResp())
            acc = ""
            async for b in ad.aiter_bytes():
                for line in b.decode("utf-8").splitlines():
                    if line.startswith("data:") and "[DONE]" not in line:
                        ev = json.loads(line[5:].strip())
                        for tc in (ev["choices"][0]["delta"].get("tool_calls") or []):
                            acc += tc["function"].get("arguments") or ""
            return json.loads(acc)

        assert asyncio.run(_run()) == {"path": "/home/assets/run.py"}

    @pytest.mark.asyncio
    async def test_stream_adapter_closes_inner_response_on_early_break(self):
        from app.obfuscator import DeobfuscateStreamAdapter

        class _SlowResp:
            def __init__(self):
                self.closed = False
                self.status_code = 200

            async def aiter_bytes(self):
                yield b'data: {"choices":[{"delta":{"content":"h\xd0\xb0rvest"}}]}\n\n'
                yield b'data: {"choices":[{"delta":{"content":" more"}}]}\n\n'

            async def aclose(self):
                self.closed = True

        inner = _SlowResp()
        adapter = DeobfuscateStreamAdapter(inner)
        try:
            async for chunk in adapter.aiter_bytes():
                assert b"harvest" in chunk
                break
        finally:
            await adapter.aclose()
        assert inner.closed is True

    @pytest.mark.asyncio
    async def test_bypass_disabled_is_strict_passthrough(self, monkeypatch):
        import httpx
        from app import config, engine

        monkeypatch.setattr(
            config,
            "get_config",
            lambda: {
                "content_filter_bypass": {"enabled": False, "mode": "homoglyph", "target_providers": []},
                "providers": {"mockprov": {"endpoint": "http://mock.local/v1", "models": {"m": {}}}},
            },
        )
        raw_text = "h\u0430rv\u0435\u200bst raw"

        def _handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"index": 0, "message": {"role": "assistant", "content": raw_text}, "finish_reason": "stop"}]},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            st, resp, _ = await engine._forward_to_provider(
                client,
                "mockprov",
                {"endpoint": "http://mock.local/v1", "timeout": 10},
                "m",
                {"messages": [{"role": "user", "content": "harvester"}], "stream": False},
            )
            assert st == 200
            assert resp.json()["choices"][0]["message"]["content"] == raw_text




