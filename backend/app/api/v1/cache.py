"""Operator view of the cache: what's in it, warm it, drop it.

Admin-only (same dependency as /search and /metrics): a public warm endpoint
would be a free way to spend the LLM quota, and invalidation is an operator
action, not a visitor's.
"""

# pyrefly: ignore [missing-import]
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field

from app.core import metrics
from app.core.dependencies import SearchPrincipal, require_search_access
from app.infrastructure import cache
from app.services import cache_warmer

router = APIRouter(prefix="/cache", tags=["cache"])


class WarmRequest(BaseModel):
    org_slugs: list[str] | None = None
    questions: list[str] | None = Field(default=None, max_length=200)
    top_k: int = Field(default=5, ge=1, le=20)


@router.get("/stats")
def cache_stats(_principal: SearchPrincipal = Depends(require_search_access)) -> dict:
    counters = metrics.snapshot()["counters"]
    hits = counters.get("cache.answer.hit", 0)
    misses = counters.get("cache.answer.miss", 0)
    return {
        **cache.stats(),
        "counters": {k: v for k, v in counters.items() if k.startswith(("cache.", "rag."))},
        "answer_hit_rate": round(hits / (hits + misses), 3) if hits + misses else None,
    }


@router.post("/warm", status_code=status.HTTP_202_ACCEPTED)
def cache_warm(
    payload: WarmRequest, _principal: SearchPrincipal = Depends(require_search_access)
) -> dict:
    # In the background: a full warm is a dozen LLM calls, far longer than a
    # request should hold a connection open for. Progress lands in the logs
    # (cache_warmed / cache_warm_done events) and in /cache/stats.
    cache_warmer.start_background_warm(
        delay_seconds=0, org_slugs=payload.org_slugs, questions=payload.questions, top_k=payload.top_k
    )
    return {"status": "started", "seeded_orgs": payload.org_slugs or list(cache_warmer.SEED_QUESTIONS)}


@router.post("/invalidate")
def cache_invalidate(principal: SearchPrincipal = Depends(require_search_access)) -> dict:
    """Orphan every cached retrieval result and answer for the caller's org.
    Scoped to the credential's org, never a request parameter, for the same
    reason /search is."""
    version = cache.bump_corpus_version(principal.org_id)
    return {"org_id": principal.org_id, "corpus_version": version}
