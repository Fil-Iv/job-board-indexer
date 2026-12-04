import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobindex.api import app as app_module
from jobindex.api import search as search_module
from jobindex.api import ui as ui_module
from jobindex.api.app import app
from jobindex.config import get_settings
from jobindex.dedup import run_dedup
from jobindex.models import FetchRun, FetchStatus, Job, JobStatus, RemoteType, Source

T0 = datetime(2026, 10, 1, tzinfo=UTC)


@pytest.fixture
async def client(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[httpx.AsyncClient]:
    # Bypass the lifespan (which builds its own engine) and inject the test session factory.
    app.state.session_factory = session_factory
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _seed(session: AsyncSession) -> None:
    """Acme's Greenhouse board + a job board that re-lists one Acme posting."""
    ats = Source(platform="greenhouse", board_identifier="acme", base_url="https://x/acme", id=1)
    board = Source(
        platform="niceboard",
        board_identifier="jobs.example",
        base_url="https://jobs.example",
        id=2,
        consecutive_failures=2,
        last_error="HTTP 503",
    )
    session.add_all([ats, board])
    await session.flush()
    common = {"company": "Acme", "posted_at": T0, "first_seen_at": T0, "last_seen_at": T0}
    session.add_all(
        [
            Job(
                source_id=1,
                external_id="1",
                title="Senior Python Engineer",
                description_text="FastAPI and PostgreSQL",
                remote_type=RemoteType.REMOTE,
                country="DE",
                employment_type="full_time",
                source_url="https://boards.greenhouse.io/acme/jobs/1",
                apply_url="https://boards.greenhouse.io/acme/jobs/1#app",
                content_hash="a",
                **common,
            ),
            Job(  # the same opening on the job board, with a salary
                source_id=2,
                external_id="n1",
                title="Senior Python Engineer",
                remote_type=RemoteType.REMOTE,
                country="DE",
                salary_min=Decimal(70000),
                salary_max=Decimal(90000),
                salary_currency="EUR",
                salary_period="year",
                source_url="https://jobs.example/job/senior-python",
                content_hash="b",
                **common,
            ),
            Job(
                source_id=1,
                external_id="2",
                title="Product Designer",
                description_text="Figma",
                city="Austin",
                region="TX",
                country="US",
                content_hash="c",
                **common,
            ),
            Job(
                source_id=1,
                external_id="3",
                title="Python Intern",
                status=JobStatus.CLOSED,
                content_hash="d",
                **common,
            ),
        ]
    )
    session.add(FetchRun(source_id=2, status=FetchStatus.FAILED, error="HTTP 503", finished_at=T0))
    await session.commit()
    await run_dedup(session, now=T0)


async def test_health(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert response.json() == {"status": "ok", "database": "ok"}


async def test_search_returns_one_result_per_opening(
    client: httpx.AsyncClient, session: AsyncSession
) -> None:
    await _seed(session)
    body = (await client.get("/jobs", params={"q": "python"})).json()
    assert body["total"] == 1  # two listings of one opening; closed intern excluded
    item = body["items"][0]
    assert item["id"] == 1
    assert [s["platform"] for s in item["sources"]] == ["greenhouse", "niceboard"]
    assert item["sources"][0]["apply_url"] == "https://boards.greenhouse.io/acme/jobs/1#app"
    assert item["salary_max"] == "90000.00"  # taken from the listing that has it

    # A filter matching only the job-board listing still returns the opening.
    body = (await client.get("/jobs", params={"salary_min": 80000})).json()
    assert [j["id"] for j in body["items"]] == [1]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({}, [1, 3]),
        ({"q": "postgresql"}, [1]),  # description match
        ({"q": "python", "status": "closed"}, [4]),
        ({"q": "python", "status": "any"}, [1, 4]),
        ({"location": "Germany"}, [1]),
        ({"location": "austin, TX"}, [3]),
        ({"location": "Austin, DE"}, []),
        ({"remote_type": "remote"}, [1]),
        ({"employment_type": "full_time"}, [1]),
        ({"company": "acm"}, [1, 3]),
        ({"salary_min": 95000}, []),
        ({"salary_currency": "usd"}, []),
        ({"posted_since": "2026-10-02"}, []),
        ({"posted_since": "2026-09-30"}, [1, 3]),
        ({"platform": "niceboard"}, [1]),
    ],
)
async def test_search_filters(
    client: httpx.AsyncClient,
    session: AsyncSession,
    params: dict[str, str | int],
    expected: list[int],
) -> None:
    await _seed(session)
    response = await client.get("/jobs", params=params)
    assert response.status_code == 200, response.text
    assert sorted(j["id"] for j in response.json()["items"]) == expected


