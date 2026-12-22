from __future__ import annotations

import re

import asyncio
from pathlib import Path
from typing import Literal, Protocol

import httpx
from openai import AsyncOpenAI

from ophelia.config import Settings
from ophelia.providers.auth import resolve_xai_bearer
from ophelia.providers.oauth_refresh import (
    ensure_fresh_token,
    load_oauth_state,
    resolve_oauth_auth_path,
)

ProviderRole = Literal[
    "chat", "consciousness", "reaction", "vision", "curator", "image", "video"
]

ROLE_ENV: dict[ProviderRole, str] = {
    "chat": "OPHELIA_PROVIDER_CHAT",
    "consciousness": "OPHELIA_PROVIDER_CONSCIOUSNESS",
    "reaction": "OPHELIA_PROVIDER_REACTION",
    "vision": "OPHELIA_PROVIDER_VISION",
    "curator": "OPHELIA_PROVIDER_CURATOR",
    "image": "OPHELIA_PROVIDER_IMAGE",
    "video": "OPHELIA_PROVIDER_VIDEO",
}

VISION_CAPABLE = frozenset({"xai-oauth", "xai", "openai", "openai-oauth", "deepseek",
                            "compat", "ollama"})

# Image-only media providers (no chat/vision). Several are NSFW-capable.
# See Settings.NSFW_CAPABLE_PROVIDERS for the uncensored subset.
IMAGE_MEDIA_PROVIDERS = frozenset(
    {"pollinations", "a1111", "comfyui", "fal", "replicate", "civitai", "modelslab"}
)


class MediaOnlyBackend:
    """Placeholder backend for image-only media providers (pollinations, a1111,
    comfyui, fal, replicate, civitai, modelslab).

    These providers don't speak the OpenAI chat API — media.py drives them with
    httpx directly. This class only exists so ProviderStack.backend("image")
    returns a non-crashing object (e.g. when uses_xai_oauth/xai_backend iterate
    roles) and exposes the per-role image model.
    """

    def __init__(self, settings: Settings, name: str, model: str) -> None:
        self.settings = settings
        self._name = name
        self._model = model

    def provider_name(self) -> str:
        return self._name

    def async_client(self) -> AsyncOpenAI:
        raise RuntimeError(
            f"{self._name} is an image-only media provider — no chat client. "
            "Use ophelia.providers.media.generate_image, not the chat API."
        )

    def default_model(self) -> str:
        return self._model

    def model_for_role(self, role: ProviderRole) -> str | None:
        return self._model if role == "image" else None

    def label(self) -> str:
        return f"{self._name} (image-only)"


class LLMBackend(Protocol):
    def async_client(self) -> AsyncOpenAI: ...
    def default_model(self) -> str: ...
    def label(self) -> str: ...
    def provider_name(self) -> str: ...
    def model_for_role(self, role: ProviderRole) -> str | None: ...


# base_url → ((token, base_url), client): one live xAI client per endpoint,
# shared across backends (the provider stack is rebuilt in several places).
_XAI_CLIENTS: dict[str, tuple[tuple[str, str, int], AsyncOpenAI]] = {}


