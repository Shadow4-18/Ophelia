"""A Telegram network blip must not eat a message (Dec 12: the typing
indicator timed out and the owner's message was never answered)."""

from __future__ import annotations

import asyncio

import pytest
from telegram.error import BadRequest, TimedOut

from ophelia.channels import telegram_bot, telegram_format


class _Chat:
    def __init__(self, exc=None):
        self.exc, self.calls = exc, 0

    async def send_action(self, action):
        self.calls += 1
        if self.exc:
            raise self.exc


def test_typing_timeout_is_swallowed():
    chat = _Chat(TimedOut())
    asyncio.run(telegram_bot._typing(chat))  # must not raise
    assert chat.calls == 1


def test_typing_hang_is_cut_off(monkeypatch):
    class Hang:
        async def send_action(self, action):
            await asyncio.sleep(60)

    real = asyncio.wait_for
    monkeypatch.setattr(telegram_bot.asyncio, "wait_for",
                        lambda c, timeout: real(c, timeout=0.05))
    asyncio.run(telegram_bot._typing(Hang()))


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(telegram_format, "RETRY_DELAYS", (0, 0))


def test_reply_retried_after_timeout():
    calls = []

    async def reply_text(**kw):
        calls.append(kw)
        if len(calls) < 3:
            raise TimedOut()
        return "sent"

    assert asyncio.run(telegram_format.send(reply_text, "hi")) == "sent"
    assert len(calls) == 3


def test_reply_gives_up_after_three_tries():
    calls = []

    async def reply_text(**kw):
        calls.append(kw)
        raise TimedOut()

    with pytest.raises(TimedOut):
        asyncio.run(telegram_format.send(reply_text, "hi"))
    assert len(calls) == 3


def test_bad_request_not_retried():
    calls = []

    async def reply_text(**kw):
        calls.append(kw)
        raise BadRequest("chat not found")

    with pytest.raises(BadRequest):
        asyncio.run(telegram_format.send(reply_text, "plain"))
    assert len(calls) == 1


def test_no_raw_send_action_left():
    import inspect
    src = inspect.getsource(telegram_bot)
    assert src.count('send_action("typing")') == 1  # only inside _typing
