"""TDD suite for FLLMingo v10 true request counting, universal tokenization,
3-tier pricing, streaming TTFT/latency, mid-stream error detection, combo
strategies, and indexed SQLite analytics (Pre-Flight Gates G1-G8).
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app import config as cfg_mod
from app import database as db
from app import engine
from app import main
from app import pricing
from app import sanitizer
from app import state
from app import tokenizer


def test_gate_g1_zero_sql_date_wrappers_in_where_clauses():
    """G1: No WHERE date(timestamp) or WHERE strftime(..., timestamp) full-table scans."""
    src = (Path(db.__file__)).read_text(encoding="utf-8")
    assert "WHERE date(timestamp)" not in src
    assert "WHERE strftime(" not in src


def test_universal_usage_extractor_all_six_shapes():
    # 1. Standard OpenAI root usage + prompt_tokens_details / completion_tokens_details
    u1 = tokenizer.extract_usage_universal({
        "usage": {
            "prompt_tokens": 1200,
            "completion_tokens": 340,
            "prompt_tokens_details": {"cached_tokens": 800},
            "completion_tokens_details": {"reasoning_tokens": 140},
        }
    })
    assert u1 == (1200, 340, 800, 140)

    # 2. choices[0].usage (Together / Moonshot / Fireworks)
    u2 = tokenizer.extract_usage_universal({
        "choices": [{"index": 0, "delta": {}, "usage": {"prompt_tokens": 410, "completion_tokens": 95}}]
    })
    assert u2 == (410, 95, 0, 0)

    # 3. choices[0].delta.usage (New-API / One-API pool proxies)
    u3 = tokenizer.extract_usage_universal({
        "choices": [{"index": 0, "delta": {"usage": {"input_tokens": 512, "output_tokens": 88}}}]
    })
    assert u3 == (512, 88, 0, 0)

    # 4. Anthropic message.usage with cache_creation + cache_read
    u4 = tokenizer.extract_usage_universal({
        "message": {
            "usage": {
                "input_tokens": 100,
                "cache_creation_input_tokens": 250,
                "cache_read_input_tokens": 650,
                "output_tokens": 120,
            }
        }
    })
    assert u4 == (1000, 120, 650, 0)

    # 5. Gemini usageMetadata
    u5 = tokenizer.extract_usage_universal({
        "usageMetadata": {
            "promptTokenCount": 2048,
            "candidatesTokenCount": 310,
            "thoughtsTokenCount": 90,
            "cachedContentTokenCount": 1024,
        }
    })
    assert u5 == (2048, 400, 1024, 90)

    # 6. x_groq.usage
    u6 = tokenizer.extract_usage_universal({
        "x_groq": {"usage": {"prompt_tokens": 77, "completion_tokens": 33}}
    })
    assert u6 == (77, 33, 0, 0)


def test_subword_bpe_fallback_estimator_and_gate_g4_valid_snapshot():
    big_sys = "You are a systems architect. " * 1200  # ~34 KB > 5000 chars!
    payload = {
        "model": "premium",
        "stream": True,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": big_sys},
            {"role": "user", "content": "Explain epoll edge-triggered mode vs level-triggered mode in Linux."},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file from disk",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ],
    }
    est_pt = tokenizer.estimate_request_tokens(payload)
    assert est_pt > 4000, f"Expected >4000 prompt tokens for 34KB payload, got {est_pt}"

    est_ct = tokenizer.estimate_completion_tokens(
        content="Edge-triggered (EPOLLET) only notifies when readiness changes.",
        reasoning="Checking kernel fs/eventpoll.c semantics...",
        tool_calls=[{"function": {"name": "read_file", "arguments": '{"path":"/etc/hosts"}'}}],
    )
    assert 20 <= est_ct <= 120

    # Gate G4: build_request_snapshot MUST produce valid JSON even on 34 KB+ payloads
    snap_str = tokenizer.build_request_snapshot(payload)
    parsed = json.loads(snap_str)
    assert parsed["stream"] is True
    assert parsed["message_count"] == 2
    assert "read_file" in parsed["tools"]
    assert parsed["messages"][-1]["role"] == "user"
    assert "epoll" in parsed["messages"][-1]["content"]


def test_pricing_three_tier_resolution_with_wildcard_inheritance(tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
providers:
  wildcard_prov:
    endpoint: http://127.0.0.1:9999/v1
    models:
      "*":
        cost_per_1k_input: 0.002
        cost_per_1k_output: 0.008
  unpriced_prov:
    endpoint: http://127.0.0.1:9998/v1
    models: {}
""",
        encoding="utf-8",
    )
    cfg_mod.load_config(cfg_file)

    # Tier 1: Wildcard config inheritance
    in_p, out_p, is_ref = pricing.resolve_model_pricing("wildcard_prov", "any-custom-model")
    assert (in_p, out_p, is_ref) == (0.002, 0.008, False)

    # Tier 2: Live catalog cache
    state.catalog_cache["data"] = [
        {"provider": "unpriced_prov", "id": "cat-special", "input_price": 0.0015, "output_price": 0.006}
    ]
    in_p2, out_p2, is_ref2 = pricing.resolve_model_pricing("unpriced_prov", "cat-special")
    assert (in_p2, out_p2, is_ref2) == (0.0015, 0.006, False)

    # Tier 3: Built-in frontier reference tariff
    in_p3, out_p3, is_ref3 = pricing.resolve_model_pricing("unpriced_prov", "gemini-premium/gemini-4-carbon")
    assert in_p3 > 0 and out_p3 > 0 and is_ref3 is True

    cost = pricing.compute_cost("unpriced_prov", "claude-opus-4-6", 10_000, 1_000)
    assert cost >= 0.07


