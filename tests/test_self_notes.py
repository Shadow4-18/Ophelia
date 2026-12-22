"""Her notes to herself never reach him (Dec 21: '[[No reply: same game,
same spot, nothing to say.]]' went out four times)."""

from __future__ import annotations

import pytest

from ophelia.channels.proactive_filter import strip_consciousness_tick_leak, strip_self_notes


@pytest.mark.parametrize("text", [
    "[[No reply: the game's mid-move and he's watching. Nothing to say over the board.]]",
    "[[No reply: same game, same spot, nothing to say.]]",
    "[No reply - nothing new]",
    "(staying quiet)",
    "*silent*",
])
def test_whole_note_becomes_nothing(text):
    assert strip_consciousness_tick_leak(text) == ""


def test_note_with_a_real_line_keeps_the_line():
    text = ("[[No reply: board's the same, waiting on me to castle. Silently.]]\n"
            "Still no castle. Let me actually do it.")
    assert strip_consciousness_tick_leak(text) == "Still no castle. Let me actually do it."


@pytest.mark.parametrize("text", [
    "Bishop's out to e3, Black answered with Be6. Now I can finally castle.",
    "one[[break]]two",
    "Say it [pause:0.8s] slowly",
    "No reply from Eri yet, I'll try her tomorrow.",
])
def test_ordinary_text_untouched(text):
    assert strip_self_notes(text) == text
