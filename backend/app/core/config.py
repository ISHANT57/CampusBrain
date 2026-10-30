from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Discrete fields — used for self-hosted Postgres (dev, or the VPS path)
    # where there's no single connection string to hand around. Optional
    # (not required) because a Neon-style deploy sets DATABASE_URL instead
    # and never touches these; see database_url below for how the two combine.
    postgres_user: str = ""
    postgres_password: str = ""
    postgres_db: str = ""
    # Container-to-container traffic always uses Postgres's own port (5432),
    # not POSTGRES_PORT (that only maps the port for connections from the host).
    postgres_host: str = "postgres"
    postgres_internal_port: int = 5432

    # Set by Neon (or any managed Postgres that hands out one connection
    # string) — takes priority over the discrete fields above when present.
    # Needs an explicit alias: the property below is already named
    # `database_url`, so without this, pydantic-settings would map this field
    # to env var DATABASE_URL_RAW (its own uppercased name), not the
    # DATABASE_URL every managed Postgres provider actually sets.
    database_url_raw: str | None = Field(default=None, alias="DATABASE_URL")

    jwt_secret_key: str
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60

    # Machine-to-machine credential for read-only retrieval (/search only).
    #
    # Why this exists separately from JWT auth: the only credential this API
    # had was a human admin's email+password exchanged for a 60-minute token.
    # A service calling /search would have to store that password, re-login
    # hourly against a 5/min rate limiter, and would incidentally hold
    # document-UPLOAD rights it has no use for. Those are three different
    # problems, and all three come from using a human credential for a machine.
    #
    # Unset by default, which means the feature is OFF and existing deploys are
    # completely unaffected. Generate with: python -c "import secrets;
    # print(secrets.token_urlsafe(32))"
    service_api_key: str = ""
    # Which organization a service key resolves to. Single-institution deploys
    # keep the default; this is the seam where a real key->org mapping goes if
    # more than one ever needs machine access.
    service_api_key_org_id: int = 1

    # Object storage — any S3-compatible endpoint. Production uses Supabase
    # Storage's S3 API; the dev compose stack runs a local MinIO container so
    # nothing external is needed to boot. storage_endpoint is a full URL
    # (Supabase's includes a path, e.g. .../storage/v1/s3), not just a
    # host:port — that's *why* this uses boto3 rather than the `minio`
    # package, whose endpoint parameter only accepts a bare hostname.
    storage_endpoint: str
    storage_region: str
    storage_access_key: str
    storage_secret_key: str
    storage_bucket_name: str = "documents"

    # Embedding provider. embedding_dim is authoritative for the Qdrant
    # collection size (vector_store reads it via the provider, not this field
    # directly) — change it together with embedding_model, never alone, or
    # vector_store's dimension-mismatch check will recreate every collection
    # for no reason.
    gemini_api_key: str = ""
    embedding_model: str = "gemini-embedding-001"
    embedding_dim: int = 768
    # Answer generation, same key. Deliberately NOT reusing llm_model below:
    # that one holds an OpenRouter model id ("openai/gpt-oss-20b:free") in
    # every existing deploy's environment, and reusing the name would have
    # meant every one of them sending an OpenRouter id to Gemini until someone
    # remembered to change it. A separate var makes the switch a code deploy
    # with nothing to update by hand.
    gemini_llm_model: str = "gemini-3.5-flash-lite"

    # Discrete host/port — self-hosted Qdrant (dev, or the VPS path), no auth.
    qdrant_host: str = "qdrant"
    qdrant_internal_port: int = 6333
    # Set for Qdrant Cloud — a full URL (e.g.
    # https://xxxx.aws.cloud.qdrant.io), takes priority over qdrant_host/
    # qdrant_internal_port above when present. qdrant_api_key is required
    # alongside it; Qdrant Cloud rejects unauthenticated requests.
    qdrant_url: str | None = None
    qdrant_api_key: str = ""

    # Only read when get_llm_provider() returns OpenRouterProvider, which it
    # no longer does by default — its free tier caps at 50 requests per DAY.
    openrouter_api_key: str = ""
    llm_model: str = "openai/gpt-oss-20b:free"

    # Shared (L2) cache -- Upstash Redis's REST API in production, or the dev
    # stack's redis-http container speaking the same protocol. Unset (the
    # default) means no shared cache: cache.py treats a missing URL as an
    # always-miss, never an error, and the in-process L1 cache still works.
    upstash_redis_rest_url: str = ""
    upstash_redis_rest_token: str = ""

    # Response caching (cache.py). On by default: a repeated first-turn
    # question is answered from cache -- no embedding call, no Qdrant, no
    # Postgres full-text query, no reranker, no LLM. Entries are keyed on the
    # org's corpus version, so any re-index orphans them immediately; the TTLs
    # below only bound how long an untouched entry lives. False turns the
    # retrieval and answer caches off together (the embedding cache stays).
    response_cache_enabled: bool = True
    cache_answer_ttl_seconds: int = 24 * 60 * 60
    cache_retrieval_ttl_seconds: int = 60 * 60
    # In-process L1 size. Entries are small (an answer with citations is a
    # few KB) so 4096 is a few MB at most, well inside a 512 MB box.
    cache_memory_max_entries: int = 4096
    # Pre-answer the seeded questions (services/cache_warmer.py) in a
    # background thread a few seconds after boot, so a first visitor's first
    # click is a cache hit. Off by default: it spends LLM quota on every boot,
    # which a free-tier deploy that restarts often may not want.
    cache_warm_on_startup: bool = False

    # Reranking. Optional — unset means retrieval behaves exactly as before,
    # ordering purely by Reciprocal Rank Fusion.
    #
    # Worth having because the two retrieval arms rank on different, and
    # individually weak, evidence: embedding similarity across this corpus is
    # flat (every chunk scores 0.62-0.68 against a typical question, so the
    # ordering barely discriminates), and ts_rank has no IDF at all. A
    # cross-encoder reads the question and the chunk together and can tell
    # "lists three students at KlearNow" from "mentions KlearNow in a list of
    # 30 partners" — which neither arm can.
    #
    # v3 over v2-base-multilingual on measurement, not preference: ~0.4s vs
    # 1.4-6.2s, and it scores irrelevant chunks NEGATIVE (-0.12) rather than
    # merely lower (0.06), which makes the numbers interpretable.
    # Key: https://jina.ai/reranker (free tier).
    jina_api_key: str = ""
    rerank_model: str = "jina-reranker-v3"

    # Comma-separated list, e.g. "https://your-app.vercel.app,http://localhost:5173".
    # "*" (the default) is fine for local dev only — a split-origin deploy
    # (Vercel frontend, Render backend) needs the real Vercel origin here, or
    # every browser request the frontend makes gets blocked by CORS.
    cors_allowed_origins: str = "*"

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def database_url(self) -> str:
        if self.database_url_raw:
            return self.database_url_raw
        return (
            f"postgresql+psycopg2://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_internal_port}/{self.postgres_db}"
        )


settings = Settings()
