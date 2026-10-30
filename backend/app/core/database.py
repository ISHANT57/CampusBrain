from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from app.core.config import settings

# pool_pre_ping: a connection that Postgres (or Neon's idle timeout, or a
# compose restart) silently dropped is detected and replaced before a request
# uses it, instead of that request failing with "server closed the connection
# unexpectedly" and the user seeing a 500 for a one-off they can't reproduce.
#
# pool_size/max_overflow: one uvicorn worker runs sync endpoints on a
# threadpool of ~40, plus the ingestion worker thread and the cache warmer.
# SQLAlchemy's default pool of 5 (+10 overflow) made the 16th concurrent
# request queue for a connection; this sizes the pool to the threadpool.
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=30,
    pool_recycle=1800,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