async def test_pagination(client: httpx.AsyncClient, session: AsyncSession) -> None:
    await _seed(session)
    first = (await client.get("/jobs", params={"size": 1})).json()
    second = (await client.get("/jobs", params={"size": 1, "page": 2})).json()
    assert (first["total"], first["pages"]) == (2, 2)
    assert [first["items"][0]["id"], second["items"][0]["id"]] == [3, 1]
    assert (await client.get("/jobs", params={"size": 101})).status_code == 422


async def test_pagination_depth_is_capped(
    client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(session)
    monkeypatch.setattr(search_module, "MAX_RESULT_WINDOW", 1)  # 2 openings, window of 1
    first = (await client.get("/jobs", params={"size": 1})).json()
    assert (first["total"], first["pages"], len(first["items"])) == (2, 1, 1)
    beyond = (await client.get("/jobs", params={"size": 1, "page": 2})).json()
    assert (beyond["total"], beyond["items"]) == (2, [])  # no deep OFFSET query


async def test_job_detail(client: httpx.AsyncClient, session: AsyncSession) -> None:
    await _seed(session)
    detail = (await client.get("/jobs/1")).json()
    assert detail["description_text"] == "FastAPI and PostgreSQL"
    assert len(detail["sources"]) == 2
    assert (await client.get("/jobs/2")).json()["id"] == 1  # duplicate resolves to opening
    assert (await client.get("/jobs/999")).status_code == 404


async def test_sources_and_stats(client: httpx.AsyncClient, session: AsyncSession) -> None:
    await _seed(session)
    sources = (await client.get("/sources")).json()
    assert [(s["board_identifier"], s["open_jobs"]) for s in sources] == [
        ("acme", 2),
        ("jobs.example", 1),
    ]
    failing = (await client.get("/sources", params={"failing": "true"})).json()
    assert [s["id"] for s in failing] == [2]

    stats = (await client.get("/stats")).json()
    assert (stats["open_jobs"], stats["open_openings"], stats["failing_sources"]) == (3, 2, 1)
    assert [(p["platform"], p["open_jobs"]) for p in stats["platforms"]] == [
        ("greenhouse", 2),
        ("niceboard", 1),
    ]
    assert stats["recent_failures"][0]["error"] == "HTTP 503"


async def test_openapi_is_documented(client: httpx.AsyncClient) -> None:
    spec = (await client.get("/openapi.json")).json()
    for path in ("/jobs", "/jobs/{job_id}", "/sources", "/stats", "/health"):
        operation = spec["paths"][path]["get"]
        assert operation["summary"], path
        assert operation["description"], path
        for param in operation.get("parameters", []):
            where = f"{path} {param['name']}"
            assert param.get("description"), where
            assert param.get("examples") or param["schema"].get("examples"), where


async def test_search_page(client: httpx.AsyncClient, session: AsyncSession) -> None:
    await _seed(session)
    html = (await client.get("/", params={"q": "python", "salary_min": "", "page": "x"})).text
    assert "1 opening" in html
    assert 'href="https://boards.greenhouse.io/acme/jobs/1#app"' in html  # apply link
    assert 'href="https://jobs.example/job/senior-python"' in html  # second source
    assert "Product Designer" not in html

    html = (await client.get("/", params={"size": "1", "location": "Austin"})).text
    assert "Product Designer" in html
    assert "Senior Python Engineer" not in html


async def test_search_page_link_labels(client: httpx.AsyncClient, session: AsyncSession) -> None:
    """Separate posting/apply links when they differ, one "posting · apply" link otherwise."""
    session.add(Source(platform="greenhouse", board_identifier="x", base_url="https://x", id=1))
    await session.flush()
    url = "https://job-boards.greenhouse.io/x/jobs/1"
    session.add_all(
        [
            Job(source_id=1, external_id="1", title="Same", source_url=url, apply_url=url,
                content_hash="a"),
            Job(source_id=1, external_id="2", title="Different", source_url=url + "2",
                apply_url=url + "2#app", content_hash="b"),
        ]
    )  # fmt: skip
    await session.commit()
    html = (await client.get("/")).text
    assert (
        html.count(f'href="{url}" rel="noopener nofollow" target="_blank">posting · apply</a>') == 1
    )
    assert f'href="{url}2" rel="noopener nofollow" target="_blank">posting</a>' in html
    assert f'href="{url}2#app" rel="noopener nofollow" target="_blank">apply</a>' in html


async def test_search_page_drops_unsafe_links(
    client: httpx.AsyncClient, session: AsyncSession
) -> None:
    session.add(Source(platform="fake", board_identifier="x", base_url="https://x", id=1))
    await session.flush()
    session.add(
        Job(
            source_id=1,
            external_id="1",
            title="<b>Engineer</b>",
            source_url="javascript:alert(1)",
            content_hash="a",
        )
    )
    await session.commit()
    html = (await client.get("/")).text
    assert "javascript:" not in html
    assert "&lt;b&gt;Engineer&lt;/b&gt;" in html


async def test_search_page_header_totals_and_platform_filter(
    client: httpx.AsyncClient, session: AsyncSession
) -> None:
    await _seed(session)
    html = (await client.get("/")).text
    assert "<b>2</b> open jobs" in html  # openings: the merged Python job + the designer
    assert "<b>2</b> of 68 platforms" in html
    assert "last crawl <b>never</b>" in html
    assert '<option value="greenhouse" >Greenhouse (2)</option>' in html
    assert '<option value="niceboard" >Niceboard (1)</option>' in html

    source = await session.get(Source, 1)
    assert source is not None
    source.last_success_at = T0
    await session.commit()
    html = (await client.get("/", params={"platform": "niceboard"})).text
    assert '<time datetime="2026-10-01T00:00:00+00:00">2026-10-01 00:00 UTC</time>' in html
    assert '<option value="niceboard" selected>Niceboard (1)</option>' in html
    assert "1 opening" in html
    assert "Product Designer" not in html

    # An unknown or malformed platform is kept in the form but matches nothing.
    html = (await client.get("/", params={"platform": "nope"})).text
    assert '<option value="nope" selected>nope</option>' in html
    assert "0 openings" in html
    assert "0 openings" not in (await client.get("/", params={"platform": "<x>"})).text


async def test_search_page_look(client: httpx.AsyncClient, session: AsyncSession) -> None:
    """One look on every page: no theme switcher, no theme-specific CSS or fonts."""
    await _seed(session)
    html = (await client.get("/")).text
    assert '<html lang="en">' in html
    assert "theme" not in html.lower()
    assert "IBM+Plex+Sans" in html
    assert "IBM+Plex+Mono" in html
    for gone in ("Cinzel", "Cormorant", "Uncial", "fantasy", "parchment"):
        assert gone not in html, gone
    assert 'class="tag workplace">remote</span>' in html


async def test_search_page_clear_date_and_reset_filters(client: httpx.AsyncClient) -> None:
    """Date clear link and "Reset filters": shown only when there is something to clear."""
    html = (await client.get("/", params={"q": "python", "status": "open"})).text
    assert 'class="clear"' not in html
    assert 'class="reset"' not in html

    params = {"q": "python", "posted_since": "2026-10-01", "location": "Berlin", "status": "open"}
    html = (await client.get("/", params=params)).text
    assert (
        '<a class="clear" href="/?q=python&amp;location=Berlin&amp;status=open"'
        ' data-clears="posted_since"'
    ) in html
    assert '<a class="reset" href="/?q=python">Reset filters</a>' in html

    html = (await client.get("/", params={"posted_since": "2026-10-01"})).text
    assert '<a class="clear" href="/"' in html
    assert '<a class="reset" href="/">Reset filters</a>' in html


async def test_search_page_posted_since_is_text_until_focused(client: httpx.AsyncClient) -> None:
    """Safari shows today's date in an empty date field: empty, it is a text field."""
    html = (await client.get("/", params={"q": "python"})).text
    assert (
        '<input type="text" name="posted_since" value="" placeholder="Any date" data-date' in html
    )
    html = (await client.get("/", params={"posted_since": "2026-10-01"})).text
    assert '<input type="date" name="posted_since" value="2026-10-01"' in html


@pytest.mark.parametrize(
    "failure", [TimeoutError(), OperationalError("SELECT", {}, Exception("statement timeout"))]
)
async def test_failed_search_is_an_error_not_zero_results(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """A slow or failed query answers 503 with a message, never "0 openings"."""

    async def fail(*args: object, **kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(ui_module, "search", fail)
    monkeypatch.setattr(app_module, "search", fail)

    page = await client.get("/", params={"q": "python", "location": "Sofia"})
    assert page.status_code == 503
    assert page.headers["cache-control"] == "no-store"
    assert "did not finish" in page.text
    assert "0 openings" not in page.text
    assert "No openings match" not in page.text
    assert 'value="Sofia"' in page.text  # the form keeps the search

    api = await client.get("/jobs", params={"q": "python", "location": "Sofia"})
    assert api.status_code == 503
    assert api.headers["cache-control"] == "no-store"
    assert "did not finish" in api.json()["detail"]


async def test_search_past_the_request_deadline_is_an_error(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(*args: object, **kwargs: object) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(get_settings(), "request_deadline_seconds", 0.05)
    monkeypatch.setattr(ui_module, "search", slow)
    monkeypatch.setattr(app_module, "search", slow)
    assert (await client.get("/", params={"q": "python"})).status_code == 503
    assert (await client.get("/jobs", params={"q": "python"})).status_code == 503
