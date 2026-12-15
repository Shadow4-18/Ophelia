"""Dec 15 photoreal fixes: variety no longer stacks a second pose on a
body she arranged, discovered photoreal checkpoints get photoreal
settings, no mirror fill-ins, and Grok isn't asked again right after
refusing."""

from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from ophelia.providers import image_routing
from ophelia.providers.civitai import discovery, variety
from ophelia.providers.image_job import ImageJob


def _settings(tmp_path):
    return SimpleNamespace(data_dir=str(tmp_path), civitai_variety="on",
                           civitai_discover=True, image_nsfw_allowed=True)


DEC15 = ("a pale goth woman in sheer black lingerie on her knees on a bed of dark "
         "sheets, hands sliding up her own thighs, head tipped back, lips parted, "
         "eyes closed")


def test_no_second_pose_on_an_arranged_body(tmp_path):
    for seed in range(30):
        _, added = variety.add_variety(_settings(tmp_path), DEC15, natural=False,
                                       rng=random.Random(seed))
        assert not set(added) & set(variety._BANKS["pose"][1]), added


@pytest.mark.parametrize("text", ["on her knees", "sitting cross-legged on the floor",
                                  "face down on the sheets", "head thrown back"])
def test_more_poses_recognised(text):
    assert variety.covered(text, "pose")


def test_open_pose_still_filled(tmp_path):
    _, added = variety.add_variety(_settings(tmp_path), "1girl, solo, black lingerie",
                                   natural=False, rng=random.Random(1))
    assert any(a in variety._BANKS["pose"][1] for a in added)


def test_no_mirror_fill_in():
    for opts in variety._BANKS["camera"][1:]:
        assert not any("mirror" in o for o in opts)


def test_discovered_photoreal_gets_photoreal_settings():
    entry = {"air": "urn:air:sdxl:checkpoint:civitai:1815169@3496460",
             "base_model": "SDXL 1.0", "style": "realistic", "name": "Reality BoundXL"}
    r = discovery._recipe(entry, weight=0.7, key="found-reality-boundxl", note="")
    assert r is not None and (r.steps, r.cfg) == (30, 4.5)


def test_grok_skipped_after_a_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(image_routing, "_last_censored_refusal", 0.0)
    job = ImageJob(prompt="a goth woman in black lace lingerie on a bed", nsfw=True)
    s = _settings(tmp_path)
    assert image_routing.prepare_job(s, job, is_owner=True).nsfw is False  # Grok first
    assert image_routing.is_moderation_refusal(
        "Error code: 400 - {'code': 'imagine:content-moderated'}")
    image_routing.note_censored_refusal()
    assert image_routing.prepare_job(s, job, is_owner=True).nsfw is True  # straight to Civitai
    image_routing.note_censored_refusal(now=1.0)  # long ago
    assert image_routing.prepare_job(s, job, is_owner=True).nsfw is False