class XAIBackend:
    """xAI Grok — SuperGrok OAuth or API key."""

    def __init__(self, settings: Settings, *, prefer_oauth: bool) -> None:
        self.settings = settings
        self.prefer_oauth = prefer_oauth
        self._client: AsyncOpenAI | None = None

    def provider_name(self) -> str:
        return "xai-oauth" if self.prefer_oauth else "xai"

    def _oauth_path(self) -> Path | None:
        return resolve_oauth_auth_path(
            hermes_home=self.settings.hermes_home,
            hermes_auth_path=self.settings.hermes_auth_path,
            oauth_path=self.settings.xai_oauth_token_path,
        )

    def bearer(self) -> str | None:
        return resolve_xai_bearer(
            api_key=self.settings.xai_api_key if not self.prefer_oauth else None,
            oauth_path=self.settings.xai_oauth_token_path,
            grok_cli_path=self.settings.grok_cli_auth_path,
            hermes_auth_path=self.settings.hermes_auth_path,
            hermes_home=self.settings.hermes_home,
            prefer_oauth=self.prefer_oauth,
        )

    async def bearer_fresh(self) -> str:
        if self.prefer_oauth:
            path = self._oauth_path()
            if path and load_oauth_state(path):
                return await ensure_fresh_token(path)
        token = self.bearer()
        if not token:
            raise RuntimeError(self._auth_help())
        return token

    def async_client(self) -> AsyncOpenAI:
        token = self.bearer()
        if not token:
            raise RuntimeError(self._auth_help())
        if self._client is None:
            self._client = AsyncOpenAI(
                api_key=token,
                base_url=self.settings.xai_base_url,
            )
        return self._client

    async def async_client_fresh(self) -> AsyncOpenAI:
        """A client with a current token. Reused until the token changes: a new
        client per call opened a new connection pool each time (TLS handshake
        on every request) and never closed the old ones."""
        token = await self.bearer_fresh()
        # Also per event loop: an httpx pool can't be reused across loops
        # (the CLI and tests start new ones).
        key = (token, self.settings.xai_base_url, id(asyncio.get_running_loop()))
        cached = _XAI_CLIENTS.get(self.settings.xai_base_url)
        if cached is not None and cached[0] == key:
            return cached[1]
        client = AsyncOpenAI(api_key=token, base_url=self.settings.xai_base_url)
        _XAI_CLIENTS[self.settings.xai_base_url] = (key, client)
        return client

    def default_model(self) -> str:
        return self.settings.xai_model

    def model_for_role(self, role: ProviderRole) -> str | None:
        """Per-role model override, if set. None = fall back to default_model()."""
        if role == "consciousness":
            return self.settings.xai_consciousness_model
        if role == "reaction":
            return (
                self.settings.xai_reaction_model
                or self.settings.xai_consciousness_model
            )
        if role == "curator":
            return self.settings.xai_curator_model
        return None

    def label(self) -> str:
        mode = "OAuth" if self.prefer_oauth else "API key"
        return f"xAI Grok ({mode})"

    def _auth_help(self) -> str:
        if self.prefer_oauth:
            return (
                "No xAI OAuth token. Options:\n"
                "  ophelia auth login           (fresh SuperGrok OAuth via browser)\n"
                "  ophelia auth import-hermes   (re-sync from ~/.hermes/auth.json)\n"
                "  ophelia auth import-grok     (Grok CLI login)\n"
                "Or switch to an API key: set XAI_API_KEY and OPHELIA_PROVIDER=xai"
            )
        return (
            "No xAI API key found for OPHELIA_PROVIDER=xai. "
            "Set XAI_API_KEY in ~/.ophelia/.env.\n"
            "Note: xai mode uses the API key only — it will NOT fall back to your "
            "SuperGrok OAuth token, because OAuth is a different tier that may not "
            "have access to the same models.\n"
            "If you want to use OAuth instead, set OPHELIA_PROVIDER=xai-oauth."
        )

    def reset(self) -> None:
        self._client = None


class OpenAICompatibleBackend:
    """OpenAI API or any OpenAI-compatible server (OpenRouter, LM Studio, etc.)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        label: str,
        provider_name: str,
        consciousness_model: str | None = None,
        reaction_model: str | None = None,
        curator_model: str | None = None,
        vision_model: str | None = None,
        image_model: str | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._consciousness_model = consciousness_model
        self._reaction_model = reaction_model
        self._curator_model = curator_model
        self._vision_model = vision_model
        self._image_model = image_model
        self._label = label
        self._provider_name = provider_name
        self._client: AsyncOpenAI | None = None

    def provider_name(self) -> str:
        return self._provider_name

    def async_client(self) -> AsyncOpenAI:
        if self._client is None:
            self._client = AsyncOpenAI(api_key=self._api_key, base_url=self._base_url)
        return self._client

    def default_model(self) -> str:
        return self._model

    def model_for_role(self, role: ProviderRole) -> str | None:
        if role == "consciousness":
            return self._consciousness_model
        if role == "reaction":
            return self._reaction_model or self._consciousness_model
        if role == "curator":
            return self._curator_model
        if role == "vision":
            return self._vision_model
        if role == "image":
            return self._image_model
        return None

    def label(self) -> str:
        return self._label


OPENAI_OAUTH_FALLBACK_MODEL = "gpt-6.2-sol"  # the docs' example; used only if listing failed


def openai_oauth_model(settings: Settings) -> str:
    from ophelia.providers import openai_oauth

    return (settings.openai_oauth_model or openai_oauth.load(settings).get("model")
            or OPENAI_OAUTH_FALLBACK_MODEL)


class OpenAIOAuthBackend:
    """GPT on the owner's ChatGPT plan (providers/openai_oauth.py)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client = None

    def provider_name(self) -> str:
        return "openai-oauth"

    def async_client(self):
        from ophelia.providers import openai_oauth

        if not openai_oauth.available(self.settings):
            raise RuntimeError("Not signed in with ChatGPT. Run: ophelia auth openai")
        if self._client is None:
            self._client = openai_oauth.OAuthChatClient(self.settings, self.default_model())
        return self._client

    def default_model(self) -> str:
        return openai_oauth_model(self.settings)

    def model_for_role(self, role: ProviderRole) -> str | None:
        s = self.settings
        if role == "consciousness":
            return s.openai_oauth_consciousness_model
        if role == "reaction":
            return s.openai_oauth_reaction_model or s.openai_oauth_consciousness_model
        if role == "curator":
            return s.openai_oauth_curator_model
        if role == "vision":
            return s.openai_oauth_vision_model
        return None

    def label(self) -> str:
        return "GPT (ChatGPT plan)"


