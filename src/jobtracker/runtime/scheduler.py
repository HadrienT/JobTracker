"""One source's collection cycle — blueprint/05-SEQUENCES.md §1, blueprint/wp/WP08-runtime.md §3.

Cadence has two independent layers: `configs/sources.yaml`'s `interval_min`
decides how often the *source* itself is even looked at (the caller's job —
see `cli.py`), while a board's registry `priority` decides how often *that
company* is actually fetched once its source is due (this module's job:
priority 1 every cycle, 2 daily, 3 weekly). Board order is reshuffled every
cycle so a fixed alphabetical order never lets late-alphabet companies be
the ones that silently starve when a request budget runs out.
"""

import random
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from ulid import ULID

from jobtracker.collect.ats.ashby import AshbyCollector
from jobtracker.collect.ats.greenhouse import GreenhouseCollector
from jobtracker.collect.ats.lever import LeverCollector
from jobtracker.collect.ats.personio import PersonioCollector
from jobtracker.collect.ats.recruitee import RecruiteeCollector
from jobtracker.collect.ats.smartrecruiters import SmartRecruitersCollector
from jobtracker.collect.ats.workable import WorkableCollector
from jobtracker.collect.ats.workday import KnownWorkdaySummary, WorkdayCollector
from jobtracker.collect.base import Collector, ReusesDescriptions
from jobtracker.collect.custom import CustomCollector, KnownCustomPosting
from jobtracker.collect.http import HttpClient, PolicedHttpSession, SourcesConfig
from jobtracker.core.clock import utc_now
from jobtracker.core.enums import AGGREGATOR_SOURCES, Source, Tier, Track
from jobtracker.core.errors import BoardNotFound, CollectError, SourceBlocked, SourceUnavailable
from jobtracker.core.geo import GeoIndex
from jobtracker.core.hashing import content_hash
from jobtracker.core.logging import get_logger
from jobtracker.core.models import BREAKER_OPEN, Board, RawPosting, SourceRun
from jobtracker.match.profile import Profile
from jobtracker.normalize.taxonomy import Taxonomy
from jobtracker.runtime.breaker import BreakerStatus, compute_state
from jobtracker.runtime.pipeline import ingest
from jobtracker.runtime.residual import LlmClientConfig
from jobtracker.store.postings import deactivate_missing, deactivate_unseen, known_descriptions
from jobtracker.store.runs import last_run_at_for_board, recent_runs, record_run

_logger = get_logger(__name__)

DEFAULT_COLLECTORS: dict[Source, Collector] = {
    Source.GREENHOUSE: GreenhouseCollector(),
    Source.LEVER: LeverCollector(),
    Source.ASHBY: AshbyCollector(),
    Source.SMARTRECRUITERS: SmartRecruitersCollector(),
    Source.WORKABLE: WorkableCollector(),
    Source.RECRUITEE: RecruiteeCollector(),
    Source.PERSONIO: PersonioCollector(),
    Source.WORKDAY: WorkdayCollector(),
    Source.CUSTOM: CustomCollector(),
}

_PRIORITY_INTERVALS = {2: timedelta(days=1), 3: timedelta(days=7)}
_BREAKER_HISTORY_DEPTH = 50
# An aggregator posting not listed for this long is taken as closed. LinkedIn's queries look
# at the past week only (configs/aggregators.yaml), so a still-open role drops out of them
# after a week; three more cover the usual month a posting stays up.
AGGREGATOR_POSTING_TTL = timedelta(days=21)
# How many blocked boards (403/429) end a source's cycle. On a shared API the first one
# means the whole source is refused. `custom` boards are each another company's site: a
# wall there says nothing of the next board, so it never ends the cycle. Workday tenants
# have hosts of their own (`<tenant>.wdN.myworkdayjobs.com`) but sit behind one shared
# edge: one wall can be a single tenant's, a second in the same cycle is the edge refusing
# us, and every further request only prolongs the penalty (#21: 70 refused requests a run
# for nine days, while the one or two tenants that still answered kept the run `ok`).
_DEFAULT_BLOCKS_TO_STOP = 1
_BLOCKS_TO_STOP: Mapping[Source, int | None] = {Source.CUSTOM: None, Source.WORKDAY: 2}


@dataclass
class _Stats:
    fetched: int = 0
    new: int = 0
    updated: int = 0
    aliased: int = 0
    rejected: int = 0

    def add(self, other: "_Stats") -> None:
        self.fetched += other.fetched
        self.new += other.new
        self.updated += other.updated
        self.aliased += other.aliased
        self.rejected += other.rejected


