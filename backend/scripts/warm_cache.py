#!/usr/bin/env python3
"""Pre-answer the seed questions so the next visitor gets a cache hit.

Run after an ingest (which invalidates every cached answer for that org):

    docker compose -f docker/docker-compose.yml --env-file .env \
        exec backend python scripts/warm_cache.py
    python scripts/warm_cache.py --org sitare
    python scripts/warm_cache.py --org sitare --question "What is the fee structure?"
    python scripts/warm_cache.py --questions-file questions.txt   # one per line

Exit code is 1 if any question failed, so this is usable from a script.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services import cache_warmer  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed the answer cache.")
    parser.add_argument("--org", action="append", dest="orgs", help="org slug (repeatable); default: all seeded orgs")
    parser.add_argument("--question", action="append", dest="questions", help="question (repeatable); default: the org's seed list")
    parser.add_argument("--questions-file", type=Path, help="file with one question per line")
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()

    questions = list(args.questions or [])
    if args.questions_file:
        questions += [q.strip() for q in args.questions_file.read_text(encoding="utf-8").splitlines() if q.strip()]

    report = cache_warmer.warm(org_slugs=args.orgs, questions=questions or None, top_k=args.top_k)
    print(json.dumps(report, indent=2))
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
