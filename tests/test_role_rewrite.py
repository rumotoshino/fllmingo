"""Unit tests for app/role_rewrite.py - provider-specific role rewriting preprocessor."""
from app.role_rewrite import rewrite_roles_for_provider


def test_no_provider_returns_input_unchanged():
    body = {"messages": [{"role": "user", "content": "hi"}]}
    out = rewrite_roles_for_provider(body, "openai")
    assert out == body
    assert out is not body  # new dict


def test_developer_role_rewritten_for_zhipu():
    body = {"messages": [
        {"role": "system", "content": "be concise"},
        {"role": "developer", "content": "dev notes"},
        {"role": "user", "content": "hello"},
    ]}
    out = rewrite_roles_for_provider(body, "zhipu")
    assert out["messages"][0]["role"] == "system"
    assert out["messages"][1]["role"] == "system"
    assert out["messages"][1]["content"] == "dev notes"
    assert out["messages"][2]["role"] == "user"


def test_other_roles_untouched():
    body = {"messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "tool", "content": "x", "tool_call_id": "abc"},
    ]}
    out = rewrite_roles_for_provider(body, "zhipu")
    assert out["messages"][0]["role"] == "user"
    assert out["messages"][1]["role"] == "assistant"
    assert out["messages"][2]["role"] == "tool"
    assert out["messages"][2]["tool_call_id"] == "abc"


def test_developer_unchanged_for_non_zhipu():
    body = {"messages": [{"role": "developer", "content": "x"}]}
    out = rewrite_roles_for_provider(body, "freetheai")
    assert out["messages"][0]["role"] == "developer"


def test_empty_messages_returns_copy():
    body = {"messages": []}
    out = rewrite_roles_for_provider(body, "zhipu")
    assert out == body
    assert out is not body


def test_missing_messages_key():
    body = {}
    out = rewrite_roles_for_provider(body, "zhipu")
    assert out == body


def test_preserves_non_messages_keys():
    body = {"messages": [{"role": "developer", "content": "x"}], "model": "glm-5", "tools": []}
    out = rewrite_roles_for_provider(body, "zhipu")
    assert out["model"] == "glm-5"
    assert out["tools"] == []


def test_multiple_developer_messages_all_rewritten():
    body = {"messages": [
        {"role": "developer", "content": "first"},
        {"role": "user", "content": "q"},
        {"role": "developer", "content": "second"},
    ]}
    out = rewrite_roles_for_provider(body, "zhipu")
    assert out["messages"][0]["role"] == "system"
    assert out["messages"][1]["role"] == "user"
    assert out["messages"][2]["role"] == "system"


def test_preserves_tool_calls_field_on_assistant():
    body = {"messages": [
        {"role": "assistant", "content": None, "tool_calls": [{"id": "x"}]},
    ]}
    out = rewrite_roles_for_provider(body, "zhipu")
    assert out["messages"][0]["tool_calls"] == [{"id": "x"}]
