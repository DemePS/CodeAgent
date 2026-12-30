"""A model served through an OpenAI-compatible chat-completions API (Mistral, Scaleway, and others that
serve DeepSeek's own models or their own through the same widely-copied shape), behind the same interface
loop.py calls on `anthropic.Anthropic`: a `.messages.stream(...)` context manager, iterated for the usual
Anthropic-style events, `.get_final_message()` at the end. No other module needs to know the wire format
underneath differs -- this one translates both ways and raises genuine `anthropic.APIStatusError` /
`APIConnectionError` on failure, so errors.py's and context.py's existing handling (status codes, the
context-overflow retry) keeps working unchanged.

Known gaps, acceptable for a first version: no extended thinking (the `thinking`/`output_config` request
options are silently dropped), no automatic retry on a transient network error or 5xx (unlike the real
SDK), and no server-side web_search (that tool has no `input_schema` and is dropped, same as for DeepSeek).
"""

import json
from dataclasses import dataclass, field

import anthropic
import httpx

STOP_REASON_MAP = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use", "content_filter": "refusal"}


def _flatten_system(system) -> str:
    """system_param() returns a plain string, or a list of {"type": "text", "text": ..., "cache_control": ...}
    blocks (Anthropic's own cache-point markers, meaningless here): join the text, drop the rest."""
    if not system:
        return ""
    if isinstance(system, str):
        return system
    return "\n\n".join(b["text"] for b in system if b.get("type") == "text")


def _content_parts(blocks) -> list | str:
    """An Anthropic content value (a string, or a list of text/image/document blocks) as OpenAI content
    parts. tool_use and tool_result are not handled here: they change the shape of the *message* they
    appear in, not just one part of it (see _to_openai_messages)."""
    if isinstance(blocks, str) or blocks is None:
        return blocks or ""
    parts = []
    for b in blocks:
        t = b.get("type")
        if t == "text":
            parts.append({"type": "text", "text": b["text"]})
        elif t == "image":
            src = b["source"]
            parts.append({"type": "image_url", "image_url": {"url": f"data:{src['media_type']};base64,{src['data']}"}})
        elif t == "document":
            # Not produced for this provider: the callers that would attach a PDF render it to images
            # instead (tools/documents.py, tools/excel_look.py), the same way they already do for DeepSeek.
            parts.append({"type": "text", "text": "[a PDF was attached here; ask to read it as images instead]"})
    return parts


def _to_openai_tools(tools: list[dict]) -> list[dict]:
    """Anthropic tool defs (name, description, input_schema) as OpenAI's {"type": "function", "function": {...}}.
    A server-side-only tool (Anthropic's own web_search_*, which has no input_schema) is dropped: nothing
    here could execute it, and no OpenAI-compatible provider understands that tool type."""
    return [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
             "parameters": t.get("input_schema") or {"type": "object", "properties": {}}}}
            for t in tools if "input_schema" in t]


def _to_openai_messages(system, messages: list) -> list[dict]:
    """The conversation so far (Anthropic shape: tool_use and tool_result live inside a block list) as
    OpenAI messages (a tool call is its own array on the assistant message; a tool result is its own
    role="tool" message, one per call -- there is no single message holding both, unlike Anthropic's)."""
    out = ([{"role": "system", "content": _flatten_system(system)}] if system else [])
    for m in messages:
        role, content = m["role"], m["content"]
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        if role == "assistant":
            text = "".join(b["text"] for b in content if b.get("type") == "text")
            calls = [{"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
                      for b in content if b.get("type") == "tool_use"]
            entry = {"role": "assistant", "content": text or None}
            if calls:
                entry["tool_calls"] = calls
            out.append(entry)
            continue
        # role == "user": tool_result blocks become their own "tool" messages; whatever else is left
        # (text, images) becomes one ordinary user message, in the order it was given.
        rest = []
        for b in content:
            if b.get("type") == "tool_result":
                out.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": _content_parts(b["content"]) or "(no output)"})
            else:
                rest.append(b)
        if rest:
            out.append({"role": "user", "content": _content_parts(rest)})
    return out


@dataclass
class _Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass
class _Block:
    """One block of the final message: duck-types Anthropic's TextBlock/ToolUseBlock enough for loop.py
    (to_dict(), for the saved history) and context.py (`.type`, `.text`, for the compaction summary)."""
    type: str
    text: str = ""
    id: str = ""
    name: str = ""
    input: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"type": "text", "text": self.text} if self.type == "text" else \
               {"type": "tool_use", "id": self.id, "name": self.name, "input": self.input}