@dataclass
class CycleContext:
    """Everything one source's cycle needs, gathered once by the caller."""

    sources_config: SourcesConfig
    taxonomy: Taxonomy
    geo: GeoIndex
    profile: Profile
    user_agent: str
    llm: LlmClientConfig | None = None
    # Aggregator hooks (WP13) — inert defaults, so an ATS-only run is unchanged.
    client_factories: Mapping[Source, Callable[[], HttpClient]] = field(default_factory=dict)
    resolve_employer: Callable[[RawPosting], RawPosting] = lambda raw: raw
    collectors: dict[Source, Collector] = field(default_factory=lambda: dict(DEFAULT_COLLECTORS))
    # The searches beside the quant feed (configs/tracks.yaml), scored by runtime.tracks.
    tracks: Mapping[Track, Profile] = field(default_factory=dict)


def _with_known_descriptions(
    conn: sqlite3.Connection, source: Source, collector: Collector
) -> Collector:
    """Hand a one-request-per-description collector what the store already holds.

    `collect` has no store access (contract D5), so the runtime is where a previous
    cycle's descriptions reach it: an unchanged posting then costs no detail request.
    """
    if isinstance(collector, WorkdayCollector):
        return WorkdayCollector(
            known={
                (slug, job_id): KnownWorkdaySummary(
                    summary_hash=content_hash(title, "", location), description_raw=description
                )
                for slug, job_id, title, location, description in known_descriptions(conn, source)
            }
        )
    if isinstance(collector, CustomCollector):
        return CustomCollector(
            known={
                (slug, job_id): KnownCustomPosting(title, location, description)
                for slug, job_id, title, location, description in known_descriptions(conn, source)
            }
        )
    if isinstance(collector, ReusesDescriptions):
        return collector.with_known_descriptions(
            {
                job_id: description
                for _, job_id, _, _, description in known_descriptions(conn, source)
            }
        )
    return collector


def is_board_due(conn: sqlite3.Connection, board: Board, *, now: datetime) -> bool:
    if board.priority <= 1:
        return True
    last = last_run_at_for_board(conn, board.source, board.company_slug)
    if last is None:
        return True
    return now - last >= _PRIORITY_INTERVALS.get(board.priority, timedelta(0))


