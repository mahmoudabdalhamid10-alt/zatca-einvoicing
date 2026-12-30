"""Database engine and session plumbing."""
from __future__ import annotations

from starlette.requests import Request

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker, Session

from .config import settings

connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(
    settings.database_url,
    connect_args=connect_args,
    pool_pre_ping=True,
    future=True,
)

if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - driver hook
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()


class Base(DeclarativeBase):
    pass


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)


def get_db(request: "Request"):
    """FastAPI dependency: exactly one session per request.

    The tenant middleware opens the session, resolves the signed-in user on it
    and puts it on ``request.state``; every route reuses that same session so
    the ORM identity map stays consistent (a detached tenant row would let two
    documents take the same ICV). Requests that never pass the middleware, such
    as the login form, get a short-lived session of their own.
    """
    session = getattr(getattr(request, "state", None), "db", None)
    if session is not None:
        yield session
        return
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
