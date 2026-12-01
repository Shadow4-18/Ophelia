"""Albums arrive as one turn; photos she sends a guest count as delivered and
show up in the logs as photos."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ophelia.mind import follow_through as ft


def _gateway():
    from ophelia.channels.telegram_bot import TelegramGateway

    gw = TelegramGateway.__new__(TelegramGateway)
    gw.ALBUM_QUIET_S = 0.3
    return gw


def _update(msg_id, group="g1", user=1):
    return SimpleNamespace(effective_user=SimpleNamespace(id=user),
                           message=SimpleNamespace(media_group_id=group, message_id=msg_id))


@pytest.mark.asyncio
async def test_an_album_becomes_one_turn(tmp_path):
    gw = _gateway()
    paths = [tmp_path / f"in_1_{n}.jpg" for n in (9999, 10000, 10001)]

    async def arrive(i, delay):
        await asyncio.sleep(delay)
        return await gw._album(_update(9999 + i), paths[i], "send these to eri" if i == 0 else "")

    first, second, third = await asyncio.gather(arrive(0, 0), arrive(2, 0.05), arrive(1, 0.1))
    assert second == [] and third == []  # handled by the first photo's turn
    assert [p for p, _ in first] == paths  # in message order, 9999 before 10000
    assert [c for _, c in first][0] == "send these to eri"


@pytest.mark.asyncio
async def test_a_single_photo_is_its_own_turn(tmp_path):
    gw = _gateway()
    p = tmp_path / "in_1_5.jpg"
    assert await gw._album(_update(5, group=None), p, "hi") == [(p, "hi")]


def test_sending_a_guest_media_counts_as_delivered():
    results = [("send_message_to_guest", "Sent to Eri (telegram:2) [photo + text].")]
    assert ft.delivery_status(results)[0] == "ok"
    assert ft.delivery_status([("relay_to_owner", "Delivered to your owner (text).")])[0] == "ok"


@pytest.mark.asyncio
async def test_photos_to_guests_are_logged_as_photos(tmp_path, monkeypatch):
    from ophelia.channels import telegram_bot as tb

    gw = _gateway()
    gw.settings = MagicMock()
    gw._app = SimpleNamespace(bot=SimpleNamespace(send_photo=AsyncMock()))
    gw.session = SimpleNamespace(log_outgoing=AsyncMock())
    pic = tmp_path / "x.png"
    pic.write_bytes(b"\x89PNG")
    monkeypatch.setattr(tb, "media_kind", lambda p: "photo", raising=False)
    ok = await gw.send_file_to_user(2, pic, caption="look")
    assert ok
    kw = gw.session.log_outgoing.await_args.kwargs
    assert kw["media_path"] == pic and kw["media_kind"] == "photo" and kw["text"] == "look"
