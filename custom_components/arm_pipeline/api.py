"""Read-only client for the pipeline app's /api/ha summary.

Security notes - this integration only ever READS:
* one request type: GET <url>/api/ha with the app's read-only token; no other URL, method or body is ever sent
* the app never receives anything from Home Assistant and has no way to call it
* redirects are not followed, responses over MAX_BYTES are refused, and every value is checked and clipped
  before it reaches an entity (see clean())
"""
from __future__ import annotations

import ipaddress
import json
import math
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .const import MAX_BYTES, TIMEOUT


class PipelineError(Exception):
    """Can't reach the app or it sent something unusable."""


class PipelineAuthError(PipelineError):
    """The token was refused."""


def normalise_url(url: str) -> str:
    """http(s)://host[:port] on the local network only, nothing else (no path, query, user info)."""
    u = urlsplit((url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError("bad_url")
    if u.path not in ("", "/"):
        raise ValueError("bad_url")
    try:
        ip = ipaddress.ip_address(u.hostname)
        if not (ip.is_private or ip.is_loopback):
            raise ValueError("not_local")
    except ValueError as e:
        if str(e) == "not_local":
            raise
        # a hostname: allowed only for local names (ripper, ripper.lan, ripper.local, ...)
        if "." in u.hostname and not u.hostname.endswith((".lan", ".local", ".home", ".internal", ".home.arpa")):
            raise ValueError("not_local") from None
    port = f":{u.port}" if u.port else ""
    return f"{u.scheme}://{u.hostname}{port}"


def _txt(v: Any, n: int = 120) -> str | None:
    if v is None:
        return None
    s = "".join(ch for ch in str(v) if ch.isprintable())
    return s[:n]


def _num(v: Any, lo: float = -1e12, hi: float = 1e12) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
    if not math.isfinite(v):
        return None
    return float(min(max(v, lo), hi))


def _int(v: Any, lo: int = 0, hi: int = 1_000_000) -> int | None:
    n = _num(v, lo, hi)
    return None if n is None else int(n)


def clean(raw: Any) -> dict[str, Any]:
    """Keep only the fields we know, with the types we expect."""
    if not isinstance(raw, dict):
        raise PipelineError("unexpected reply")
    d = lambda k: raw.get(k) if isinstance(raw.get(k), dict) else {}
    drives = []
    for x in (raw.get("drives") or [])[:8] if isinstance(raw.get("drives"), list) else []:
        if not isinstance(x, dict):
            continue
        name = _txt(x.get("name"), 12) or ""
        if not name.isalnum() or any(y["name"] == name for y in drives):
            continue
        drives.append({
            "name": name, "model": _txt(x.get("model"), 40), "state": _txt(x.get("state"), 30),
            "responding": x.get("responding") is True, "tray": _txt(x.get("tray"), 20),
            "title": _txt(x.get("title"), 120), "type": _txt(x.get("type"), 20), "job_id": _int(x.get("job_id")),
            "progress": _num(x.get("progress"), 0, 100), "step": _txt(x.get("step"), 80), "health": _txt(x.get("health"), 20),
        })
    enc, stg, disk = d("encoding"), d("stages"), d("disk")
    dsk = lambda k: {"free_gb": _num((disk.get(k) or {}).get("free_gb") if isinstance(disk.get(k), dict) else None, 0),
                     "used_pct": _num((disk.get(k) or {}).get("used_pct") if isinstance(disk.get(k), dict) else None, 0, 100)}
    needs = raw.get("needs_you_list") if isinstance(raw.get("needs_you_list"), list) else []
    return {
        "version": _txt(raw.get("version"), 20),
        "drives": drives,
        "ripping": _int(raw.get("ripping"), 0, 8) or 0,
        "matching": raw.get("matching") is True,
        "encoding": {"active": _int(enc.get("active"), 0, 32) or 0, "file": _txt(enc.get("file"), 150),
                     "progress": _num(enc.get("progress"), 0, 100), "fps": _num(enc.get("fps"), 0, 10000),
                     "queue": _int(enc.get("queue")) or 0, "errors": _int(enc.get("errors")) or 0,
                     "eta_seconds": _int(enc.get("eta_seconds"), 0, 10**8), "finish": _num(enc.get("finish"), 0, 4e9)},
        "stages": {k: _int(stg.get(k)) or 0 for k in ("tv_to_match", "unmatched", "tv_to_encode", "movies_to_encode", "unidentified")},
        "extras_review": _int(raw.get("extras_review")) or 0,
        "redo_open": _int(raw.get("redo_open")) or 0,
        "needs_you": _int(raw.get("needs_you")) or 0,
        "needs_you_list": [t for t in (_txt(x, 200) for x in needs[:10]) if t],
        "two_parters": _int(raw.get("two_parters")) or 0,
        "disk": {"scratch": dsk("scratch"), "nas": dsk("nas")},
        "cpu_temp": _num(raw.get("cpu_temp"), -50, 150),
    }


class PipelineClient:
    def __init__(self, session: aiohttp.ClientSession, url: str, token: str, verify_ssl: bool = True) -> None:
        self._session = session
        self._url = normalise_url(url) + "/api/ha"
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        self._ssl = verify_ssl

    async def fetch(self) -> dict[str, Any]:
        try:
            async with self._session.get(self._url, headers=self._headers, allow_redirects=False, ssl=self._ssl,
                                         timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as r:
                if r.status == 401:
                    raise PipelineAuthError("token refused")
                if r.status != 200:
                    raise PipelineError(f"HTTP {r.status}")
                if (r.content_length or 0) > MAX_BYTES:
                    raise PipelineError("reply too large")
                body = await r.content.read(MAX_BYTES + 1)
                if len(body) > MAX_BYTES:
                    raise PipelineError("reply too large")
        except (aiohttp.ClientError, TimeoutError) as e:
            raise PipelineError(type(e).__name__) from None
        try:
            return clean(json.loads(body.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise PipelineError("reply isn't JSON") from None
