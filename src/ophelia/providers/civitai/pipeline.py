"""One Civitai generation, start to finish.

plan_generation() decides everything that will be sent: model (auto or
pinned), LoRAs (checked for family), prompt and negatives shaped for that
model, size/steps for the quality profile, image count. run_generation()
submits it, waits up to OPHELIA_CIVITAI_WAIT_SECONDS, saves every image and
logs one ledger line. Slower jobs are handed to the pending store and
delivered when Civitai finishes, so a paid image is never dropped.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import structlog

from ophelia.config import Settings
from ophelia.providers.civitai import loras as auto_loras
from ophelia.providers.civitai.stack import LoraPick, plan_stack
from ophelia.providers.civitai import discovery, feedback, rewrite, selection, site, variety
from ophelia.providers.civitai.air import (
    air_kind,
    base_family,
    ecosystem_from_air_or_base,
    is_air,
    lora_family_error,
    model_id,
    explicit_lora_weights,
    parse_loras,
    sanitize_air,
    version_id,
)
from ophelia.providers.civitai.catalog import (
    AUTO_RECIPE,
    negative_embeddings,
    QUALITIES,
    RECIPES,
    Recipe,
    recipe_by_name,
    recipe_for_air,
    render_settings,
)
from ophelia.providers.civitai.orchestration import (
    CivitaiClient,
    build_input,
    cost_of,
    failure_reason,
    images_ready,
    output_images,
    resolve_image_url,
    supports_pose,
    with_pose,
    status_of,
    TERMINAL_BAD,
    TERMINAL_OK,
)
from ophelia.providers.civitai.prompting import (
    detect_style_with_reason,
    format_prompt,
    minor_terms,
    merge_negatives,
    negative_for,
    split_negatives,
)

log = structlog.get_logger()

# LoRA ecosystem → the recipe that can carry it (auto mode).
_LORA_ECO_RECIPE = {
    "anima": "anima", "zimage": "zimage-base", "qwen": "qwen", "flux1": "flux1",
    "flux2": "flux2-klein",
}
_LORA_FAMILY_RECIPE = {"illustrious": "illustrious", "pony": "pony", "sdxl": "lustify"}
_POLL_SCHEDULE = (2, 5, 10, 15)
_STALE_HINTS = ("not found", "does not exist", "unavailable", "deleted", "no longer")
_now = time.monotonic  # patched in tests


@dataclass
class GenerationRequest:
    prompt: str
    aspect_ratio: str = "1:1"
    nsfw: bool = False
    model: str = ""  # checkpoint AIR, alias/recipe name, or "" / "auto"
    quality: str = ""  # standard | high | max ("" = settings default)
    loras: Any = None
    negative_prompt: str | None = None
    image: str | None = None
    strength: float = 0.7
    count: int = 1
    deliver_to: str = ""  # channel for images that finish after the wait
    pose_image: str | None = None  # reference whose body pose to copy (ControlNet)
    style_terms: list[str] = field(default_factory=list)  # from a style reference


@dataclass
class Plan:
    recipe: Recipe
    prompt: str
    negative: str
    width: int
    height: int
    steps: int
    quality: str
    loras: dict[str, float]
    quantity: int
    strength: float
    notes: list[str] = field(default_factory=list)
    lora_triggers: list[str] = field(default_factory=list)
    error: str = ""
    fallback: Recipe | None = None  # the pool's head, if a rotated-in model is refused
    added: list[str] = field(default_factory=list)  # variety fill-ins
    auto_loras: list[str] = field(default_factory=list)  # LoRAs auto mode added
    raw_prompt: str = ""  # before shaping for the model
    aspect: str = "1:1"
    nsfw: bool = False
    extra_negative: str = ""  # hers + what was moved out of the prompt
    embeddings: list[str] = field(default_factory=list)  # negative embedding AIRs
    use_embeddings: bool = True

    def retarget(self, recipe: Recipe) -> None:
        """Shape this plan for another model (the pool head after a refusal)."""
        if recipe.family != self.recipe.family:
            for air in self.auto_loras:
                self.loras.pop(air, None)
        self.recipe = recipe
        self.prompt = format_prompt(recipe, self.raw_prompt, nsfw=self.nsfw)
        self.negative, self.embeddings = build_negative(
            recipe, nsfw=self.nsfw, extra=self.extra_negative, embeddings=self.use_embeddings,
            prompt=self.raw_prompt)
        self.width, self.height, self.steps = render_settings(recipe, self.quality, self.aspect)

    @property
    def buzz_label(self) -> str:
        if self.recipe.cost == "api":
            return "priced by Civitai"
        return f"~{self.est_buzz} Buzz"

    @property
    def est_buzz(self) -> float:
        return round(
            self.recipe.estimate_buzz(self.width, self.height, self.steps, self.quantity), 1
        )


def _checkpoint_overrides(settings: Settings) -> dict[str, str]:
    raw = getattr(settings, "civitai_checkpoints", "") or ""
    out: dict[str, str] = {}
    for part in raw.split(","):
        style, _, air = part.partition("=")
        if style.strip() and is_air(air):
            out[style.strip().lower()] = sanitize_air(air)
    return out


async def _meta(settings: Settings, air: str) -> site.CivitaiResource | None:
    vid = version_id(air)
    if vid is None:
        return None
    try:
        return await site.get_version(settings, vid)
    except Exception as e:
        log.debug("civitai.meta_failed", air=air, error=str(e))
        return None


async def plan_generation(settings: Settings, req: GenerationRequest) -> Plan:
    from ophelia.providers.media import normalize_aspect_ratio

    notes: list[str] = []
    if req.nsfw and (bad := minor_terms(req.prompt)):
        return _refusal("explicit images are of adults only; the prompt describes a minor ("
                        + ", ".join(bad) + "). Rewrite it with adult characters.")
    loras = {sanitize_air(k): v for k, v in parse_loras(req.loras).items() if sanitize_air(k)}
    pin = sanitize_air((req.model or "").strip())
    if pin.lower() in ("auto", "pick", "dynamic", "flux"):
        pin = ""
    # A LoRA is never sent as the model: move it to loras=.
    if pin and air_kind(pin) == "lora":
        loras.setdefault(pin, 0.8)
        notes.append("model was a LoRA, moved to loras")
        pin = ""

    lora_base: dict[str, str] = {}
    triggers: list[str] = []
    explicit = {sanitize_air(a) for a in explicit_lora_weights(req.loras)}
    her_picks: list[LoraPick] = []
    for air in list(loras)[:5]:
        meta = await _meta(settings, air)
        if meta:
            lora_base[air] = meta.base_model or ""
            trig = auto_loras.trigger_tags(meta.trained_words)
            triggers.extend(trig)
            her_picks.append(LoraPick(
                air=air, name=meta.name, category=meta.category, rec=meta.rec_weight,
                weight=loras[air] if air in explicit else None, source="hers",
                triggers=trig))
        else:
            her_picks.append(LoraPick(air=air, source="hers",
                                      weight=loras[air] if air in explicit else None))

    fallback: Recipe | None = None
    if pin and is_air(pin):
        meta = await _meta(settings, pin)
        recipe = recipe_for_air(pin, meta.base_model if meta else "")
        if meta and meta.name and recipe.key == "custom":
            recipe = replace(recipe, label=meta.name[:60])
        notes.append(f"pinned {recipe.label}")
    elif pin:
        named = recipe_by_name(pin)
        if not named:
            return _refusal(f"unknown model {pin!r}. Use a recipe name ({', '.join(RECIPES)}) "
                            "or a checkpoint AIR from search_civitai_models.")
        recipe = named
        notes.append(f"recipe {recipe.key}")
        if req.nsfw and recipe.cost == "api" and recipe.engine != "comfy":
            notes.append(f"{recipe.key} is a hosted engine with its own filter; explicit "
                         "prompts may be blocked (chroma or the auto pick won't be)")
    else:
        recipe, fallback = _auto_recipe(settings, req, loras, lora_base, notes)

    if req.image and not recipe.img2img:
        if pin:
            return _refusal(f"{recipe.label} can't edit an image (text-to-image only). "
                            "Pick an SDXL model (illustrious, pony, lustify) for img2img.")
        swap = RECIPES["lustify" if recipe.style == "realistic" else "illustrious"]
        notes.append(f"{recipe.key} has no img2img, using {swap.key}")
        recipe, fallback = swap, None

    if req.pose_image and not supports_pose(recipe):
        if pin:
            return _refusal(f"{recipe.label} can't copy a pose (pose control needs an "
                            "SDXL model: illustrious, pony, lustify...).")
        swap = RECIPES["lustify" if recipe.style == "realistic" else "illustrious"]
        notes.append(f"{recipe.key} can't copy a pose, using {swap.key}")
        recipe, fallback = swap, None
    if loras and not recipe.loras:
        return _refusal(f"{recipe.label} doesn't take LoRAs.")

    # Negative-only words she put in the prompt ("no extra limbs", "bad
    # anatomy") draw exactly those things there: move them to the negative.
    prompt, moved = split_negatives(req.prompt)
    if moved:
        notes.append("moved to negative: " + ", ".join(moved[:8]))
    if not req.image:
        prompt, why = await rewrite.rewrite(settings, recipe, prompt, nsfw=req.nsfw)
        if why:
            notes.append(why)
    found: dict[str, float] = {}
    auto_picks: list[LoraPick] = []
    if not pin and req.nsfw and not req.image:
        picks, lora_notes = await auto_loras.concept_picks(
            settings, recipe, prompt, others=tuple(p.air for p in her_picks))
        # Her LoRAs come first: skip a concept one of hers already covers.
        hers = " ".join(f"{p.name} {' '.join(p.triggers)}".lower() for p in her_picks)
        picks = [p for p in picks if not (p.query and p.query.lower() in hers)]
        auto_picks.extend(picks)
        notes.extend(lora_notes)
    if req.style_terms and not req.image:
        picks, style_notes = await auto_loras.style_picks(settings, recipe, req.style_terms)
        auto_picks.extend(picks)
        notes.extend(style_notes)
    if her_picks or auto_picks:
        for p in her_picks + auto_picks:
            if p.weight is None:
                p.liked = feedback.liked_weight(settings, p.air, recipe.model)
                if p.liked is not None:
                    notes.append(f"{p.label} at {p.liked:g} (the weight he liked)")
        kept, weights, stack_notes = plan_stack(her_picks + auto_picks)
        loras = weights
        notes.extend(stack_notes)
        for p in kept:
            if p.source != "hers":
                found[p.air] = weights[p.air]
                lora_base[p.air] = recipe.base_model
                notes.append(f"auto {p.category} LoRA {p.label} @{weights[p.air]:g}")
        # Every kept LoRA's trigger words go in (hers too: a LoRA without its
        # trigger mostly does nothing).
        low = prompt.lower()
        fresh: list[str] = []
        for p in kept:
            for t in p.triggers:
                if t.lower() not in low and t.lower() not in {f.lower() for f in fresh}:
                    fresh.append(t)
        if fresh:
            prompt = ", ".join(fresh) + ", " + prompt
            notes.append("trigger words added: " + ", ".join(fresh[:8]))
    added: list[str] = []
    if not req.image and variety.enabled(settings):
        prompt, added = variety.add_variety(settings, prompt,
                                            natural=recipe.prompt_style == "natural")
        if added:
            notes.append("variety: " + ", ".join(added))
    ck_air = recipe.model if is_air(recipe.model) else ""
    mismatches = [
        err for air in loras
        if (err := lora_family_error(ck_air, recipe.base_model, air, lora_base.get(air, ""),
                                     ecosystem=recipe.ecosystem if not ck_air else ""))
    ]
    if mismatches:
        return _refusal(
            "LoRA/checkpoint family mismatch: " + "; ".join(mismatches)
            + ". Use LoRAs of the model's family, or pin a matching model "
            "(model='pony' or model='illustrious'), or leave model empty so the "
            "model follows the LoRA.",
            recipe,
        )

    quality = (req.quality or getattr(settings, "civitai_quality", "") or "standard").lower()
    if quality not in QUALITIES:
        quality = "standard"
    aspect = normalize_aspect_ratio(req.aspect_ratio)
    width, height, steps = render_settings(recipe, quality, aspect)
    max_count = max(1, int(getattr(settings, "civitai_max_count", 4) or 1))
    quantity = max(1, min(int(req.count or 1), recipe.max_quantity, max_count))
    try:
        strength = min(1.0, max(0.05, float(req.strength)))
    except (TypeError, ValueError):
        strength = 0.7
    # Opt-in: on Civitai these drew Patreon watermarks and censor bars into
    # anime images (what a negative embedding encodes, applied positively).
    use_emb = getattr(settings, "civitai_negative_embeddings", False) is True
    extra_negative = merge_negatives(req.negative_prompt or "", ", ".join(moved))
    negative, embeddings = build_negative(recipe, nsfw=req.nsfw, extra=extra_negative,
                                          prompt=prompt,
                                          embeddings=use_emb)
    return Plan(
        recipe=recipe,
        prompt=format_prompt(recipe, prompt, nsfw=req.nsfw),
        negative=negative,
        width=width, height=height, steps=steps, quality=quality,
        loras=loras, quantity=quantity, strength=strength,
        notes=notes, lora_triggers=triggers, fallback=fallback, added=added,
        auto_loras=list(found), raw_prompt=prompt, aspect=aspect, nsfw=req.nsfw,
        extra_negative=extra_negative, embeddings=embeddings, use_embeddings=use_emb,
    )


def _auto_recipe(
    settings: Settings,
    req: GenerationRequest,
    loras: dict[str, float],
    lora_base: dict[str, str],
    notes: list[str],
) -> tuple[Recipe, Recipe | None]:
    """(recipe, the pool head to fall back to if a rotated-in one is refused)."""
    # LoRAs decide the model family (a Pony LoRA gets the Pony checkpoint).
    ecos = {ecosystem_from_air_or_base(a) for a in loras}
    fams = {base_family(b) for b in lora_base.values() if b}
    key = ""
    if len(ecos) == 1 and next(iter(ecos)) in _LORA_ECO_RECIPE:
        key = _LORA_ECO_RECIPE[next(iter(ecos))]
    elif len(fams) == 1 and next(iter(fams)) in _LORA_FAMILY_RECIPE:
        key = _LORA_FAMILY_RECIPE[next(iter(fams))]
    family = ""
    if key:
        notes.append(f"{key} (follows the LoRA family)")
        style = RECIPES[key].style
        family = RECIPES[key].family
    else:
        style, matched = detect_style_with_reason(req.prompt)
        if style == "sdxl":
            style = _default_style(settings)
            matched = ""
        key = AUTO_RECIPE.get(style, "illustrious")
        notes.append(
            f"{key} (style={style}, " + (f"matched {matched!r})" if matched else "default)")
        )
    recipe = RECIPES[key]
    head: Recipe | None = None
    override = _checkpoint_overrides(settings).get(recipe.style) or \
        _checkpoint_overrides(settings).get(style)
    if override and recipe.ecosystem == "sdxl":
        recipe = replace(recipe, model=override, key=f"{recipe.key}*", label=override)
        notes.append(f"checkpoint override {override}")
    elif recipe.pool:
        discovery.refresh_in_background(settings)
        picked, why = selection.pick(settings, recipe.pool, recipe, family=family)
        if why:
            head, recipe = recipe, picked
            notes.append(f"{picked.key} ({why})")
    log.info("civitai.auto_pick", recipe=recipe.key, model=recipe.model or recipe.ecosystem,
             loras=list(loras) or None, note=notes[-1])
    return recipe, head


def _default_style(settings: Settings) -> str:
    """Style for a prompt with no style words: the setting, or "mix" for
    anime or realistic by turns."""
    style = (getattr(settings, "civitai_default_style", "") or "anime")
    style = str(style).strip().lower()
    if style in ("mix", "mixed", "random", "any"):
        return random.choices(("anime", "realistic"), weights=(3, 2))[0]
    return style


def build_negative(recipe: Recipe, *, nsfw: bool, extra: str = "",
                   embeddings: bool = True, prompt: str = "") -> tuple[str, list[str]]:
    """(negative prompt, embedding AIRs): negative embedding trigger words,
    the model's tuned negatives, then hers. Hers adds to the defaults; it
    never replaces them (that dropped the anatomy terms)."""
    if not recipe.negative:
        return "", []
    emb = negative_embeddings(recipe) if embeddings else []
    neg = merge_negatives(", ".join(t for _, t in emb), negative_for(recipe, nsfw=nsfw, prompt=prompt),
                         extra)
    return neg, [air for air, _ in emb]


def _refusal(msg: str, recipe: Recipe | None = None) -> Plan:
    return Plan(
        recipe=recipe or RECIPES["illustrious"], prompt="", negative="", width=0, height=0,
        steps=0, quality="standard", loras={}, quantity=0, strength=0.7, error=msg,
    )


# --- ledger + saving --------------------------------------------------------


def ledger_path(settings: Settings) -> Path:
    return Path(settings.data_dir) / "logs" / "image_generations.jsonl"


_LEDGER_MAX_BYTES = 8 * 1024 * 1024
_LEDGER_KEEP_LINES = 5000


def write_ledger(settings: Settings, record: dict) -> None:
    """One line per generation (success, failure or pending): what was sent
    and what came back. Never raises."""
    try:
        path = ledger_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": round(time.time(), 3), **record}, default=str) + "\n")
        if path.stat().st_size > _LEDGER_MAX_BYTES:
            # It only ever grew, and several places read it whole. Keep the
            # recent history (all anything looks at) and drop the rest.
            from ophelia.fileio import atomic_write_text

            keep = path.read_text(encoding="utf-8").splitlines()[-_LEDGER_KEEP_LINES:]
            atomic_write_text(path, "\n".join(keep) + "\n")
            log.info("image.ledger_trimmed", kept=len(keep))
    except Exception as e:
        log.debug("image.ledger_failed", error=str(e))


def _save(content: bytes, artifacts_dir: Path, seed: Any, index: int) -> Path:
    from ophelia.providers.media import _image_ext_from_bytes

    artifacts_dir.mkdir(parents=True, exist_ok=True)
    stem = f"civitai_{int(time.time())}_{seed or 'x'}_{index}"
    out = artifacts_dir / f"{stem}{_image_ext_from_bytes(content)}"
    n = 1
    while out.exists():
        out = artifacts_dir / f"{stem}-{n}{out.suffix}"
        n += 1
    out.write_bytes(content)
    return out


async def collect_images(
    settings: Settings, client: CivitaiClient, wf: dict, artifacts_dir: Path, seed: Any
) -> tuple[list[Path], int, str]:
    """Download every finished image. (paths, total bytes, error)."""
    def urls_of(w: dict) -> list[str]:
        return [img["url"] for img in output_images(w)
                if isinstance(img.get("url"), str) and img["url"] and not img.get("blockedReason")]

    urls = urls_of(wf)
    if not urls:
        return [], 0, f"Civitai finished but returned no image URL: {failure_reason(wf)}"
    paths: list[Path] = []
    total = 0
    errors: list[str] = []
    for i in range(len(urls)):
        dl = await client.download(urls[i])
        if dl.status_code in (403, 404) and (wf.get("id") or wf.get("workflowId")):
            # Not uploaded yet, or the signed URL expired: ask again for a
            # fresh one, once, after a short wait.
            await asyncio.sleep(5)
            fresh = await client.get(wf.get("id") or wf.get("workflowId"))
            fresh_urls = urls_of(fresh) if fresh else []
            if i < len(fresh_urls):
                dl = await client.download(fresh_urls[i])
        if dl.status_code >= 400 or len(dl.content or b"") < 100:
            errors.append(f"download {i + 1} failed HTTP {dl.status_code} ({len(dl.content or b'')} bytes)")
            continue
        paths.append(_save(dl.content, artifacts_dir, seed, i))
        total += len(dl.content)
    return paths, total, "; ".join(errors)



# --- detail pass ------------------------------------------------------------

DETAIL_SCALE = 1.5
DETAIL_STRENGTH = 0.35  # redraws detail; composition and pose stay
DETAIL_STEPS = 24
DETAIL_MIN_WAIT = 45  # seconds left in the budget to bother


def wants_detail_pass(settings: Settings, recipe: Recipe, *, edit: bool) -> bool:
    mode = str(getattr(settings, "civitai_detail_pass", "realistic") or "off").strip().lower()
    if mode in ("off", "false", "0", "no") or edit:
        return False
    if recipe.ecosystem != "sdxl" or not recipe.img2img or recipe.engine == "flux2":
        return False
    return mode in ("all", "on", "true", "1") or (mode == "realistic"
                                                  and recipe.style == "realistic")


def detail_size(recipe: Recipe, width: int, height: int) -> tuple[int, int]:
    """1.5x on the recipe's grid, shrunk to fit its largest side."""
    scale = min(DETAIL_SCALE, recipe.max_side / max(width, height))
    m = recipe.size_multiple
    return (max(m, int(width * scale) // m * m), max(m, int(height * scale) // m * m))


async def detail_pass(
    settings: Settings, client: Any, plan: Plan, recipe: Recipe, seed: Any,
    paths: list[Path], artifacts_dir: Path, budget: float, mature: bool,
) -> tuple[list[Path], list[Any], str]:
    """(paths, costs, note). Each image redrawn at 1.5x; any that fail keep
    their first-pass version, so this can only make the result better."""
    width, height = detail_size(recipe, plan.width, plan.height)
    started = _now()
    out: list[Path] = []
    costs: list[Any] = []
    done = 0
    for path in paths:
        remaining = budget - (_now() - started)
        if remaining < DETAIL_MIN_WAIT:
            out.append(path)
            continue
        try:
            src = await resolve_image_url(settings, str(path))
            inp = build_input(
                recipe, prompt=plan.prompt, width=width, height=height,
                steps=DETAIL_STEPS, negative=plan.negative, loras=plan.loras or None,
                quantity=1, embeddings=plan.embeddings or None, seed=seed,
                image_url=src, strength=DETAIL_STRENGTH,
            )
            body: dict[str, Any] = {"steps": [{"$type": "imageGen", "input": inp}]}
            if mature:
                body["allowMatureContent"] = True
            r = await client.submit(body, wait=int(min(90, remaining)), mature=mature)
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
            wf = r.json()
            wf_id = wf.get("id") or wf.get("workflowId")
            polls = 0
            while not images_ready(wf):
                if status_of(wf) in TERMINAL_BAD:
                    raise RuntimeError(f"{status_of(wf)}: {failure_reason(wf)}")
                left = budget - (_now() - started)
                if left <= 0 or not wf_id:
                    raise RuntimeError("timed out")
                delay = _POLL_SCHEDULE[polls] if polls < len(_POLL_SCHEDULE) else 15
                await asyncio.sleep(min(delay, max(1.0, left)))
                polls += 1
                wf = await client.get(wf_id) or wf
            costs.append(cost_of(wf))
            got, _, err = await collect_images(settings, client, wf, artifacts_dir, seed)
            if not got:
                raise RuntimeError(err or "no image")
            out.append(got[0])
            done += 1
        except Exception as e:
            log.warning("civitai.detail_pass_failed", error=str(e)[:300])
            out.append(path)
    if not done:
        return out, costs, "detail pass failed, sent the first pass"
    note = f"detail pass at {width}x{height}"
    if done < len(paths):
        note += f" ({done} of {len(paths)})"
    log.info("civitai.detail_pass", done=done, of=len(paths), width=width, height=height)
    return out, costs, note


# --- run --------------------------------------------------------------------


def _summary(plan: Plan, record: dict, paths: list[Path], note: str = "",
             settings: Settings | None = None) -> str:
    head = "\n".join(f"Image saved to {p}" for p in paths)
    bits = [f"civitai {record.get('operation')}", f"model={plan.recipe.key} ({record.get('model')})"]
    if plan.quality != "standard":
        bits.append(f"quality={plan.quality}")
    if plan.loras:
        bits.append("loras=" + ", ".join(f"{k}:{v}" for k, v in plan.loras.items()))
    if record.get("strength") is not None:
        bits.append(f"strength={record['strength']}")
    if record.get("seed") is not None:
        bits.append(f"seed={record['seed']}")
    bits.append(plan.buzz_label)
    if plan.notes:
        bits.append("picked: " + "; ".join(plan.notes))
    try:
        fav = feedback.liked_prompts(settings, plan.recipe.key, limit=1) if settings else []
    except Exception:
        fav = []
    if fav and fav[0].get("prompt") != plan.prompt:
        bits.append(f"he loved this one on {plan.recipe.key}: {str(fav[0]['prompt'])[:220]}")
    missing = [t for t in plan.lora_triggers if t.lower() not in plan.prompt.lower()]
    if missing:
        bits.append("LoRA trigger words not in your prompt: " + ", ".join(missing[:6]))
    if note:
        bits.append(note)
    # Exactly what went to Civitai, so she can read it back instead of guessing.
    sent = [f"settings: {plan.width}x{plan.height}, {plan.steps} steps, cfg {plan.recipe.cfg}"
            + (f", sampler {record['sampler']}" if record.get("sampler") else "")
            + (f", embeddings {', '.join(plan.embeddings)}" if plan.embeddings else ""),
            f"prompt sent: {plan.prompt[:1500]}",
            f"negative sent: {plan.negative[:1500] or '(none)'}"]
    return f"{head} [" + "; ".join(bits) + "]\n" + "\n".join(sent)


@dataclass
class _Submit:
    """What a resubmission may change."""
    recipe: Recipe
    seed: int | None
    pose_url: str | None = None
    dropped: set[str] = field(default_factory=set)  # input fields Civitai refused


def _low(r: Any) -> str:
    return r.text.lower() if r.status_code == 400 else ""


def _seed_refused(st: _Submit, plan: Plan, r: Any) -> bool:
    return st.seed is not None and "seed" in _low(r)


async def _drop_seed(st: _Submit, plan: Plan, r: Any, settings: Settings, record: dict) -> bool:
    st.seed = None
    record["seed"] = None
    return True


def _extras_refused(st: _Submit, plan: Plan, r: Any) -> bool:
    low = _low(r)
    return ("embedding" in low and bool(plan.embeddings)) or (
        ("samplemethod" in low or "schedule" in low) and "sampleMethod" not in st.dropped)


async def _drop_extras(st: _Submit, plan: Plan, r: Any, settings: Settings,
                       record: dict) -> bool:
    """Civitai refused the negative embeddings or the sampler: send without."""
    low = _low(r)
    if "embedding" in low and plan.embeddings:
        plan.use_embeddings = False
        plan.retarget(st.recipe)
        plan.notes.append("negative embeddings refused, sent without")
    if "samplemethod" in low or "schedule" in low:
        st.dropped.update(("sampleMethod", "schedule"))
        plan.notes.append("sampler refused, used Civitai's default")
    record.update(negative_prompt=plan.negative or None, embeddings=plan.embeddings or None)
    log.warning("civitai.input_refused", error=r.text[:300])
    return True


def _pose_refused(st: _Submit, plan: Plan, r: Any) -> bool:
    return bool(st.pose_url) and any(w in _low(r)
                                     for w in ("controlnet", "comfy", "preprocessor"))


async def _drop_pose(st: _Submit, plan: Plan, r: Any, settings: Settings,
                     record: dict) -> bool:
    log.warning("civitai.pose_refused", error=r.text[:300])
    plan.notes.append("pose control refused by Civitai, made without it")
    st.pose_url = None
    record.pop("pose_image", None)
    return True


def _version_gone(st: _Submit, plan: Plan, r: Any) -> bool:
    return r.status_code in (400, 404) and is_air(st.recipe.model) and \
        any(h in r.text.lower() for h in _STALE_HINTS)


async def _use_latest_version(st: _Submit, plan: Plan, r: Any, settings: Settings,
                              record: dict) -> bool:
    mid = model_id(st.recipe.model)
    newer = await site.latest_version_air(settings, mid, st.recipe.base_model) if mid else ""
    if not newer or sanitize_air(newer) == st.recipe.model:
        return False
    log.warning("civitai.checkpoint_updated", old=st.recipe.model, new=newer)
    plan.notes.append(f"stored version gone, used {newer}")
    st.recipe = replace(st.recipe, model=sanitize_air(newer))
    record["model"] = st.recipe.model
    return True


def _rotated_in_refused(st: _Submit, plan: Plan, r: Any) -> bool:
    return r.status_code in (400, 404, 422) and plan.fallback is not None and \
        st.recipe is not plan.fallback and "buzz" not in r.text.lower()


async def _use_pool_head(st: _Submit, plan: Plan, r: Any, settings: Settings,
                         record: dict) -> bool:
    """A rotated-in checkpoint Civitai won't run: bench it, use the pool's head."""
    selection.bench(settings, st.recipe.model, f"HTTP {r.status_code}: {r.text[:200]}")
    plan.notes.append(f"{st.recipe.key} refused (HTTP {r.status_code}), "
                      f"used {plan.fallback.key}")
    st.recipe = plan.fallback
    plan.retarget(st.recipe)
    record.update(recipe=st.recipe.key, model=st.recipe.model, cfg=st.recipe.cfg,
                  label=st.recipe.label, base_model=st.recipe.base_model or None,
                  loras=dict(plan.loras), prompt=plan.prompt, steps=plan.steps,
                  width=plan.width, height=plan.height, est_buzz=plan.est_buzz,
                  negative_prompt=plan.negative or None,
                  embeddings=plan.embeddings or None)
    return True


# What to change when Civitai refuses a request, most specific first. Each
# rule runs at most once per image; a rule whose fix finds nothing to change
# (no newer version) lets the next one try.
_SUBMIT_RULES = (
    ("seed", _seed_refused, _drop_seed),
    ("extras", _extras_refused, _drop_extras),
    ("pose", _pose_refused, _drop_pose),
    ("version", _version_gone, _use_latest_version),
    ("fallback", _rotated_in_refused, _use_pool_head),
)


async def run_generation(
    settings: Settings, req: GenerationRequest, artifacts_dir: Path
) -> str:
    plan = await plan_generation(settings, req)
    record: dict[str, Any] = {
        "provider": "civitai",
        "recipe": plan.recipe.key,
        "model": plan.recipe.model or plan.recipe.ecosystem,
        "label": plan.recipe.label,
        "base_model": plan.recipe.base_model or None,
        "loras": dict(plan.loras),
        "prompt": plan.prompt or req.prompt,
        "nsfw": req.nsfw,
        "pick": "; ".join(plan.notes) or None,
        "variety": plan.added or None,
    }
    if plan.error:
        msg = f"Refused: {plan.error}"
        write_ledger(settings, {**record, "error": msg})
        log.warning("civitai.refused", error=plan.error)
        return msg

    image_url = None
    if req.image:
        record.update(strength=plan.strength, source_image=req.image)
        try:
            image_url = await resolve_image_url(settings, req.image)
        except Exception as e:
            msg = f"Civitai img2img source failed: {e}"
            write_ledger(settings, {**record, "error": msg})
            return msg

    pose_url = None
    if req.pose_image and not image_url and supports_pose(plan.recipe):
        try:
            pose_url = await resolve_image_url(settings, req.pose_image)
            record["pose_image"] = req.pose_image
        except Exception as e:
            plan.notes.append(f"pose reference unreadable ({e}), made without it")

    st = _Submit(recipe=plan.recipe, seed=random.randint(1, 2**32 - 1), pose_url=pose_url)

    def body_for() -> dict:
        inp = build_input(
            st.recipe, prompt=plan.prompt, width=plan.width, height=plan.height,
            steps=plan.steps, negative=plan.negative, loras=plan.loras or None,
            quantity=plan.quantity, embeddings=plan.embeddings or None,
            seed=st.seed, image_url=image_url, strength=plan.strength,
        )
        for key in st.dropped:
            inp.pop(key, None)
        if st.pose_url and supports_pose(st.recipe):
            inp = with_pose(inp, st.pose_url)
        body: dict[str, Any] = {"steps": [{"$type": "imageGen", "input": inp}]}
        if req.nsfw:
            # Mature content forces yellow Buzz, so only explicit requests ask.
            body["allowMatureContent"] = True
        return body

    inp = body_for()["steps"][0]["input"]
    record.update(
        sampler=f"{inp['sampleMethod']}/{inp['schedule']}" if "sampleMethod" in inp else None,
    )
    record.update(
        operation=inp.get("operation"), width=plan.width, height=plan.height,
        steps=plan.steps, cfg=st.recipe.cfg, quality=plan.quality, quantity=plan.quantity,
        negative_prompt=plan.negative or None, seed=st.seed, est_buzz=plan.est_buzz,
        embeddings=plan.embeddings or None,
    )
    client = CivitaiClient(settings)
    wait_total = max(30, int(getattr(settings, "civitai_wait_seconds", 180) or 180))
    started = _now()
    log.info("civitai.submit", **{k: v for k, v in record.items() if k != "prompt"},
             prompt=plan.prompt[:300])

    def fail(msg: str) -> str:
        log.warning("civitai.failed", error=msg[:300])
        write_ledger(settings, {**record, "error": msg})
        return msg

    async def submit():
        return await client.submit(body_for(), wait=min(90, wait_total), mature=req.nsfw)

    # Civitai refused the request: apply the first rule that fits (each at
    # most once) and send it again; stop when none does.
    r = await submit()
    used: set[str] = set()
    while r.status_code >= 400:
        for name, applies, fix in _SUBMIT_RULES:
            if name in used or not applies(st, plan, r):
                continue
            used.add(name)
            if await fix(st, plan, r, settings, record):
                break
        else:
            break
        r = await submit()
    recipe, seed = st.recipe, st.seed
    if r.status_code >= 400:
        return fail(f"Civitai submit failed HTTP {r.status_code}: {r.text[:300]}")

    wf = r.json()
    wf_id = wf.get("id") or wf.get("workflowId")
    record["workflow_id"] = wf_id
    status = status_of(wf)
    polls = 0
    while True:
        if status in TERMINAL_BAD:
            record["cost"] = cost_of(wf)
            return fail(f"Civitai workflow {status}: {failure_reason(wf)}")
        if images_ready(wf):
            break
        remaining = wait_total - (_now() - started)
        if remaining <= 0 or not wf_id:
            break
        delay = _POLL_SCHEDULE[polls] if polls < len(_POLL_SCHEDULE) else 30
        await asyncio.sleep(min(delay, max(1.0, remaining)))
        polls += 1
        fresh = await client.get(wf_id)
        if fresh:
            wf = fresh
            status = status_of(wf)

    if not images_ready(wf):
        if not wf_id:
            return fail(f"Civitai returned no workflow id: {str(wf)[:300]}")
        from ophelia.providers.civitai.pending import PendingStore

        record.update(deliver_to=req.deliver_to or "", artifacts_dir=str(artifacts_dir))
        PendingStore(settings).add(
            workflow_id=wf_id, record=record, deliver_to=req.deliver_to,
            artifacts_dir=str(artifacts_dir), summary=_summary(plan, record, []),
        )
        write_ledger(settings, {**record, "pending": True})
        log.info("civitai.pending", workflow_id=wf_id, waited=round(_now() - started))
        return (
            f"Pending: still rendering on Civitai after {wait_total}s (workflow {wf_id}, "
            f"{plan.buzz_label}). It'll be sent here automatically when it finishes, "
            "no need to generate it again."
        )

    paths, total, err = await collect_images(settings, client, wf, artifacts_dir, seed)
    record["cost"] = cost_of(wf)
    if not paths:
        return fail(err)
    if wants_detail_pass(settings, recipe, edit=bool(image_url)):
        left = wait_total - (_now() - started)
        paths, detail_costs, detail_note = await detail_pass(
            settings, client, plan, recipe, seed, paths, artifacts_dir,
            budget=max(left, 120.0), mature=req.nsfw)
        record["detail_pass"] = detail_note
        if detail_costs:
            record["detail_cost"] = detail_costs
        plan.notes.append(detail_note)
        total = sum(p.stat().st_size for p in paths if p.exists())
    record.update(paths=[str(p) for p in paths], path=str(paths[0]), bytes=total)
    write_ledger(settings, record)
    log.info("image.saved", provider="civitai", recipe=recipe.key, model=record["model"],
             loras=dict(plan.loras) or None, seed=seed, paths=record["paths"], bytes=total,
             est_buzz=plan.est_buzz, cost=record["cost"])
    return _summary(plan, record, paths, note=err, settings=settings)
