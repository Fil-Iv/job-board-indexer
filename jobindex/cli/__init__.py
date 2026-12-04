"""Command-line interface: ``python -m jobindex.cli <command>``.

Commands:
    add-source <url> [--company-name NAME]   register a job board (hosted board URL,
                                             embed URL or custom-domain careers page)
    seed-demo [--platform KEY ...]           register every example board of every `done`
                                             platform in coverage/platforms.yaml
    seed-demo --file coverage/demo_sources.yaml
                                             register the boards listed in that file
    trim-to-cap                              delete open postings beyond each board's cap
                                             (max_jobs / MAX_JOBS_PER_SOURCE), then VACUUM
    retire-sources --file coverage/demo_sources_retired.yaml
                                             delete the boards listed in that file and
                                             their postings (idempotent)
    crawl <source_id> | --all | --ids 1,2,3  crawl one source, every active one, or a list
          [--deadline-minutes M] [--no-dedup] [--allow-failures]
                                             (then dedup); see `crawl --help`
    crawl-plan --shards N [--recover-after-hours H] [--github-output FILE]
                                             split active sources into N shards (JSON)
    crawl-due --min-hours H [--github-output FILE]
                                             is the last crawl at least H hours old? (due=…)
    crawl-summary --since ISO-TIME           Markdown summary of the runs since then
    set-company <source_id> <name>           set the company name used for the source's jobs
    dedup                                    recompute cross-source duplicates
    fill-rates [--markdown] [--strict]       share of open postings with each field, per
                                             platform (--strict: exit 1 on required gaps)
    db-size [--markdown] [--warn-above-mb W] [--fail-above-mb N]
                                             database and table sizes (exit 1 above N MB)
    prune [--closed-days N] [--changes-days N] [--runs-days N]
                                             delete old closed postings / history / runs
                                             (defaults: *_RETENTION_DAYS settings)
    db-security                              audit database access: RLS on every public table,
                                             nothing for Supabase's anon/authenticated roles
                                             (exit 1 on any problem)
    check-pending [--limit N]                live-check URLs queued via /add or POST /sources
                                             (robots.txt, platform, dry-run job count)
    schedule                                 crawl continuously (the worker process)
"""

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from jobindex.config import get_settings
from jobindex.connectors.registry import Registry, default_registry
from jobindex.coverage import PLATFORMS_FILE, load_platforms
from jobindex.crawler import CrawlResult, active_source_ids, crawl_sources
from jobindex.crawlplan import crawl_summary, plan_shards, render_summary, source_estimates
from jobindex.db import create_engine, create_session_factory
from jobindex.dbsecurity import audit
from jobindex.dedup import run_dedup
from jobindex.http import FetchError, HttpClient
from jobindex.intake import process_pending
from jobindex.maintenance import (
    compact,
    compact_descriptions,
    db_size,
    prune,
    recover_abandoned_runs,
    render_db_size,
    trim_to_caps,
    vacuum,
    vacuum_full,
)
from jobindex.models import FetchRun, FetchStatus, Job, Source
from jobindex.quality import fill_rates, render_markdown, render_text
from jobindex.scheduler import CrawlScheduler


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m jobindex.cli", description="JobIndex command-line interface."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add-source", help="register a job board by URL")
    add.add_argument("url")
    add.add_argument("--company-name", help="override the company name")

    pending = sub.add_parser(
        "check-pending", help="live-check career pages queued via /add or POST /sources"
    )
    pending.add_argument("--limit", type=int, default=20, help="at most this many (oldest first)")

    seed = sub.add_parser(
        "seed-demo", help="register the example boards from coverage/platforms.yaml"
    )
    seed.add_argument("--platform", nargs="+", metavar="KEY", help="only these platform keys")
    seed.add_argument(
        "--file",
        type=Path,
        help="register the boards of this file instead (e.g. coverage/demo_sources.yaml)",
    )

    retire = sub.add_parser(
        "retire-sources", help="delete the boards listed in a file, with their postings"
    )
    retire.add_argument("--file", type=Path, required=True, help="same format as seed-demo")

    pause = sub.add_parser(
        "pause-sources", help="stop crawling the boards listed in a file (deletes nothing)"
    )
    pause.add_argument("--file", type=Path, required=True, help="same format as seed-demo")

    sub.add_parser(
        "trim-to-cap",
        help="delete open postings beyond each board's cap (after lowering max_jobs)",
    )

    company = sub.add_parser("set-company", help="set a source's company name")
    company.add_argument("source_id", type=int)
    company.add_argument("name")

    crawl = sub.add_parser("crawl", help="crawl a source now")
    target = crawl.add_mutually_exclusive_group(required=True)
    target.add_argument("source_id", nargs="?", type=int)
    target.add_argument("--all", action="store_true", help="crawl every active source")
    target.add_argument(
        "--ids", type=_id_list, metavar="1,2,3", help="crawl these sources (crawl-plan output)"
    )
    crawl.add_argument(
        "--deadline-minutes",
        type=float,
        metavar="M",
        help="cancel crawls still running after M minutes (recorded as failed; resumable "
        "connectors continue from their checkpoint next time) and skip unstarted ones",
    )
    crawl.add_argument("--no-dedup", action="store_true", help="skip dedup afterwards")
    crawl.add_argument(
        "--allow-failures",
        action="store_true",
        help="exit 0 even if some sources failed (failures are recorded and printed)",
    )

    due = sub.add_parser(
        "crawl-due", help="is a crawl due? (scheduled workflow guard against double runs)"
    )
    due.add_argument("--min-hours", type=float, required=True, help="hours since the last crawl")
    due.add_argument("--github-output", type=Path, help="append due=true|false to this file")

    plan = sub.add_parser("crawl-plan", help="split active sources into shards (JSON)")
    plan.add_argument("--shards", type=int, required=True, metavar="N")
    plan.add_argument(
        "--recover-after-hours",
        type=float,
        metavar="H",
        help="first mark runs still 'running' after H hours as failed (killed jobs)",
    )
    plan.add_argument(
        "--github-output",
        type=Path,
        metavar="FILE",
        help="append matrix=... and started_at=... to FILE ($GITHUB_OUTPUT) and print a "
        "readable plan instead of JSON",
    )
    summary = sub.add_parser("crawl-summary", help="Markdown summary of recent fetch runs")
    summary.add_argument(
        "--since", type=_aware_datetime, required=True, metavar="ISO-TIME", help="UTC if no zone"
    )

    sub.add_parser("dedup", help="recompute cross-source duplicates (canonical_job_id)")
    fill = sub.add_parser("fill-rates", help="field fill rates of open postings per platform")
    fill.add_argument("--markdown", action="store_true", help="print a Markdown table")
    fill.add_argument("--strict", action="store_true", help="exit 1 if a required field has gaps")
    size = sub.add_parser("db-size", help="database and table sizes")
    size.add_argument("--markdown", action="store_true", help="print a Markdown table")
    size.add_argument("--warn-above-mb", type=float, metavar="MB", help="warn if larger")
    size.add_argument(
        "--fail-above-mb", type=float, metavar="MB", help="exit 1 if the database is larger"
    )
    shrink = sub.add_parser("db-compact", help="rebuild bloated tables (locks them briefly)")
    shrink.add_argument(
        "--above-mb", type=float, default=0, metavar="MB", help="only if the database is larger"
    )
    sub.add_parser(
        "db-security", help="audit RLS and grants (exit 1 if anon/authenticated can reach data)"
    )
    prune_cmd = sub.add_parser("prune", help="delete old closed postings, history and runs")
    prune_cmd.add_argument("--closed-days", type=int, metavar="N", help="closed > N days ago")
    prune_cmd.add_argument("--changes-days", type=int, metavar="N", help="job_changes > N days")
    prune_cmd.add_argument("--runs-days", type=int, metavar="N", help="fetch_runs > N days")
    sub.add_parser("schedule", help="crawl every active source on its interval, forever")
    return parser


