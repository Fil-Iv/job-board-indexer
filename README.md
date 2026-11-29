# JobForge

**Live demo: <https://job-board-indexer.vercel.app>** — search page; API docs at
[/docs](https://job-board-indexer.vercel.app/docs), counts at
[/stats](https://job-board-indexer.vercel.app/stats), market overview at
[/pulse](https://job-board-indexer.vercel.app/pulse), jobs by country and city at
[/browse](https://job-board-indexer.vercel.app/browse). Every search has an RSS feed:
`/jobs.rss` with the same query parameters as the search page (newest 50 matches), e.g.
[/jobs.rss?q=python&remote_type=remote](https://job-board-indexer.vercel.app/jobs.rss?q=python&remote_type=remote).
The home page maps the countries with open jobs (a world map, with a globe view) and the
top 150 cities from
[/places.json](https://job-board-indexer.vercel.app/places.json) (city positions from an
offline [GeoNames](https://www.geonames.org) extract, CC BY 4.0, `scripts/make_cities.py`).
Reviewer walkthrough:
[docs/DEMO.md](docs/DEMO.md).

**The demo is capped by the free database tier, not by the product.** Hosted demo on free tiers (Supabase Free 500 MB), as of 2026-11-29: about 45,000 open openings from 419 crawled boards, 68 working platforms (67 with open jobs in the demo; CareerSiteCloud refuses the hosted crawler), at most 1,000 postings per board, database 274 MB after compaction (live numbers: [/stats](https://job-board-indexer.vercel.app/stats)). The same system indexes far more with a larger database (≈ 1.5 M jobs on Supabase Pro, full history on a VPS): see the scaling table in [docs/OPERATIONS.md#scaling](docs/OPERATIONS.md#scaling).

A job board indexer: pulls postings from ATS platforms (Greenhouse, Lever, Workday, …) and
job-board platforms into one searchable, continuously updated PostgreSQL index.

Project rules (stack, connector conventions, crawling etiquette) are in [CLAUDE.md](CLAUDE.md).

| Doc | |
|---|---|
| [docs/DEMO.md](docs/DEMO.md) | 11-step reviewer walkthrough: live search, API examples, MCP for AI agents, adding a source, coverage evidence |
| [docs/DEPLOY.md](docs/DEPLOY.md) | **Hosted demo for €0** (Supabase + Vercel + GitHub Actions), click by click; alternative: one VPS (`docker-compose.prod.yml`, HTTPS, backups) |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Crawl workflow, **size budget**, add a source, re-run a board, monitor failures, tuning, **scaling table** (free tier / Supabase Pro / VPS), **monthly cost** + upgrade path, external dependencies |
| [docs/CONNECTORS.md](docs/CONNECTORS.md) | How each connector works, how to add one, deduplication rules |
| [docs/COVERAGE.md](docs/COVERAGE.md) | Generated: all 78 platforms, status, live job counts |

## Quick start

Requirements: Docker with Compose v2.24+ and `make`. Everything runs in containers
(Python 3.12), so no local Python setup is needed. Ports 8000 (app) and 5432 (Postgres)
must be free; otherwise set `APP_PORT` / `POSTGRES_PORT` in `.env` (created by `make up`)
or in the shell, e.g. `APP_PORT=18000 POSTGRES_PORT=55432 make up`.

```sh
make up        # build + start postgres and the app (first build ~1 min)
make migrate   # apply database migrations; then search page http://localhost:8000/, API docs /docs
make test      # offline test suite (fixtures, jobindex_test database)
make test-live # live tests against real employer boards (network)
make lint      # ruff + mypy
make coverage  # live-crawl done platforms' examples, regenerate docs/COVERAGE.md
make seed-demo # register the example boards of every done platform (real data)
make seed-demo FILE=coverage/demo_sources.yaml  # only the small boards of the hosted demo
make crawl     # crawl every active source (then dedup)
make db-size   # database + table sizes; make prune: drop old closed postings/history
make fill-rates # field fill rates per platform (ARGS=--markdown)
```

Challenge audit with evidence for every criterion: [docs/CHALLENGE_CHECKLIST.md](docs/CHALLENGE_CHECKLIST.md).

Platform coverage and the work plan for the remaining platforms live in
[docs/COVERAGE.md](docs/COVERAGE.md), generated from `coverage/platforms.yaml`.

Register and crawl a board:

```sh
docker compose run --rm app python -m jobindex.cli add-source https://jobs.lever.co/spotify
docker compose run --rm app python -m jobindex.cli add-source https://www.figma.com/careers/
docker compose run --rm app python -m jobindex.cli crawl 1      # or: make crawl SOURCE=1
make crawl                                                     # all active sources
docker compose run --rm app python -m jobindex.cli schedule    # crawl continuously
```

Then search at http://localhost:8000/ or via the API (`GET /jobs?q=python&location=Berlin`,
`GET /stats`; OpenAPI docs at `/docs`). Results are deduplicated: an opening listed on
several sources is returned once, with every source's link.

`add-source` accepts hosted board URLs, job URLs, embed URLs, API URLs, and custom-domain
careers pages. For the last kind it downloads the page (respecting robots.txt) and looks for
platform fingerprints (embed scripts, iframes, links to the hosted board).

## Use JobForge in your AI agent (MCP)

The API is also an [MCP](https://modelcontextprotocol.io) server at **`/mcp`**
(Streamable HTTP, stateless JSON, read-only, no auth, rate-limited per client IP via
`MCP_RATE_LIMIT_PER_MINUTE`, default 60). Tools:

| Tool | Arguments | Returns |
|---|---|---|
| `search_jobs` | `q`, `company`, `location`, `remote_type` (`remote`/`hybrid`/`onsite`), `page` | 10 openings per page: id, title, company, location, salary, date, URL |
| `get_job` | `id` | Full description text, every listing's posting and apply URL |

Claude Code:

```sh
claude mcp add --transport http jobforge https://job-board-indexer.vercel.app/mcp
```

Claude Desktop: *Settings → Connectors → Add custom connector* with the URL above, or in
`claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "jobforge": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://job-board-indexer.vercel.app/mcp"]
    }
  }
}
```

Locally the endpoint is `http://localhost:8000/mcp`. Implementation notes:
`jobindex/api/mcp.py`.

## Supported platforms

68 connectors (64 verified on two real employers each; CareerSiteCloud, FirstStage, JobKit and Nodex are
partial: only one live board or customer site found); 9 platforms are blocked by the site and 1 is not built; `docs/COVERAGE.md` (generated by `make coverage`) has live job counts
for every example board, plus the plan for the remaining platforms (`coverage/platforms.yaml`).

| Platform | Endpoint | Notes |
|---|---|---|
| ADP Workforce Now | `workforcenow.adp.com/.../staffing/v1/job-requisitions?cid=` + detail | `$skip` is 1-based; board id carries `:lang` outside `en_US` |
| Ashby | `api.ashbyhq.com/posting-api/job-board/{name}?includeCompensation=true` | One request; structured compensation |
| BambooHR | `{company}.bamboohr.com/careers/list` + `/careers/{id}/detail` | Detail request per new/changed job |
| BrassRing | preload page `sjobs.brassring.com/TGnewUI/Search/Home/HomeWithPreLoad?partnerid=&siteid=` + job-detail preload | Sites with ≤ 50 jobs only; bigger sites fail the crawl (no partial list) |
| Breezy HR | `{company}.breezy.hr/json?verbose=true` | One request; descriptions only with `verbose=true` |
| CareerPlug | `{account}.careerplug.com/jobs?page=N` (and white-label `*.otrecruit.com`, `*.careinhomesjobs.com`, ...) | List only (title, location, date/type), no descriptions: job pages are under the robots-disallowed `/apps/` |
| Comeet | board page `www.comeet.com/jobs/{slug}/{uid}` (embedded `COMPANY_POSITIONS_DATA`) | One request; every position with descriptions |
| Freshteam | `{company}.freshteam.com/jobs` + job pages (HTML) | List checked against the page's job count; widget JSON is robots-disallowed |
| Gem | `api.gem.com/job_board/v0/{slug}/job_posts/` | One request |
| Greenhouse | `boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true&pay_transparency=true` | One request; descriptions + pay ranges |
| HiBob | `{company}.careers.hibob.com/api/job-ad` (header `companyIdentifier`) | One request; pay-transparency ranges |
| HireBridge | `recruit.hirebridge.com/v3/Jobs/list.aspx?cid=` + job pages (HTML) | One posting per job id (locations grouped); job-drop guard |
| HireHive | `{company}.hirehive.com/api/v1/jobs` | One request; `nextPage` followed, count checked |
| JazzHR | `{company}.applytojob.com/apply` + job pages (HTML) | No job count: job-drop guard |
| JOIN.com | `join.com/companies/{company}?page={n}` (embedded `__NEXT_DATA__`) + JSON-LD job pages | 5/page checked against `total`; companies with > 100 jobs refused (site serves 20 pages) |
| Jobvite | `jobs.jobvite.com/{company}/search/?p={n}` + job pages (HTML) | 50/page checked against the total; JSON-LD used when the tenant has it |
| Lever | `api.lever.co/v0/postings/{site}?mode=json` | Paginated (`skip`/`limit`); EU boards as `eu:{site}` |
| Manatal | `api.manatal.com/open/v3/career-page/{slug}/jobs/` | 100/page, `ordering=created_at` (default order skips jobs) |
| Oracle Recruiting | `{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions` + details | 200/page; detail request per new/changed job |
| Paylocity | `recruiting.paylocity.com/recruiting/jobs/All/{guid}` (embedded `pageData`) + job pages (HTML) | Detail request per new/changed job |
| PageUp | `careers.pageuppeople.com/{id}/{portal}/{lang}/rss` | One request (RSS, complete); closing date = `expires_at` |
| Personio | `{company}.jobs.personio.de/xml` | XML (defusedxml); never pass `?language=` |
| Pinpoint | `{company}.pinpointhq.com/postings.json` | One request; robots.txt differs per tenant |
| Polymer | `api.polymer.co/v1/hire/organizations/{slug}/jobs?page={n}` + detail | Detail request per new/changed job |
| Recruitee | `{company}.recruitee.com/api/offers/` | One request |
| Rippling | `api.rippling.com/platform/api/ats/v1/board/{slug}/jobs` + detail | One list row per job *location* (grouped) |
| SmartRecruiters | public career pages `careers.smartrecruiters.com/{company}` | API refused by robots.txt; HTML route (API behind `SMARTRECRUITERS_USE_API`) |
| Teamtailor | `{career-site-host}/jobs.rss` | Works on custom domains; big feeds cross-checked with HTML |
| TriNet Hire | `app.trinethire.com/companies/{id}/jobs` + job pages (HTML) | Job-drop guard (no count) |
| Trakstar Hire | `jsapi.recruiterbox.com/v1/openings?client_name={company}` | Former Recruiterbox |
| Workable | `apply.workable.com/api/v1/widget/accounts/{account}?details=true` | One request |
| Workday | `POST {host}/wday/cxs/{tenant}/{site}/jobs` + detail | 20/page, 2000-result cap split by facets, **resumable**; some `*.myworkdayjobs.com` boards answer the crawler 429 |
| Dayforce | `jobs.dayforcehcm.com/{locale}/{namespace}/{site}` (headless browser) | Reads the job-search responses the page receives; checked against the site's total |
| jobBoardHQ | `{board}/search` (headless browser) + JSON-LD job pages | Only boards the site lists in full (≤ 1,000 jobs) |
| ejobsitesoftware.com | `{board}/rss/job.php` + JSON-LD job pages | Feed capped at 200 items: bigger boards fail the crawl |
| WP Job Manager | `{site}/wp-json/wp/v2/job-listings` | WordPress REST API, 100/page; filled positions dropped |

Platforms without a usable API use the **generic sitemap + JSON-LD connector**
(`jobindex/connectors/generic_jsonld.py`): job URLs from the board's sitemap, one request
per *new or changed* job page (sitemap `<lastmod>`), schema.org `JobPosting` from the page.
Each platform is a thin subclass (sitemap location, job-URL pattern, page fingerprint for
custom domains):

| Platform | Job list | Board identifier / notes |
|---|---|---|
| ApplicantPro, iSolved Hire | `{tenant}.{domain}/job_site_map.xml` | tenant; same software |
| GoHire | paged board `jobs.gohire.io/{board}/?page={n}` (no usable sitemap) | board slug; `validThrough` ignored |
| HiringThing | `{company}.hiringthing.com/api/rss.xml` (RSS) | host; global S3 sitemap not addressable per tenant |
| Deel, Kula | `jobs.deel.com/{org}/sitemap.xml`, `careers.kula.ai/{company}/sitemap.xml` | org/company slug |
| JobBoard.io | `{board}/sitemaps/jobs/job_sitemap_details.xml` chunks | host (custom domains only) |
| Rival (SilkRoad) | paged board `jobs.silkroad.com/{company}/{portal}?page={n}` | `company/portal`; Crawl-delay 10 |
| Hireology | `careers.hireology.com/sitemap_index.xml` (all tenants, ~8 MB) | slug; `validThrough` ignored (posted + 30 days) |
| iCIMS | `{host}/sitemap.xml` | host (`careers-x.icims.com` or custom domain) |
| Jobboardly, JBoard, Niceboard, SmartJobBoard | `{board}/sitemap.xml` (index) | host; JBoard has no `<lastmod>` |
| Wiley Madgex | paged listing `{board}/{n}/` checked against "Found N jobs" | listing URL (custom domains only) |
| Eightfold AI | `{site}/careers/sitemap_index.xml?domain=` (JSON API answers 403) | host (`{tenant}.eightfold.ai` or custom domain) |
| Jobiqo, JobMount | `{board}/sitemap.xml` | host (custom domains only) |
| Phenom | `{site}/{cc}/{lang}/sitemap.xml` | `host/cc/lang` |
| Recooty, WeRecruit | one sitemap for all tenants | slug |
| SuccessFactors (RMK sites) | `{site}/sitemap.xml` | host; Java-style dates |
| Taleo | `{tenant}.taleo.net/careersection/sitemap.jss?portalCode={section}` + `jobdetail.ftl` pages | `host/section`; posting from the page's `fillList` data |
| Paradox | per-brand/per-locale sitemaps of the employer's career domain | host (custom domains, CNAME `*.sites.paradox.ai`) |
| Avature | `{host}/{portal}/sitemap_index.xml`, checked against the search page's "N results" | `host/portal` |
| Zoho Recruit | job list embedded in `{host}/jobs/{portal}`; posting from the job page's inline JSON | `host/portal` |
| JobBoard.com | `{board}/sitemap.xml` (index of `/xml-sitemaps/{n}.xml`) | host (custom domains only) |
| jobboardsoftware.com (Exenzo) | `{tenant}.api.exenzo.com/api/public/v1/job-boards/{id}/jobs` (JSON, checked against `total`) | `{tenant}/{board id}` |
| FirstStage | listing page `{tenant}.firststage.co/jobs` checked against "N jobs open" | tenant; partial (one live board) |
| JobKit | `{board}/sitemap.xml` | host; partial (one live board) |
| Nodex | `{board}/sitemap.xml` | host (custom domains only); partial (one live board) |
| CareerSiteCloud | paged list `{site}.careersitecloud.com/{view}` checked against the stated total | `host[/view]`; partial (one customer site, WPP; lists whose order shifts between pages are refused; verified locally, but the site answers 403 to the hosted crawler's datacenter IPs, so the demo does not crawl it) |

Generic-connector safety: a posting whose `validThrough` passed, or whose page says it is
closed/expired (or answers 404/410), is stored **closed** and not re-fetched until its
`<lastmod>` changes; a crawl that finds more than `GENERIC_MAX_JOB_DROP` (default 50%)
fewer open postings than the last successful one fails instead of closing them; fetched
pages are checkpointed every 100, so a failed first crawl of a big board resumes.

Sites that refuse us (robots.txt rule or HTTP 403) are listed with request-level evidence in
`coverage/blocked_by_site.yaml`.

## Layout

| Path | Purpose |
|---|---|
| `jobindex/models/` | SQLAlchemy models: `sources`, `jobs`, `fetch_runs`, `job_changes` |
| `jobindex/connectors/base.py` | `RawJob`, the `BaseConnector` interface and its contract |
| `jobindex/connectors/registry.py` | `@register`, `resolve_url()` (URL patterns + custom-domain HTML fingerprints) |
| `jobindex/connectors/<platform>.py` | One connector per platform |
| `jobindex/connectors/generic_jsonld.py` | Base class for sitemap + schema.org JobPosting platforms |
| `jobindex/http.py` | Shared polite HTTP client: User-Agent, robots.txt, per-host rate limit + Crawl-delay, timeouts, retry/backoff |
| `jobindex/robots.py` | RFC 9309 robots.txt parser (wildcards, longest match) |
| `jobindex/normalize.py` | Location / country / remote / salary / employment-type parsing, HTML→text, `content_hash` |
| `jobindex/crawler.py` | `crawl_source()`: runs a connector and reconciles results with the DB |
| `jobindex/checkpoint.py` | Resumable fetches: per-source progress in `sources.crawl_checkpoint` |
| `jobindex/access.py`, `discovery.py`, `schemaorg.py` | Research tooling: robots/403 evidence, sitemap/RSS discovery, schema.org JobPosting extraction |
| `jobindex/dedup/` | Cross-source dedup: fills `jobs.canonical_job_id` after every crawl (`keys.py` matching keys, `cluster.py` rules) |
| `jobindex/api/` | FastAPI app: `/jobs` (full-text + filters, one result per opening), `/jobs/{id}`, `/sources`, `/stats`, `/health`; docs at `/docs` |
| `jobindex/crawlplan.py` | Shards for the GitHub Actions crawl (`crawl-plan`), Markdown run summary (`crawl-summary`) |
| `jobindex/maintenance.py` | `db-size`, `prune` (size budget), abandoned-run recovery |
| `jobindex/scheduler/` | Crawl scheduler (`python -m jobindex.cli schedule`): per-platform intervals, jitter, failure backoff, concurrency limit, skip-if-running, dedup after crawls |
| `jobindex/cli/` | `python -m jobindex.cli add-source <url>` / `seed-demo [--file]` / `crawl <id>\|--all\|--ids` / `crawl-plan` / `crawl-summary` / `dedup` / `prune` / `db-size` / `fill-rates` / `schedule` / `set-company` |
| `jobindex/quality.py` | Field fill rates of open postings per platform (`fill-rates`) |
| `jobindex/coverage.py` | Coverage report logic (`scripts/coverage_report.py`, `make coverage`) |
| `coverage/platforms.yaml` | All 78 target platforms: status, tier, endpoints, URL patterns, examples |
| `coverage/demo_sources.yaml` | Boards of the hosted demo (generated by `scripts/make_demo_sources.py`, `make demo-sources`) |
| `coverage/demo_sources_extra.yaml` | More hosted-demo boards (tech, cybersecurity, remote-first), checked live by `scripts/check_boards.py` from `coverage/candidate_boards.yaml` (results: `candidate_results.json`) |
| `coverage/blocked_by_site.yaml` | Platforms whose sites refuse us (or whose only route is one we decided not to use, e.g. an internal host), with the exact evidence |
| `scripts/` | `coverage_report.py`, `capture_fixture.py` (save a real response as a fixture), `check_access.py`, `evaluate_generic.py`, `check_boards.py` |
| `migrations/` | Alembic migrations |
| `api/index.py`, `vercel.json`, `requirements.txt` | Vercel deployment of the API + search page (docs/DEPLOY.md, part A) |
| `.github/workflows/` | `crawl.yml` (every 6 h, sharded), `migrate.yml` (push to main), `ci.yml` (lint + test) |
| `docker-compose.prod.yml`, `docker/` | VPS production stack (Caddy, backups); see docs/DEPLOY.md, part B |
| `tests/fixtures/<platform>/` | Saved real responses used by connector tests |

## How a crawl works

1. A `fetch_runs` row is created (`running`).
2. The source's connector returns the complete list of open postings — or raises.
   Platforms without descriptions in their list endpoint (Workday, Oracle, BambooHR,
   Rippling, SmartRecruiters, all generic sitemap connectors) get one detail request per
   *new or changed* posting (`detail_cache_key`; for sitemap platforms the `<lastmod>`,
   stored in `jobs.list_version`); unchanged postings reuse stored details (progress is
   logged every 100 jobs). Long fetches (Workday lists, generic job pages) save progress
   in `sources.crawl_checkpoint`; if the crawl fails half-way, the next attempt resumes
   there (Workday: max 2 h old; generic pages: max 24 h).
   Postings are then normalised (`RawJob.normalized()`).
3. **Failure**: the run is marked `failed`, `sources.consecutive_failures` is incremented,
   and no job is modified. A failed fetch is never interpreted as "all jobs closed".
4. **Success**: new postings are inserted; postings whose `content_hash` changed are updated
   with one `job_changes` row per changed meaningful field (`normalize.HASH_FIELDS`);
   cosmetic changes (URLs, HTML markup, dates) are applied silently; postings that
   disappeared are closed; closed postings that reappear are reopened; postings whose
   `expires_at` has passed are stored/kept closed. Connectors can opt into a job-count
   drop guard (`max_job_drop()`): a result with too few open postings fails the run.
5. **Dedup** (`jobindex/dedup/`) then regroups postings of the same opening across sources
   (`jobs.canonical_job_id`); see [docs/CONNECTORS.md](docs/CONNECTORS.md#deduplication).

Full-text search uses a generated, weighted `tsvector` column (title > company >
description) with a GIN index, queried via `websearch_to_tsquery`.

## Adding a connector

Full guide: [docs/CONNECTORS.md](docs/CONNECTORS.md#adding-a-connector). In short:

1. Create `jobindex/connectors/<platform>.py` with a `@register`-decorated `BaseConnector`
   subclass implementing `detect`, `board_url` and `fetch_jobs` (plus `fetch_job_detail`
   if the list lacks descriptions). Use `self.http` for every request. Check the API
   host's robots.txt first.
2. Save a real response into `tests/fixtures/<platform>/` with
   `docker compose run --rm app python scripts/capture_fixture.py URL tests/fixtures/<platform>/<name>`
   (goes through the polite client), trim it, and note URL + date in the test docstring.
3. Add `tests/connectors/test_<platform>.py`: URL-detection table, fixture test via
   `tests.fakes.mock_http`, and a `@pytest.mark.live` test against 2 real employers.
   `tests/connectors/test_gem.py` (one request) and `test_bamboohr.py` (list + detail) are
   good templates.
4. Mark the platform `done` in `coverage/platforms.yaml` (connector module + 2 examples)
   and run `make coverage`.

## Configuration

See [.env.example](.env.example). `make up` copies it to `.env` if missing. Set
`HTTP_USER_AGENT` to include a real contact URL before crawling for real.