class OllamaBackend:
    def __init__(self, settings: Settings, *, role: ProviderRole = "chat") -> None:
        self.settings = settings
        self.role = role
        self._client: AsyncOpenAI | None = None

    def provider_name(self) -> str:
        return "ollama"

    def async_client(self) -> AsyncOpenAI:
        if self._client is None:
            self._client = AsyncOpenAI(
                api_key="ollama",
                base_url=self.settings.ollama_base_url.rstrip("/"),
            )
        return self._client

    def default_model(self) -> str:
        return resolve_ollama_model(self.settings, self.role)

    def model_for_role(self, role: ProviderRole) -> str | None:
        """Per-role override already resolved by resolve_ollama_model."""
        m = resolve_ollama_model(self.settings, role)
        base = self.settings.ollama_model
        return m if m and m != base else None

    def label(self) -> str:
        return f"Ollama ({self.role}) @ {self.settings.ollama_base_url}"


def resolve_ollama_model(settings: Settings, role: ProviderRole) -> str:
    by_role: dict[ProviderRole, str | None] = {
        "vision": settings.ollama_vision_model,
        "consciousness": settings.ollama_consciousness_model,
        "reaction": settings.ollama_reaction_model,
        "curator": settings.ollama_curator_model,
        "image": settings.ollama_image_model,
    }
    specific = by_role.get(role)
    if specific:
        return specific
    # Reaction defaults to consciousness model, then a phone-safe 1B — never
    # the chat-sized OLLAMA_MODEL, which would thrash VRAM on an S21 Ultra.
    if role == "reaction":
        return settings.ollama_consciousness_model or "llama3.2:1b"
    return settings.ollama_model


def _ollama_reachable(settings: Settings, timeout: float = 2.0) -> bool:
    base = settings.ollama_base_url.rstrip("/").removesuffix("/v1")
    try:
        r = httpx.get(f"{base}/api/tags", timeout=timeout)
        return r.status_code == 200
    except (httpx.HTTPError, OSError):
        return False


def _xai_oauth_available(settings: Settings) -> bool:
    return bool(
        resolve_xai_bearer(
            api_key=None,
            oauth_path=settings.xai_oauth_token_path,
            grok_cli_path=settings.grok_cli_auth_path,
            hermes_auth_path=settings.hermes_auth_path,
            hermes_home=settings.hermes_home,
            prefer_oauth=True,
        )
    )


def _openai_oauth_available(settings: Settings) -> bool:
    from ophelia.providers import openai_oauth

    return openai_oauth.available(settings)


def _deepseek_available(settings: Settings) -> bool:
    return bool(settings.deepseek_api_key)


