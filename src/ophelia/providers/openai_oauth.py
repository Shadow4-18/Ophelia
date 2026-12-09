"""GPT through the owner's ChatGPT plan ("Sign in with ChatGPT").

OpenAI lets open-source, locally hosted apps run Responses API requests on
a user's ChatGPT plan (Plus/Pro, and Go/Business where offered) instead of
an API key: OAuth with PKCE against auth.openai.com, a loopback redirect,
and dynamic client registration (first sign-in uses client_id
dynamic_agent_client and gets back an issued oaiapp_... id). Requests go to
POST https://api.openai.com/v1/responses with the access token as a bearer,
and must stream with store=false. Image generation is not available this
way, and several request fields are refused (temperature, max_output_tokens,
explicit system messages...).

Everything else in Ophelia calls ``client.chat.completions.create(...)``, so
OAuthChatClient speaks that shape outward and the Responses API underneath:
system messages become ``instructions``, tool calls become function_call /
function_call_output items, and the streamed result comes back as an
ordinary ChatCompletion. Tokens refresh themselves (1h access token, 30-day
rotating refresh token).

Usage counts against the plan: on Plus the five-hour limit is shared with
the owner's own ChatGPT use; when it's reached requests fail (429) and her
fallback provider takes over.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import structlog

log = structlog.get_logger()

AUTH_URL = "https://auth.openai.com/api/accounts/authorize"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
API_BASE = "https://api.openai.com/v1"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
DYNAMIC_CLIENT = "dynamic_agent_client"
CALLBACK_PORT = 1455
CALLBACK_PATH = "/auth/callback"
APP_NAME = "Ophelia"
REFRESH_MARGIN_S = 300.0
TERMINAL_REFRESH_ERRORS = {"invalid_grant", "invalid_refresh_token", "token_expired",
                           "refresh_token_expired", "refresh_token_invalidated",
                           "refresh_token_reused"}

_refresh_lock = asyncio.Lock()


class OAuthPlanError(RuntimeError):
    """A plan-usage failure. The message carries the HTTP status (429, 503...)
    so the agent's fallback logic can tell a usage limit from a bad request."""

    def __init__(self, status: int, code: str, message: str) -> None:
        self.status_code = status
        self.code = code
        super().__init__(f"{status} {code}: {message}")


# --- token store -------------------------------------------------------------


def token_path(settings: Any = None) -> Path:
    from ophelia.config import OPHELIA_HOME

    custom = getattr(settings, "openai_oauth_token_path", None) if settings else None
    return Path(custom).expanduser() if custom else OPHELIA_HOME / "openai_oauth.json"