@dataclass
class _Message:
    content: list
    stop_reason: str
    usage: _Usage


@dataclass
class _ContentBlock:
    """What `event.content_block` exposes during streaming (content_block_start / content_block_stop)."""
    type: str
    name: str = ""
    input: dict = field(default_factory=dict)


@dataclass
class _Event:
    type: str
    content_block: "_ContentBlock | None" = None
    text: str = ""


def _safe_json(response: httpx.Response):
    try:
        return response.json()
    except ValueError:
        return None


class _Stream:
    """Turns the provider's SSE chunks into the handful of event shapes loop.py reads (content_block_start,
    text, content_block_stop), and the final response into get_final_message(). A tool call's full input is
    only known once its argument string has finished streaming, so -- unlike Anthropic's own stream, which
    closes each block as soon as the next one starts -- every block here closes only once the whole answer
    has arrived; the tool's name (and so ui.tool_start()) is still shown as soon as it is known."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self._final_message: _Message | None = None

    def __enter__(self) -> "_Stream":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        self._response.close()

    def get_final_message(self) -> _Message:
        """Like the real SDK's: if the caller already iterated the stream (loop.py always does, to show each
        event as it arrives), this is free; otherwise it consumes whatever is left itself (coding-agent
        --check calls it directly, with no loop of its own)."""
        if self._final_message is None:
            for _ in self:
                pass
        return self._final_message

    def __iter__(self):
        text = ""
        text_open = False
        calls: dict[int, dict] = {}   # delta index -> {"id", "name", "arguments"}
        call_order: list[int] = []
        finish_reason = None
        usage = _Usage()

        for raw in self._response.iter_lines():
            if not raw.startswith("data:"):
                continue
            data = raw[len("data:"):].strip()
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            if chunk.get("usage"):
                u = chunk["usage"]
                usage = _Usage(input_tokens=u.get("prompt_tokens") or 0, output_tokens=u.get("completion_tokens") or 0,
                                cache_read_input_tokens=(u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            choices = chunk.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            finish_reason = choice.get("finish_reason") or finish_reason
            delta = choice.get("delta") or {}
            if delta.get("content"):
                if not text_open:
                    text_open = True
                    yield _Event(type="content_block_start", content_block=_ContentBlock(type="text"))
                text += delta["content"]
                yield _Event(type="text", text=delta["content"])
            for tc in delta.get("tool_calls") or []:
                i = tc.get("index", 0)
                if i not in calls:
                    calls[i] = {"id": tc.get("id") or f"call_{i}", "name": "", "arguments": ""}
                    call_order.append(i)
                if tc.get("id"):
                    calls[i]["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name") and not calls[i]["name"]:
                    calls[i]["name"] = fn["name"]
                    yield _Event(type="content_block_start", content_block=_ContentBlock(type="tool_use", name=fn["name"]))
                if fn.get("arguments"):
                    calls[i]["arguments"] += fn["arguments"]

        blocks = []
        if text_open:
            blocks.append(_Block(type="text", text=text))
            yield _Event(type="content_block_stop", content_block=_ContentBlock(type="text"))
        for i in call_order:
            call = calls[i]
            try:
                args = json.loads(call["arguments"]) if call["arguments"] else {}
            except json.JSONDecodeError:
                args = {}
            blocks.append(_Block(type="tool_use", id=call["id"], name=call["name"], input=args))
            yield _Event(type="content_block_stop", content_block=_ContentBlock(type="tool_use", name=call["name"], input=args))

        self._final_message = _Message(content=blocks, stop_reason=STOP_REASON_MAP.get(finish_reason, "end_turn"), usage=usage)


class _Messages:
    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def stream(self, *, model: str, max_tokens: int, system=None, tools=None, messages=None, **_ignored) -> _Stream:
        """**_ignored swallows what this provider has no equivalent for: cache_control, thinking,
        output_config -- the same request loop.py sends Anthropic, unchanged."""
        payload = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": _to_openai_messages(system, messages or []),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        oa_tools = _to_openai_tools(tools or [])
        if oa_tools:
            payload["tools"] = oa_tools
        request = self._http.build_request("POST", "/chat/completions", json=payload)
        try:
            response = self._http.send(request, stream=True)
        except httpx.HTTPError as e:
            raise anthropic.APIConnectionError(request=request) from e
        if response.status_code >= 400:
            response.read()
            raise anthropic.APIStatusError(f"Error code: {response.status_code} - {response.text[:500]}",
                                           response=response, body=_safe_json(response))
        return _Stream(response)

    def create(self, *, model: str, max_tokens: int, system=None, tools=None, messages=None, **_ignored) -> _Message:
        """A single, non-streaming call (client.messages.create): used for the agent's own small calls
        (context.summarize_history, memory.update_memory) and `coding-agent --check` -- the main loop
        always streams, through stream() above."""
        payload = {"model": model, "max_tokens": max_tokens, "messages": _to_openai_messages(system, messages or [])}
        oa_tools = _to_openai_tools(tools or [])
        if oa_tools:
            payload["tools"] = oa_tools
        request = self._http.build_request("POST", "/chat/completions", json=payload)
        try:
            response = self._http.send(request)
        except httpx.HTTPError as e:
            raise anthropic.APIConnectionError(request=request) from e
        if response.status_code >= 400:
            raise anthropic.APIStatusError(f"Error code: {response.status_code} - {response.text[:500]}",
                                           response=response, body=_safe_json(response))
        data = response.json()
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        blocks = []
        if msg.get("content"):
            blocks.append(_Block(type="text", text=msg["content"]))
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            blocks.append(_Block(type="tool_use", id=tc.get("id", ""), name=fn.get("name", ""), input=args))
        u = data.get("usage") or {}
        usage = _Usage(input_tokens=u.get("prompt_tokens") or 0, output_tokens=u.get("completion_tokens") or 0,
                       cache_read_input_tokens=(u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        return _Message(content=blocks, stop_reason=STOP_REASON_MAP.get(choice.get("finish_reason"), "end_turn"), usage=usage)


class OpenAICompatClient:
    """Duck-types `anthropic.Anthropic` closely enough for loop.py, context.py, memory.py, session.py and
    `coding-agent --check` (diagnose.py): a `.messages.stream(...)` context manager yielding Anthropic-shaped
    events, `.messages.create(...)` for the agent's own small, non-streaming calls, and `.with_options(...)`.
    config._build_client() is the only place that constructs one."""

    def __init__(self, api_key: str, base_url: str, timeout: httpx.Timeout | None = None) -> None:
        self._api_key = api_key
        self._base_url = base_url
        http = httpx.Client(base_url=base_url.rstrip("/"), headers={"Authorization": f"Bearer {api_key}"},
                            timeout=timeout or httpx.Timeout(600.0, connect=10.0))
        self.messages = _Messages(http)

    def with_options(self, *, max_retries: int = 0, timeout: float | None = None) -> "OpenAICompatClient":
        """max_retries is ignored: this adapter does not retry on its own (see the module docstring)."""
        return OpenAICompatClient(self._api_key, self._base_url,
                                  timeout=httpx.Timeout(timeout, connect=10.0) if timeout else None)