def _provider_configured_for_role(
    settings: Settings, provider: str, role: ProviderRole
) -> bool:
    """True if `provider` has the credentials/model needed to serve `role`."""
    if role == "vision":
        if provider not in VISION_CAPABLE:
            return False
        if provider == "ollama":
            return bool(settings.ollama_vision_model)
        if provider in ("xai-oauth", "xai"):
            return bool(settings.xai_api_key or _xai_oauth_available(settings))
        if provider == "openai":
            return bool(settings.openai_api_key)
        if provider == "openai-oauth":
            return _openai_oauth_available(settings)
        if provider == "deepseek":
            return _deepseek_available(settings) and bool(settings.deepseek_vision_resolved())
        if provider == "compat":
            return bool(settings.compat_api_key and settings.compat_base_url and settings.compat_model)
        return True
    if provider in ("xai-oauth", "xai"):
        if role == "image":
            return bool(settings.xai_image_model) and bool(
                settings.xai_api_key or _xai_oauth_available(settings)
            )
        if role == "video":
            return bool(settings.xai_video_model) and bool(
                settings.xai_api_key or _xai_oauth_available(settings)
            )
        return bool(settings.xai_api_key or _xai_oauth_available(settings))
    if provider == "ollama":
        if role in ("image",) and not settings.ollama_image_model:
            return False
        return _ollama_reachable(settings)
    if provider == "openai":
        if role in ("image",):
            return bool(settings.openai_api_key)
        return bool(settings.openai_api_key)
    if provider == "deepseek":
        if role in ("image", "video"):
            return False  # DeepSeek makes no images or video
        return _deepseek_available(settings)
    if provider == "openai-oauth":
        if role in ("image", "video"):
            return False  # plan usage doesn't cover image generation
        return _openai_oauth_available(settings)
    if provider == "compat":
        return bool(settings.compat_api_key and settings.compat_base_url and settings.compat_model)
    # Image-only media providers can only serve the image role.
    if provider in IMAGE_MEDIA_PROVIDERS:
        if role != "image":
            return False
        return settings.image_backend_configured(provider)
    return False


def _provider_default_model_for_role(
    settings: Settings, provider: str, role: ProviderRole
) -> str | None:
    """The model a fallback provider would use for a role (no per-role override)."""
    if provider in ("xai-oauth", "xai"):
        if role == "image":
            return settings.xai_image_model
        if role == "video":
            return settings.xai_video_model
        if role == "vision":
            return settings.vision_model or settings.xai_model
        return settings.xai_model
    if provider == "ollama":
        if role == "image":
            return settings.ollama_image_model or "flux"
        return resolve_ollama_model(settings, role)
    if provider == "openai":
        if role == "image":
            return settings.openai_image_model
        if role == "vision":
            return settings.openai_vision_model or settings.openai_model
        return settings.openai_model
    if provider == "deepseek":
        if role == "vision":
            return settings.deepseek_vision_resolved()
        return settings.deepseek_model
    if provider == "openai-oauth":
        if role in ("image", "video"):
            return None
        if role == "vision":
            return settings.openai_oauth_vision_model or openai_oauth_model(settings)
        return openai_oauth_model(settings)
    if provider == "compat":
        if role == "vision":
            return settings.compat_vision_model or settings.compat_model
        return settings.compat_model
    if provider in IMAGE_MEDIA_PROVIDERS:
        if role != "image":
            return None
        return _image_media_model(settings, provider)
    return None


def _image_media_model(settings: Settings, provider: str) -> str:
    """Default model string for an image-only media provider."""
    if provider == "pollinations":
        return settings.pollinations_image_model
    if provider == "a1111":
        return settings.a1111_image_model or "sdxl"
    if provider == "comfyui":
        return settings.comfyui_image_model or "sdxl"
    if provider == "fal":
        return settings.fal_image_model
    if provider == "replicate":
        return settings.replicate_image_model
    if provider == "civitai":
        return settings.civitai_image_model or "flux"
    if provider == "modelslab":
        return settings.modelslab_image_model
    return "flux"