def test_gate_g8_auto_strip_on_400_unions_stream_options(tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "routing:\n  auto_strip_on_400:\n    - reasoning_effort\n    - service_tier\n",
        encoding="utf-8",
    )
    cfg_mod.load_config(cfg_file)
    cleaned, stripped = sanitizer.auto_strip_on_400({
        "model": "x",
        "reasoning_effort": "high",
        "think": {"type": "enabled"},
        "stream_options": {"include_usage": True},
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert "stream_options" not in cleaned
    assert "think" not in cleaned
    assert "reasoning_effort" not in cleaned
    assert len(stripped) == 3


@pytest.mark.asyncio
async def test_health_probe_does_not_inflate_provider_requests_and_analytics_queries(tmp_path, monkeypatch):
    test_db = tmp_path / "router.db"
    monkeypatch.setattr(db, "_DB_PATH", test_db)
    monkeypatch.setattr(db, "_DB", None)

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
providers:
  googleLMAO:
    endpoint: http://127.0.0.1:9111/v1
  paid_pool:
    endpoint: http://127.0.0.1:9112/v1
""",
        encoding="utf-8",
    )
    cfg_mod.load_config(cfg_file)
    await db.init_db()

    # Simulate 50 background health probes (count_request=False) -> must record 0 requests!
    for _ in range(50):
        await db.update_provider_health("googleLMAO", success=True, count_request=False)

    # Log 2 real inference requests + 1 failure
    id1 = await db.log_request(
        request_id="r1",
        incoming_model="premium",
        resolved_provider="googleLMAO",
        resolved_model="gemini-4-carbon",
        tier="premium",
        status_code=200,
        latency_ms=420,
        ttft_ms=110,
        prompt_tokens=1500,
        completion_tokens=300,
        cached_tokens=500,
        reasoning_tokens=80,
        tokens_estimated=False,
        cost=0.005,
        api_key_prefix="llm-testkey1",
        response_excerpt="Hello Rumo!",
    )
    assert isinstance(id1, int) and id1 > 0
    await db.update_provider_health("googleLMAO", success=True, count_request=True)

    await db.log_request(
        request_id="r2",
        incoming_model="premium",
        resolved_provider="paid_pool",
        resolved_model="claude-opus-4-6",
        tier="premium",
        status_code=502,
        latency_ms=95,
        prompt_tokens=0,
        completion_tokens=0,
        cost=0.0,
        error="Upstream 502",
        api_key_prefix="llm-testkey1",
    )
    await db.update_provider_health("paid_pool", success=False, error="502", count_request=True)

    pstats = await db.get_provider_stats()
    g_stat = next(p for p in pstats if p["provider"] == "googleLMAO")
    assert g_stat["total_requests"] == 1, f"Health probes inflated count to {g_stat['total_requests']}!"
    assert g_stat["prompt_tokens"] == 1500
    assert g_stat["completion_tokens"] == 300

    # Per-provider latency percentiles (not fake "all"!)
    lat = await db.get_latency_stats("7d")
    provs = {p["provider"]: p for p in lat["providers"]}
    assert "googleLMAO" in provs
    assert provs["googleLMAO"]["p50"] == 420

    # Leaderboard sort="cost"
    lb = await db.get_leaderboard(sort="cost", period="7d")
    assert lb[0]["model"] == "gemini-4-carbon"
    assert lb[0]["cost"] == pytest.approx(0.005)

    # Time-series endpoint data
    ts = await db.get_timeseries_stats("24h")
    assert len(ts["buckets"]) == 24
    assert sum(b["requests"] for b in ts["buckets"]) == 2

    # Paginated & filtered query_requests
    q_ok = await db.query_requests(status_class="2xx", limit=10, offset=0)
    assert q_ok["total"] == 1
    assert q_ok["items"][0]["id"] == id1

    q_err = await db.query_requests(status_class="5xx", limit=10, offset=0)
    assert q_err["total"] == 1

    # Windowed API key usage
    win_cnt = await db.get_api_key_window_usage("llm-testkey1", "day")
    assert win_cnt == 2

    if db._DB:
        await db._DB.close()
        monkeypatch.setattr(db, "_DB", None)


@pytest.mark.asyncio
async def test_gates_g3_g5_g7_streaming_crlf_eof_fallback_ttft_and_midstream_error(tmp_path, monkeypatch):
    test_db = tmp_path / "router.db"
    monkeypatch.setattr(db, "_DB_PATH", test_db)
    monkeypatch.setattr(db, "_DB", None)

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
providers:
  mock_up:
    endpoint: http://mock.local/v1
    key: sk-test-1234567890
    type: openai
    models: {}
tiers:
  combo_rr:
    strategy: round_robin
    models:
      - provider: mock_up
        model: model-a
      - provider: mock_up
        model: model-b
passthrough:
  enabled: true
  providers: [mock_up]
""",
        encoding="utf-8",
    )
    cfg_mod.load_config(cfg_file)
    await db.init_db()

    seen_payloads: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        mod = body["model"]

        if mod == "crlf-eof-usage":
            # CRLF delimiter + final usage chunk WITHOUT trailing \n\n!
            async def gen1():
                yield b'data: {"choices":[{"index":0,"delta":{"content":"Hello "}}]}\r\n\r\n'
                await asyncio.sleep(0.06)
                yield b'data: {"choices":[{"index":0,"delta":{"content":"world!"}}]}\r\n\r\n'
                yield b'data: {"choices":[],"usage":{"prompt_tokens":321,"completion_tokens":45}}'

            return httpx.Response(200, stream=httpx.AsyncByteStream(), extensions={})

        return httpx.Response(200, json={
            "id": "cmpl-1",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": f"Reply from {mod}"}, "finish_reason": "stop"}],
            "usage": {},  # Intentionally empty usage to test BPE fallback estimator!
        })

    # Custom mock transport supporting streaming chunks with delay
    class MockStream(httpx.AsyncByteStream):
        def __init__(self, mode: str):
            self.mode = mode

        async def __aiter__(self):
            if self.mode == "crlf":
                yield b'data: {"choices":[{"index":0,"delta":{"content":"Hello "}}]}\r\n\r\n'
                await asyncio.sleep(0.06)
                yield b'data: {"choices":[{"index":0,"delta":{"content":"world!"}}]}\r\n\r\n'
                yield b'data: {"choices":[],"usage":{"prompt_tokens":321,"completion_tokens":45}}'
            elif self.mode == "no_usage":
                yield b'data: {"choices":[{"index":0,"delta":{"content":"Streamed without usage block"}}]}\n\n'
                yield b'data: [DONE]\n\n'
            elif self.mode == "midstream_err":
                yield b': keep-alive\n\n'
                yield b'data: {"error":{"message":"Quota exhausted mid-stream","code":429}}\n\n'

        async def aclose(self):
            pass

    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        mod = body["model"]
        if mod == "crlf-eof-usage":
            return httpx.Response(200, stream=MockStream("crlf"))
        if mod == "stream-no-usage":
            return httpx.Response(200, stream=MockStream("no_usage"))
        if mod == "stream-mid-err":
            return httpx.Response(200, stream=MockStream("midstream_err"))
        return httpx.Response(200, json={
            "id": "cmpl-1",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": f"Reply from {mod}"}, "finish_reason": "stop"}],
            "usage": {},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as client:
        # 1. CRLF + EOF usage + Gate G7 (latency_ms > ttft_ms) + outbound stream_options
        events = [ev async for ev in engine.route_request(
            {"model": "mock_up/crlf-eof-usage", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            client,
        )]
        assert seen_payloads[-1].get("stream_options") == {"include_usage": True}
        done_ev = next(d for t, d in events if t == "done")
        assert done_ev["prompt_tokens"] == 321
        assert done_ev["completion_tokens"] == 45
        assert done_ev["latency_ms"] >= 55
        assert done_ev["ttft_ms"] < done_ev["latency_ms"]
        row1 = await db.get_request_by_id(done_ev["id"])
        assert row1["response_excerpt"] == "Hello world!"

        # 2. Stream without usage -> fallback BPE estimator kicks in (tokens_estimated=1, >0 tokens!)
        events2 = [ev async for ev in engine.route_request(
            {"model": "mock_up/stream-no-usage", "stream": True, "messages": [{"role": "user", "content": "Count my tokens please"}]},
            client,
        )]
        done2 = next(d for t, d in events2 if t == "done")
        assert done2["prompt_tokens"] > 0 and done2["completion_tokens"] > 0
        assert done2["tokens_estimated"] is True

        # 3. Gate G5: Chunk-2 mid-stream error after `: keep-alive` must NOT log status_code=200!
        events3 = [ev async for ev in engine.route_request(
            {"model": "mock_up/stream-mid-err", "stream": True, "messages": [{"role": "user", "content": "trigger error"}]},
            client,
        )]
        latest = (await db.get_recent_requests(1))[0]
        assert latest["status_code"] >= 400
        assert "Quota exhausted" in (latest["error"] or "")

        # 4. Round-robin combo strategy rotates model-a -> model-b!
        ev_rr1 = [ev async for ev in engine.route_request(
            {"model": "combo_rr", "stream": False, "messages": [{"role": "user", "content": "1"}]},
            client,
        )]
        ev_rr2 = [ev async for ev in engine.route_request(
            {"model": "combo_rr", "stream": False, "messages": [{"role": "user", "content": "2"}]},
            client,
        )]
        m1 = next(d["model"] for t, d in ev_rr1 if t == "done")
        m2 = next(d["model"] for t, d in ev_rr2 if t == "done")
        assert {m1, m2} == {"model-a", "model-b"}

    if db._DB:
        await db._DB.close()
        monkeypatch.setattr(db, "_DB", None)


@pytest.mark.asyncio
async def test_gate_g3_models_poll_never_increments_key_usage_and_tier_scope_enforced(tmp_path, monkeypatch):
    test_db = tmp_path / "router.db"
    monkeypatch.setattr(db, "_DB_PATH", test_db)
    monkeypatch.setattr(db, "_DB", None)

    raw_key = "llm-TestScopedKey1234567890"
    key_hash = main._hash_key(raw_key)
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"""
server:
  auth_token: master-secret-token
providers:
  mock_up:
    endpoint: http://mock.local/v1
    key: sk-up
tiers:
  allowed_tier:
    strategy: fallback
    models:
      - provider: mock_up
        model: m1
  forbidden_tier:
    strategy: fallback
    models:
      - provider: mock_up
        model: m2
api_keys:
  - name: ScopedClient
    key_hash: "{key_hash}"
    key_prefix: "{raw_key[:12]}"
    allowed_tiers: ["allowed_tier"]
    quota_requests: 5
    quota_period: "day"
    usage_count: 0
    is_active: true
""",
        encoding="utf-8",
    )
    cfg_mod.load_config(cfg_file)
    await db.init_db()

    class FakeReq:
        def __init__(self, method: str, path: str):
            self.method = method
            self.headers = {"Authorization": f"Bearer {raw_key}"}
            self.url = type("U", (), {"path": path})()
            self.state = type("S", (), {})()

    for _ in range(20):
        ok = await main.verify_api_key(FakeReq("GET", "/v1/models"))
        assert ok is True

    assert await db.get_key_usage(raw_key[:12]) == 0
    assert cfg_mod.get_config()["api_keys"][0]["usage_count"] == 0

    inf_req = FakeReq("POST", "/v1/chat/completions")
    assert await main.verify_api_key(inf_req) is True
    await asyncio.sleep(0.05)
    assert await db.get_key_usage(raw_key[:12]) == 1
    assert getattr(inf_req.state, "allowed_tiers", None) == ["allowed_tier"]
    assert getattr(inf_req.state, "api_key_prefix", None) == raw_key[:12]

    if db._DB:
        await db._DB.close()
        monkeypatch.setattr(db, "_DB", None)


@pytest.mark.asyncio
async def test_gate_g6_client_stream_abort_logs_499_partial_tokens(tmp_path, monkeypatch):
    test_db = tmp_path / "router.db"
    monkeypatch.setattr(db, "_DB_PATH", test_db)
    monkeypatch.setattr(db, "_DB", None)

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
providers:
  mock_up:
    endpoint: http://mock.local/v1
    key: sk-test
passthrough:
  enabled: true
  providers: [mock_up]
""",
        encoding="utf-8",
    )
    cfg_mod.load_config(cfg_file)
    await db.init_db()

    class LongStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"index":0,"delta":{"content":"First partial sentence generated before abort."}}]}\n\n'
            await asyncio.sleep(0.02)
            yield b'data: {"choices":[{"index":0,"delta":{"content":"Second sentence that client cancels."}}]}\n\n'

        async def aclose(self):
            pass

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=LongStream()))) as client:
        gen = engine.route_request(
            {"model": "mock_up/abort-model", "stream": True, "messages": [{"role": "user", "content": "Write an essay"}]},
            client,
        )
        async for ev_type, _ in gen:
            if ev_type == "chunk":
                break
        await gen.aclose()

    rows = await db.get_recent_requests(5)
    assert len(rows) == 1
    assert rows[0]["status_code"] == 499
    assert rows[0]["completion_tokens"] > 0

    if db._DB:
        await db._DB.close()
        monkeypatch.setattr(db, "_DB", None)


def test_openrouter_dynamic_cross_provider_pricing_and_caching():
    """Verify googleLMAO/sigma/paid_pool models dynamically match OpenRouter tariffs + cache read/write + >200k overrides."""
    pricing.ingest_openrouter_models([
        {
            "id": "anthropic/claude-opus-5.5",
            "pricing": {
                "prompt": "0.000004",
                "completion": "0.000020",
                "input_cache_read": "0.0000002",
                "input_cache_write": "0.000005",
            },
        },
        {
            "id": "google/gemini-2.5-pro",
            "pricing": {
                "prompt": "0.00000125",
                "completion": "0.000010",
                "input_cache_read": "0.000000125",
                "overrides": [
                    {
                        "min_prompt_tokens": 200000,
                        "prompt": "0.0000025",
                        "completion": "0.000015",
                        "input_cache_read": "0.00000025",
                    }
                ],
            },
        },
    ])

    det = pricing.resolve_pricing_detail("googleLMAO", "vsllm/claude-opus-5-5-antigravity")
    assert det.source == "openrouter:anthropic/claude-opus-5.5"

    assert pricing.compute_cost("googleLMAO", "claude-opus-5.5", 10000, 2000) == pytest.approx(0.08)
    assert pricing.compute_cost("googleLMAO", "claude-opus-5.5", 10000, 2000, cached_tokens=8000) == pytest.approx(0.0496)
    assert pricing.compute_cost("googleLMAO", "claude-opus-5.5", 10000, 2000, cache_write_tokens=8000) == pytest.approx(0.088)

    det_long = pricing.resolve_pricing_detail("sigma", "[CN-All]gemini-2.5-pro-preview-N183", prompt_tokens=250000)
    assert det_long.input_per_1k == pytest.approx(0.0025)
    assert det_long.output_per_1k == pytest.approx(0.015)


def test_historical_backfill_recovers_routes_tokens_cache_and_costs(tmp_path):
    """Verify backfill recovers blank resolved_model, truncated request_body tokens, Hermes assistant turns + cache ratio, and cost."""
    import sqlite3
    from app import backfill

    pricing.ingest_openrouter_models([
        {
            "id": "anthropic/claude-opus-5.5",
            "pricing": {"prompt": "0.000004", "completion": "0.000020", "input_cache_read": "0.0000002"},
        }
    ])

    h_db = tmp_path / "state.db"
    hc = sqlite3.connect(h_db)
    hc.executescript("""
        CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT);
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,
            tool_calls TEXT, reasoning TEXT, reasoning_content TEXT,
            timestamp REAL, token_count INTEGER
        );
        CREATE TABLE session_model_usage (
            session_id TEXT, model TEXT, input_tokens INTEGER,
            cache_read_tokens INTEGER, cache_write_tokens INTEGER
        );
    """)
    hc.execute("INSERT INTO sessions VALUES ('s1', 'googleLMAO/claude-opus-5.5')")
    hc.execute("INSERT INTO session_model_usage VALUES ('s1', 'googleLMAO/claude-opus-5.5', 2000, 8000, 0)")
    hc.execute(
        "INSERT INTO messages VALUES (1, 's1', 'assistant', 'Recovered assistant reply from Hermes state.db!', '', '', '', 1796644815.0, 250)"
    )
    hc.commit()
    hc.close()

    r_db = tmp_path / "router.db"
    rc = sqlite3.connect(r_db)
    rc.executescript(db.SCHEMA)
    for col_name, col_def in db._MIGRATION_COLUMNS:
        try:
            rc.execute(f"ALTER TABLE requests ADD COLUMN {col_name} {col_def}")
        except sqlite3.OperationalError:
            pass
    trunc_body = '{"messages":[{"role":"user","content":"' + ("Explain distributed consensus in detail. " * 140)
    trunc_body = trunc_body[:5000]
    rc.execute(
        """INSERT INTO requests (timestamp, incoming_model, resolved_provider, resolved_model, status_code, latency_ms, prompt_tokens, completion_tokens, cost, request_body)
           VALUES ('2026-12-07 12:00:00', 'googleLMAO/claude-opus-5.5', '', '', 200, 14500, 0, 0, 0.0, ?)""",
        (trunc_body,),
    )
    rc.commit()
    rc.close()

    summary = backfill.run_historical_backfill(r_db, hermes_state_dbs=[h_db], rumotouchy_db_path=None)
    assert summary["models_recovered"] == 1
    assert summary["tokens_recovered_hermes"] == 1
    assert summary["truncated_prompts_upgraded"] == 1
    assert summary["cached_rows_recovered"] == 1

    rc = sqlite3.connect(r_db)
    row = rc.execute(
        "SELECT resolved_provider, resolved_model, prompt_tokens, completion_tokens, cached_tokens, cost, response_excerpt FROM requests"
    ).fetchone()
    rc.close()
    assert row[0] == "googleLMAO"
    assert row[1] == "claude-opus-5.5"
    assert row[2] == 10000
    assert row[3] == 250
    assert row[4] == 8000
    assert row[5] > 0.0
    assert "Recovered assistant reply" in row[6]


@pytest.mark.asyncio
async def test_stream_client_close_after_done_logs_200_not_499_while_midstream_abort_logs_499(tmp_path, monkeypatch):
    """When downstream closes socket right after receiving `data: [DONE]`, must log 200 OK (never 499!)."""
    import sqlite3
    test_db = tmp_path / "router_done.db"
    monkeypatch.setattr(db, "_DB_PATH", test_db)
    monkeypatch.setattr(db, "_DB", None)
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "providers:\n  googleLMAO:\n    endpoint: http://127.0.0.1:9111/v1\n    api_key: test\n",
        encoding="utf-8",
    )
    cfg_mod.load_config(cfg_file)
    await db.init_db()

    class _FakeByteStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]):
            self._chunks = chunks

        async def __aiter__(self):
            for ch in self._chunks:
                yield ch

    # Case 1: Final chunk contains finish_reason + usage + data: [DONE], and client breaks immediately!
    resp_done = httpx.Response(200, stream=_FakeByteStream([
        b'data: {"choices":[{"index":0,"delta":{"content":"Hello Rumo!"}}]}\n\n',
        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":42000,"completion_tokens":18}}\n\ndata: [DONE]\n\n',
    ]))
    gen1 = engine._meter_and_yield_success(
        response=resp_done,
        is_stream=True,
        start_time=0.0,
        header_latency_ms=80,
        request_id="req-done-200",
        incoming_model="googleLMAO/gemini-4-carbon",
        prov_name="googleLMAO",
        model_name="gemini-4-carbon",
        tier_name="passthrough",
        incoming_payload={"model": "googleLMAO/gemini-4-carbon", "messages": [{"role": "user", "content": "hi"}]},
        retried=False,
        strip_log=[],
        api_key_prefix="llm-test",
        attempted=[],
    )
    async for ev_type, chunk_txt in gen1:
        if ev_type == "chunk" and "[DONE]" in chunk_txt:
            # Client closes socket immediately upon seeing data: [DONE] BEFORE generator exits loop!
            break
    await gen1.aclose()

    # Case 2: Client closes socket mid-sentence BEFORE finish_reason or [DONE] -> true 499!
    resp_abort = httpx.Response(200, stream=_FakeByteStream([
        b'data: {"choices":[{"index":0,"delta":{"content":"Partial sentence cut off"}}]}\n\n',
        b'data: {"choices":[{"index":0,"delta":{"content":" never reached"}}]}\n\n',
    ]))
    gen2 = engine._meter_and_yield_success(
        response=resp_abort,
        is_stream=True,
        start_time=0.0,
        header_latency_ms=80,
        request_id="req-abort-499",
        incoming_model="googleLMAO/gemini-4-carbon",
        prov_name="googleLMAO",
        model_name="gemini-4-carbon",
        tier_name="passthrough",
        incoming_payload={"model": "googleLMAO/gemini-4-carbon", "messages": [{"role": "user", "content": "hi"}]},
        retried=False,
        strip_log=[],
        api_key_prefix="llm-test",
        attempted=[],
    )
    async for ev_type, _ in gen2:
        if ev_type == "chunk":
            break
    await gen2.aclose()

    c = sqlite3.connect(test_db)
    r1 = c.execute("SELECT status_code, prompt_tokens, completion_tokens, error, response_excerpt FROM requests WHERE request_id='req-done-200'").fetchone()
    r2 = c.execute("SELECT status_code, prompt_tokens, completion_tokens, error FROM requests WHERE request_id='req-abort-499'").fetchone()
    c.close()
    assert r1 == (200, 42000, 18, None, "Hello Rumo!")
    assert r2[0] == 499 and r2[1] > 0 and r2[2] > 0 and "499" in r2[3]


def test_backfill_repairs_false_499_and_idempotently_imports_dropped_hermes_turns(tmp_path):
    import sqlite3
    from app import backfill

    h_db = tmp_path / "state.db"
    hc = sqlite3.connect(h_db)
    hc.executescript("""
        CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT, billing_base_url TEXT);
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,
            tool_calls TEXT, reasoning TEXT, reasoning_content TEXT,
            timestamp REAL, token_count INTEGER
        );
        CREATE TABLE session_model_usage (
            session_id TEXT, model TEXT, billing_base_url TEXT,
            input_tokens INTEGER, output_tokens INTEGER,
            cache_read_tokens INTEGER, cache_write_tokens INTEGER
        );
    """)
    hc.execute("INSERT INTO sessions VALUES ('sessA', 'googleLMAO/gemini-4-carbon', 'http://localhost:8100/v1')")
    hc.execute("INSERT INTO session_model_usage VALUES ('sessA', 'googleLMAO/gemini-4-carbon', 'http://localhost:8100/v1', 200000, 1000, 100000, 0)")
    hc.execute("INSERT INTO messages VALUES (10, 'sessA', 'user', 'Fix tokens please', '', '', '', 1796644800.0, NULL)")
    hc.execute("INSERT INTO messages VALUES (11, 'sessA', 'assistant', 'Turn 1 matched', '', '', '', 1796644810.0, 400)")
    hc.execute("INSERT INTO messages VALUES (12, 'sessA', 'user', 'And dropped turn?', '', '', '', 1796644900.0, NULL)")
    hc.execute("INSERT INTO messages VALUES (13, 'sessA', 'assistant', 'Turn 2 was dropped by pre-v10 GeneratorExit!', '', '', '', 1796644915.0, 600)")
    hc.commit()
    hc.close()

    r_db = tmp_path / "router.db"
    rc = sqlite3.connect(r_db)
    rc.executescript(db.SCHEMA)
    for col_name, col_def in db._MIGRATION_COLUMNS:
        try:
            rc.execute(f"ALTER TABLE requests ADD COLUMN {col_name} {col_def}")
        except sqlite3.OperationalError:
            pass
    # Turn 1 exists in router.db as a false 499! Turn 2 is completely missing from router.db!
    rc.execute(
        """INSERT INTO requests (timestamp, request_id, incoming_model, resolved_provider, resolved_model, status_code, latency_ms, prompt_tokens, completion_tokens, error)
           VALUES ('2026-12-07 12:00:05', 'live-req-1', 'googleLMAO/gemini-4-carbon', 'googleLMAO', 'gemini-4-carbon', 499, 5000, 100000, 400, 'Client aborted stream (499)')"""
    )
    rc.commit()
    rc.close()

    s1 = backfill.run_historical_backfill(r_db, hermes_state_dbs=[h_db], rumotouchy_db_path=None)
    assert s1["false_499_repaired"] == 1
    assert s1["missing_hermes_turns_imported"] == 1

    # Running a second time MUST be 100% idempotent (0 new imports, 0 duplicate rows!)
    s2 = backfill.run_historical_backfill(r_db, hermes_state_dbs=[h_db], rumotouchy_db_path=None)
    assert s2["missing_hermes_turns_imported"] == 0

    rc = sqlite3.connect(r_db)
    all_rows = rc.execute("SELECT request_id, status_code, prompt_tokens, completion_tokens, cached_tokens, error FROM requests ORDER BY id ASC").fetchall()
    rc.close()
    assert len(all_rows) == 2
    assert all_rows[0][1] == 200 and all_rows[0][5] is None
    assert all_rows[1][0].startswith("hermes-") and all_rows[1][1] == 200 and all_rows[1][2] > 150000 and all_rows[1][3] == 600
