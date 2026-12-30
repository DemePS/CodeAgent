"""seedagent.providers.openai_compat: the adapter that lets an OpenAI-compatible provider (Mistral, Scaleway,
...) stand in for `anthropic.Anthropic` -- request/response translation, streaming, and error mapping."""

import json

import anthropic
import httpx
import pytest

from seedagent.providers import openai_compat as oc


def test_system_and_simple_messages_translate_straight_across():
    out = oc._to_openai_messages("be helpful", [{"role": "user", "content": "hi"}])
    assert out == [{"role": "system", "content": "be helpful"}, {"role": "user", "content": "hi"}]


def test_a_cache_control_system_block_list_is_flattened_to_its_text():
    system = [{"type": "text", "text": "be helpful", "cache_control": {"type": "ephemeral"}}]
    assert oc._flatten_system(system) == "be helpful"
    assert oc._flatten_system(None) == ""
    assert oc._flatten_system("") == ""


def test_an_image_block_becomes_a_data_url():
    out = oc._to_openai_messages(None, [{"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QQ=="}},
    ]}])
    assert out == [{"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,QQ=="}},
    ]}]


def test_an_assistant_tool_use_becomes_a_tool_call_and_the_result_becomes_its_own_tool_message():
    messages = [
        {"role": "user", "content": "what time is it in Dakar?"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "Let me check."},
            {"type": "tool_use", "id": "call_1", "name": "get_time", "input": {"city": "Dakar"}},
        ]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "18:00"}]},
    ]
    out = oc._to_openai_messages(None, messages)
    assert out[1] == {"role": "assistant", "content": "Let me check.",
                      "tool_calls": [{"id": "call_1", "type": "function",
                                      "function": {"name": "get_time", "arguments": json.dumps({"city": "Dakar"})}}]}
    assert out[2] == {"role": "tool", "tool_call_id": "call_1", "content": "18:00"}


def test_a_tool_use_with_no_text_sends_null_content_not_an_empty_string():
    out = oc._to_openai_messages(None, [{"role": "assistant", "content": [
        {"type": "tool_use", "id": "call_1", "name": "f", "input": {}},
    ]}])
    assert out[0]["content"] is None


def test_a_server_side_only_tool_has_no_input_schema_and_is_dropped():
    tools = [
        {"name": "read_file", "description": "...", "input_schema": {"type": "object", "properties": {}}},
        {"type": "web_search_20250305", "name": "web_search", "max_uses": 4},  # Anthropic's server-side tool
    ]
    out = oc._to_openai_tools(tools)
    assert len(out) == 1
    assert out[0] == {"type": "function", "function": {"name": "read_file", "description": "...",
                                                        "parameters": {"type": "object", "properties": {}}}}


# --- Over HTTP (a mocked transport, no real network) -------------------------------------------------------------------

def _client(handler) -> oc._Messages:
    return oc._Messages(httpx.Client(base_url="https://fake.example/v1", transport=httpx.MockTransport(handler)))


def test_create_reads_text_and_usage_from_a_plain_json_response():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["model"] == "fake-model" and body["messages"][0]["content"] == "hi"
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "hello!"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        })
    message = _client(handler).create(model="fake-model", max_tokens=50, messages=[{"role": "user", "content": "hi"}])
    assert len(message.content) == 1 and message.content[0].type == "text" and message.content[0].text == "hello!"
    assert message.stop_reason == "end_turn"
    assert message.usage.input_tokens == 5 and message.usage.output_tokens == 2


def test_create_reads_a_tool_call_from_the_response():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "call_1", "function": {"name": "get_time", "arguments": '{"city": "Dakar"}'}},
        ]}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    message = _client(handler).create(model="fake-model", max_tokens=50, messages=[{"role": "user", "content": "hi"}])
    assert message.stop_reason == "tool_use"
    block = message.content[0]
    assert block.type == "tool_use" and block.name == "get_time" and block.input == {"city": "Dakar"}
    assert block.to_dict() == {"type": "tool_use", "id": "call_1", "name": "get_time", "input": {"city": "Dakar"}}


def test_create_raises_a_real_anthropic_status_error_on_a_bad_response():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad key"}})
    with pytest.raises(anthropic.APIStatusError) as raised:
        _client(handler).create(model="fake-model", max_tokens=50, messages=[{"role": "user", "content": "hi"}])
    assert raised.value.status_code == 401 and "bad key" in raised.value.message


def test_a_connection_failure_raises_a_real_anthropic_connection_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nope", request=request)
    with pytest.raises(anthropic.APIConnectionError):
        _client(handler).create(model="fake-model", max_tokens=50, messages=[{"role": "user", "content": "hi"}])


def _sse(*chunks: dict) -> bytes:
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    return ("".join(lines) + "data: [DONE]\n\n").encode()


def test_streaming_text_then_a_tool_call():
    body = _sse(
        {"choices": [{"delta": {"content": "Hel"}}]},
        {"choices": [{"delta": {"content": "lo"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "get_time", "arguments": ""}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"city":'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": ' "Dakar"}'}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    stream = _client(handler).stream(model="fake-model", max_tokens=50, messages=[{"role": "user", "content": "hi"}])
    with stream as s:
        events = list(s)
        message = s.get_final_message()

    types = [e.type for e in events]
    assert types == ["content_block_start", "text", "text", "content_block_start", "content_block_stop", "content_block_stop"]
    assert "".join(e.text for e in events if e.type == "text") == "Hello"
    assert events[3].content_block.type == "tool_use" and events[3].content_block.name == "get_time"
    assert events[5].content_block.input == {"city": "Dakar"}  # only known once the argument string finishes streaming

    assert message.stop_reason == "tool_use"
    assert [b.type for b in message.content] == ["text", "tool_use"]
    assert message.content[0].text == "Hello"
    assert message.content[1].name == "get_time" and message.content[1].input == {"city": "Dakar"}
    assert message.usage.input_tokens == 7 and message.usage.output_tokens == 3


def test_get_final_message_consumes_the_stream_itself_if_nothing_iterated_it_first():
    """coding-agent --check calls get_final_message() with no loop of its own, the way the real SDK allows."""
    body = _sse({"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    with _client(handler).stream(model="fake-model", max_tokens=50, messages=[{"role": "user", "content": "hi"}]) as stream:
        message = stream.get_final_message()
    assert message.content[0].text == "hi" and message.stop_reason == "end_turn"


def test_streaming_a_bad_response_raises_a_real_anthropic_status_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "rate limited"}})
    with pytest.raises(anthropic.APIStatusError) as raised:
        _client(handler).stream(model="fake-model", max_tokens=50, messages=[{"role": "user", "content": "hi"}])
    assert raised.value.status_code == 429