def load(settings: Any = None) -> dict:
    try:
        data = json.loads(token_path(settings).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save(state: dict, settings: Any = None) -> None:
    path = token_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def available(settings: Any = None) -> bool:
    st = load(settings)
    return bool(st.get("refresh_token") and st.get("client_id"))


def host_id(state: dict) -> str:
    """Stable, opaque per-host id (urn:uuid), chosen before first sign-in."""
    return state.get("host_id") or f"urn:uuid:{uuid.uuid4()}"


def _absorb(state: dict, tok: dict) -> dict:
    """Replace access token, expiry, scopes and refresh token together."""
    now = time.time()
    state = dict(state)
    state["access_token"] = tok["access_token"]
    state["expires_at"] = now + float(tok.get("expires_in") or 3600)
    if tok.get("refresh_token"):
        state["refresh_token"] = tok["refresh_token"]
    if tok.get("id_token"):
        state["id_token"] = tok["id_token"]
    if tok.get("scope"):
        state["scope"] = tok["scope"]
    if tok.get("earliest_refresh_at"):
        state["earliest_refresh_at"] = tok["earliest_refresh_at"]
    return state


def email_of(state: dict) -> str:
    """The signed-in account's email, read from the ID token's claims."""
    tok = state.get("id_token") or ""
    try:
        payload = tok.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return str(claims.get("email") or "")
    except Exception:
        return ""


# --- sign-in -------------------------------------------------------------------


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorize_url(state: dict, *, verifier_challenge: str, oauth_state: str, nonce: str,
                  redirect_uri: str) -> str:
    client_id = state.get("client_id") or DYNAMIC_CLIENT
    params = {
        "client_id": client_id,
        "ext_agent_host_id": host_id(state),
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "resource": RESOURCE,
        "state": oauth_state,
        "nonce": nonce,
        "code_challenge": verifier_challenge,
        "code_challenge_method": "S256",
    }
    if client_id == DYNAMIC_CLIENT:
        params["agent_name_hint"] = APP_NAME
    elif state.get("id_token"):
        params["id_token_hint"] = state["id_token"]
    return f"{AUTH_URL}?{urlencode(params)}"


class _Callback(BaseHTTPRequestHandler):
    result: dict = {}
    done = threading.Event()

    def log_message(self, *a):  # quiet
        pass

    def do_GET(self):
        url = urlparse(self.path)
        if url.path != CALLBACK_PATH:
            self.send_response(404)
            self.end_headers()
            return
        type(self).result = {k: v[0] for k, v in parse_qs(url.query).items()}
        ok = "code" in type(self).result
        body = ("<h2>Signed in. You can close this tab and go back to Termux.</h2>" if ok
                else "<h2>Sign-in didn't finish. Go back to Termux.</h2>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        type(self).done.set()


def _open_browser(url: str) -> None:
    import shutil
    import subprocess
    import webbrowser

    if shutil.which("termux-open-url"):
        try:
            subprocess.run(["termux-open-url", url], timeout=10, check=False)
            return
        except Exception:
            pass
    try:
        webbrowser.open(url)
    except Exception:
        pass


async def exchange(state: dict, *, code: str, verifier: str, redirect_uri: str,
                   http: httpx.AsyncClient | None = None) -> dict:
    data = {
        "grant_type": "authorization_code",
        "client_id": state["client_id"],
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": redirect_uri,
        "resource": RESOURCE,
    }
    async with (http or httpx.AsyncClient(timeout=30)) as client:
        r = await client.post(TOKEN_URL, data=data)
    if r.status_code != 200:
        raise RuntimeError(f"token exchange failed ({r.status_code}): {r.text[:300]}")
    return r.json()


async def login(settings: Any = None, *, port: int = CALLBACK_PORT, timeout: float = 600.0,
                open_browser: bool = True, say=print) -> dict:
    """Sign in with ChatGPT in the browser; saves and returns the token state."""
    state = load(settings)
    state["host_id"] = host_id(state)
    pending_client = state.get("client_id") or DYNAMIC_CLIENT
    verifier, challenge = pkce_pair()
    oauth_state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    redirect_uri = f"http://127.0.0.1:{port}{CALLBACK_PATH}"
    url = authorize_url(state, verifier_challenge=challenge, oauth_state=oauth_state,
                        nonce=nonce, redirect_uri=redirect_uri)

    handler = type("Cb", (_Callback,), {"result": {}, "done": threading.Event()})
    server = HTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        say("Opening ChatGPT sign-in in your browser. If it doesn't open, visit:\n" + url)
        if open_browser:
            _open_browser(url)
        got = await asyncio.to_thread(handler.done.wait, timeout)
        if not got:
            raise RuntimeError("sign-in timed out")
    finally:
        server.shutdown()
    cb = handler.result
    if cb.get("state") != oauth_state:
        raise RuntimeError("sign-in returned the wrong state; try again")
    if cb.get("error"):
        raise RuntimeError(f"sign-in was not allowed: {cb.get('error')}")
    issued = cb.get("client_id")
    if pending_client == DYNAMIC_CLIENT:
        if not issued:
            raise RuntimeError("registration didn't return a client id; try again")
        state["client_id"] = issued
    elif issued and issued != pending_client:
        raise RuntimeError("sign-in returned a different client id than expected")
    tok = await exchange(state, code=cb["code"], verifier=verifier, redirect_uri=redirect_uri)
    state = _absorb(state, tok)
    if PLAN_SCOPE not in str(state.get("scope", "")).split():
        save(state, settings)
        raise RuntimeError("signed in, but this account didn't grant ChatGPT plan usage "
                           "(it needs an eligible plan, e.g. Plus or Pro)")
    save(state, settings)
    log.info("openai_oauth.signed_in", client_id=state["client_id"], email=email_of(state))
    return state


async def refresh(settings: Any = None, *, http: httpx.AsyncClient | None = None) -> dict:
    state = load(settings)
    if not state.get("refresh_token") or not state.get("client_id"):
        raise OAuthPlanError(401, "not_signed_in",
                             "not signed in with ChatGPT (run: ophelia auth openai)")
    data = {
        "grant_type": "refresh_token",
        "client_id": state["client_id"],
        "refresh_token": state["refresh_token"],
        "resource": RESOURCE,
    }
    async with (http or httpx.AsyncClient(timeout=30)) as client:
        r = await client.post(TOKEN_URL, data=data)
    if r.status_code != 200:
        try:
            err = str(r.json().get("error") or "")
        except Exception:
            err = ""
        if err in TERMINAL_REFRESH_ERRORS:
            # Keep the issued client id and host id; drop the dead tokens.
            save({k: v for k, v in state.items()
                  if k in ("client_id", "host_id", "id_token", "model")}, settings)
            raise OAuthPlanError(401, err, "ChatGPT sign-in expired (run: ophelia auth openai)")
        raise OAuthPlanError(r.status_code if r.status_code >= 500 else 503, err or "refresh_failed",
                             f"token refresh failed: {r.text[:200]}")
    state = _absorb(state, r.json())
    save(state, settings)
    return state


async def access_token(settings: Any = None) -> str:
    st = load(settings)
    if st.get("access_token") and float(st.get("expires_at") or 0) - time.time() > REFRESH_MARGIN_S:
        return st["access_token"]
    async with _refresh_lock:  # one refresh at a time: the refresh token rotates
        st = load(settings)
        if st.get("access_token") and float(st.get("expires_at") or 0) - time.time() > REFRESH_MARGIN_S:
            return st["access_token"]
        st = await refresh(settings)
        return st["access_token"]


async def list_models(settings: Any = None) -> list[dict]:
    """Models this account can use: [{"slug", "display_name"}], server order."""
    token = await access_token(settings)
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{API_BASE}/models", headers={"Authorization": f"Bearer {token}"})
    r.raise_for_status()
    body = r.json()
    items = body.get("models") or body.get("data") or []
    out = []
    for m in items:
        if not isinstance(m, dict) or m.get("visibility", "list") != "list":
            continue
        slug = m.get("slug") or m.get("id")
        if slug:
            out.append({"slug": slug, "display_name": m.get("display_name") or slug})
    return out


# --- Chat Completions in, Responses API out ----------------------------------


def _content_parts(content: Any, *, assistant: bool) -> Any:
    if isinstance(content, str) or content is None:
        return content or ""
    parts = []
    for p in content:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "text":
            parts.append({"type": "output_text" if assistant else "input_text",
                          "text": p.get("text", "")})
        elif p.get("type") == "image_url" and not assistant:
            url = (p.get("image_url") or {}).get("url") if isinstance(p.get("image_url"), dict) \
                else p.get("image_url")
            if url:
                parts.append({"type": "input_image", "image_url": url})
    return parts


def to_responses(messages: list[dict], tools: list[dict] | None = None,
                 response_format: dict | None = None) -> dict:
    """A chat.completions request as a Responses API body (minus model/stream)."""
    instructions: list[str] = []
    items: list[dict] = []
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if role == "system":
            text = content if isinstance(content, str) else " ".join(
                p.get("text", "") for p in content or [] if isinstance(p, dict))
            if not items:
                instructions.append(text)
            else:
                # Explicit system items are refused; later ones are notes to her.
                items.append({"role": "developer", "content": text})
        elif role == "tool":
            items.append({"type": "function_call_output", "call_id": m.get("tool_call_id", ""),
                          "output": content if isinstance(content, str) else json.dumps(content)})
        elif role == "assistant":
            if content:
                items.append({"role": "assistant",
                              "content": _content_parts(content, assistant=True)})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                items.append({"type": "function_call", "call_id": tc.get("id", ""),
                              "name": fn.get("name", ""), "arguments": fn.get("arguments") or "{}"})
        else:
            items.append({"role": "user", "content": _content_parts(content, assistant=False)})
    body: dict[str, Any] = {"input": items, "store": False, "stream": True}
    if instructions:
        body["instructions"] = "\n\n".join(t for t in instructions if t)
    if tools:
        body["tools"] = [{"type": "function", "name": t["function"]["name"],
                          "description": t["function"].get("description", ""),
                          "parameters": t["function"].get("parameters") or
                          {"type": "object", "properties": {}}}
                         for t in tools if t.get("type", "function") == "function"
                         and t.get("function")]
    if response_format and response_format.get("type") == "json_object":
        body["text"] = {"format": {"type": "json_object"}}
    return body


def to_chat_completion(response: dict, model: str) -> Any:
    """A completed Responses object as an openai ChatCompletion."""
    from openai.types.chat import ChatCompletion

    text_parts: list[str] = []
    tool_calls = []
    for item in response.get("output") or []:
        if item.get("type") == "message":
            for c in item.get("content") or []:
                if c.get("type") in ("output_text", "text"):
                    text_parts.append(c.get("text", ""))
        elif item.get("type") == "function_call":
            tool_calls.append({"id": item.get("call_id") or item.get("id") or "",
                               "type": "function",
                               "function": {"name": item.get("name", ""),
                                            "arguments": item.get("arguments") or "{}"}})
    usage = response.get("usage") or {}
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return ChatCompletion.model_validate({
        "id": response.get("id") or f"resp_{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(response.get("created_at") or time.time()),
        "model": response.get("model") or model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": "tool_calls" if tool_calls else "stop"}],
        "usage": {"prompt_tokens": int(usage.get("input_tokens") or 0),
                  "completion_tokens": int(usage.get("output_tokens") or 0),
                  "total_tokens": int(usage.get("total_tokens") or 0)},
    })


def _error_from(err: dict | None, fallback_status: int = 500) -> OAuthPlanError:
    err = err or {}
    code = str(err.get("code") or err.get("type") or "error")
    status = {
        "subscription_sharing_usage_limit_exceeded": 429,
        "subscription_sharing_usage_unavailable": 503,
        "subscription_sharing_user_unavailable": 503,
        "subscription_sharing_user_not_eligible": 403,
        "subscription_sharing_invalid_user": 401,
        "subscription_sharing_unsupported_capability": 400,
        "subscription_sharing_route_not_supported": 403,
    }.get(code, fallback_status)
    msg = str(err.get("message") or code)
    if code == "subscription_sharing_usage_limit_exceeded":
        msg = "ChatGPT plan usage limit reached (rate limit); see ChatGPT Settings > Usage"
    return OAuthPlanError(status, code, msg)


async def stream_response(body: dict, token: str, *, timeout: float = 180.0,
                          http: httpx.AsyncClient | None = None) -> dict:
    """POST /responses streaming; the completed response object."""
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
               "Accept": "text/event-stream"}
    t = httpx.Timeout(timeout, connect=20)
    client = http or httpx.AsyncClient(timeout=t)
    try:
        async with client.stream("POST", f"{API_BASE}/responses", json=body, headers=headers,
                                 timeout=t) as r:
            if r.status_code >= 400:
                raw = (await r.aread()).decode("utf-8", "replace")
                try:
                    data = json.loads(raw)
                    err = data.get("error") if isinstance(data.get("error"), dict) else \
                        {"code": "http_error", "message": data.get("detail") or raw[:300]}
                except json.JSONDecodeError:
                    err = {"code": "http_error", "message": raw[:300]}
                raise _error_from(err, r.status_code)
            data_lines: list[str] = []
            async for line in r.aiter_lines():
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                    continue
                if line.strip() or not data_lines:
                    continue
                raw, data_lines = "\n".join(data_lines), []
                if raw == "[DONE]":
                    break
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                kind = event.get("type", "")
                if kind == "response.completed":
                    return event.get("response") or {}
                if kind in ("response.failed", "response.incomplete"):
                    resp = event.get("response") or {}
                    raise _error_from(resp.get("error") or {"code": kind, "message": str(
                        resp.get("incomplete_details") or kind)})
                if kind == "error":
                    raise _error_from(event.get("error") or event)
    finally:
        if http is None:
            await client.aclose()
    raise OAuthPlanError(503, "stream_interrupted", "the response stream ended early")


class _Completions:
    def __init__(self, settings: Any, default_model: str) -> None:
        self._settings = settings
        self._default_model = default_model

    async def create(self, *, model: str | None = None, messages: list[dict],
                     tools: list[dict] | None = None, response_format: dict | None = None,
                     timeout: float | None = None, **_ignored: Any) -> Any:
        """chat.completions.create, run on the ChatGPT plan. Fields the plan
        route refuses (temperature, max_tokens, extra_body...) are dropped."""
        model = model or self._default_model
        body = to_responses(messages, tools, response_format)
        body["model"] = model
        token = await access_token(self._settings)
        try:
            response = await stream_response(body, token, timeout=float(timeout or 180.0))
        except OAuthPlanError as e:
            if e.status_code != 401:
                raise
            token = (await refresh(self._settings))["access_token"]  # once, then give up
            response = await stream_response(body, token, timeout=float(timeout or 180.0))
        return to_chat_completion(response, model)


class OAuthChatClient:
    """Looks like AsyncOpenAI to the rest of Ophelia (chat.completions only)."""

    def __init__(self, settings: Any, default_model: str) -> None:
        self.chat = type("Chat", (), {})()
        self.chat.completions = _Completions(settings, default_model)
