"""HTTP API: job search (Postgres full-text, deduplicated), sources, stats, health."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text

from jobindex import __version__
from jobindex.api.add_page import router as add_router
from jobindex.api.browse import router as browse_router
from jobindex.api.coverage_page import router as coverage_router
from jobindex.api.deps import QUERY_FAILURES, SEARCH_FAILED, SessionDep, request_deadline
from jobindex.api.feed import router as feed_router
from jobindex.api.job_page import router as job_page_router
from jobindex.api.mcp import router as mcp_router
from jobindex.api.places import router as places_router
from jobindex.api.pulse import router as pulse_router
from jobindex.api.schemas import (
    EmploymentType,
    FailureOut,
    HealthOut,
    JobDetailOut,
    JobSearchOut,
    PlatformStats,
    Seniority,
    SourceOut,
    StatsOut,
    StatusFilter,
)
from jobindex.api.search import MAX_PAGE_SIZE, SearchParams, get_opening, group_id, search
from jobindex.api.status_page import router as status_router
from jobindex.api.ui import router as ui_router
from jobindex.config import get_settings
from jobindex.db import create_engine, create_session_factory
from jobindex.models import FetchRun, FetchStatus, Job, JobStatus, RemoteType, Source

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    engine = create_engine(settings.database_url)
    app.state.session_factory = create_session_factory(engine)
    try:
        yield
    finally:
        await engine.dispose()


DESCRIPTION = """
Search job postings collected from ATS platforms (Greenhouse, Lever, Workday, …) and
job-board platforms.

* An **opening** posted on several sources is returned once; `sources` lists every
  listing with its original URL and apply URL.
* Postings are **open** while the latest successful crawl of their source lists them.
  A failed crawl never closes anything — see `GET /stats` for crawl health.
"""

app = FastAPI(
    title="JobForge",
    version=__version__,
    description=DESCRIPTION,
    lifespan=lifespan,
    openapi_tags=[
        {"name": "jobs", "description": "Search and read openings."},
        {"name": "sources", "description": "Crawled job boards and crawl health."},
        {"name": "ops", "description": "Health check for load balancers and Docker."},
    ],
)


app.include_router(ui_router)
app.include_router(feed_router)
app.include_router(mcp_router)
app.include_router(pulse_router)
app.include_router(browse_router)
app.include_router(places_router)
app.include_router(coverage_router)
app.include_router(job_page_router)
app.include_router(status_router)
app.include_router(add_router)

UNCACHED_PATHS = frozenset({"/health"})


async def query_failed(request: Request, exc: Exception) -> JSONResponse:
    """A timed-out or failed query answers 503 with a message, never an empty result
    that a client (or the CDN) would take for "no matches"."""
    logger.warning("%s %s failed: %r", request.method, request.url.path, exc)
    return JSONResponse(
        {"detail": SEARCH_FAILED},
        status_code=503,
        headers={"Cache-Control": "no-store", "Retry-After": "60"},
    )


for _failure in QUERY_FAILURES:
    app.add_exception_handler(_failure, query_failed)


@app.middleware("http")
async def cache_control(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Let a CDN (Vercel) serve repeated GETs for ``API_CACHE_SECONDS``: the index only
    changes when a crawl finishes, and every cached hit saves a database round trip."""
    response = await call_next(request)
    seconds = get_settings().api_cache_seconds
    if (
        seconds > 0
        and request.method == "GET"
        and response.status_code == 200
        and request.url.path not in UNCACHED_PATHS
        and "cache-control" not in response.headers
    ):
        response.headers["Cache-Control"] = (
            f"public, max-age=0, s-maxage={seconds}, stale-while-revalidate={seconds * 12}"
        )
    return response


