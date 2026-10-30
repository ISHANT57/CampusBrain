"""Seed the answer cache with the questions visitors actually ask.

The first click on the welcome screen is one of a handful of suggested
questions (frontend/src/orgs.ts), and a class of students asking the chatbot
the same day asks the same dozen things. Answering those once, ahead of time,
turns the first visitor's first question from a 3-8 second retrieval +
generation into a cache hit -- and every warm answer is the real pipeline's
output, stored exactly as answer_question would have returned it, so a
warmed answer and a live one are indistinguishable.

Runs through rag_service.answer_question rather than writing to the cache
directly: it is the pipeline that decides what the answer is, and the
warmer must never be a second, slightly different one.

Invoked three ways:
  - python scripts/warm_cache.py           an operator, after an ingest
  - POST /api/v1/cache/warm                an admin, from the API
  - CACHE_WARM_ON_STARTUP=true             a few seconds after every boot

Every path is best-effort: a question that fails (quota, network) is
counted and skipped, never allowed to stop the rest or the process.
"""

import logging
import threading
import time

from sqlalchemy import text as sql_text

from app.core.database import SessionLocal
from app.models.organization import Organization
from app.services import rag_service

logger = logging.getLogger("cache_warmer")

# Keep the first entries of each list in sync with the suggestions in
# frontend/src/orgs.ts: those are the questions a first visitor clicks.
SEED_QUESTIONS: dict[str, list[str]] = {
    "sitare": [
        "How do I apply to Sitare University?",
        "What does the full scholarship cover?",
        "Walk me through the four-year curriculum",
        "What is campus life like in Lucknow?",
        "What happens after graduation?",
        "Why was Sitare University founded?",
        "What is the eligibility criteria for admission?",
        "What is the fee structure?",
        "Where is Sitare University located?",
        "What is the Sitare Foundation?",
        "Which companies hire Sitare students for internships?",
        "What programs does Sitare University offer?",
    ],
    "goqii": [
        "What does Goqii Technologies do?",
        "Summarise the documents you can see",
        "What can I ask you about?",
    ],
}

# Between questions, so a warm run never bursts the provider's per-minute
# quota that a live visitor is sharing.
_PAUSE_SECONDS = 0.5


def _has_chunks(db, org_id: int) -> bool:
    row = db.execute(
        sql_text("SELECT 1 FROM chunks WHERE org_id = :org_id LIMIT 1"), {"org_id": org_id}
    ).first()
    return row is not None


def warm(
    org_slugs: list[str] | None = None,
    questions: list[str] | None = None,
    top_k: int = 5,
    session_factory=SessionLocal,
) -> dict:
    """Answer every seed question not already cached. Returns a report:
    {"answered", "already_cached", "skipped", "failed", "orgs": {slug: ...}}.

    org_slugs defaults to every org in SEED_QUESTIONS; questions defaults to
    that org's seed list. An org with no indexed chunks is skipped outright
    -- every answer would be the refusal, and caching a dozen refusals
    against a corpus about to be loaded is worse than useless.
    """
    report: dict = {"answered": 0, "already_cached": 0, "skipped": 0, "failed": 0, "orgs": {}}
    db = session_factory()
    try:
        for slug in org_slugs or list(SEED_QUESTIONS):
            org = db.query(Organization).filter(Organization.slug == slug).first()
            if org is None:
                report["orgs"][slug] = "skipped: unknown organization"
                report["skipped"] += 1
                continue
            if not _has_chunks(db, org.id):
                report["orgs"][slug] = "skipped: no indexed documents"
                report["skipped"] += 1
                continue

            per_org = {"answered": 0, "already_cached": 0, "failed": 0}
            for question in questions or SEED_QUESTIONS.get(slug, []):
                if rag_service.cached_answer(org.id, question, top_k) is not None:
                    per_org["already_cached"] += 1
                    continue
                started = time.perf_counter()
                try:
                    rag_service.answer_question(db, org.id, question, top_k=top_k)
                except Exception as e:  # noqa: BLE001 -- one failure must not end the run
                    per_org["failed"] += 1
                    logger.warning("cache warm failed for a question", extra={"event": {
                        "event": "cache_warm_failed", "org": slug, "question": question,
                        "error": type(e).__name__,
                    }})
                    continue
                per_org["answered"] += 1
                logger.info("cache warmed", extra={"event": {
                    "event": "cache_warmed", "org": slug, "question": question,
                    "ms": round((time.perf_counter() - started) * 1000),
                }})
                time.sleep(_PAUSE_SECONDS)

            report["orgs"][slug] = per_org
            for key in per_org:
                report[key] += per_org[key]
    finally:
        db.close()
    return report


def start_background_warm(delay_seconds: float = 5.0, **kwargs) -> threading.Thread:
    """Run warm() on a daemon thread after a short delay (so boot finishes
    and /health answers first). Daemon: a shutdown must never wait on it."""

    def run() -> None:
        time.sleep(delay_seconds)
        try:
            report = warm(**kwargs)
            logger.info("cache warm finished", extra={"event": {"event": "cache_warm_done", **report}})
        except Exception:  # noqa: BLE001
            logger.exception("cache warm crashed")

    thread = threading.Thread(target=run, name="cache-warmer", daemon=True)
    thread.start()
    return thread
