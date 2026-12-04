"""FastAPI dependencies shared by the JSON API and the HTML page."""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobindex.config import get_settings
from jobindex.db import create_engine, create_session_factory

#: Raised by a query that timed out (statement_timeout, the request deadline) or found the
#: database unreachable. Pages and the API answer 503 with a message, never an empty result.
QUERY_FAILURES: tuple[type[Exception], ...] = (TimeoutError, SQLAlchemyError, OSError)

SEARCH_FAILED = (
    "The search did not finish (the database is busy or unreachable). Please try again in a minute."
)


def request_deadline() -> asyncio.Timeout:
    """``async with request_deadline():`` cancels the queries inside after
    ``REQUEST_DEADLINE_SECONDS`` (none when unset) with ``TimeoutError``."""
    return asyncio.timeout(get_settings().request_deadline_seconds)


def session_factory(app: FastAPI) -> async_sessionmaker[AsyncSession]:
    """The app's session factory, created on first use when the lifespan did not run
    (serverless runtimes such as Vercel may skip ASGI lifespan events)."""
    factory: async_sessionmaker[AsyncSession] | None = getattr(app.state, "session_factory", None)
    if factory is None:
        factory = app.state.session_factory = create_session_factory(create_engine())
    return factory


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with session_factory(request.app)() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]