def _id_list(value: str) -> list[int]:
    try:
        ids = [int(part) for part in value.replace(" ", "").split(",") if part]
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a comma-separated list of ids: {value!r}") from None
    return ids


def _aware_datetime(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO date/time: {value!r}") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _annotate(level: str, message: str) -> None:
    """Print to stderr, as a GitHub Actions annotation when running there."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{level}::{message}", file=sys.stderr)
    else:
        print(f"{level}: {message}", file=sys.stderr)


async def add_source(
    session_factory: async_sessionmaker[AsyncSession],
    registry: Registry,
    http: HttpClient,
    url: str,
    company_name: str | None,
    *,
    max_jobs: int | None = None,
    sync_max_jobs: bool = False,
) -> int:
    """Register the board at ``url`` (idempotent). ``sync_max_jobs`` (seed files): also
    set an existing board's ``max_jobs`` to ``max_jobs`` (None = the global cap)."""
    try:
        board = await registry.resolve_url(url, http)
    except FetchError as exc:
        print(f"error: could not inspect {url}: {exc}", file=sys.stderr)
        return 2
    if board is None:
        supported = ", ".join(registry.platforms) or "none yet"
        print(
            f"error: no supported platform found for {url!r} (supported: {supported})",
            file=sys.stderr,
        )
        return 2

    async with session_factory() as session:
        existing = await session.scalar(
            select(Source).where(
                Source.platform == board.platform,
                Source.board_identifier == board.board_identifier,
            )
        )
        if existing is not None:
            print(
                f"source already exists: id={existing.id} "
                f"({existing.platform}/{existing.board_identifier})"
            )
            if company_name and not existing.company_name:
                existing.company_name = company_name
                await session.commit()
                print(f"  company set to {company_name!r}")
            if sync_max_jobs and existing.max_jobs != max_jobs:
                existing.max_jobs = max_jobs
                await session.commit()
                print(f"  max_jobs set to {max_jobs if max_jobs is not None else 'the default'}")
            return 0

        connector_cls = registry.get(board.platform)
        if company_name is None:
            try:
                company_name = await connector_cls(http).fetch_company_name(board.board_identifier)
            except FetchError:
                company_name = None  # optional nicety; never block adding a source
        source = Source(
            platform=board.platform,
            board_identifier=board.board_identifier,
            base_url=connector_cls.board_url(board.board_identifier),
            company_name=company_name,
            active=True,
            max_jobs=max_jobs,
        )
        session.add(source)
        await session.commit()
        suffix = f" company={company_name!r}" if company_name else " (set --company-name)"
        print(f"added source id={source.id} ({source.platform}/{source.board_identifier}){suffix}")
        return 0


async def seed_demo(
    session_factory: async_sessionmaker[AsyncSession],
    registry: Registry,
    http: HttpClient,
    only: set[str] | None = None,
    platforms_file: Path = PLATFORMS_FILE,
) -> int:
    """Register every example board of every ``done`` platform (idempotent).

    Gives a fresh install a realistic index: two or more real employers per platform.
    Returns 1 if any example could not be registered (the others are still added).
    """
    failed = 0
    for platform in load_platforms(platforms_file):
        if platform.status != "done" or (only and platform.key not in only):
            continue
        companies = dict(platform.example_companies)
        for url in platform.examples:
            if await add_source(session_factory, registry, http, url, companies.get(url)) != 0:
                failed += 1
    if failed:
        print(f"seed-demo: {failed} example(s) could not be registered", file=sys.stderr)
    return 1 if failed else 0


def _demo_entries(path: Path) -> list[dict[str, Any]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    entries = data.get("sources") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f"{path}: expected a top-level 'sources:' list")
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
            raise ValueError(f"{path}: every source needs a 'url': {entry!r}")
        cap = entry.get("max_jobs")
        if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 1):
            raise ValueError(f"{path}: max_jobs must be a positive integer: {entry!r}")
    return entries