def _auto_pick_provider(settings: Settings, role: ProviderRole) -> str:
    """Local-first: prefer Ollama when reachable, cloud as fallback."""

    if role == "vision":
        # DeepSeek Flash sees fast and cheaply in the cloud; local Ollama
        # vision takes tens of seconds per look on a phone CPU.
        if _deepseek_available(settings) and settings.deepseek_vision_resolved():
            return "deepseek"
        if _ollama_reachable(settings) and settings.ollama_vision_model:
            return "ollama"
        if _xai_oauth_available(settings):
            return "xai-oauth"
        if settings.xai_api_key:
            return "xai"
        if settings.openai_api_key:
            return "openai"
        if settings.compat_api_key and settings.compat_base_url:
            return "compat"
        # No vision-capable provider configured. Prefer Grok OAuth (can do
        # vision) as a last resort.
        if _xai_oauth_available(settings):
            return "xai-oauth"
        return "ollama"

    if role == "image":
        if _ollama_reachable(settings) and settings.ollama_image_model:
            return "ollama"
        if _xai_oauth_available(settings):
            return "xai-oauth"
        if settings.xai_api_key:
            return "xai"
        if settings.openai_api_key:
            return "openai"
        # No LLM-image provider configured — fall to a dedicated image backend.
        for prov in ("fal", "replicate", "civitai", "modelslab", "a1111", "comfyui"):
            if settings.image_backend_configured(prov):
                return prov
        # Pollinations is free and keyless — image generation always works.
        return "pollinations"

    if role == "video":
        if _xai_oauth_available(settings):
            return "xai-oauth"
        if settings.xai_api_key:
            return "xai"
        return "xai-oauth"

    if role == "consciousness":
        if settings.ollama_consciousness_model and _ollama_reachable(settings):
            return "ollama"
        if settings.auto_local_consciousness and _ollama_reachable(settings):
            return "ollama"

    if role == "reaction":
        # Same local-first bias as consciousness — reaction is the fast reflex.
        if (
            settings.ollama_reaction_model
            or settings.ollama_consciousness_model
            or settings.auto_local_consciousness
        ) and _ollama_reachable(settings):
            return "ollama"

    if _ollama_reachable(settings):
        return "ollama"
    if _xai_oauth_available(settings):
        return "xai-oauth"
    if settings.xai_api_key:
        return "xai"
    if _deepseek_available(settings):
        return "deepseek"
    if settings.openai_api_key:
        return "openai"
    if settings.compat_api_key and settings.compat_base_url and settings.compat_model:
        return "compat"
    return "ollama"


MEDIA_ROLES = frozenset({"image", "video"})


def resolve_provider_name(settings: Settings, role: ProviderRole = "chat") -> str:
    role_attr = {
        "chat": settings.provider_chat,
        "consciousness": settings.provider_consciousness,
        "reaction": settings.provider_reaction,
        "vision": settings.provider_vision,
        "curator": settings.provider_curator,
        "image": settings.provider_image,
        "video": settings.provider_video,
    }[role]
    if role_attr and role_attr.strip().lower() != "auto":
        return role_attr.strip().lower()

    # An explicitly-set primary provider (anything other than "auto") should
    # apply to media roles too — otherwise image/video silently fall back to
    # xai-oauth even when the user deliberately chose xai (API key) or openai.
    # But only if the primary can actually serve that role: providers like
    # deepseek have no image/video/vision capability, so they must auto-pick.
    primary = (settings.provider or "auto").strip().lower()
    if primary != "auto":
        if not _provider_configured_for_role(settings, primary, role):
            return _auto_pick_provider(settings, role)
        return primary
    return _auto_pick_provider(settings, role)


