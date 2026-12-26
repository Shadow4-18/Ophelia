"""The few GitHub REST calls her workshop needs, made with her own token."""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from typing import Any

import httpx

API = "https://api.github.com"
MAX_ARTIFACT = 200 * 1024 * 1024


class GitHubError(Exception):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class GitHub:
    def __init__(self, token: str, *, transport: Any = None) -> None:
        self._token = token
        self._transport = transport
        self._me: dict | None = None
        self.scopes: set[str] | None = None

    async def _send(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            # Redirects (logs, artifacts) go to other hosts; httpx drops the
            # Authorization header when the host changes.
            async with httpx.AsyncClient(
                base_url=API, timeout=60.0, follow_redirects=True, transport=self._transport,
                headers={"Authorization": f"Bearer {self._token}",
                         "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28"},
            ) as c:
                r = await c.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise GitHubError(f"couldn't reach GitHub ({type(e).__name__})") from e
        if r.status_code >= 400:
            try:
                body = r.json()
                msg = str(body.get("message") or "")
                errs = [str(e.get("message") or "") for e in body.get("errors") or []
                        if isinstance(e, dict)]
                msg = "; ".join(x for x in [msg, *errs] if x)
            except ValueError:
                msg = r.text[:200]
            if r.status_code == 401:
                msg = ("the token was refused (expired or mistyped). Okia needs to make a "
                       "new one and save it as OPHELIA_GITHUB_TOKEN")
            raise GitHubError(msg or f"HTTP {r.status_code}", r.status_code)
        return r

    async def me(self) -> dict:
        """The account the token belongs to (and what the token may do)."""
        if self._me is None:
            r = await self._send("GET", "/user")
            raw = r.headers.get("x-oauth-scopes")
            # Fine-grained tokens don't list scopes: None = unknown.
            self.scopes = None if raw is None else {s.strip() for s in raw.split(",") if s.strip()}
            self._me = r.json()
        return self._me

    async def create_repo(self, name: str, about: str) -> dict:
        """Always private; only set_private(False), after his OK, changes that."""
        r = await self._send("POST", "/user/repos", json={
            "name": name, "description": about[:340], "private": True,
            "has_wiki": False, "auto_init": False})
        return r.json()

    async def repo(self, full: str) -> dict:
        return (await self._send("GET", f"/repos/{full}")).json()

    async def set_private(self, full: str, private: bool) -> dict:
        return (await self._send("PATCH", f"/repos/{full}", json={"private": private})).json()

    async def enable_pages(self, full: str) -> str:
        try:
            r = await self._send("POST", f"/repos/{full}/pages",
                                 json={"source": {"branch": "main", "path": "/"}})
        except GitHubError as e:
            if e.status != 409:  # 409: already on
                raise
            r = await self._send("GET", f"/repos/{full}/pages")
        return str(r.json().get("html_url") or "")

    async def run_for(self, full: str, sha: str) -> dict | None:
        r = await self._send("GET", f"/repos/{full}/actions/runs",
                             params={"head_sha": sha, "per_page": 1})
        runs = r.json().get("workflow_runs") or []
        return runs[0] if runs else None

    async def failure(self, full: str, run_id: int) -> str:
        """Which step failed, and the part of its log that says why."""
        jobs = (await self._send("GET", f"/repos/{full}/actions/runs/{run_id}/jobs")).json()
        for job in jobs.get("jobs") or []:
            if job.get("conclusion") not in ("failure", "timed_out"):
                continue
            steps = [s["name"] for s in job.get("steps") or []
                     if s.get("conclusion") in ("failure", "timed_out")]
            try:
                log = (await self._send("GET", f"/repos/{full}/actions/jobs/{job['id']}/logs")).text
            except GitHubError as e:
                log = f"(log not available: {e})"
            return f"Failed step: {', '.join(steps) or job.get('name')}\n" + error_lines(log)
        return "It failed before any step ran (check the repo's Actions tab)."

    async def fetch_apk(self, full: str, run_id: int, dest: Path) -> Path | None:
        """Save the APK a build made to ``dest`` (None if it made none)."""
        r = await self._send("GET", f"/repos/{full}/actions/runs/{run_id}/artifacts")
        for art in r.json().get("artifacts") or []:
            if art.get("expired") or int(art.get("size_in_bytes") or 0) > MAX_ARTIFACT:
                continue
            z = await self._send("GET", f"/repos/{full}/actions/artifacts/{art['id']}/zip")
            try:
                with zipfile.ZipFile(io.BytesIO(z.content)) as zf:
                    apk = next((n for n in zf.namelist() if n.endswith(".apk")), None)
                    if apk and zf.getinfo(apk).file_size <= MAX_ARTIFACT:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(zf.read(apk))
                        return dest
            except zipfile.BadZipFile:
                continue
        return None


_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?", re.M)
_ERR = re.compile(r"^e: |\berror:|\bERROR\b|##\[error\]|FAILURE:|What went wrong|"
                  r"Unresolved reference|Exception|FAILED|^\* ", re.I)


def error_lines(log: str, limit: int = 3500) -> str:
    """The useful part of a CI log: lines that look like errors, with a
    little after each; the tail when nothing does."""
    lines = _STAMP.sub("", log or "").splitlines()
    keep: set[int] = set()
    for i, ln in enumerate(lines):
        if _ERR.search(ln):
            keep.update(range(i, min(len(lines), i + 3)))
    picked = [lines[i] for i in sorted(keep)] if keep else lines[-40:]
    picked = list(dict.fromkeys(ln[:400] for ln in picked if ln.strip()))
    text = "\n".join(picked)
    return text if len(text) <= limit else text[:limit] + "\n…"