def run_source_cycle(
    conn: sqlite3.Connection,
    source: Source,
    boards: list[Board],
    *,
    ctx: CycleContext,
    force: bool = False,
) -> SourceRun:
    """Run one full cycle for `source` over `boards` (already filtered to that source).

    Always writes an aggregate `source_runs` row (company_slug=None) and,
    for every board actually attempted, a per-board row too — `store.health`
    reads the aggregate rows for breaker/watchdog purposes and the per-board
    rows for the boards_ok/boards_error counts.

    `force` ignores the per-board cadence (`is_board_due`): a by-hand `collect --force` means
    "look at everything now". It never overrides the circuit breaker.
    """
    now = utc_now()
    run_id = str(ULID())
    breaker = compute_state(
        [
            r
            for r in recent_runs(conn, source, limit=_BREAKER_HISTORY_DEPTH)
            if r.company_slug is None
        ],
        now=now,
    )

    if breaker.status == BreakerStatus.OPEN:
        _logger.info("scheduler_source_skipped", source=source.value, run_id=run_id)
        run = _make_run(
            run_id, source, None, now, _Stats(), 0, status="skipped", error_kind=BREAKER_OPEN
        )
        record_run(conn, run)
        conn.commit()
        return run

    due = [b for b in boards if b.enabled and (force or is_board_due(conn, b, now=now))]
    random.shuffle(due)
    if breaker.status == BreakerStatus.HALF_OPEN and due:
        due = [random.choice(due)]

    collector = _with_known_descriptions(conn, source, ctx.collectors[source])
    http_config = ctx.sources_config.for_source(source)
    client_factory: Callable[[], HttpClient] = ctx.client_factories.get(source, httpx.Client)
    session = PolicedHttpSession(
        client=client_factory(), config=http_config, user_agent=ctx.user_agent
    )

    totals = _Stats()
    requests_made = 0
    blocked = False
    blocked_boards = 0
    blocks_to_stop = _BLOCKS_TO_STOP.get(source, _DEFAULT_BLOCKS_TO_STOP)
    any_attempt_succeeded = False
    listed_any = False

    for board in due:
        try:
            result = collector.fetch(board, session)
        except SourceBlocked as exc:
            _logger.warning(
                "collect_source_blocked",
                source=source.value,
                company_slug=board.company_slug,
                detail=str(exc),
            )
            record_run(
                conn,
                _make_run(
                    run_id,
                    source,
                    board.company_slug,
                    now,
                    _Stats(),
                    0,
                    status="blocked",
                    error_kind="SourceBlocked",
                ),
            )
            conn.commit()
            blocked_boards += 1
            if blocks_to_stop is None or blocked_boards < blocks_to_stop:
                continue  # that wall may be one company's: the next board is another site
            blocked = True
            break
        except (SourceUnavailable, BoardNotFound, CollectError) as exc:
            _logger.error(
                "collect_board_failed",
                source=source.value,
                company_slug=board.company_slug,
                error_kind=type(exc).__name__,
            )
            record_run(
                conn,
                _make_run(
                    run_id,
                    source,
                    board.company_slug,
                    now,
                    _Stats(),
                    0,
                    status="error",
                    error_kind=type(exc).__name__,
                ),
            )
            conn.commit()
            continue

        if result.truncated and not result.postings:
            # The run's request budget ran out before this board listed a single posting: it
            # was not asked, so it is no `empty` board, and a row for it would push its next
            # turn a cadence away. The boards left in `due` would starve the same way, so the
            # cycle ends here; they stay due for the next one.
            _logger.warning(
                "collect_board_starved",
                source=source.value,
                company_slug=board.company_slug,
                boards_left=len(due) - due.index(board),
            )
            break

        any_attempt_succeeded = True
        requests_made += result.requests_made
        board_stats = _Stats()
        for collected in result.postings:
            raw = ctx.resolve_employer(collected)
            outcome = ingest(
                conn,
                raw,
                taxonomy=ctx.taxonomy,
                geo=ctx.geo,
                profile=ctx.profile,
                hq_country=board.hq_country,
                llm=ctx.llm,
            )
            board_stats.fetched += 1
            if outcome.outcome == "new":
                board_stats.new += 1
            elif outcome.outcome == "updated":
                board_stats.updated += 1
            elif outcome.outcome == "aliased":
                board_stats.aliased += 1
            if outcome.tier == Tier.REJECTED:
                board_stats.rejected += 1

        listed_any = listed_any or bool(result.postings)
        if result.postings and not result.truncated:
            # blueprint/05-SEQUENCES.md §4: only a *non-empty* result may
            # deactivate postings absent from it — a zero-offer response
            # never deactivates anything, indistinguishable as it is from a
            # broken token. Nor may a truncated one: a posting the budget kept
            # this cycle from reaching is not a posting that closed.
            seen_ids = {posting.source_job_id for posting in result.postings}
            deactivate_missing(conn, source, board.company_slug, seen_ids)

        totals.add(board_stats)
        board_status = "ok" if result.postings else "empty"
        record_run(
            conn,
            _make_run(
                run_id,
                source,
                board.company_slug,
                now,
                board_stats,
                result.requests_made,
                status=board_status,
                error_kind=None,
            ),
        )
        conn.commit()

    if source in AGGREGATOR_SOURCES and listed_any:
        # An aggregator's postings belong to its employers, not to the search that listed
        # them, so `deactivate_missing` never reaches them: one not seen for a while has
        # closed. Only after a cycle that listed something — a blocked one proves nothing.
        deactivate_unseen(conn, source, before=now - AGGREGATOR_POSTING_TTL)
        conn.commit()

    # A rendering client holds a browser process; `httpx.Client` a connection pool.
    close = getattr(session.client, "close", None)
    if callable(close):
        close()

    # Every board refused, even below the stop threshold (the half-open probe is one board):
    # the source is walled off, and an `error` here would close the breaker again.
    blocked = blocked or (blocked_boards > 0 and not any_attempt_succeeded)
    aggregate_status = _aggregate_status(blocked, any_attempt_succeeded, totals, bool(due))
    aggregate = _make_run(
        run_id, source, None, now, totals, requests_made, status=aggregate_status, error_kind=None
    )
    record_run(conn, aggregate)
    conn.commit()
    return aggregate


def _aggregate_status(
    blocked: bool, any_success: bool, totals: _Stats, had_due_boards: bool
) -> str:
    if blocked:
        return "blocked"
    if not had_due_boards:
        return "skipped"  # no board's turn: nothing was asked, so silence says nothing
    if not any_success:
        return "error"
    return "ok" if totals.fetched > 0 else "empty"


def _make_run(  # noqa: PLR0917 — one positional per SourceRun field it's assembling
    run_id: str,
    source: Source,
    company_slug: str | None,
    started_at: datetime,
    stats: _Stats,
    requests_made: int,
    *,
    status: str,
    error_kind: str | None,
) -> SourceRun:
    return SourceRun(
        run_id=run_id,
        source=source,
        company_slug=company_slug,
        started_at=started_at,
        ended_at=utc_now(),
        fetched=stats.fetched,
        new=stats.new,
        updated=stats.updated,
        aliased=stats.aliased,
        rejected=stats.rejected,
        requests_made=requests_made,
        status=status,
        error_kind=error_kind,
    )
