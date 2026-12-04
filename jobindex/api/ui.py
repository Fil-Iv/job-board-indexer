"""Server-rendered search page at ``/`` (Jinja2, no build step).

It runs the same search as ``GET /jobs``. Form values are parsed leniently: an empty or
invalid field is ignored instead of producing a 422 error page.

Every page shares one look (``templates/base.html``, plain CSS, no build step): dark slate,
cyan accent, IBM Plex Sans / Mono. The landing page (no filters, page 1) adds a world map
of open jobs with a secondary globe view (``templates/_globe.html``).
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from jobindex.api.deps import QUERY_FAILURES, SEARCH_FAILED, SessionDep, request_deadline
from jobindex.api.schemas import SENIORITY_LABELS, EmploymentType, Seniority, StatusFilter
from jobindex.api.search import SearchParams, group_id, search
from jobindex.catalog import platform_name, working_platforms
from jobindex.config import get_settings
from jobindex.currency import infer_currency
from jobindex.models import Job, JobStatus, RemoteType, Source

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

PAGE_SIZE = 20


def safe_url(url: str | None) -> str | None:
    """Only http(s) links from crawled data reach an ``href`` (no ``javascript:``)."""
    if url and urlsplit(url).scheme.lower() in {"http", "https"}:
        return url
    return None


templates.env.filters["safe_url"] = safe_url
#: Platforms with a working connector (live or partial on /coverage).
templates.env.globals["working_platforms"] = working_platforms()
templates.env.filters["platform_name"] = platform_name
templates.env.filters["local_currency"] = infer_currency


def public_url(request: Request, path: str) -> str:
    """Absolute URL of ``path`` as the visitor sees it (Vercel terminates TLS in front
    of the app and passes the original scheme in X-Forwarded-Proto)."""
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}{path}"


def _enum[E: (RemoteType, EmploymentType, StatusFilter, Seniority)](
    cls: type[E], value: str | None, default: E | None = None
) -> E | None:
    try:
        return cls(value) if value else default
    except ValueError:
        return default


def _decimal(value: str | None) -> Decimal | None:
    try:
        number = Decimal(value.replace(",", "").strip()) if value else None
    except InvalidOperation:
        return None
    return number if number is not None and number.is_finite() and number >= 0 else None


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _page(value: str | None) -> int:
    return int(value) if value and value.isdigit() and 0 < int(value) < 10_000 else 1


def _platform(value: str | None) -> str | None:
    """Connector keys are lowercase ``[a-z0-9_]``; anything else matches nothing anyway."""
    value = (value or "").strip().lower()
    return value if value and len(value) <= 64 and value.replace("_", "").isalnum() else None


def form_params(request: Request) -> SearchParams:
    qp = request.query_params
    employment = _enum(EmploymentType, qp.get("employment_type"))
    level = _enum(Seniority, qp.get("seniority"))
    return SearchParams(
        q=(qp.get("q") or "").strip() or None,
        company=(qp.get("company") or "").strip() or None,
        location=(qp.get("location") or "").strip() or None,
        remote_type=_enum(RemoteType, qp.get("remote_type")),
        employment_type=employment.value if employment else None,
        seniority=level.value if level else None,
        salary_min=_decimal(qp.get("salary_min")),
        posted_since=_date(qp.get("posted_since")),
        status=_enum(StatusFilter, qp.get("status"), StatusFilter.OPEN) or StatusFilter.OPEN,
        platform=_platform(qp.get("platform")),
        page=_page(qp.get("page")),
        size=PAGE_SIZE,
    )


@dataclass(slots=True)
class HeaderStats:
    """Live totals in the page header (the same numbers as ``GET /stats``)."""

    open_openings: int
    platforms: list[tuple[str, int]]  # (platform, open postings), platforms with open postings
    last_crawl_at: datetime | None


async def header_stats(session: AsyncSession) -> HeaderStats:
    is_open = Job.status == JobStatus.OPEN
    per_platform = await session.execute(
        select(Source.platform, func.count())
        .select_from(Job)
        .join(Source, Source.id == Job.source_id)
        .where(is_open)
        .group_by(Source.platform)
        .order_by(Source.platform)
    )
    openings = await session.scalar(select(func.count(func.distinct(group_id()))).where(is_open))
    last_crawl = await session.scalar(select(func.max(Source.last_success_at)))
    return HeaderStats(
        open_openings=openings or 0,
        platforms=[(platform, n) for platform, n in per_platform],
        last_crawl_at=last_crawl,
    )


@dataclass(slots=True)
class DemoScale:
    """Size of the hosted demo for the "capped by the free tier" note (home, /coverage)."""

    jobs: int
    employers: int


async def demo_scale(session: AsyncSession, stats: HeaderStats) -> DemoScale | None:
    """The hosted demo's size, or ``None`` outside Vercel (a VPS index is not capped).

    The demo's size is set by the free 500 MB database (docs/OPERATIONS.md#scaling),
    not by the software; the pages say so.
    """
    if not get_settings().vercel:
        return None
    employers = await session.scalar(
        select(func.count(func.distinct(func.lower(Job.company)))).where(
            Job.status == JobStatus.OPEN
        )
    )
    return DemoScale(jobs=stats.open_openings, employers=employers or 0)


logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)

FAVICON = (Path(__file__).parent / "static" / "favicon.svg").read_bytes()


@router.get("/favicon.svg")
async def favicon() -> Response:
    """The site icon: a cyan anvil with a spark on slate (original SVG)."""
    return Response(
        FAVICON,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400, s-maxage=604800"},
    )


#: Query URLs (searches, filtered maps and feeds) cost database queries and there are
#: endlessly many of them: crawlers get the pages, not every search.
ROBOTS_TXT = "User-agent: *\nAllow: /\nDisallow: /*?\nDisallow: /mcp\n"


@router.get("/robots.txt")
async def robots_txt() -> Response:
    return Response(
        ROBOTS_TXT,
        media_type="text/plain",
        headers={"Cache-Control": "public, max-age=86400, s-maxage=604800"},
    )


@router.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    session: SessionDep,
    params: Annotated[SearchParams, Depends(form_params)],
) -> HTMLResponse:
    form = {k: v for k, v in request.query_params.items() if k != "page" and v}

    def page_url(page: int) -> str:
        return "/?" + urlencode({**form, "page": page})

    def url_without(*keys: str) -> str:
        kept = {k: v for k, v in form.items() if k not in keys}
        return "/?" + urlencode(kept) if kept else "/"

    # Anything beyond the text query (status=open is the default the form always sends).
    filtered = any(k != "q" and (k, v) != ("status", "open") for k, v in form.items())
    hero = not form and params.page == 1  # the globe / map, on the plain landing page
    context: dict[str, Any] = {
        "form": form,
        "params": params,
        "page_url": page_url,
        # Plain links (no JS needed): drop the date filter / every filter but the query.
        "clear_date_url": url_without("posted_since") if "posted_since" in form else None,
        "reset_url": ("/?" + urlencode({"q": form["q"]}) if "q" in form else "/")
        if filtered
        else None,
        "nav": "search",
        "rss_url": "/jobs.rss" + (f"?{urlencode(form)}" if form else ""),
        "mcp_url": public_url(request, "/mcp"),
        "remote_types": [r.value for r in RemoteType if r is not RemoteType.UNKNOWN],
        "employment_types": [e.value for e in EmploymentType],
        "seniorities": [(s.value, SENIORITY_LABELS[s]) for s in Seniority],
    }
    try:
        async with request_deadline():
            results = await search(session, params)
            stats = await header_stats(session)
            demo = await demo_scale(session, stats)
            briefing: list[dict[str, Any]] = []
            if hero:
                from jobindex.api.places import cached_places  # places imports this module

                countries = (await cached_places(session))["countries"].values()
                briefing = sorted(countries, key=lambda c: (-c["count"], c["name"]))
    except QUERY_FAILURES:
        # A slow or failed query is an error, never "0 openings" (2026-12-04: searches
        # timed out while a crawl loaded the free-tier database).
        logger.warning("search page failed: %s", request.url.query, exc_info=True)
        return templates.TemplateResponse(
            request,
            "index.html",
            {**context, "error": SEARCH_FAILED, "platform_options": []},
            status_code=503,
            headers={"Cache-Control": "no-store", "Retry-After": "60"},
        )

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            **context,
            "results": results,
            "stats": stats,
            "platform_options": sorted(
                stats.platforms, key=lambda p: platform_name(p[0]).casefold()
            ),
            "hero": hero,
            # search results: a compact map of the matching jobs (same data, filtered)
            "map_url": None
            if hero or not results.total
            else "/places.json" + (f"?{urlencode(form)}" if form else ""),
            "briefing": briefing,
            "demo": demo,
        },
    )
