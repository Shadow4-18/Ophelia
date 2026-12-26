"""What must never leave the phone in a push: keys, and (when a project is
public) the people in her life."""

from __future__ import annotations

import os
import re
from typing import Any, Iterable

_NAME = re.compile(r"(?i)(key|token|secret|password|passwd|credential|cookie)")

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [(n, re.compile(p)) for n, p in [
    ("a GitHub token", r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
    ("an API key", r"\b(?:sk|xai|pk|rk)-[A-Za-z0-9_-]{20,}"),
    ("a Google key", r"\bAIza[0-9A-Za-z_-]{35}"),
    ("an AWS key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("a Telegram bot token", r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    ("a Slack token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    ("a private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]]
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b")
_NOT_PERSONAL = re.compile(r"(?i)(noreply|@example\.|@localhost|\.(png|jpg|svg|webp)$)")


def known_values(settings: Any) -> dict[str, str]:
    """{value: name} of every secret she's configured with: her settings, the
    whole .env (keys other tools use) and the environment."""
    out: dict[str, str] = {}

    def add(name: str, value: Any) -> None:
        v = str(value or "").strip().strip("'\"")
        if len(v) >= 8 and _NAME.search(name) and not v.isdigit() \
                and not v.startswith(("/", "~", "http")) and v.lower() not in ("password", "disabled"):
            out[v] = name

    for name in getattr(type(settings), "model_fields", {}) or {}:
        v = getattr(settings, name, None)
        if isinstance(v, str):
            add(name, v)
    try:
        from ophelia.setup.env_io import env_path

        for line in env_path().read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, _, v = line.partition("=")
                add(k, v)
    except (OSError, UnicodeDecodeError):
        pass
    for k, v in os.environ.items():
        add(k, v)
    return out


def find_secrets(text: str, known: dict[str, str]) -> list[str]:
    """What kinds of secrets are in ``text`` (never the secrets themselves)."""
    hits = [f"your {name}" for value, name in known.items() if value in text]
    hits += [what for what, rx in _PATTERNS if rx.search(text)]
    return list(dict.fromkeys(hits))


def find_personal(text: str, names: Iterable[str]) -> list[str]:
    """Names, ids and email addresses of real people in ``text``."""
    hits = [n for n in names
            if n and re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text, re.IGNORECASE)]
    hits += [e for e in _EMAIL.findall(text) if not _NOT_PERSONAL.search(e)]
    return list(dict.fromkeys(hits))


def clean_env() -> dict[str, str]:
    """The environment for code she's trying out: no keys in it."""
    # GIT_CONFIG_COUNT/KEY_n/VALUE_n only work as a set (and can hold logins).
    return {k: v for k, v in os.environ.items()
            if not _NAME.search(k) and not re.match(r"GIT_CONFIG_(COUNT|KEY_|VALUE_)", k)}
