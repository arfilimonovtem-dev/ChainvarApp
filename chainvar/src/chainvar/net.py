"""Networking layer: one place that knows how to talk to the outside world.

WHY A DEDICATED MODULE
----------------------
Every other module (uniprot, pdb, gnomad) needs HTTP. If each one called
`requests.get` directly you would end up with three slightly different retry
policies, no shared cache and no shared rate limiting. Centralising it means:

  1. Politeness. gnomAD allows 10 requests per IP per 60 s and blocks IPs that
     exceed it. A rate limiter here protects you from getting banned while you
     iterate on code at 2 a.m.
  2. Reproducibility + speed. Every response is cached on disk, keyed by the
     exact request. Re-running the pipeline while you debug the *join* logic
     costs zero network calls and returns byte-identical inputs.
  3. Testability. Tests can swap out ONE object (the Fetcher) instead of
     monkey-patching `requests` in five places.

DESIGN NOTE: why not `requests-cache`?
It is a fine library. Writing ~40 lines ourselves keeps the dependency list
short and makes the cache transparent: it is just files you can `ls` and
`less`. When a tool is small and the behaviour matters, owning it is OK.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from chainvar import __version__

# One logger per module, named after the module. The CLI configures handlers
# and levels once; library code only *emits*. Never call logging.basicConfig()
# inside a library module — that hijacks the caller's logging setup.
log = logging.getLogger(__name__)

# Minimum seconds between two requests to the same host.
# gnomAD: 10 req / 60 s  -> 6 s; we use 6.5 s as a safety margin.
# Others are generous, but a small delay is basic API etiquette.
DEFAULT_MIN_INTERVAL = {
    "gnomad.broadinstitute.org": 6.5,
    "rest.uniprot.org": 0.2,
    "files.rcsb.org": 0.2,
}


def default_cache_dir() -> Path:
    """Follow the XDG Base Directory spec used by Linux desktops.

    ~/.cache/<app> is where Linux programs are *expected* to keep re-creatable
    data. Respecting $XDG_CACHE_HOME lets users (or HPC admins) relocate it.
    """
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "chainvar"


class Fetcher:
    """HTTP client with retries, per-host throttling and an on-disk cache.

    Parameters
    ----------
    cache_dir : where raw responses are stored. One file per unique request.
    refresh   : if True, ignore cached files and re-download (then overwrite).
                Use it when you *want* the latest gnomAD/UniProt release.
    contact   : optional e-mail put in the User-Agent. EBI/RCSB/Broad admins
                can then contact you instead of silently blocking your IP.
    """

    def __init__(self, cache_dir: Path | None = None, refresh: bool = False,
                 contact: str | None = None, timeout: float = 60.0) -> None:
        self.cache_dir = Path(cache_dir or default_cache_dir())
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.refresh = refresh
        self.timeout = timeout
        self._last_call: dict[str, float] = {}

        self.session = requests.Session()
        ua = f"chainvar/{__version__} (+research tool)"
        if contact:
            ua += f" mailto:{contact}"
        self.session.headers["User-Agent"] = ua

        # Retry policy, applied at the transport level by urllib3.
        #  - total=5 attempts, exponential backoff: 1, 2, 4, 8, 16 s
        #  - retry on 429 (rate limited) and 5xx (server hiccups), which are
        #    transient. Do NOT retry 4xx like 400/404: those mean *your request*
        #    is wrong and retrying just hammers the server.
        #  - POST is not retried by default (non-idempotent in general). Our
        #    POSTs are read-only GraphQL queries, so retrying them is safe.
        #  - respect_retry_after_header: if the server says "wait 30 s", we do.
        retry = Retry(
            total=5,
            backoff_factor=1.0,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "POST"}),
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    # ------------------------------------------------------------------ cache
    def _cache_path(self, method: str, url: str, body: Any | None) -> Path:
        """Deterministic file name for a request.

        We hash method + URL + canonical JSON body. `sort_keys=True` matters:
        {"a":1,"b":2} and {"b":2,"a":1} are the same query and must hit the
        same cache file. The host name prefix keeps the folder browsable.
        """
        key = json.dumps({"m": method, "u": url, "b": body}, sort_keys=True)
        digest = hashlib.sha256(key.encode()).hexdigest()[:24]
        host = urlparse(url).netloc.replace(":", "_")
        return self.cache_dir / host / f"{digest}.cache"

    # --------------------------------------------------------------- throttle
    def _throttle(self, url: str) -> None:
        host = urlparse(url).netloc
        min_gap = DEFAULT_MIN_INTERVAL.get(host, 0.2)
        last = self._last_call.get(host)
        if last is not None:
            wait = min_gap - (time.monotonic() - last)
            if wait > 0:
                log.debug("throttling %s for %.1fs", host, wait)
                time.sleep(wait)
        # time.monotonic(), not time.time(): monotonic never jumps backwards
        # when the system clock is adjusted (NTP, DST), so intervals are safe.
        self._last_call[host] = time.monotonic()

    # ------------------------------------------------------------------- core
    def _request(self, method: str, url: str, body: Any | None = None) -> bytes:
        path = self._cache_path(method, url, body)
        if path.exists() and not self.refresh:
            log.debug("cache hit %s", url)
            return path.read_bytes()

        self._throttle(url)
        log.info("%s %s", method, url)
        if method == "GET":
            resp = self.session.get(url, timeout=self.timeout)
        else:
            resp = self.session.post(url, json=body, timeout=self.timeout)

        # raise_for_status turns 4xx/5xx into an exception with the URL in the
        # message. Failing loudly beats writing an HTML error page to the cache
        # and parsing it as FASTA three steps later.
        resp.raise_for_status()

        # Atomic write: write to a temp file, then rename. If the process is
        # killed mid-write you never get a truncated (corrupt) cache file,
        # because rename() on the same filesystem is atomic on Linux.
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(resp.content)
        tmp.replace(path)
        return resp.content

    # -------------------------------------------------------------- public API
    def get_text(self, url: str) -> str:
        return self._request("GET", url).decode("utf-8")

    def get_json(self, url: str) -> Any:
        return json.loads(self._request("GET", url))

    def post_json(self, url: str, body: dict) -> Any:
        return json.loads(self._request("POST", url, body))

    def invalidate(self, method: str, url: str, body: Any | None = None) -> None:
        """Delete one cached response.

        Needed for GraphQL: a failed GraphQL query still returns HTTP 200 with
        an {"errors": [...]} body, so it passes raise_for_status() and gets
        cached. The caller detects the error and calls this so the next run
        retries instead of replaying the failure forever.
        """
        self._cache_path(method, url, body).unlink(missing_ok=True)
