"""Startup line: the exact model behind each role's configured name."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from ophelia.providers import router


class _Stack:
    settings = NS(deepseek_thinking=False)

    def __init__(self, names, served, fail=()):
        self.names, self.served, self.fail = names, served, fail
        self.calls = []

    def name(self, role):
        return self.names[role][0]

    def model(self, role):
        return self.names[role][1]

    def backend(self, role):
        stack = self

        class Completions:
            async def create(self, **kw):
                stack.calls.append(kw["model"])
                if role in stack.fail:
                    raise RuntimeError("401 bad key")
                return NS(model=stack.served[kw["model"]])

        return NS(async_client=lambda: NS(chat=NS(completions=Completions())))


@pytest.mark.asyncio
async def test_reports_what_the_alias_resolves_to():
    stack = _Stack({"chat": ("deepseek", "deepseek-flash"),
                    "vision": ("deepseek", "deepseek-flash")},
                   {"deepseek-flash": "deepseek-v4.1-flash-1214"})
    rows = await router.served_models(stack)
    assert rows == [{"role": "chat", "provider": "deepseek", "requested": "deepseek-flash",
                     "served": "deepseek-v4.1-flash-1214"}]
    assert stack.calls == ["deepseek-flash"]  # same model for both roles: asked once


@pytest.mark.asyncio
async def test_failure_is_reported_not_raised():
    stack = _Stack({"chat": ("deepseek", "deepseek-flash"), "vision": ("xai", "grok-4")},
                   {"grok-4": "grok-4-0709"}, fail=("chat",))
    rows = await router.served_models(stack)
    assert rows[0]["served"] is None and "401" in rows[0]["error"]
    assert rows[1]["served"] == "grok-4-0709"