def search_params(
    q: Annotated[
        str | None,
        Query(
            description='Full-text query (web-search syntax): `python "data engineer" -senior`.'
            " Ranked by title, then company, then description.",
            examples=['python "data engineer" -senior'],
        ),
    ] = None,
    company: Annotated[
        str | None,
        Query(description="Company name contains (any case).", examples=["gitlab"]),
    ] = None,
    location: Annotated[
        str | None,
        Query(
            description="City, region or country (name or ISO code); comma-separate to combine,"
            " e.g. `Austin, TX` or `Berlin, Germany`.",
            examples=["Berlin, Germany"],
        ),
    ] = None,
    remote_type: Annotated[
        RemoteType | None,
        Query(description="Work arrangement as detected from the posting.", examples=["remote"]),
    ] = None,
    employment_type: Annotated[
        EmploymentType | None,
        Query(description="Normalised employment type.", examples=["full_time"]),
    ] = None,
    seniority: Annotated[
        Seniority | None,
        Query(
            description="Level derived from the job title (see `seniority` in the result):"
            " internship, junior, mid, senior, lead, management, or unknown.",
            examples=["senior"],
        ),
    ] = None,
    salary_min: Annotated[
        Decimal | None,
        Query(
            ge=0,
            description="Upper end of the published salary range is at least this"
            " (postings without a salary are excluded).",
            examples=[80000],
        ),
    ] = None,
    salary_currency: Annotated[
        str | None,
        Query(min_length=3, max_length=3, description="ISO 4217, e.g. `USD`.", examples=["USD"]),
    ] = None,
    posted_since: Annotated[
        date | None,
        Query(
            description="Posted on or after this date (first-seen date if none is given).",
            examples=["2026-11-01"],
        ),
    ] = None,
    status: Annotated[
        StatusFilter,
        Query(description="`any` returns open and closed openings.", examples=["open"]),
    ] = StatusFilter.OPEN,
    platform: Annotated[
        str | None,
        Query(
            description="Only this platform (connector key, see `GET /stats`).",
            examples=["lever"],
        ),
    ] = None,
    source_id: Annotated[
        int | None,
        Query(description="Only this source (`GET /sources` lists the IDs).", examples=[3]),
    ] = None,
    page: Annotated[int, Query(ge=1, description="1-based page number.", examples=[1])] = 1,
    size: Annotated[
        int,
        Query(
            ge=1,
            le=MAX_PAGE_SIZE,
            description=f"Openings per page (max {MAX_PAGE_SIZE}).",
            examples=[20],
        ),
    ] = 20,
) -> SearchParams:
    return SearchParams(
        q=q.strip() if q and q.strip() else None,
        company=company or None,
        location=location or None,
        remote_type=remote_type,
        employment_type=employment_type.value if employment_type else None,
        seniority=seniority.value if seniority else None,
        salary_min=salary_min,
        salary_currency=salary_currency,
        posted_since=posted_since,
        status=status,
        platform=platform or None,
        source_id=source_id,
        page=page,
        size=size,
    )


@app.get("/health", response_model=HealthOut, tags=["ops"], summary="Health check")
async def health(session: SessionDep) -> HealthOut | JSONResponse:
    """`200` when the API and the database answer, `503` otherwise. Never cached."""
    try:
        await session.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse({"status": "error", "database": "unreachable"}, status_code=503)
    return HealthOut(status="ok", database="ok")


@app.get("/jobs", response_model=JobSearchOut, tags=["jobs"], summary="Search openings")
async def search_jobs(
    session: SessionDep, params: Annotated[SearchParams, Depends(search_params)]
) -> JobSearchOut:
    """One result per opening (deduplicated across sources), newest first, or by
    relevance when `q` is given. Filters match if any listing of the opening matches.
    `503` when the search times out or the database is unavailable."""
    async with request_deadline():
        return await search(session, params)


@app.get(
    "/jobs/{job_id}",
    response_model=JobDetailOut,
    tags=["jobs"],
    summary="Get one opening",
    responses={404: {"description": "No posting with this ID."}},
)
async def get_job(
    job_id: Annotated[
        int,
        Path(
            description="Any posting ID of the opening (`id` or `sources[].job_id`).", examples=[1]
        ),
    ],
    session: SessionDep,
) -> JobDetailOut:
    """The opening with its description. Any listing's `job_id` resolves to its opening."""
    opening = await get_opening(session, job_id)
    if opening is None:
        raise HTTPException(status_code=404, detail="job not found")
    return opening


