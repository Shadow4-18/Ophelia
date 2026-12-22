"""A model name DeepSeek rejects is swapped for the closest one it takes
(Dec 21: deepseek-v4.1-flash-1214 in .env failed every turn)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from ophelia.core.orchestrator import Orchestrator
from ophelia.providers.router import suggest_model

DETAIL = ("Error code: 400 - {'error': {'message': 'The supported API model names are "
          "deepseek-flash, deepseek-v4-pro, but you passed deepseek-v4.1-flash-1214. "
          "(request_id: x)'}}")


def test_suggest_same_tier():
    assert suggest_model("deepseek-v4.1-flash-1214", DETAIL) == "deepseek-flash"
    assert suggest_model("deepseek-v4.1-pro", DETAIL) == "deepseek-v4-pro"
    assert suggest_model("whatever", DETAIL) == "deepseek-flash"
    assert suggest_model("x", "HTTP 401: bad key") is None


class Stack:
    def __init__(self, settings):
        self.settings = settings
        self._backends = {("deepseek", "chat"): object()}

    def name(self, role):
        return "deepseek"

    def model(self, role):
        if role == "vision":
            return self.settings.deepseek_vision_model
        return self.settings.deepseek_model

    async def check(self, role):
        m = self.model(role)
        if m == "deepseek-flash":
            return True, "OK"
        return False, DETAIL.replace("deepseek-v4.1-flash-1214", m)


def test_startup_swaps_bad_name_and_tells_owner():
    settings = SimpleNamespace(deepseek_model="deepseek-v4.1-flash-1214",
                               deepseek_vision_model="deepseek-v4.1-flash-1214",
                               deepseek_consciousness_model=None,
                               deepseek_reaction_model=None, deepseek_curator_model=None)
    orch = Orchestrator.__new__(Orchestrator)
    orch.settings = settings
    orch.stack = Stack(settings)
    orch._startup_notes = []
    asyncio.run(orch._validate_models_at_startup())
    assert settings.deepseek_model == "deepseek-flash"
    assert settings.deepseek_vision_model == "deepseek-flash"
    assert orch.stack._backends == {}
    assert len(orch._startup_notes) == 1
    assert "DEEPSEEK_MODEL" in orch._startup_notes[0]
    assert "DEEPSEEK_VISION_MODEL" in orch._startup_notes[0]


def test_other_errors_left_alone():
    settings = SimpleNamespace(deepseek_model="deepseek-flash2",
                               deepseek_vision_model=None, deepseek_consciousness_model=None,
                               deepseek_reaction_model=None, deepseek_curator_model=None)
    orch = Orchestrator.__new__(Orchestrator)
    orch.settings = settings
    orch.stack = Stack(settings)
    orch.stack.check = lambda role: asyncio.sleep(0, (False, "HTTP 401: invalid key"))
    orch._startup_notes = []
    asyncio.run(orch._validate_models_at_startup())
    assert settings.deepseek_model == "deepseek-flash2" and not orch._startup_notes
