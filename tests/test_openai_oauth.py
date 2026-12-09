"""GPT on the owner's ChatGPT plan: chat.completions in, Responses API out,
sign-in, token refresh and routing."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from ophelia.providers import openai_oauth as oo


def _settings(tmp_path):
    s = MagicMock()
    s.openai_oauth_token_path = str(tmp_path / "openai_oauth.json")
    s.openai_oauth_model = None
    for role in ("consciousness", "reaction", "curator", "vision"):
        setattr(s, f"openai_oauth_{role}_model", None)
    return s


def test_chat_messages_become_a_responses_body():
    tools = [{"type": "function", "function": {"name": "web_search", "description": "search",
                                               "parameters": {"type": "object", "properties": {
                                                   "query": {"type": "string"}}}}}]
    body = oo.to_responses([
        {"role": "system", "content": "You are Ophelia."},
        {"role": "system", "content": "Mood: settled."},
        {"role": "user", "content": [{"type": "text", "text": "what's this?"},
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "web_search", "arguments": '{"query": "x"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "results"},
        {"role": "system", "content": "[INNER] thinking"},
        {"role": "assistant", "content": "found it"},
    ], tools, {"type": "json_object"})
    assert body["instructions"] == "You are Ophelia.\n\nMood: settled."
    assert body["store"] is False and body["stream"] is True
    items = body["input"]
    assert items[0] == {"role": "user", "content": [
        {"type": "input_text", "text": "what's this?"},
        {"type": "input_image", "image_url": "data:image/png;base64,AA"}]}
    assert items[1] == {"type": "function_call", "call_id": "call_1", "name": "web_search",
                        "arguments": '{"query": "x"}'}
    assert items[2] == {"type": "function_call_output", "call_id": "call_1", "output": "results"}
    assert items[3] == {"role": "developer", "content": "[INNER] thinking"}  # never role=system
    assert items[4]["role"] == "assistant"
    assert body["tools"] == [{"type": "function", "name": "web_search", "description": "search",
                              "parameters": tools[0]["function"]["parameters"]}]
    assert body["text"] == {"format": {"type": "json_object"}}
    for forbidden in ("temperature", "max_output_tokens", "previous_response_id"):
        assert forbidden not in body


def test_a_completed_response_becomes_a_chat_completion():
    resp = {"id": "resp_1", "model": "gpt-x", "usage": {"input_tokens": 10, "output_tokens": 3,
                                                        "total_tokens": 13},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "hi"}]},
                       {"type": "function_call", "call_id": "c9", "name": "send_message",
                        "arguments": '{"text":"x"}'}]}
    cc = oo.to_chat_completion(resp, "gpt-x")
    msg = cc.choices[0].message
    assert msg.content == "hi"
    assert msg.tool_calls[0].id == "c9" and msg.tool_calls[0].function.name == "send_message"
    assert cc.choices[0].finish_reason == "tool_calls" and cc.usage.total_tokens == 13


def _sse(*events):
    return "".join(f"event: {e.get('type')}\ndata: {json.dumps(e)}\n\n" for e in events)


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_streaming_returns_the_completed_response():
    seen = {}

    def handler(req):
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        body = _sse({"type": "response.output_text.delta", "delta": "h"},
                    {"type": "response.completed", "response": {"id": "r", "output": []}})
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    out = await oo.stream_response({"model": "m", "input": []}, "tok", http=_client(handler))
    assert out == {"id": "r", "output": []}
    assert seen["auth"] == "Bearer tok"


@pytest.mark.asyncio
async def test_usage_limit_is_a_429_her_fallback_retries():
    from ophelia.core.agent_loop import AgentLoop

    def handler(req):
        body = _sse({"type": "response.output_text.delta", "delta": "h"},
                    {"type": "response.failed", "response": {"error": {
                        "code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}}})
        return httpx.Response(200, text=body)

    with pytest.raises(oo.OAuthPlanError) as e:
        await oo.stream_response({}, "tok", http=_client(handler))
    assert e.value.status_code == 429
    assert AgentLoop._is_transient_error(e.value)  # falls back instead of failing

    def bad(req):
        return httpx.Response(400, json={"error": {"code": "subscription_sharing_unsupported_capability",
                                                   "message": "temperature"}})

    with pytest.raises(oo.OAuthPlanError) as e:
        await oo.stream_response({}, "tok", http=_client(bad))
    assert e.value.status_code == 400 and not AgentLoop._is_transient_error(e.value)

    def cut(req):
        return httpx.Response(200, text=_sse({"type": "response.output_text.delta", "delta": "h"}))

    with pytest.raises(oo.OAuthPlanError) as e:
        await oo.stream_response({}, "tok", http=_client(cut))
    assert e.value.code == "stream_interrupted"


@pytest.mark.asyncio
async def test_tokens_refresh_and_a_dead_refresh_token_clears(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    oo.save({"client_id": "oaiapp_1", "host_id": "urn:uuid:h", "access_token": "old",
             "refresh_token": "r1", "expires_at": time.time() - 10}, s)
    sent = {}

    def ok(req):
        sent.update(parse_qs(req.content.decode()))
        return httpx.Response(200, json={"access_token": "new", "refresh_token": "r2",
                                         "expires_in": 3600, "scope": oo.SCOPES})

    real = httpx.AsyncClient
    monkeypatch.setattr(oo.httpx, "AsyncClient",
                        lambda *a, **k: real(transport=httpx.MockTransport(ok)))
    assert await oo.access_token(s) == "new"
    assert sent["grant_type"] == ["refresh_token"] and sent["client_id"] == ["oaiapp_1"]
    assert sent["refresh_token"] == ["r1"] and sent["resource"] == [oo.RESOURCE]
    assert oo.load(s)["refresh_token"] == "r2"  # rotated
    assert await oo.access_token(s) == "new"  # still fresh: no second refresh

    st = oo.load(s)
    st["expires_at"] = 0
    oo.save(st, s)

    def dead(req):
        return httpx.Response(400, json={"error": "refresh_token_reused"})

    monkeypatch.setattr(oo.httpx, "AsyncClient",
                        lambda *a, **k: real(transport=httpx.MockTransport(dead)))
    with pytest.raises(oo.OAuthPlanError) as e:
        await oo.access_token(s)
    assert e.value.status_code == 401
    left = oo.load(s)
    assert "refresh_token" not in left and left["client_id"] == "oaiapp_1"  # sign in again
    assert not oo.available(s)


@pytest.mark.asyncio
async def test_first_sign_in_registers_and_saves(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    urls = []

    async def fake_exchange(state, *, code, verifier, redirect_uri, http=None):
        assert state["client_id"] == "oaiapp_new" and code == "C" and verifier
        return {"access_token": "a", "refresh_token": "r", "expires_in": 3600,
                "scope": "openid email chatgpt.tokens.use.direct offline_access"}

    monkeypatch.setattr(oo, "exchange", fake_exchange)

    async def browser():
        while not urls:
            await asyncio.sleep(0.02)
        q = {k: v[0] for k, v in parse_qs(urlparse(urls[0].split("\n")[-1]).query).items()}
        assert q["client_id"] == oo.DYNAMIC_CLIENT and q["agent_name_hint"] == "Ophelia"
        assert q["code_challenge_method"] == "S256" and q["resource"] == oo.RESOURCE
        assert q["ext_agent_host_id"].startswith("urn:uuid:")
        assert oo.PLAN_SCOPE in q["scope"].split()
        cb = f"{q['redirect_uri']}?code=C&state={q['state']}&client_id=oaiapp_new"
        async with httpx.AsyncClient() as h:
            r = await h.get(cb)
        assert "Signed in" in r.text

    state, _ = await asyncio.gather(
        oo.login(s, port=18455, open_browser=False, say=urls.append), browser())
    assert state["client_id"] == "oaiapp_new" and oo.available(s)
    saved = oo.load(s)
    assert saved["host_id"] == state["host_id"] and saved["access_token"] == "a"


@pytest.mark.asyncio
async def test_the_client_looks_like_openai_to_the_rest_of_her(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    oo.save({"client_id": "c", "access_token": "t", "refresh_token": "r",
             "expires_at": time.time() + 3600}, s)
    got = {}

    async def fake_stream(body, token, **kw):
        got["body"], got["token"] = body, token
        return {"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}

    monkeypatch.setattr(oo, "stream_response", fake_stream)
    client = oo.OAuthChatClient(s, "gpt-default")
    resp = await client.chat.completions.create(
        model=None, messages=[{"role": "user", "content": "hi"}], temperature=1.2,
        max_tokens=50, extra_body={"thinking": {}})
    assert resp.choices[0].message.content == "ok"
    assert got["body"]["model"] == "gpt-default" and got["token"] == "t"
    assert "temperature" not in got["body"]


def test_routing(tmp_path, monkeypatch):
    from ophelia.providers import router

    s = _settings(tmp_path)
    assert not router._provider_configured_for_role(s, "openai-oauth", "curator")
    oo.save({"client_id": "c", "refresh_token": "r", "model": "gpt-from-login"}, s)
    assert router._provider_configured_for_role(s, "openai-oauth", "curator")
    assert router._provider_configured_for_role(s, "openai-oauth", "vision")
    assert not router._provider_configured_for_role(s, "openai-oauth", "image")
    backend = router.build_backend_for_name(s, "openai-oauth", role="curator")
    assert backend.provider_name() == "openai-oauth"
    assert backend.default_model() == "gpt-from-login"
    s.openai_oauth_model = "gpt-chosen"
    assert router._provider_default_model_for_role(s, "openai-oauth", "chat") == "gpt-chosen"
    assert isinstance(backend.async_client(), oo.OAuthChatClient)