def build_backend_for_name(settings: Settings, name: str, *, role: ProviderRole = "chat") -> LLMBackend:
    n = name.strip().lower()
    if n in ("xai-oauth", "xai"):
        return XAIBackend(settings, prefer_oauth=(n == "xai-oauth"))
    if n == "ollama":
        return OllamaBackend(settings, role=role)
    if n == "openai":
        key = settings.openai_api_key
        if not key:
            raise RuntimeError("OPENAI_API_KEY missing for OPHELIA_PROVIDER=openai")
        return OpenAICompatibleBackend(
            api_key=key,
            base_url=settings.openai_base_url,
            model=settings.openai_model,
            consciousness_model=settings.openai_consciousness_model,
            reaction_model=settings.openai_reaction_model,
            curator_model=settings.openai_curator_model,
            vision_model=settings.openai_vision_model,
            image_model=settings.openai_image_model,
            label=f"OpenAI @ {settings.openai_base_url}",
            provider_name="openai",
        )
    if n == "openai-oauth":
        return OpenAIOAuthBackend(settings)
    if n == "deepseek":
        key = settings.deepseek_api_key
        if not key:
            raise RuntimeError("DEEPSEEK_API_KEY missing for OPHELIA_PROVIDER=deepseek")
        return OpenAICompatibleBackend(
            api_key=key,
            base_url=settings.deepseek_base_url,
            model=settings.deepseek_model,
            consciousness_model=settings.deepseek_consciousness_model,
            reaction_model=settings.deepseek_reaction_model,
            curator_model=settings.deepseek_curator_model,
            vision_model=settings.deepseek_vision_resolved(),
            label=f"DeepSeek @ {settings.deepseek_base_url}",
            provider_name="deepseek",
        )
    if n == "compat":
        key = settings.compat_api_key
        base = settings.compat_base_url
        model = settings.compat_model
        if not key or not base or not model:
            raise RuntimeError(
                "Set OPHELIA_COMPAT_API_KEY, OPHELIA_COMPAT_BASE_URL, OPHELIA_COMPAT_MODEL"
            )
        return OpenAICompatibleBackend(
            api_key=key,
            base_url=base,
            model=model,
            consciousness_model=settings.compat_consciousness_model,
            reaction_model=settings.compat_reaction_model,
            curator_model=settings.compat_curator_model,
            vision_model=settings.compat_vision_model,
            label=f"OpenAI-compatible @ {base}",
            provider_name="compat",
        )
    if n in IMAGE_MEDIA_PROVIDERS:
        return MediaOnlyBackend(settings, n, _image_media_model(settings, n))
    raise RuntimeError(
        f"Unknown provider '{name}'. Use: xai-oauth, xai, ollama, openai, openai-oauth, "
        "deepseek, compat, pollinations, a1111, comfyui, fal, replicate, "
        "civitai, modelslab, auto"
    )


