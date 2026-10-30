"""Two-tier, fail-open cache: in-process memory (L1) in front of Upstash
Redis's REST API (L2).

L1 is always on. It is a bounded, TTL'd, LRU dict in this process: a hit
costs microseconds and needs no network at all. It is what makes a repeated
question answer instantly even on a deploy with no remote cache configured.

L2 is optional (UPSTASH_REDIS_REST_URL unset == off) and shared: it survives
a restart and is visible to every process -- the API, the ingestion tool
running as a separate process in the same container, a second worker. REST,
not the TCP redis-py client: Upstash's REST API is a single HTTPS POST with a
command array, which is what every other outbound call in this app already
does (raw httpx, no SDK). The same wire protocol is served locally by the
dev stack's redis-http container, so dev and prod run identical code.

What is cached, and why each is safe to cache (ADR-013: Redis is never a
source of truth; Postgres is):

  embeddings   query text -> vector. Deterministic for a (model, dim).
  retrieval    (org, query, top_k) -> fused chunk hits. Depends on the corpus,
               so the key carries the org's corpus version (below).
  answers      (org, question, top_k) -> the full answer, citations and
               grounding. Same corpus-version key, plus the prompt version
               and model id, so a prompt or model change is never served a
               stale answer.
  corpus       one monotonically increasing version per org, bumped by every
  version      write to that org's chunks/vectors. Bumping it orphans every
               retrieval/answer entry for the org at once -- no scan, no
               delete -- which is what makes caching answers safe at all.

Best-effort by design: any L2 failure (unreachable, misconfigured, timeout)
is treated as a miss, never as a request failure. A cache is a latency/cost
optimisation; a chat request must still answer correctly with the cache
down or turned off entirely.
"""

import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict

import httpx

from app.core import metrics
from app.core.config import settings

logger = logging.getLogger("cache")

# Popular questions repeat within a class day, not across a semester -- and a
# short TTL means a corpus re-index is never shadowed by a stale cached
# embedding for longer than this.
TTL_SECONDS = 6 * 60 * 60
EMBEDDING_TTL_SECONDS = TTL_SECONDS

# Long: the version key is what every retrieval/answer key hangs off. If it
# expired while its dependants were still alive they'd keep being served
# under a version that then "resets", so it outlives everything keyed on it.
_VERSION_TTL_SECONDS = 30 * 24 * 60 * 60

# How long this process trusts its own copy of an org's corpus version before
# asking L2 again. Bounds how stale a cached answer can be after ANOTHER
# process (tools/ingest.py) re-indexes: at most this many seconds. Short, and
# one tiny GET per chat request past it, which is still far cheaper than the
# retrieval + generation it saves.
_VERSION_L1_TTL_SECONDS = 10.0


