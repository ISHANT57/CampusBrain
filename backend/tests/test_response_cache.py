"""Answer and retrieval caching (infrastructure/cache.py, used by rag_service
and retrieval_service).

hybrid_search and get_llm_provider are monkeypatched -- no DB, no Qdrant, no
Gemini key. The property under test: a repeated first-turn question is served
from cache with NO second retrieval or generation, and every event that
should invalidate that (a corpus change, a follow-up with history, the
feature flag) actually does. The replayed answer must be byte-identical to
the live one -- a cache that returns something subtly different is worse
than no cache.
"""

import time

import pytest

from app.infrastructure import cache
from app.infrastructure.llm.base import GenerationResult, StreamChunk
from app.services import rag_service, retrieval_service

HITS = [
    {"chunk_id": 1, "document_id": 10, "page_number": 1, "text": "Fees are 50000.", "semantic_score": 0.9},
    {"chunk_id": 2, "document_id": 11, "page_number": 3, "text": "Other info.", "semantic_score": 0.8},
]


class _CountingProvider:
    def __init__(self, text: str = "Fees are 50000 [1]."):
        self.text = text
        self.calls = 0

    def generate(self, _prompt):
        self.calls += 1
        return GenerationResult(text=self.text, usage=None)

    def generate_stream(self, _prompt):
        self.calls += 1
        yield StreamChunk(text=self.text[:5])
        yield StreamChunk(text=self.text[5:])


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(rag_service.eval_service, "record_trace", lambda **kw: None)
    monkeypatch.setattr(rag_service.usage_service, "record", lambda **kw: None)
    monkeypatch.setattr(rag_service, "sanitize_context", lambda t: t)
    monkeypatch.setattr(cache.settings, "response_cache_enabled", True)
    monkeypatch.setattr(cache.settings, "upstash_redis_rest_url", "")  # L1 only: no remote store in tests


@pytest.fixture
def pipeline(monkeypatch):
    """A counting fake of everything below rag_service: how many times
    retrieval ran, how many times the model ran."""
    retrievals: list[str] = []
    provider = _CountingProvider()
    monkeypatch.setattr(rag_service, "hybrid_search", lambda db, org_id, q, k: retrievals.append(q) or HITS)
    monkeypatch.setattr(rag_service, "get_llm_provider", lambda: provider)
    return retrievals, provider


def test_repeated_question_skips_retrieval_and_generation(pipeline):
    retrievals, provider = pipeline
    first = rag_service.answer_question(None, 1, "What are the fees?")
    # Case and whitespace differences are the same question.
    second = rag_service.answer_question(None, 1, "  what are   the fees?")
    assert second == first
    assert provider.calls == 1
    assert retrievals == ["What are the fees?"]
    assert first["citations"][0]["document_id"] == 10


def test_cached_answer_is_scoped_to_the_organization(pipeline):
    _, provider = pipeline
    rag_service.answer_question(None, 1, "What are the fees?")
    rag_service.answer_question(None, 2, "What are the fees?")
    assert provider.calls == 2


def test_follow_ups_with_history_are_never_cached(pipeline):
    """"What about semester 5?" means something different under every
    conversation that precedes it."""
    _, provider = pipeline
    history = [{"role": "user", "content": "tell me about fees"}, {"role": "assistant", "content": "ok"}]
    rag_service.answer_question(None, 1, "what about semester 5?", history=history)
    rag_service.answer_question(None, 1, "what about semester 5?", history=history)
    assert provider.calls == 2
    assert rag_service.cached_answer(1, "what about semester 5?", history=history) is None


def test_corpus_change_invalidates_every_cached_answer(pipeline):
    """A re-index (upsert_chunks / delete_points) bumps the org's corpus
    version; nothing answered against the old corpus may be served after."""
    _, provider = pipeline
    rag_service.answer_question(None, 1, "What are the fees?")
    cache.bump_corpus_version(1)
    rag_service.answer_question(None, 1, "What are the fees?")
    assert provider.calls == 2


def test_other_organizations_are_untouched_by_a_bump(pipeline):
    _, provider = pipeline
    rag_service.answer_question(None, 1, "What are the fees?")
    cache.bump_corpus_version(2)
    rag_service.answer_question(None, 1, "What are the fees?")
    assert provider.calls == 1