def load_demo_sources(path: Path) -> list[tuple[str, str | None]]:
    """``(url, company)`` pairs from a demo sources file (format: see
    coverage/demo_sources.yaml)."""
    result: list[tuple[str, str | None]] = []
    for entry in _demo_entries(path):
        company = entry.get("company")
        result.append((entry["url"], str(company) if company else None))
    return result


def load_demo_caps(path: Path) -> dict[str, int]:
    """``url -> max_jobs`` for the boards of a demo sources file that override
    ``MAX_JOBS_PER_SOURCE``."""
    return {e["url"]: e["max_jobs"] for e in _demo_entries(path) if e.get("max_jobs") is not None}


#: seed-demo --file fails only when more than this share of the boards fail to register.
SEED_MAX_FAILED_SHARE = 0.10


async def seed_from_file(
    session_factory: async_sessionmaker[AsyncSession],
    registry: Registry,
    http: HttpClient,
    path: Path,
) -> int:
    """Register every board listed in ``path`` (idempotent). Returns 1 only if more than
    ``SEED_MAX_FAILED_SHARE`` of them failed: a few boards that refuse us or no longer
    resolve must not block the crawl, a broken seed (most boards failing) must."""
    try:
        entries = load_demo_sources(path)
        caps = load_demo_caps(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    failed = 0
    for url, company in entries:
        added = await add_source(
            session_factory,
            registry,
            http,
            url,
            company,
            max_jobs=caps.get(url),
            sync_max_jobs=True,
        )
        if added != 0:
            failed += 1
    if not failed:
        return 0
    too_many = failed > SEED_MAX_FAILED_SHARE * len(entries)
    print(
        f"seed-demo: {failed} of {len(entries)} source(s) failed"
        + (f" (more than {SEED_MAX_FAILED_SHARE:.0%})" if too_many else ""),
        file=sys.stderr,
    )
    return 1 if too_many else 0


async def retire_sources(
    session_factory: async_sessionmaker[AsyncSession], registry: Registry, path: Path
) -> int:
    """Delete every board listed in ``path`` with its postings, history and runs (FK
    cascade). Idempotent: boards that are not registered are skipped. Used to make room
    in the size-capped demo database (docs/OPERATIONS.md#size-budget); the freed space is
    reused by new postings (no VACUUM FULL, which would need the table's size again)."""
    try:
        entries = load_demo_sources(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    deleted = jobs = 0
    async with session_factory() as session:
        for url, _ in entries:
            board = registry.detect(url)
            if board is None:
                print(f"retire-sources: no platform matches {url}", file=sys.stderr)
                continue
            source = await session.scalar(
                select(Source).where(
                    Source.platform == board.platform,
                    Source.board_identifier == board.board_identifier,
                )
            )
            if source is None:
                continue
            count = select(func.count()).where(Job.source_id == source.id)
            jobs += await session.scalar(count) or 0
            await session.execute(delete(Source).where(Source.id == source.id))
            deleted += 1
            print(f"retired source {source.id} ({board.platform}/{board.board_identifier})")
        await session.commit()
    print(f"retire-sources: deleted {deleted} source(s) with {jobs} posting(s)")
    return 0


async def pause_sources(
    session_factory: async_sessionmaker[AsyncSession], registry: Registry, path: Path
) -> int:
    """Stop crawling every board listed in ``path`` (``sources.active = false``); the
    source, its postings and its run history stay. Idempotent: boards that are not
    registered are skipped. For boards that refuse the hosted crawler."""
    try:
        entries = load_demo_sources(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    paused = 0
    async with session_factory() as session:
        for url, _ in entries:
            board = registry.detect(url)
            if board is None:
                print(f"pause-sources: no platform matches {url}", file=sys.stderr)
                continue
            source = await session.scalar(
                select(Source).where(
                    Source.platform == board.platform,
                    Source.board_identifier == board.board_identifier,
                )
            )
            if source is None or not source.active:
                continue
            source.active = False
            paused += 1
            print(f"paused source {source.id} ({board.platform}/{board.board_identifier})")
        await session.commit()
    print(f"pause-sources: deactivated {paused} source(s), nothing deleted")
    return 0


async def report_db_size(
    session_factory: async_sessionmaker[AsyncSession],
    markdown: bool,
    fail_above_mb: float | None,
    warn_above_mb: float | None = None,
) -> int:
    async with session_factory() as session:
        size = await db_size(session)
    print(render_db_size(size, markdown=markdown), end="")
    mb = size.database_mb
    if fail_above_mb is not None and mb > fail_above_mb:
        _annotate(
            "error",
            f"database is {mb:.1f} MB, above the {fail_above_mb:g} MB limit "
            "(see docs/OPERATIONS.md#size-budget)",
        )
        return 1
    if warn_above_mb is not None and mb > warn_above_mb:
        _annotate(
            "warning",
            f"database is {mb:.1f} MB, above the {warn_above_mb:g} MB warning level "
            "(see docs/OPERATIONS.md#size-budget)",
        )
    return 0


async def db_security(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        problems = await audit(session)
    for problem in problems:
        _annotate("error", f"db-security: {problem} (see docs/DEPLOY.md#database-access-lockdown)")
    if not problems:
        print("db-security: ok (RLS on every public table, nothing granted to anon/authenticated)")
    return 1 if problems else 0


async def run_prune(
    session_factory: async_sessionmaker[AsyncSession],
    closed_days: int | None,
    changes_days: int | None,
    runs_days: int | None,
) -> int:
    settings = get_settings()
    async with session_factory() as session:
        result = await prune(
            session,
            closed_job_days=closed_days
            if closed_days is not None
            else settings.closed_job_retention_days,
            job_change_days=changes_days
            if changes_days is not None
            else settings.job_change_retention_days,
            fetch_run_days=runs_days
            if runs_days is not None
            else settings.fetch_run_retention_days,
        )
        compacted = await compact_descriptions(
            session, settings.description_html_max_chars, settings.description_text_max_chars
        )
        if compacted.jobs or compacted.job_changes:  # one-off after the limits changed
            bind = session.bind
            assert isinstance(bind, AsyncEngine)
            await vacuum_full(bind)
    print(
        f"prune: deleted {result.jobs} closed postings, {result.job_changes} job_changes, "
        f"{result.fetch_runs} fetch_runs; trimmed {compacted.jobs} descriptions, "
        f"{compacted.job_changes} job_changes values"
    )
    return 0


async def run_trim_to_caps(
    session_factory: async_sessionmaker[AsyncSession], engine: AsyncEngine
) -> int:
    async with session_factory() as session:
        deleted = await trim_to_caps(session, get_settings().max_jobs_per_source)
        if deleted:
            await run_dedup(session)
    if deleted:
        await vacuum(engine)
    print(f"trim-to-cap: deleted {deleted} open posting(s) beyond their board's cap")
    return 0


async def run_compact(engine: AsyncEngine, above_mb: float) -> int:
    report = await compact(engine, above_mb)
    if report is None:
        print(f"db-compact: database is not above {above_mb:g} MB, nothing to do")
        return 0
    print(report.breakdown)
    print(render_db_size(report.before), end="")
    print(f"db-compact: {report.before.database_mb:.1f} MB -> {report.after.database_mb:.1f} MB")
    return 0


async def set_company(
    session_factory: async_sessionmaker[AsyncSession], source_id: int, name: str
) -> int:
    """Set ``sources.company_name``. Jobs whose platform gives no company name pick it up
    on the next crawl; those changes are recorded with ``cause = 'local'``."""
    name = name.strip()
    if not name:
        print("error: company name must not be empty", file=sys.stderr)
        return 2
    async with session_factory() as session:
        source = await session.get(Source, source_id)
        if source is None:
            print(f"error: source {source_id} does not exist", file=sys.stderr)
            return 2
        old = source.company_name
        source.company_name = name
        await session.commit()
    print(
        f"source {source_id} ({source.platform}/{source.board_identifier}): company "
        f"{old!r} -> {name!r}; applied to its jobs on the next crawl"
    )
    return 0


async def crawl(
    session_factory: async_sessionmaker[AsyncSession],
    registry: Registry,
    http: HttpClient,
    source_id: int | None,
    *,
    source_ids: list[int] | None = None,
    deadline_minutes: float | None = None,
    run_dedup_after: bool = True,
    allow_failures: bool = False,
) -> int:
    """Crawl ``source_id``, the ``source_ids`` list, or (both None) every active source."""
    async with session_factory() as session:
        if source_ids is not None:
            known = set(
                (await session.scalars(select(Source.id).where(Source.id.in_(source_ids)))).all()
            )
            if missing := [sid for sid in source_ids if sid not in known]:
                print(f"error: unknown source ids: {missing}", file=sys.stderr)
                return 2
            ids = source_ids
        elif source_id is None:
            ids = await active_source_ids(session)
        else:
            if await session.get(Source, source_id) is None:
                print(f"error: source {source_id} does not exist", file=sys.stderr)
                return 2
            ids = [source_id]
    if not ids:
        print("no sources to crawl")
        return 0

    results = await crawl_sources(
        ids,
        session_factory=session_factory,
        http=http,
        concurrency=get_settings().crawl_concurrency,
        registry=registry,
        deadline_seconds=deadline_minutes * 60 if deadline_minutes else None,
    )
    for result in results:
        print(_format_result(result))
    ok = sum(r.status is FetchStatus.SUCCESS for r in results)
    failed = len(results) - ok
    print(f"crawl: {ok} succeeded, {failed} failed", flush=True)
    if run_dedup_after and ok:
        await dedup(session_factory)
    if failed and allow_failures:
        _annotate("warning", f"{failed} of {len(results)} source(s) failed (see the log)")
        return 0
    return 1 if failed else 0


async def crawl_due(
    session_factory: async_sessionmaker[AsyncSession],
    min_hours: float,
    github_output: Path | None = None,
    now: datetime | None = None,
) -> int:
    """Print (and write to ``$GITHUB_OUTPUT``) ``due=true`` when the latest crawl started
    at least ``min_hours`` ago (or never ran). The workflow's cron fires more often than
    the crawl interval because GitHub delays or drops scheduled events; this keeps the
    actual cadence at about ``min_hours``."""
    now = now or datetime.now(UTC)
    async with session_factory() as session:
        last = await session.scalar(select(func.max(FetchRun.started_at)))
    due = last is None or now - last >= timedelta(hours=min_hours)
    age = "never" if last is None else f"{(now - last).total_seconds() / 3600:.1f} h ago"
    print(f"due={'true' if due else 'false'} (last crawl started {age}, interval {min_hours:g} h)")
    if github_output is not None:
        with github_output.open("a", encoding="utf-8") as f:
            f.write(f"due={'true' if due else 'false'}\n")
    return 0


async def crawl_plan(
    session_factory: async_sessionmaker[AsyncSession],
    shards: int,
    recover_after_hours: float | None,
    github_output: Path | None = None,
) -> int:
    """Print ``{"started_at": ..., "matrix": {"include": [{"shard", "ids", ...}]}}``.

    Shards without sources are left out of the matrix (GitHub refuses an empty one, so
    with no active sources there is one shard with ``ids == ""``)."""
    if shards < 1:
        print("error: --shards must be >= 1", file=sys.stderr)
        return 2
    started_at = datetime.now(UTC)
    async with session_factory() as session:
        if recover_after_hours is not None:
            recovered = await recover_abandoned_runs(session, timedelta(hours=recover_after_hours))
            if recovered:
                _annotate("warning", f"marked {recovered} abandoned 'running' run(s) as failed")
        estimates = await source_estimates(session)
    plan = [s for s in plan_shards(estimates, shards) if s.source_ids]
    include = [
        {
            "shard": shard.index,
            "ids": ",".join(map(str, shard.source_ids)),
            "sources": len(shard.source_ids),
            "platforms": " ".join(shard.platforms),
            "estimated_minutes": round(shard.estimated_seconds / 60, 1),
        }
        for shard in plan
    ] or [{"shard": 1, "ids": "", "sources": 0, "platforms": "", "estimated_minutes": 0}]
    output = {"started_at": started_at.isoformat(), "matrix": {"include": include}}
    if github_output is None:
        print(json.dumps(output, separators=(",", ":")))
        return 0
    with github_output.open("a", encoding="utf-8") as out:
        out.write(f"matrix={json.dumps(output['matrix'], separators=(',', ':'))}\n")
        out.write(f"started_at={output['started_at']}\n")
    for shard in include:
        print(
            f"shard {shard['shard']}: {shard['sources']} sources, "
            f"~{shard['estimated_minutes']} min: {shard['platforms']}"
        )
    return 0


async def report_crawl_summary(
    session_factory: async_sessionmaker[AsyncSession], since: datetime
) -> int:
    async with session_factory() as session:
        summary = await crawl_summary(session, since)
    print(render_summary(summary), end="")
    return 0


async def dedup(session_factory: async_sessionmaker[AsyncSession]) -> int:
    window = timedelta(days=get_settings().dedup_date_window_days)
    async with session_factory() as session:
        result = await run_dedup(session, window=window)
    print(
        f"dedup: {result.postings} postings -> {result.openings} openings "
        f"({result.updated} updated)"
    )
    return 0


async def report_fill_rates(
    session_factory: async_sessionmaker[AsyncSession], markdown: bool, strict: bool
) -> int:
    async with session_factory() as session:
        rows = await fill_rates(session)
    print(render_markdown(rows) if markdown else render_text(rows), end="")
    return 1 if strict and any(r.gaps() for r in rows) else 0


async def schedule(
    session_factory: async_sessionmaker[AsyncSession], registry: Registry, http: HttpClient
) -> int:
    """Run the crawl scheduler until SIGINT/SIGTERM."""
    scheduler = CrawlScheduler(session_factory, http, get_settings(), registry)
    await scheduler.recover_abandoned_runs()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    scheduler.start()
    print("scheduler started; Ctrl+C to stop", flush=True)
    await stop.wait()
    print("stopping scheduler", flush=True)
    await scheduler.stop()
    return 0


def _format_result(r: CrawlResult) -> str:
    if r.status is FetchStatus.FAILED:
        return f"source {r.source_id}: FAILED (run {r.fetch_run_id}): {r.error}"
    return (
        f"source {r.source_id}: ok (run {r.fetch_run_id}) found={r.jobs_found} "
        f"new={r.jobs_new} updated={r.jobs_updated} closed={r.jobs_closed}"
    )


async def _run(args: argparse.Namespace, registry: Registry) -> int:
    engine = create_engine()
    try:
        session_factory = create_session_factory(engine)
        if args.command == "set-company":
            return await set_company(session_factory, args.source_id, args.name)
        if args.command == "dedup":
            return await dedup(session_factory)
        if args.command == "fill-rates":
            return await report_fill_rates(session_factory, args.markdown, args.strict)
        if args.command == "db-size":
            return await report_db_size(
                session_factory, args.markdown, args.fail_above_mb, args.warn_above_mb
            )
        if args.command == "db-compact":
            return await run_compact(engine, args.above_mb)
        if args.command == "db-security":
            return await db_security(session_factory)
        if args.command == "crawl-due":
            return await crawl_due(session_factory, args.min_hours, args.github_output)
        if args.command == "crawl-plan":
            return await crawl_plan(
                session_factory, args.shards, args.recover_after_hours, args.github_output
            )
        if args.command == "crawl-summary":
            return await report_crawl_summary(session_factory, args.since)
        if args.command == "pause-sources":
            return await pause_sources(session_factory, registry, args.file)
        if args.command == "trim-to-cap":
            return await run_trim_to_caps(session_factory, engine)
        if args.command == "retire-sources":
            return await retire_sources(session_factory, registry, args.file)
        if args.command == "prune":
            return await run_prune(
                session_factory, args.closed_days, args.changes_days, args.runs_days
            )
        async with HttpClient.from_settings() as http:
            if args.command == "schedule":
                return await schedule(session_factory, registry, http)
            if args.command == "seed-demo" and args.file:
                return await seed_from_file(session_factory, registry, http, args.file)
            if args.command == "seed-demo":
                only = set(args.platform) if args.platform else None
                return await seed_demo(session_factory, registry, http, only)
            if args.command == "check-pending":
                checked = await process_pending(session_factory, registry, http, args.limit)
                print(f"check-pending: {checked} queued URL(s) checked")
                return 0
            if args.command == "add-source":
                return await add_source(
                    session_factory, registry, http, args.url, args.company_name
                )
            return await crawl(
                session_factory,
                registry,
                http,
                None if args.all else args.source_id,
                source_ids=args.ids,
                deadline_minutes=args.deadline_minutes,
                run_dedup_after=not args.no_dedup,
                allow_failures=args.allow_failures,
            )
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None, registry: Registry | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(level=get_settings().log_level)
    return asyncio.run(_run(args, registry or default_registry()))
