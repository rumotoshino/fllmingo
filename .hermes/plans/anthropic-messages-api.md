# Anthropic Messages API for FLLMingo — Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Add native Anthropic `/v1/messages` compatibility to FLLMingo so Claude Code-style clients can connect without using the OpenAI shim.

**Architecture:** Extend the existing FastAPI router with an Anthropic-compatible endpoint, translate Anthropic message payloads into FLLMingo’s internal chat-completions shape, route through the current engine, then translate responses back into Anthropic format. Keep the routing core unchanged; this is an adapter layer, not a rewrite.

**Tech Stack:** Python, FastAPI, httpx, Pydantic-style request translation, existing FLLMingo engine/database/config stack.

---

## Scope

This feature adds first-class Anthropic compatibility to FLLMingo:
- `POST /v1/messages`
- Streaming and non-streaming support
- Tool-use translation where possible
- Basic model aliasing / resolution through existing FLLMingo providers and tiers
- Usage reporting in Anthropic-compatible response shape

## Non-goals

- Full Anthropic beta feature parity on day one
- Rebuilding the engine or provider routing
- Changing existing OpenAI-compatible endpoints
- Replacing the current cost/budget/circuit-breaker machinery

---

## Task 1: Add failing tests for `/v1/messages`

**Objective:** Lock down the expected Anthropic request/response shapes before touching production code.

**Files:**
- Create: `tests/test_anthropic_messages_api.py`
- Modify: none

**Step 1: Write failing tests**

Cover these cases:
1. Non-streaming `/v1/messages` returns Anthropic-shaped JSON.
2. Streaming `/v1/messages` returns SSE chunks and terminates with `[DONE]`.
3. Request translation converts `messages`, `system`, `max_tokens`, and `stream` correctly.
4. Response translation preserves `content`, `stop_reason`, and `usage`.
5. Tool use payloads are accepted and forwarded if supported by the routed provider.

Example assertions:
```python
assert response.json()["type"] == "message"
assert response.json()["role"] == "assistant"
assert "content" in response.json()
assert response.json()["usage"]["input_tokens"] >= 0
```

**Step 2: Run test to verify failure**

Run:
```bash
pytest tests/test_anthropic_messages_api.py -v
```

Expected: FAIL — endpoint missing / response shape wrong.

**Step 3: Commit**

```bash
git add tests/test_anthropic_messages_api.py
git commit -m "test: add failing coverage for anthropic messages api"
```

---

## Task 2: Add request translation helpers

**Objective:** Convert Anthropic messages payloads into the internal payload FLLMingo already routes.

**Files:**
- Modify: `app/main.py`
- Optionally create: `app/anthropic.py` if the translation logic gets large

**Step 1: Implement translation helpers**

Translate:
- `model` → existing FLLMingo model resolution
- `messages` → OpenAI-style `messages`
- Anthropic `system` string or blocks → `system` message
- `max_tokens` → existing `max_tokens`
- `stream` passthrough
- `tools` → tool schema already used by the engine when possible
- `tool_choice` passthrough if compatible

**Step 2: Keep the translator conservative**

If Anthropic-specific input is unsupported, pass through the fields you can safely map and ignore the rest rather than inventing behavior.

**Step 3: Add unit coverage**

Add tests for:
- string system prompt
- list-of-blocks user content
- assistant messages
- empty / omitted optional fields

**Step 4: Commit**

```bash
git add app/main.py tests/test_anthropic_messages_api.py
git commit -m "feat: translate anthropic messages requests"
```

---

## Task 3: Add response translation helpers

**Objective:** Translate internal OpenAI-style responses back into Anthropic response objects.

**Files:**
- Modify: `app/main.py` or `app/anthropic.py`
- Modify: `app/engine.py` only if a shared response envelope is needed

**Step 1: Non-streaming translation**

Map the final internal response into Anthropic shape:
- `type: "message"`
- `role: "assistant"`
- `content: [...]`
- `stop_reason`
- `usage: { input_tokens, output_tokens }`

**Step 2: Streaming translation**

Wrap internal chunks into Anthropic SSE events if needed. At minimum:
- forward deltas correctly
- keep the final done event
- include usage in a final chunk/event

**Step 3: Add tests**

Verify that:
- content is preserved
- stop reasons map correctly
- usage is non-zero when upstream reports usage

**Step 4: Commit**

```bash
git add app/main.py tests/test_anthropic_messages_api.py
git commit -m "feat: translate responses to anthropic format"
```

---

## Task 4: Wire `/v1/messages` into FastAPI

**Objective:** Expose the Anthropic endpoint in the live API.

**Files:**
- Modify: `app/main.py`

**Step 1: Add route handler**

Implement `POST /v1/messages` next to the existing OpenAI-compatible routes.

**Step 2: Reuse the existing engine**

Do not route directly to providers from the handler. Build a translated internal payload, call the existing request pipeline, then translate the result back.

**Step 3: Keep auth/rate-limit/budget behavior consistent**

The endpoint should go through the same middleware and policy checks as `/v1/chat/completions`.

**Step 4: Commit**

```bash
git add app/main.py
git commit -m "feat: add anthropic messages endpoint"
```

---

## Task 5: Verify end-to-end with live requests

**Objective:** Prove the new endpoint works against the running service.

**Files:**
- None or maybe `tests/` if integration tests are added

**Step 1: Restart services**

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
systemctl --user restart fllmingo.service
```

**Step 2: Non-streaming request**

Send a minimal Anthropic `/v1/messages` request and confirm:
- HTTP 200
- `type == "message"`
- response contains assistant content
- usage is populated

**Step 3: Streaming request**

Confirm:
- SSE events arrive
- final `[DONE]` arrives
- last chunk has completion metadata

**Step 4: Database/log verification**

Check the request appears in:
- `/api/requests`
- token stats
- cost stats

**Step 5: Commit any test updates**

```bash
git add tests/
git commit -m "test: verify anthropic messages endpoint"
```

---

## Suggested implementation order

1. Tests first
2. Request translation
3. Response translation
4. Route wiring
5. Live verification

---

## Acceptance criteria

- `/v1/messages` exists and responds successfully
- Streaming and non-streaming both work
- Existing `/v1/chat/completions` and `/v1/responses` continue working
- Usage is preserved in the new format
- No regressions in budgets, auth, circuit breaker, or request logging

---

## Nice-to-have follow-ups after this lands

- Embeddings endpoint
- Prometheus `/metrics`
- OpenTelemetry spans
- Per-key quotas
- RTK token compression
