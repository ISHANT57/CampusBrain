# CampusBrain AI

Multi-tenant RAG platform that lets institutions upload documents and get natural-language, **cited** answers over them. First customer: Sitare University. Domain-agnostic by design.

Planning docs: [PRD](prd.md) · [Architecture](Articheture.md) · [Roadmap](Roadmap.md) · [Development Strategy](DEVELOPMENT_STRATEGY.md)

## Status

Working MVP. Upload a document → it is extracted (with OCR for scans), chunked, embedded and indexed in the background → ask questions in the browser and get answers that cite the exact document and page.

**Built:** multi-format ingestion (PDF/DOCX/PPTX/XLSX/CSV/MD/TXT/images), durable background processing, Gemini embeddings, per-organization Qdrant collections, hybrid retrieval (semantic + BM25 fused with RRF, optional cross-encoder rerank), citation-enforced streaming answers with a no-evidence refusal, a two-tier response cache with seeded warm-up, JWT auth with role-based access, per-user rate limiting, and a React UI.

**Not built yet:** admin/analytics panels, malware scanning, a labelled evaluation harness.

## Running it

Requires Docker. Everything runs from one Compose file — Postgres, Qdrant, MinIO (local S3), Redis (+ a REST proxy), the API and the Vite dev server.

```bash
cp .env.example .env          # then set GEMINI_API_KEY (see below)
docker compose -f docker/docker-compose.yml --env-file .env up -d --build
```

Then open **http://localhost:5173**.

| Service | URL | Notes |
| --- | --- | --- |
| Frontend | http://localhost:5173 | the app |
| API docs | http://localhost:8000/docs | interactive Swagger UI |
| Readiness | http://localhost:8000/health/ready | 200 once Postgres + Qdrant answer |
| MinIO console | http://localhost:9001 | browse uploaded files (user/password from `STORAGE_*`) |
| Qdrant | http://localhost:6333/dashboard | inspect vectors |

**Required config:** `GEMINI_API_KEY` in `.env` — free at https://aistudio.google.com/apikey. It powers both embeddings and answer generation; without it every question fails. Everything else in `.env.example` has working dev defaults (local MinIO, local cache). Migrations run automatically when the backend container starts.

### First run

The migrations seed one organization (`sitare`, id 1), and the frontend knows the `sitare` and `goqii` slugs. There are no documents until you load some — the sample corpus is one command:

```bash
docker compose -f docker/docker-compose.yml --env-file .env exec backend python /tools/ingest.py /resources
```

Then ask a question at http://localhost:5173/sitare. The first answer to each question takes a few seconds (retrieval + generation); the same question again is served from cache in milliseconds.

There are no users until you make one. Register at `/register` — public self-registration always creates a **Student** (Students can ask questions but not upload). To create a Faculty/Admin account:

```bash
docker compose -f docker/docker-compose.yml --env-file .env exec backend python scripts/create_admin.py --email admin@yourcollege.edu
```

### Caching and warm-up

Three things are cached (`backend/app/infrastructure/cache.py`), each in an in-process LRU (L1) in front of a shared Redis-over-REST store (L2 — the compose stack's `redis-http`, or Upstash in production):

| What | Key | Invalidated by |
| --- | --- | --- |
| Query embeddings | model + dim + text | TTL (6h) |
| Retrieval results | org + query + top_k + corpus version | any ingest/delete for that org, else TTL (1h) |
| Full answers (text, citations, grounding) | org + question + top_k + corpus version + prompt version + model | any ingest/delete for that org, a prompt/model change, else TTL (24h) |

Only first-turn questions are cached; follow-ups carry conversation history and always run the full pipeline. Every ingest bumps the org's *corpus version*, which orphans every cached result for it at once.

To seed the cache with the questions visitors click first (`backend/app/services/cache_warmer.py`):

```bash
# after an ingest, or any time
docker compose -f docker/docker-compose.yml --env-file .env exec backend python scripts/warm_cache.py
# or set CACHE_WARM_ON_STARTUP=true in .env (the dev default) to do it on every boot
# or, as an admin: POST /api/v1/cache/warm   — and GET /api/v1/cache/stats for hit rates
```

### Running on GitHub Codespaces

Same command, with two Codespaces-specific gotchas:

1. Containers do **not** restart automatically when a Codespace resumes — re-run the `up -d` command above.
2. Forwarded ports revert to **private** on restart, which makes them return 404 in the browser. Set ports 5173 and 8000 to *Public* in the **Ports** tab (or `gh codespace ports visibility 5173:public 8000:public -c <codespace-name>`).

## Tests

```bash
docker compose -f docker/docker-compose.yml --env-file .env exec backend python -m pytest tests/ -v
```

`backend/tests/test_security.py` covers the security regressions found during development (privilege escalation, path traversal, 401-vs-403, and cross-user chat access), plus RBAC and file-type validation. `test_response_cache.py` proves a repeated question never re-runs retrieval or the model, and that an ingest invalidates it. Each test names the failure it prevents.

## Structure

```
backend/    FastAPI app — api/ services/ repositories/ models/ infrastructure/ workers/
frontend/   React + TypeScript (Vite)
docker/     Compose file and service config
resources/  Sample corpus used for testing retrieval
tools/      ingest.py — bulk-load a folder of documents
```

Database migrations are Alembic (`backend/alembic/`) and run on every backend start. To run them by hand:

```bash
docker compose -f docker/docker-compose.yml --env-file .env exec backend alembic upgrade head
```