def test_stream_replays_the_cached_answer_under_the_same_contract(pipeline):
    """A client reading only "done" gets exactly what the live stream
    produced; the "retrieved" lead event is replayed too, so the sources
    panel fills the same way."""
    _, provider = pipeline
    live = list(rag_service.stream_answer(None, 1, "What are the fees?"))
    replay = list(rag_service.stream_answer(None, 1, "What are the fees?"))
    assert provider.calls == 1

    assert [e["type"] for e in replay] == ["retrieved", "delta", "done"]
    assert replay[0] == live[0]
    assert replay[-1] == live[-1]
    assert replay[1]["text"] == live[-1]["answer"]


def test_blocking_and_streaming_paths_share_one_cache(pipeline):
    _, provider = pipeline
    blocking = rag_service.answer_question(None, 1, "What are the fees?")
    done = list(rag_service.stream_answer(None, 1, "What are the fees?"))[-1]
    assert provider.calls == 1
    assert done["answer"] == blocking["answer"]
    assert done["citations"] == blocking["citations"]
    assert done["grounding"] == blocking["grounding"]


def test_a_partial_stream_is_not_cached(monkeypatch):
    """Only a complete answer is replayable. A client that disconnects
    mid-stream leaves a partial one, and the next visitor must get a fresh
    generation, not the truncated text."""
    provider = _CountingProvider()
    monkeypatch.setattr(rag_service, "hybrid_search", lambda db, org_id, q, k: HITS)
    monkeypatch.setattr(rag_service, "get_llm_provider", lambda: provider)

    gen = rag_service.stream_answer(None, 1, "What are the fees?")
    next(gen)  # retrieved
    next(gen)  # first delta
    gen.close()  # client gone

    assert rag_service.cached_answer(1, "What are the fees?") is None
    list(rag_service.stream_answer(None, 1, "What are the fees?"))
    assert provider.calls == 2


def test_refusals_are_cached_too(monkeypatch):
    """Nothing cleared the relevance floor -- that is a result of retrieval
    and will not change until the corpus does, so it is cached like any other."""
    retrievals: list[str] = []
    monkeypatch.setattr(rag_service, "hybrid_search", lambda db, org_id, q, k: retrievals.append(q) or [])
    monkeypatch.setattr(rag_service, "get_llm_provider", lambda: pytest.fail("must not generate"))

    first = rag_service.answer_question(None, 1, "Who won the 1998 world cup?")
    second = rag_service.answer_question(None, 1, "Who won the 1998 world cup?")
    assert first == second
    assert first["grounding"]["refused"] is True
    assert len(retrievals) == 1


def test_feature_flag_turns_both_caches_off(pipeline, monkeypatch):
    monkeypatch.setattr(cache.settings, "response_cache_enabled", False)
    _, provider = pipeline
    rag_service.answer_question(None, 1, "What are the fees?")
    rag_service.answer_question(None, 1, "What are the fees?")
    assert provider.calls == 2


def test_hybrid_search_is_cached_per_query_and_corpus_version(monkeypatch):
    """A repeated query skips both retrieval arms and the reranker together."""
    arms: list[str] = []
    semantic = [{**h, "score": h["semantic_score"]} for h in HITS]  # raw arm output carries "score"
    monkeypatch.setattr(
        retrieval_service, "semantic_search", lambda org_id, q, k: arms.append("semantic") or semantic
    )
    monkeypatch.setattr(
        retrieval_service, "keyword_search", lambda db, org_id, q, k: arms.append("keyword") or []
    )
    monkeypatch.setattr(retrieval_service, "rerank", lambda q, texts: None)

    first = retrieval_service.hybrid_search(None, 1, "fees", 5)
    second = retrieval_service.hybrid_search(None, 1, "fees", 5)
    assert first == second
    assert sorted(arms) == ["keyword", "semantic"]

    cache.bump_corpus_version(1)
    retrieval_service.hybrid_search(None, 1, "fees", 5)
    assert len(arms) == 4


def test_memory_cache_is_bounded_and_expires(monkeypatch):
    store = cache._MemoryCache(max_entries=2)
    store.set("a", 1, ttl=100)
    store.set("b", 2, ttl=100)
    store.set("c", 3, ttl=100)
    assert store.get("a") is None  # least recently used was evicted
    assert store.get("b") == 2 and store.get("c") == 3

    now = time.monotonic()
    monkeypatch.setattr(cache.time, "monotonic", lambda: now + 200)
    assert store.get("b") is None  # expired


def test_corpus_version_defaults_to_zero_and_moves_on_bump():
    assert cache.corpus_version(42) == "0"
    bumped = cache.bump_corpus_version(42)
    assert bumped != "0"
    assert cache.corpus_version(42) == bumped