class ProviderStack:
    """Route chat, consciousness, reaction, vision, curator, and media backends.

    Ensemble: each role can be a different model; ModelGate ensures one runs
    at a time on local hardware (critical on S21 Ultra). See
    ophelia.mind.ensemble and docs/neuro-ensemble.md.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._backends: dict[tuple[str, ProviderRole], LLMBackend] = {}

    def name(self, role: ProviderRole = "chat") -> str:
        return resolve_provider_name(self.settings, role)

    def backend(self, role: ProviderRole = "chat") -> LLMBackend:
        name = self.name(role)
        key = (name, role)
        if key not in self._backends:
            self._backends[key] = build_backend_for_name(self.settings, name, role=role)
        return self._backends[key]

    def model(self, role: ProviderRole = "chat") -> str:
        name = self.name(role)
        if role == "image":
            if name in ("xai-oauth", "xai"):
                return self.settings.xai_image_model
            if name == "openai":
                return self.settings.openai_image_model
            if name == "ollama":
                return self.settings.ollama_image_model or "flux"
            if name in IMAGE_MEDIA_PROVIDERS:
                return _image_media_model(self.settings, name)
        if role == "video":
            return self.settings.xai_video_model
        if name in ("xai-oauth", "xai") and role == "vision":
            return self.settings.vision_model or self.settings.xai_model
        if name == "openai" and role == "vision":
            return self.settings.openai_vision_model or self.settings.openai_model
        if name == "deepseek" and role == "vision":
            return self.settings.deepseek_vision_resolved() or "deepseek-flash"
        if name == "compat" and role == "vision" and self.settings.compat_vision_model:
            return self.settings.compat_vision_model
        backend = self.backend(role)
        override = backend.model_for_role(role) if hasattr(backend, "model_for_role") else None
        if override:
            return override
        return backend.default_model()

    def image_provider_for(self, *, nsfw: bool = False) -> str:
        """Resolve the image provider for a request. Explicit NSFW-tagged
        requests route to an uncensored backend when the NSFW tier is on;
        everything else uses the normal image-role provider."""
        if nsfw and self.settings.image_nsfw_allowed:
            return self.settings.image_nsfw_provider_resolved()
        return self.name("image")

    def image_model_for(self, provider: str, *, nsfw: bool = False) -> str:
        """Resolve the image model for a provider.

        When nsfw=True and OPHELIA_IMAGE_NSFW_MODEL is set, that override wins
        so SFW and NSFW can use different models even on the same backend.
        """
        if nsfw:
            override = (self.settings.image_nsfw_model or "").strip()
            if override:
                return override
        if provider in ("xai-oauth", "xai"):
            return self.settings.xai_image_model
        if provider == "openai":
            return self.settings.openai_image_model
        if provider == "ollama":
            return self.settings.ollama_image_model or "flux"
        if provider in IMAGE_MEDIA_PROVIDERS:
            return _image_media_model(self.settings, provider)
        return "flux"

    def supports_vision(self, role: ProviderRole = "vision") -> bool:
        name = self.name(role)
        if name not in VISION_CAPABLE:
            return False
        if name == "ollama":
            return bool(self.settings.ollama_vision_model)
        if name == "deepseek":
            return bool(self.settings.deepseek_vision_resolved())
        return True

    def fallback_chain(self, role: ProviderRole = "chat") -> list[tuple[str, str]]:
        """Ordered (provider, model) pairs to try when the primary fails.

        The primary (role's resolved provider + model) is NOT included — the
        caller tries it first, then iterates this list. The fallback model
        (OPHELIA_FALLBACK_MODEL) overrides each fallback provider's default
        model if set, so a single cheap model can be used across fallbacks.
        """
        chain: list[tuple[str, str]] = []
        primary = self.name(role)
        for prov in self.settings.fallback_provider_list():
            if prov == primary or prov == "auto":
                continue
            # Skip providers that can't actually serve this role.
            if not _provider_configured_for_role(self.settings, prov, role):
                continue
            if self.settings.fallback_model:
                model = self.settings.fallback_model
            else:
                # Use the fallback provider's role-appropriate model.
                model = _provider_default_model_for_role(self.settings, prov, role)
            if model:
                chain.append((prov, model))
        return chain

    def uses_xai_oauth(self) -> bool:
        for role in (
            "chat",
            "consciousness",
            "reaction",
            "vision",
            "curator",
            "image",
            "video",
        ):
            if self.name(role) == "xai-oauth":
                return True
        return False

    def xai_backend(self) -> XAIBackend | None:
        for role in (
            "chat",
            "vision",
            "consciousness",
            "reaction",
            "curator",
            "image",
            "video",
        ):
            b = self.backend(role)
            if isinstance(b, XAIBackend):
                return b
        return None

    def media_configured(self, role: ProviderRole) -> bool:
        if role == "image":
            name = self.name("image")
            if name == "ollama":
                return bool(self.settings.ollama_image_model)
            if name in ("xai-oauth", "xai"):
                return bool(self.xai_backend())
            if name == "openai":
                return bool(self.settings.openai_api_key)
            if name in IMAGE_MEDIA_PROVIDERS:
                return self.settings.image_backend_configured(name)
            return False
        if role == "video":
            return self.name("video") in ("xai-oauth", "xai") and bool(self.xai_backend())
        return False

    async def check(self, role: ProviderRole = "chat") -> tuple[bool, str]:
        if role in ("image", "video"):
            if not self.media_configured(role):
                return False, f"not configured — set {ROLE_ENV[role]} and model env"
            if role == "video":
                name = self.name("video")
                if name in ("xai-oauth", "xai"):
                    xai = self.xai_backend()
                    if not xai or not xai.bearer():
                        return False, "missing xAI credentials for video"
                    return True, f"OK ({self.model('video')})"
            if role == "image":
                name = self.name("image")
                if name in ("xai-oauth", "xai"):
                    xai = self.xai_backend()
                    if not xai or not xai.bearer():
                        return False, "missing xAI credentials for image"
                    return True, f"OK ({self.model('image')})"
                if name == "ollama":
                    if not _ollama_reachable(self.settings):
                        return False, f"Ollama not reachable at {self.settings.ollama_base_url}"
                    return True, f"OK ({self.model('image')})"
                if name == "openai":
                    return True, f"OK ({self.model('image')})"
                if name in IMAGE_MEDIA_PROVIDERS:
                    if not self.settings.image_backend_configured(name):
                        return False, f"{name} not configured (missing API key / base URL)"
                    return True, f"OK ({self.model('image')})"
        name = self.name(role)
        try:
            backend = self.backend(role)
            if isinstance(backend, XAIBackend):
                if name == "xai-oauth" and not backend.bearer():
                    return False, "missing OAuth — ophelia auth login"
                if name == "xai" and not backend.bearer():
                    return False, "missing xAI API key"
                # Actually ping the API so a bad model name is caught here
                # rather than failing every turn at runtime.
                model = self.model(role)
                try:
                    client = (
                        await backend.async_client_fresh()
                        if isinstance(backend, XAIBackend)
                        else backend.async_client()
                    )
                except Exception as e:
                    return False, f"credential error: {e}"
                try:
                    await asyncio.wait_for(
                        client.chat.completions.create(
                            model=model,
                            messages=[{"role": "user", "content": "ping"}],
                            max_tokens=1,
                        ),
                        timeout=12.0,
                    )
                except Exception as e:
                    from ophelia.providers.errors import api_error_detail

                    detail = api_error_detail(e)
                    # A 400 here almost always means the model name is wrong.
                    hint = ""
                    if "400" in detail:
                        hint = (
                            f" — model '{model}' rejected by xAI. "
                            "Check XAI_MODEL / per-role XAI_*_MODEL in ~/.ophelia/.env. "
                            "Valid examples: grok-4, grok-4-fast, grok-4-fast-reasoning, grok-3."
                        )
                    return False, f"{detail}{hint}"
                return True, f"OK ({model})"
            if isinstance(backend, OllamaBackend):
                if not _ollama_reachable(self.settings):
                    return False, f"Ollama not reachable at {self.settings.ollama_base_url}"
                return True, f"OK ({backend.default_model()})"
            client = backend.async_client()
            from ophelia.providers.fallback import extra_body_for

            await asyncio.wait_for(
                client.chat.completions.create(
                    model=self.model(role),
                    messages=[{"role": "user", "content": "ping"}],
                    max_tokens=1,
                    extra_body=extra_body_for(self.settings, backend.provider_name()),
                ),
                timeout=8.0,
            )
            return True, "OK"
        except TimeoutError:
            return False, "timeout (8s)"
        except Exception as e:
            return False, str(e)[:120]

    def describe(self) -> str:
        lines = ["Provider routing (one model active at a time):"]
        for role in (
            "chat",
            "consciousness",
            "reaction",
            "vision",
            "curator",
            "image",
            "video",
        ):
            name = self.name(role)
            model = self.model(role)
            lines.append(f"  {role:14} {name:12} -> {model}")
        return "\n".join(lines)


async def served_models(stack: "ProviderStack", roles=("chat", "vision"),
                        timeout: float = 15.0) -> list[dict]:
    """Which model the API actually answers with, per role: one 1-token call
    each, reading the response's ``model``. A name like ``deepseek-flash``
    is an alias the provider can move to a newer release; this shows which
    one is behind it today."""
    from ophelia.providers.fallback import extra_body_for

    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for role in roles:
        try:
            provider, requested = stack.name(role), stack.model(role)
        except Exception:
            continue
        if not requested or (provider, requested) in seen:
            continue
        seen.add((provider, requested))
        row = {"role": role, "provider": provider, "requested": requested, "served": None}
        try:
            backend = stack.backend(role)
            client = (await backend.async_client_fresh() if isinstance(backend, XAIBackend)
                      else backend.async_client())
            resp = await asyncio.wait_for(client.chat.completions.create(
                model=requested, messages=[{"role": "user", "content": "ping"}],
                max_tokens=1, extra_body=extra_body_for(stack.settings, provider),
            ), timeout=timeout)
            row["served"] = getattr(resp, "model", None) or None
        except Exception as e:
            row["error"] = str(e)[:160]
        out.append(row)
    return out


def build_provider_stack(settings: Settings) -> ProviderStack:
    return ProviderStack(settings)


def build_backend(settings: Settings) -> LLMBackend:
    """Primary chat backend (backward compatible)."""
    return build_provider_stack(settings).backend("chat")


_SUPPORTED = re.compile(r"supported (?:API )?model names are\s+(.+?)(?:,?\s+but\b|[.;]|$)",
                        re.IGNORECASE)


def suggest_model(bad: str, detail: str) -> str | None:
    """When a provider rejects a model name and lists the ones it takes
    ("The supported API model names are deepseek-flash, deepseek-v4-pro, but
    you passed ..."), the closest of those: same tier (pro / flash) first."""
    m = _SUPPORTED.search(detail or "")
    if not m:
        return None
    names = [n.strip(" '\"`") for n in re.split(r",|\band\b", m.group(1))]
    names = [n for n in names if n and " " not in n]
    if not names:
        return None
    low = (bad or "").lower()
    for tier in ("pro", "flash", "chat", "reasoner"):
        if tier in low:
            for n in names:
                if tier in n.lower():
                    return n
    return names[0]