@app.get("/sources", response_model=list[SourceOut], tags=["sources"], summary="List sources")
async def list_sources(
    session: SessionDep,
    platform: Annotated[
        str | None, Query(description="Only this platform (connector key).", examples=["lever"])
    ] = None,
    failing: Annotated[
        bool | None,
        Query(
            description="`true`: only sources whose last crawl failed; `false`: only healthy.",
            examples=[True],
        ),
    ] = None,
) -> list[SourceOut]:
    """Every registered job board with its crawl state."""
    open_jobs = (
        select(Job.source_id, func.count().label("n"))
        .where(Job.status == JobStatus.OPEN)
        .group_by(Job.source_id)
        .subquery()
    )
    stmt = (
        select(Source, func.coalesce(open_jobs.c.n, 0))
        .outerjoin(open_jobs, open_jobs.c.source_id == Source.id)
        .order_by(Source.id)
    )
    if platform:
        stmt = stmt.where(Source.platform == platform)
    if failing is not None:
        stmt = stmt.where(
            Source.consecutive_failures > 0 if failing else Source.consecutive_failures == 0
        )
    rows = await session.execute(stmt)
    return [
        SourceOut.model_validate({**_source_dict(source), "open_jobs": n}) for source, n in rows
    ]


def _source_dict(source: Source) -> dict[str, object]:
    return {c.key: getattr(source, c.key) for c in Source.__table__.columns}


@app.get("/stats", response_model=StatsOut, tags=["sources"], summary="Index and crawl stats")
async def stats(session: SessionDep) -> StatsOut:
    """Jobs per platform, last crawl times and recent crawl failures."""
    is_open = Job.status == JobStatus.OPEN
    job_counts = {
        platform: (open_n, total)
        for platform, open_n, total in await session.execute(
            select(
                Source.platform,
                func.count().filter(is_open),
                func.count(),
            )
            .join(Source, Source.id == Job.source_id)
            .group_by(Source.platform)
        )
    }
    active = Source.active.is_(True)
    failing = active & (Source.consecutive_failures > 0)
    platforms = []
    for row in await session.execute(
        select(
            Source.platform,
            func.count(),
            func.count().filter(active),
            func.count().filter(failing),
            func.max(Source.last_success_at),
            func.max(Source.last_failure_at),
        )
        .group_by(Source.platform)
        .order_by(Source.platform)
    ):
        open_n, total = job_counts.get(row[0], (0, 0))
        platforms.append(
            PlatformStats(
                platform=row[0],
                sources=row[1],
                active_sources=row[2],
                failing_sources=row[3],
                open_jobs=open_n,
                total_jobs=total,
                last_success_at=row[4],
                last_failure_at=row[5],
            )
        )

    open_openings = await session.scalar(
        select(func.count(func.distinct(group_id()))).where(is_open)
    )
    runs = (
        await session.execute(
            select(
                func.max(FetchRun.finished_at),
                func.count().filter(FetchRun.status == FetchStatus.RUNNING),
            )
        )
    ).one()
    failures = await session.execute(
        select(FetchRun, Source.platform, Source.board_identifier)
        .join(Source, Source.id == FetchRun.source_id)
        .where(FetchRun.status == FetchStatus.FAILED)
        .order_by(FetchRun.started_at.desc())
        .limit(20)
    )
    return StatsOut(
        sources=sum(p.sources for p in platforms),
        active_sources=sum(p.active_sources for p in platforms),
        failing_sources=sum(p.failing_sources for p in platforms),
        open_jobs=sum(p.open_jobs for p in platforms),
        open_openings=open_openings or 0,
        total_jobs=sum(p.total_jobs for p in platforms),
        running_crawls=runs[1],
        last_crawl_at=runs[0],
        platforms=platforms,
        recent_failures=[
            FailureOut(
                fetch_run_id=run.id,
                source_id=run.source_id,
                platform=platform,
                board_identifier=board,
                started_at=run.started_at,
                finished_at=run.finished_at,
                error=run.error,
            )
            for run, platform, board in failures
        ],
    )