class _MemoryCache:
    """Bounded LRU with per-entry expiry. Thread-safe: uvicorn runs sync
    endpoints and the retrieval arms on a threadpool."""

    def __init__(self, max_entries: int) -> None:
        self._max = max(1, max_entries)
        self._data: OrderedDict[str, tuple[float, object]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> object | None:
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            expires_at, value = item
            if expires_at <= time.monotonic():
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return value

    def set(self, key: str, value: object, ttl: float) -> None:
        with self._lock:
            self._data[key] = (time.monotonic() + ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


_l1 = _MemoryCache(settings.cache_memory_max_entries)

# One client for the process: keep-alive to the REST store instead of a fresh
# TCP (+TLS, in prod) handshake per command. A slow cache must never make
# chat slower than no cache at all -- 2s is generous for a same-region REST
# round trip and still far cheaper than falling through to a real
# embedding or generation call.
_http = httpx.Client(timeout=2.0, limits=httpx.Limits(max_keepalive_connections=10, max_connections=20))


def _post(url: str, **kwargs) -> httpx.Response:
    # The one seam tests replace to fake the remote store.
    return _http.post(url, **kwargs)


def remote_enabled() -> bool:
    return bool(settings.upstash_redis_rest_url)


def _command(*args) -> object | None:
    if not remote_enabled():
        return None
    try:
        response = _post(
            settings.upstash_redis_rest_url,
            headers={"Authorization": f"Bearer {settings.upstash_redis_rest_token}"},
            json=list(args),
        )
        response.raise_for_status()
        return response.json().get("result")
    except Exception as e:
        logger.warning("cache request failed, treating as a miss", extra={"event": {
            "event": "cache_error", "command": args[0] if args else None, "error": type(e).__name__,
        }})
        return None


def _digest(*parts: object) -> str:
    # Hash rather than the raw text: keeps keys a fixed short length, and the
    # remote store's dashboard/logs don't need to hold user questions verbatim.
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode()).hexdigest()


def _key(namespace: str, text: str) -> str:
    return f"emb:{namespace}:{_digest(text)}"


# ---- generic tiered get/set -------------------------------------------------

def get_json(key: str, *, l1_ttl: float | None = None) -> object | None:
    """L1, then L2. A remote hit is promoted into L1 (for l1_ttl seconds, or
    the remaining remote TTL when None -- one extra round trip, so callers
    that know their TTL pass it) so the next lookup never leaves the
    process."""
    value = _l1.get(key)
    if value is not None:
        return value
    raw = _command("GET", key)
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if value is None:
        return None
    ttl = l1_ttl
    if ttl is None:
        remaining = _command("TTL", key)
        ttl = float(remaining) if isinstance(remaining, (int, float)) and remaining > 0 else 60.0
    _l1.set(key, value, ttl)
    return value


def set_json(key: str, value: object, ttl: int, *, l1_ttl: float | None = None) -> None:
    _l1.set(key, value, l1_ttl if l1_ttl is not None else ttl)
    _command("SET", key, json.dumps(value), "EX", int(ttl))


def delete(key: str) -> None:
    _l1.delete(key)
    _command("DEL", key)


def clear_memory() -> None:
    """Drop L1 only. For tests, and for an operator who wants this process to
    re-read L2 (e.g. after flushing it)."""
    _l1.clear()


def stats() -> dict:
    return {"memory_entries": len(_l1), "memory_max_entries": _l1._max, "remote": remote_enabled()}


# ---- corpus version: the invalidation handle --------------------------------

def _version_key(org_id: int) -> str:
    return f"corpus:{org_id}:version"


def corpus_version(org_id: int) -> str:
    """Current version token for an org's corpus. "0" until the first bump."""
    value = get_json(_version_key(org_id), l1_ttl=_VERSION_L1_TTL_SECONDS)
    return str(value) if value is not None else "0"


def bump_corpus_version(org_id: int) -> str:
    """Call after ANY write to an org's chunks or vectors. Every retrieval and
    answer entry keyed on the old version is orphaned at once; they age out
    on their own TTLs. Wall-clock based so independent processes (the API
    and tools/ingest.py) can never bump to the same value."""
    version = str(time.time_ns())
    set_json(_version_key(org_id), version, _VERSION_TTL_SECONDS, l1_ttl=_VERSION_L1_TTL_SECONDS)
    metrics.incr("cache.corpus_version.bump")
    return version


# ---- embeddings -------------------------------------------------------------

def get_embedding(namespace: str, text: str) -> list[float] | None:
    vector = get_json(_key(namespace, text), l1_ttl=EMBEDDING_TTL_SECONDS)
    if vector is None:
        metrics.incr("cache.embedding.miss")
        return None
    metrics.incr("cache.embedding.hit")
    return vector


def set_embedding(namespace: str, text: str, vector: list[float]) -> None:
    set_json(_key(namespace, text), vector, EMBEDDING_TTL_SECONDS)


# ---- retrieval results ------------------------------------------------------

def _retrieval_key(org_id: int, query: str, top_k: int, version: str) -> str:
    return f"ret:{org_id}:{version}:{top_k}:{_digest(query)}"


def get_retrieval(org_id: int, query: str, top_k: int, version: str) -> list[dict] | None:
    if not settings.response_cache_enabled:
        return None
    hits = get_json(_retrieval_key(org_id, query, top_k, version), l1_ttl=settings.cache_retrieval_ttl_seconds)
    if hits is None:
        metrics.incr("cache.retrieval.miss")
        return None
    metrics.incr("cache.retrieval.hit")
    return hits


def set_retrieval(org_id: int, query: str, top_k: int, version: str, hits: list[dict]) -> None:
    if not settings.response_cache_enabled:
        return
    set_json(_retrieval_key(org_id, query, top_k, version), hits, settings.cache_retrieval_ttl_seconds)


# ---- full answers -----------------------------------------------------------

def _answer_key(org_id: int, question: str, top_k: int, version: str, prompt_version: str, model: str) -> str:
    return f"ans:{org_id}:{version}:{top_k}:{_digest(prompt_version, model, question)}"


def get_answer(
    org_id: int, question: str, top_k: int, version: str, prompt_version: str, model: str
) -> dict | None:
    if not settings.response_cache_enabled:
        return None
    payload = get_json(
        _answer_key(org_id, question, top_k, version, prompt_version, model),
        l1_ttl=settings.cache_answer_ttl_seconds,
    )
    if payload is None:
        metrics.incr("cache.answer.miss")
        return None
    metrics.incr("cache.answer.hit")
    return payload


def set_answer(
    org_id: int, question: str, top_k: int, version: str, prompt_version: str, model: str, payload: dict
) -> None:
    if not settings.response_cache_enabled:
        return
    set_json(
        _answer_key(org_id, question, top_k, version, prompt_version, model),
        payload,
        settings.cache_answer_ttl_seconds,
    )
