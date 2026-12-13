"""Posting repository: upsert, dedup resolution, keyset pagination, favorites.

blueprint/03-INTERFACES.md §3.5 pins ``PostingFilter``, ``SortKey``, ``Page``
and this module's four public functions exactly; the API (WP07) imports
``PostingFilter`` from here rather than redefining it.
"""

import base64
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from itertools import groupby

from pydantic import BaseModel
from ulid import ULID

from jobtracker.core.clock import utc_now
from jobtracker.core.enums import (
    AGGREGATOR_SOURCES,
    ApplicationStatus,
    RemoteMode,
    RoleFamily,
    Seniority,
    Source,
    Tier,
    Track,
    Triage,
    VisaStatus,
)
from jobtracker.core.errors import StorageError
from jobtracker.core.models import (
    Compensation,
    Location,
    MatchVerdict,
    Posting,
    RawPosting,
    Reason,
)


class PostingFilter(BaseModel, frozen=True):
    """The filtering contract, shared between the API and the store — one place only."""

    countries: frozenset[str] = frozenset()
    cities: frozenset[str] = frozenset()
    # One precise location, `(country, city)`: matches a posting only when a *single*
    # location row carries both — unlike `countries` + `cities`, which are two independent
    # tests. This is what a map pin selects (London GB is not London CA).
    place: tuple[str, str] | None = None
    # Application tracking: only postings in one of these states. Asking for a state also
    # lifts the "active only" rule — an application outlives the offer that opened it.
    statuses: frozenset[ApplicationStatus] = frozenset()
    companies: frozenset[str] = frozenset()
    sectors: frozenset[str] = frozenset()
    sources: frozenset[Source] = frozenset()
    role_families: frozenset[RoleFamily] = frozenset()
    seniorities: frozenset[Seniority] = frozenset()
    remote_modes: frozenset[RemoteMode] = frozenset()
    tech_all: frozenset[str] = frozenset()
    tech_any: frozenset[str] = frozenset()
    visa: frozenset[VisaStatus] = frozenset()
    min_score: int = 0
    tiers: frozenset[Tier] = frozenset()
    # Why the pipeline set a posting aside — `match.rules.REJECTION_REASONS`. Narrows the
    # rejected tier; a posting of any other tier has no reason and never matches.
    rejection_reasons: frozenset[str] = frozenset()
    posted_within_days: int | None = None
    query: str | None = None
    favorites_only: bool = False
    include_hidden: bool = False
    # None is the main feed: postings not triaged yet. A value is that verdict's own list.
    triage: Triage | None = None
    # None is the quant feed. A track (blueprint/wp/WP20-tracks.md) reads score, tier and
    # rejection reason from `track_verdicts`, and lists only the postings that have a row there.
    track: Track | None = None


class SortKey(StrEnum):
    SCORE = "score"
    POSTED = "posted"
    SEEN = "seen"
    COMPANY = "company"
    CLOSES = "closes"


class PostingRow(BaseModel, frozen=True):
    """One feed row — WP07 maps this to the API's ``PostingOut``."""

    posting_id: str
    company_slug: str
    company_name: str
    sector: str
    source: Source
    url: str
    title: str
    title_raw: str
    role_family: RoleFamily
    seniority: Seniority
    min_years: int | None
    phd_required: bool
    locations: tuple[Location, ...]
    compensation: Compensation
    visa_sponsorship: VisaStatus
    visa_evidence: str | None
    tech: frozenset[str]
    posted_at_raw: str | None
    first_seen_at_raw: str
    last_seen_at_raw: str
    closes_at_raw: str | None
    score: int
    tier: Tier
    rejection_reason: str | None
    alias_count: int
    is_favorite: bool
    is_hidden: bool
    triage: Triage | None
    application_status: ApplicationStatus | None
    note: str


class Page(BaseModel, frozen=True):
    items: tuple[PostingRow, ...]
    next_cursor: str | None


class PostingAliasRow(BaseModel, frozen=True):
    """One `posting_aliases` row — a republication of a canonical posting."""

    source: Source
    source_job_id: str
    url: str
    seen_at: str


# (SQL column expression, direction). Every entry gets `posting_id` appended
# as its tie-breaker in that same direction — blueprint/04-DATA-MODEL.md §4.
_SORT_COLUMNS: dict[SortKey, tuple[str, str]] = {
    SortKey.SCORE: ("p.score", "DESC"),
    SortKey.POSTED: ("p.posted_at", "DESC"),
    SortKey.SEEN: ("p.first_seen_at", "DESC"),
    SortKey.COMPANY: ("p.company_slug", "ASC"),
    SortKey.CLOSES: ("p.closes_at", "ASC"),
}


def _encode_cursor(sort_value: object, posting_id: str) -> str:
    payload = json.dumps([sort_value, posting_id])
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[object, str]:
    try:
        payload = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        value, posting_id = json.loads(payload)
        if not isinstance(posting_id, str):
            raise ValueError("cursor posting_id must be a string")
        return value, posting_id
    except Exception as exc:
        raise StorageError(f"invalid pagination cursor: {cursor!r}") from exc


def _keyset_predicate(
    column: str, direction: str, cursor_value: object, cursor_id: str
) -> tuple[str, list[object]]:
    """A NULLS-LAST-aware keyset predicate: 'rows strictly after (value, id)'."""
    op = "<" if direction == "DESC" else ">"
    if cursor_value is None:
        return f"({column} IS NULL AND p.posting_id {op} ?)", [cursor_id]
    sql = (
        f"(({column} IS NOT NULL AND ({column} {op} ? "
        f"OR ({column} = ? AND p.posting_id {op} ?))) OR {column} IS NULL)"
    )
    return sql, [cursor_value, cursor_value, cursor_id]


def _order_by(column: str, direction: str) -> str:
    # NULLS LAST explicitly: SQLite defaults to NULLS FIRST on ASC (would put
    # every posting with no closes_at at the head of "closing soon" — the
    # exact inverse of what was asked, blueprint/wp/WP02-store.md §2). DESC
    # already defaults to NULLS LAST; spelling it out here too documents the
    # intent instead of relying on an implementation default.
    return f"{column} {direction} NULLS LAST, p.posting_id {direction}"


def _sort_column(sort: SortKey, flt: PostingFilter) -> tuple[str, str]:
    column, direction = _SORT_COLUMNS[sort]
    if sort is SortKey.SCORE:
        column = _verdict_columns(flt)[0]
    return column, direction


def _verdict_columns(flt: PostingFilter) -> tuple[str, str, str]:
    """(score, tier, rejection_reason) as SQL expressions, for the feed `flt` reads."""
    if flt.track is not None:
        return "tv.score", "tv.tier", "tv.rejection_reason"
    return (
        "p.score",
        "p.tier",
        "(SELECT v.rejection_reason FROM verdicts v WHERE v.posting_id = p.posting_id)",
    )


def scoring_join(flt: PostingFilter) -> tuple[str, list[object]]:
    """The join a track's feed needs, placed right after the `companies` join; '' otherwise."""
    if flt.track is None:
        return "", []
    return (
        "JOIN track_verdicts tv ON tv.posting_id = p.posting_id AND tv.track = ?",
        [flt.track.value],
    )


def requires_active(flt: PostingFilter) -> bool:
    """Closed offers leave the feed — except the ones you flagged, triaged or applied to."""
    return not flt.favorites_only and not flt.statuses and flt.triage is None


def filter_clauses(flt: PostingFilter) -> tuple[list[str], list[object]]:
    clauses: list[str] = []
    params: list[object] = []

    def _in(column: str, values: frozenset[str]) -> None:
        if not values:
            return
        placeholders = ",".join("?" for _ in values)
        clauses.append(f"{column} IN ({placeholders})")
        params.extend(sorted(values))

    if flt.countries:
        placeholders = ",".join("?" for _ in flt.countries)
        clauses.append(
            f"EXISTS (SELECT 1 FROM posting_locations pl WHERE pl.posting_id = p.posting_id "
            f"AND pl.country IN ({placeholders}))"
        )
        params.extend(sorted(flt.countries))
    if flt.cities:
        placeholders = ",".join("?" for _ in flt.cities)
        clauses.append(
            f"EXISTS (SELECT 1 FROM posting_locations pl WHERE pl.posting_id = p.posting_id "
            f"AND pl.city IN ({placeholders}))"
        )
        params.extend(sorted(flt.cities))
    if flt.place is not None:
        clauses.append(
            "EXISTS (SELECT 1 FROM posting_locations pl WHERE pl.posting_id = p.posting_id "
            "AND pl.country = ? AND pl.city = ?)"
        )
        params.extend(flt.place)
    if flt.remote_modes:
        placeholders = ",".join("?" for _ in flt.remote_modes)
        clauses.append(
            f"EXISTS (SELECT 1 FROM posting_locations pl WHERE pl.posting_id = p.posting_id "
            f"AND pl.remote_mode IN ({placeholders}))"
        )
        params.extend(sorted(v.value for v in flt.remote_modes))

    _in("p.company_slug", flt.companies)
    if flt.sectors:
        placeholders = ",".join("?" for _ in flt.sectors)
        clauses.append(f"c.sector IN ({placeholders})")
        params.extend(sorted(flt.sectors))
    _in("p.source", frozenset(v.value for v in flt.sources))
    _in("p.role_family", frozenset(v.value for v in flt.role_families))
    _in("p.seniority", frozenset(v.value for v in flt.seniorities))
    _in("p.visa_sponsorship", frozenset(v.value for v in flt.visa))
    score_col, tier_col, _ = _verdict_columns(flt)
    _in(tier_col, frozenset(v.value for v in flt.tiers))
    if flt.rejection_reasons:
        placeholders = ",".join("?" for _ in flt.rejection_reasons)
        if flt.track is not None:
            clauses.append(f"tv.rejection_reason IN ({placeholders})")
        else:
            clauses.append(
                "p.posting_id IN (SELECT posting_id FROM verdicts "
                f"WHERE rejection_reason IN ({placeholders}))"
            )
        params.extend(sorted(flt.rejection_reasons))

    if flt.tech_any:
        placeholders = ",".join("?" for _ in flt.tech_any)
        clauses.append(
            f"p.posting_id IN (SELECT posting_id FROM posting_tech WHERE tech IN ({placeholders}))"
        )
        params.extend(sorted(flt.tech_any))
    if flt.tech_all:
        placeholders = ",".join("?" for _ in flt.tech_all)
        clauses.append(
            "p.posting_id IN (SELECT posting_id FROM posting_tech "
            f"WHERE tech IN ({placeholders}) GROUP BY posting_id "
            f"HAVING COUNT(DISTINCT tech) = ?)"
        )
        params.extend(sorted(flt.tech_all))
        params.append(len(flt.tech_all))

    if flt.min_score:
        clauses.append(f"{score_col} >= ?")
        params.append(flt.min_score)

    if flt.posted_within_days is not None:
        clauses.append(
            "(CASE WHEN p.posted_at IS NOT NULL AND p.posted_at < p.first_seen_at "
            "THEN p.posted_at ELSE p.first_seen_at END) >= datetime(?, ?)"
        )
        params.extend([utc_now().isoformat(), f"-{flt.posted_within_days} days"])

    if flt.query:
        clauses.append(
            "p.posting_id IN (SELECT posting_id FROM posting_search_text "
            "WHERE rowid IN (SELECT rowid FROM postings_fts WHERE postings_fts MATCH ?))"
        )
        params.append(flt.query)

    if flt.statuses:
        placeholders = ",".join("?" for _ in flt.statuses)
        clauses.append(f"uf.application_status IN ({placeholders})")
        params.extend(sorted(status.value for status in flt.statuses))
    elif flt.triage is None and not flt.favorites_only:
        # The main feed is what is still to be decided on: a posting you applied to has
        # left it, and is read back by filtering on its status.
        clauses.append("uf.application_status IS NULL")
    if flt.favorites_only:
        clauses.append("uf.is_favorite = 1")
    if not flt.include_hidden:
        clauses.append("COALESCE(uf.is_hidden, 0) = 0")
    if flt.triage is None:
        clauses.append("uf.triage IS NULL")
    else:
        clauses.append("uf.triage = ?")
        params.append(flt.triage.value)

    return clauses, params


def list_postings(
    conn: sqlite3.Connection, flt: PostingFilter, sort: SortKey, cursor: str | None, limit: int
) -> Page:
    """Keyset-paginated feed. Never uses OFFSET (ADR-007)."""
    join, params = scoring_join(flt)
    clauses = ["p.is_canonical = 1"]
    if requires_active(flt):
        clauses.append("p.is_active = 1")

    extra_clauses, extra_params = filter_clauses(flt)
    clauses.extend(extra_clauses)
    params.extend(extra_params)

    column, direction = _sort_column(sort, flt)
    score_col, tier_col, reason_col = _verdict_columns(flt)
    if cursor is not None:
        cursor_value, cursor_id = _decode_cursor(cursor)
        predicate, predicate_params = _keyset_predicate(column, direction, cursor_value, cursor_id)
        clauses.append(predicate)
        params.extend(predicate_params)

    sql = f"""
        SELECT p.*, c.company_name AS company_name, c.sector AS sector,
               COALESCE(uf.is_favorite, 0) AS is_favorite,
               COALESCE(uf.is_hidden, 0) AS is_hidden,
               uf.triage AS triage,
               uf.application_status AS application_status,
               COALESCE(uf.note, '') AS note,
               {score_col} AS eff_score, {tier_col} AS eff_tier,
               {reason_col} AS rejection_reason
        FROM postings p
        JOIN companies c ON c.company_slug = p.company_slug
        {join}
        LEFT JOIN user_flags uf ON uf.posting_id = p.posting_id
        WHERE {" AND ".join(clauses)}
        ORDER BY {_order_by(column, direction)}
        LIMIT ?
    """
    rows = conn.execute(sql, [*params, limit + 1]).fetchall()

    items = [_row_to_posting_row(conn, row) for row in rows[:limit]]
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        key = "eff_score" if column == score_col else column.split(".")[-1]
        next_cursor = _encode_cursor(last[key], last["posting_id"])
    return Page(items=tuple(items), next_cursor=next_cursor)


def _row_to_posting_row(conn: sqlite3.Connection, row: sqlite3.Row) -> PostingRow:
    locations = tuple(
        Location(
            city=loc["city"],
            country=loc["country"],
            region=loc["region"],
            remote_mode=RemoteMode(loc["remote_mode"]),
            raw=loc["raw"],
        )
        for loc in conn.execute(
            "SELECT city, country, region, remote_mode, raw FROM posting_locations "
            "WHERE posting_id = ?",
            (row["posting_id"],),
        ).fetchall()
    )
    tech = frozenset(
        r["tech"]
        for r in conn.execute(
            "SELECT tech FROM posting_tech WHERE posting_id = ?", (row["posting_id"],)
        ).fetchall()
    )
    alias_count = conn.execute(
        "SELECT COUNT(*) AS n FROM posting_aliases WHERE canonical_id = ?", (row["posting_id"],)
    ).fetchone()["n"]
    compensation = Compensation(
        amount_min=Decimal(row["salary_min"]) if row["salary_min"] is not None else None,
        amount_max=Decimal(row["salary_max"]) if row["salary_max"] is not None else None,
        currency=row["salary_currency"],
        period=row["salary_period"],
        bonus_mentioned=False,
        equity_mentioned=False,
        raw=None,
    )
    return PostingRow(
        posting_id=row["posting_id"],
        company_slug=row["company_slug"],
        company_name=row["company_name"],
        sector=row["sector"],
        source=Source(row["source"]),
        url=row["url"],
        title=row["title"],
        title_raw=row["title_raw"],
        role_family=RoleFamily(row["role_family"]),
        seniority=Seniority(row["seniority"]),
        min_years=row["min_years"],
        phd_required=bool(row["phd_required"]),
        locations=locations,
        compensation=compensation,
        visa_sponsorship=VisaStatus(row["visa_sponsorship"]),
        visa_evidence=row["visa_evidence"],
        tech=tech,
        posted_at_raw=row["posted_at"],
        first_seen_at_raw=row["first_seen_at"],
        last_seen_at_raw=row["last_seen_at"],
        closes_at_raw=row["closes_at"],
        score=row["eff_score"],
        tier=Tier(row["eff_tier"]),
        rejection_reason=row["rejection_reason"],
        alias_count=alias_count,
        is_favorite=bool(row["is_favorite"]),
        is_hidden=bool(row["is_hidden"]),
        triage=Triage(row["triage"]) if row["triage"] else None,
        application_status=(
            ApplicationStatus(row["application_status"]) if row["application_status"] else None
        ),
        note=row["note"],
    )


def _existing_by_identity(conn: sqlite3.Connection, posting: Posting) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT posting_id, content_hash, is_canonical FROM postings "
        "WHERE source = ? AND company_slug = ? AND source_job_id = ?",
        (posting.source.value, posting.company_slug, posting.source_job_id),
    ).fetchone()
    return row


def _canonical_by_fingerprint(
    conn: sqlite3.Connection, posting: Posting, *, excluding: str | None = None
) -> sqlite3.Row | None:
    """The canonical row `posting` repeats, if any (invariant I4, 03-INTERFACES §3.4).

    A fingerprint only says "same employer, same title, same country". Across sources that is
    a republication. Within one board it can be a sibling requisition, the same title in
    another city: only the same content makes it a duplicate there, so a live sibling is kept
    apart rather than hidden behind it. A board with nothing live left falls through: the
    role was reposted, and `_takes_over` decides.
    """
    rows: list[sqlite3.Row] = [
        row
        for row in conn.execute(
            "SELECT posting_id, source, company_slug, content_hash, is_active FROM postings "
            "WHERE fingerprint = ? AND is_canonical = 1 "
            "ORDER BY is_active DESC, last_seen_at DESC, posting_id",
            (posting.fingerprint,),
        )
        if row["posting_id"] != excluding
    ]
    if not rows:
        return None
    if posting.source in AGGREGATOR_SOURCES:
        return rows[0]
    board = [
        row
        for row in rows
        if row["source"] == posting.source.value and row["company_slug"] == posting.company_slug
    ]
    for row in board:
        if row["content_hash"] == posting.content_hash:
            return row
    return None if any(row["is_active"] for row in board) else rows[0]


def _takes_over(canonical: sqlite3.Row, source: Source) -> bool:
    """Whether a posting from `source` replaces `canonical` as its fingerprint's canonical row.

    An ATS posting replaces an aggregator one (case 3), and it replaces a canonical
    the boards no longer list: the same role reposted under a new requisition id, or a
    sibling requisition outliving the one that was canonical. Aliasing it to the
    closed posting would keep a live offer out of the feed, which shows active
    canonical rows only. An aggregator never takes over: it keeps listing a role for
    weeks after the employer closed it.
    """
    if source in AGGREGATOR_SOURCES:
        return False
    return Source(canonical["source"]) in AGGREGATOR_SOURCES or not canonical["is_active"]


def resolve_posting_id(
    conn: sqlite3.Connection, source: Source, company_slug: str, source_job_id: str
) -> str:
    """The posting_id this (source, company_slug, source_job_id) already has, or a
    freshly allocated one if it has never been seen.

    blueprint/05-SEQUENCES.md §1: the pipeline archives a raw payload *before*
    calling normalize(), so the id it archives under has to be knowable from
    the raw posting's own identity alone — normalize() generates its own id
    for a genuinely new posting, but by the time upsert_posting runs,
    `_existing_by_identity` will resolve to this same row and reuse it.
    """
    row = conn.execute(
        "SELECT posting_id FROM postings "
        "WHERE source = ? AND company_slug = ? AND source_job_id = ?",
        (source.value, company_slug, source_job_id),
    ).fetchone()
    return str(row["posting_id"]) if row is not None else str(ULID())


def previous_content_hash(
    conn: sqlite3.Connection, source: Source, company_slug: str, source_job_id: str
) -> str | None:
    """The stored `content_hash` for this identity, or ``None`` if it is new.

    The pipeline (WP08) uses this to tell a genuinely new posting apart from
    an unchanged republish before scoring anything — `upsert_posting` makes
    the same distinction internally, but its own return value (a bare
    posting_id) does not expose which branch it took.
    """
    row = conn.execute(
        "SELECT content_hash FROM postings "
        "WHERE source = ? AND company_slug = ? AND source_job_id = ?",
        (source.value, company_slug, source_job_id),
    ).fetchone()
    return str(row["content_hash"]) if row is not None else None


def resolve_dedup(conn: sqlite3.Connection, posting: Posting) -> str | None:
    """Whether `posting` is about to become an alias, without writing anything.

    Returns the existing canonical posting's id if `posting` would be
    recorded as an alias of it (blueprint/03-INTERFACES.md §3.4's collision
    rules), or ``None`` if it is headed for its own canonical row (new or
    updated in place). Calling this before `match.evaluate()` is what makes
    "dedup precedes scoring" (blueprint/wp/WP08-runtime.md §2) possible: an
    alias never pays for a score it will never display.
    """
    if _existing_by_identity(conn, posting) is not None:
        return None  # same (source, company_slug, source_job_id): always the canonical path
    canonical = _canonical_by_fingerprint(conn, posting)
    if canonical is None:
        return None  # a new fingerprint, or a sibling of a live posting: canonical
    if _takes_over(canonical, posting.source):
        return None  # case 3, or a closed canonical: the new posting takes over
    return str(canonical["posting_id"])  # alias of the canonical posting


def _write_posting_row(
    conn: sqlite3.Connection, posting: Posting, verdict: MatchVerdict, *, is_canonical: bool
) -> None:
    conn.execute(
        """
        INSERT INTO postings (
            posting_id, fingerprint, is_canonical, source, company_slug, source_job_id, url,
            title, title_raw, score, tier, role_family, seniority, min_years, phd_required,
            visa_sponsorship, visa_evidence, salary_min, salary_max, salary_currency,
            salary_period, posted_at, first_seen_at, last_seen_at, closes_at, content_hash,
            normalize_version, is_active, resolver_stage
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        ON CONFLICT (posting_id) DO UPDATE SET
            fingerprint = excluded.fingerprint, is_canonical = excluded.is_canonical,
            source = excluded.source, company_slug = excluded.company_slug,
            source_job_id = excluded.source_job_id, url = excluded.url, title = excluded.title,
            title_raw = excluded.title_raw, score = excluded.score, tier = excluded.tier,
            role_family = excluded.role_family, seniority = excluded.seniority,
            min_years = excluded.min_years, phd_required = excluded.phd_required,
            visa_sponsorship = excluded.visa_sponsorship, visa_evidence = excluded.visa_evidence,
            salary_min = excluded.salary_min, salary_max = excluded.salary_max,
            salary_currency = excluded.salary_currency, salary_period = excluded.salary_period,
            posted_at = excluded.posted_at,
            last_seen_at = excluded.last_seen_at, closes_at = excluded.closes_at,
            content_hash = excluded.content_hash, normalize_version = excluded.normalize_version,
            is_active = excluded.is_active, resolver_stage = excluded.resolver_stage
        """,
        (
            posting.posting_id,
            posting.fingerprint,
            int(is_canonical),
            posting.source.value,
            posting.company_slug,
            posting.source_job_id,
            posting.url,
            posting.title,
            posting.title_raw,
            verdict.score,
            verdict.tier.value,
            posting.role_family.value,
            posting.seniority.value,
            posting.min_years,
            int(posting.phd_required),
            posting.visa_sponsorship.value,
            posting.visa_evidence,
            str(posting.compensation.amount_min)
            if posting.compensation.amount_min is not None
            else None,
            str(posting.compensation.amount_max)
            if posting.compensation.amount_max is not None
            else None,
            posting.compensation.currency,
            posting.compensation.period.value if posting.compensation.period else None,
            posting.posted_at.isoformat() if posting.posted_at else None,
            posting.first_seen_at.isoformat(),
            posting.last_seen_at.isoformat(),
            posting.closes_at.isoformat() if posting.closes_at else None,
            posting.content_hash,
            posting.normalize_version,
            1,
            posting.resolver_stage,
        ),
    )
    conn.execute("DELETE FROM posting_locations WHERE posting_id = ?", (posting.posting_id,))
    conn.executemany(
        "INSERT INTO posting_locations (posting_id, city, country, region, remote_mode, raw) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (posting.posting_id, loc.city, loc.country, loc.region, loc.remote_mode.value, loc.raw)
            for loc in posting.locations
        ],
    )
    conn.execute("DELETE FROM posting_tech WHERE posting_id = ?", (posting.posting_id,))
    conn.executemany(
        "INSERT INTO posting_tech (posting_id, tech) VALUES (?, ?)",
        [(posting.posting_id, tech) for tech in sorted(posting.tech)],
    )
    conn.execute(
        """
        INSERT INTO verdicts (
            posting_id, score, tier, rejection_reason, reasons_json, profile_version, scored_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (posting_id) DO UPDATE SET
            score = excluded.score, tier = excluded.tier,
            rejection_reason = excluded.rejection_reason, reasons_json = excluded.reasons_json,
            profile_version = excluded.profile_version, scored_at = excluded.scored_at
        """,
        (
            posting.posting_id,
            verdict.score,
            verdict.tier.value,
            verdict.rejection_reason,
            json.dumps([r.model_dump(mode="json") for r in verdict.reasons]),
            verdict.profile_version,
            verdict.scored_at.isoformat(),
        ),
    )
    company_name_row = conn.execute(
        "SELECT company_name FROM companies WHERE company_slug = ?", (posting.company_slug,)
    ).fetchone()
    company_name = company_name_row["company_name"] if company_name_row else posting.company_slug
    conn.execute(
        """
        INSERT INTO posting_search_text (posting_id, title, company_name, tech)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (posting_id) DO UPDATE SET
            title = excluded.title, company_name = excluded.company_name, tech = excluded.tech
        """,
        (posting.posting_id, posting.title, company_name, " ".join(sorted(posting.tech))),
    )


def upsert_posting(conn: sqlite3.Connection, posting: Posting, verdict: MatchVerdict) -> str:
    """Insert or refresh a posting, resolving fingerprint collisions.

    blueprint/wp/WP02-store.md §4, three branches:
    1. Unknown fingerprint, or a live sibling requisition on the same board (see
       `_canonical_by_fingerprint`) -> new canonical posting.
    2. Known fingerprint, the existing canonical is active and the new posting does
       not take it over (`_takes_over`) -> the new one becomes an alias, no posting
       row is created.
    3. Known fingerprint, the existing canonical is an aggregator or no longer listed,
       and the new posting is an ATS one -> the new posting takes over as canonical;
       the old one is demoted to an alias and its user flags follow the new id.
    """
    existing = _existing_by_identity(conn, posting)
    if existing is not None:
        posting_id = str(existing["posting_id"])
        if existing["content_hash"] == posting.content_hash:
            # Same content already stored: touch freshness only, never rescore
            # (blueprint/wp/WP02-store.md §4) — `scored_at` stays untouched. A posting
            # the board lists again is open again, whatever an earlier cycle concluded
            # from a listing it was missing from.
            conn.execute(
                "UPDATE postings SET last_seen_at = ?, is_active = 1 WHERE posting_id = ?",
                (posting.last_seen_at.isoformat(), posting_id),
            )
        else:
            _write_posting_row(
                conn,
                posting.model_copy(update={"posting_id": posting_id}),
                verdict,
                is_canonical=bool(existing["is_canonical"]),
            )
            if existing["is_canonical"]:
                _merge_into_twin(conn, posting, posting_id)
        if not existing["is_canonical"]:
            _reclaim_canonical(conn, posting, posting_id)
        return posting_id

    canonical = _canonical_by_fingerprint(conn, posting)
    if canonical is None:
        _write_posting_row(conn, posting, verdict, is_canonical=True)
        _forget_alias(conn, posting.source.value, posting.source_job_id)
        return posting.posting_id

    if not _takes_over(canonical, posting.source):
        record_alias(
            conn,
            str(canonical["posting_id"]),
            RawPosting(
                source=posting.source,
                company_slug=posting.company_slug,
                source_job_id=posting.source_job_id,
                url=posting.url,
                title_raw=posting.title_raw,
                description_raw="",
                location_raw=None,
                department_raw=None,
                posted_at_raw=None,
                payload=b"",
                fetched_at=posting.last_seen_at,
                content_hash=posting.content_hash,
            ),
        )
        return str(canonical["posting_id"])

    _write_posting_row(conn, posting, verdict, is_canonical=True)
    _take_over(conn, posting, posting.posting_id, str(canonical["posting_id"]))
    return posting.posting_id


def _merge_into_twin(conn: sqlite3.Connection, posting: Posting, posting_id: str) -> None:
    """An edit made this posting identical to another live one on its board: one row stays."""
    twin = _canonical_by_fingerprint(conn, posting, excluding=posting_id)
    if twin is None or twin["content_hash"] != posting.content_hash or not twin["is_active"]:
        return
    if twin["source"] != posting.source.value:
        return
    _demote(conn, new_id=str(twin["posting_id"]), old_id=posting_id)


def _forget_alias(conn: sqlite3.Connection, source: str, source_job_id: str) -> None:
    conn.execute(
        "DELETE FROM posting_aliases WHERE source = ? AND source_job_id = ?",
        (source, source_job_id),
    )


def _reclaim_canonical(conn: sqlite3.Connection, posting: Posting, posting_id: str) -> None:
    """A demoted posting listed again becomes canonical when nothing live holds its place."""
    canonical = _canonical_by_fingerprint(conn, posting, excluding=posting_id)
    if canonical is None:
        conn.execute("UPDATE postings SET is_canonical = 1 WHERE posting_id = ?", (posting_id,))
        _forget_alias(conn, posting.source.value, posting.source_job_id)
    elif _takes_over(canonical, posting.source):
        conn.execute("UPDATE postings SET is_canonical = 1 WHERE posting_id = ?", (posting_id,))
        _take_over(conn, posting, posting_id, str(canonical["posting_id"]))


def _take_over(conn: sqlite3.Connection, posting: Posting, new_id: str, old_id: str) -> None:
    """Demote `old_id` to an alias of `new_id`, already written as canonical.

    The new posting's own identity stops being an alias: it may have been recorded as
    one while the old posting was still listed.
    """
    _forget_alias(conn, posting.source.value, posting.source_job_id)
    _demote(conn, new_id=new_id, old_id=old_id)


def _demote(conn: sqlite3.Connection, *, new_id: str, old_id: str) -> None:
    """`old_id` becomes an alias of `new_id`. Everything that pointed at it follows: its
    aliases, its applications, and its user flags (favorite, hidden, triage, application
    status) unless the new posting already has its own."""
    old_row = conn.execute(
        "SELECT source, source_job_id, url, last_seen_at FROM postings WHERE posting_id = ?",
        (old_id,),
    ).fetchone()
    conn.execute("UPDATE postings SET is_canonical = 0 WHERE posting_id = ?", (old_id,))
    conn.execute("UPDATE applications SET posting_id = ? WHERE posting_id = ?", (new_id, old_id))
    conn.execute(
        "UPDATE posting_aliases SET canonical_id = ? WHERE canonical_id = ?", (new_id, old_id)
    )
    conn.execute(
        """
        INSERT INTO posting_aliases (canonical_id, source, source_job_id, url, seen_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (source, source_job_id) DO UPDATE SET
            canonical_id = excluded.canonical_id, seen_at = excluded.seen_at
        """,
        (
            new_id,
            old_row["source"],
            old_row["source_job_id"],
            old_row["url"],
            old_row["last_seen_at"],
        ),
    )
    moved = conn.execute(
        "UPDATE user_flags SET posting_id = ? WHERE posting_id = ? "
        "AND NOT EXISTS (SELECT 1 FROM user_flags WHERE posting_id = ?)",
        (new_id, old_id, new_id),
    )
    if moved.rowcount == 0:
        conn.execute("DELETE FROM user_flags WHERE posting_id = ?", (old_id,))


@dataclass(frozen=True)
class DuplicateGroup:
    """Live canonical rows of one board with the same fingerprint and the same content."""

    keep: str
    drop: tuple[str, ...]


def find_duplicates(conn: sqlite3.Connection) -> tuple[list[DuplicateGroup], list[tuple[str, ...]]]:
    """Duplicates to merge, and groups left alone: two rows carrying the user's own flags
    cannot be merged without choosing between them. The row kept is the one the user marked,
    else the best scored, else the most recent.

    "3 Locations" says nothing about the place: two such rows without a description are not
    known to be the same posting, whatever their hash.
    """
    rows = conn.execute(
        """
        SELECT p.posting_id, p.fingerprint, p.source, p.company_slug, p.content_hash,
               u.posting_id IS NOT NULL AS flagged
        FROM postings p
        JOIN (
            SELECT fingerprint, source, company_slug, content_hash FROM postings
            WHERE is_canonical = 1 AND is_active = 1
                AND COALESCE(location_raw, '') NOT GLOB '[0-9]* Location*'
            GROUP BY 1, 2, 3, 4 HAVING COUNT(*) > 1
        ) d ON (d.fingerprint, d.source, d.company_slug, d.content_hash)
             = (p.fingerprint, p.source, p.company_slug, p.content_hash)
        LEFT JOIN user_flags u ON u.posting_id = p.posting_id
        WHERE p.is_canonical = 1 AND p.is_active = 1
        ORDER BY p.fingerprint, p.source, p.company_slug, p.content_hash,
                 flagged DESC, p.score DESC, p.last_seen_at DESC, p.posting_id DESC
        """
    ).fetchall()
    groups: list[DuplicateGroup] = []
    left_alone: list[tuple[str, ...]] = []
    for _, members in groupby(
        rows, key=lambda r: (r["fingerprint"], r["source"], r["company_slug"], r["content_hash"])
    ):
        group = list(members)
        ids = tuple(str(row["posting_id"]) for row in group)
        if sum(bool(row["flagged"]) for row in group) > 1:
            left_alone.append(ids)
        else:
            groups.append(DuplicateGroup(keep=ids[0], drop=ids[1:]))
    return groups, left_alone


def merge_duplicates(conn: sqlite3.Connection, group: DuplicateGroup) -> None:
    for posting_id in group.drop:
        _demote(conn, new_id=group.keep, old_id=posting_id)


def record_alias(conn: sqlite3.Connection, canonical_id: str, alias: RawPosting) -> None:
    """Record a republication of `canonical_id` without creating a new posting."""
    conn.execute(
        """
        INSERT INTO posting_aliases (canonical_id, source, source_job_id, url, seen_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (source, source_job_id) DO UPDATE SET
            canonical_id = excluded.canonical_id, url = excluded.url, seen_at = excluded.seen_at
        """,
        (
            canonical_id,
            alias.source.value,
            alias.source_job_id,
            alias.url,
            alias.fetched_at.isoformat(),
        ),
    )


def mark_favorite(conn: sqlite3.Connection, posting_id: str, value: bool) -> None:
    conn.execute(
        """
        INSERT INTO user_flags (posting_id, is_favorite, is_hidden, updated_at)
        VALUES (?, ?, 0, ?)
        ON CONFLICT (posting_id) DO UPDATE SET is_favorite = excluded.is_favorite,
            updated_at = excluded.updated_at
        """,
        (posting_id, int(value), utc_now().isoformat()),
    )


def mark_hidden(conn: sqlite3.Connection, posting_id: str, value: bool) -> None:
    conn.execute(
        """
        INSERT INTO user_flags (posting_id, is_favorite, is_hidden, updated_at)
        VALUES (?, 0, ?, ?)
        ON CONFLICT (posting_id) DO UPDATE SET is_hidden = excluded.is_hidden,
            updated_at = excluded.updated_at
        """,
        (posting_id, int(value), utc_now().isoformat()),
    )


def set_triage(conn: sqlite3.Connection, posting_id: str, triage: Triage | None) -> None:
    conn.execute(
        """
        INSERT INTO user_flags (posting_id, is_favorite, is_hidden, updated_at, triage)
        VALUES (?, 0, 0, ?, ?)
        ON CONFLICT (posting_id) DO UPDATE SET triage = excluded.triage,
            updated_at = excluded.updated_at
        """,
        (posting_id, utc_now().isoformat(), triage.value if triage is not None else None),
    )


def set_application_status(
    conn: sqlite3.Connection, posting_id: str, status: ApplicationStatus | None
) -> None:
    now = utc_now().isoformat()
    conn.execute(
        """
        INSERT INTO user_flags (posting_id, is_favorite, is_hidden, updated_at,
                                application_status, status_updated_at)
        VALUES (?, 0, 0, ?, ?, ?)
        ON CONFLICT (posting_id) DO UPDATE SET application_status = excluded.application_status,
            status_updated_at = excluded.status_updated_at, updated_at = excluded.updated_at
        """,
        (posting_id, now, status.value if status is not None else None, now),
    )


def set_note(conn: sqlite3.Connection, posting_id: str, note: str) -> None:
    conn.execute(
        """
        INSERT INTO user_flags (posting_id, is_favorite, is_hidden, updated_at, note)
        VALUES (?, 0, 0, ?, ?)
        ON CONFLICT (posting_id) DO UPDATE SET note = excluded.note,
            updated_at = excluded.updated_at
        """,
        (posting_id, utc_now().isoformat(), note),
    )


def get_posting_row(
    conn: sqlite3.Connection, posting_id: str, *, track: Track | None = None
) -> PostingRow | None:
    """One posting for `GET /postings/{id}` — WP07 (blueprint/03-INTERFACES.md §3.6).

    With a `track`, its score and tier — or the quant ones when that track never scored it.
    """
    row = conn.execute(
        """
        SELECT p.*, c.company_name AS company_name, c.sector AS sector,
               COALESCE(uf.is_favorite, 0) AS is_favorite,
               COALESCE(uf.is_hidden, 0) AS is_hidden,
               uf.triage AS triage,
               uf.application_status AS application_status,
               COALESCE(uf.note, '') AS note,
               COALESCE(tv.score, p.score) AS eff_score,
               COALESCE(tv.tier, p.tier) AS eff_tier,
               CASE WHEN tv.posting_id IS NOT NULL THEN tv.rejection_reason
                    ELSE (SELECT v.rejection_reason FROM verdicts v
                          WHERE v.posting_id = p.posting_id) END AS rejection_reason
        FROM postings p
        JOIN companies c ON c.company_slug = p.company_slug
        LEFT JOIN track_verdicts tv ON tv.posting_id = p.posting_id AND tv.track = ?
        LEFT JOIN user_flags uf ON uf.posting_id = p.posting_id
        WHERE p.posting_id = ?
        """,
        (track.value if track is not None else None, posting_id),
    ).fetchone()
    return _row_to_posting_row(conn, row) if row is not None else None


def get_verdict(conn: sqlite3.Connection, posting_id: str) -> MatchVerdict | None:
    row = conn.execute("SELECT * FROM verdicts WHERE posting_id = ?", (posting_id,)).fetchone()
    if row is None:
        return None
    reasons = tuple(Reason(**r) for r in json.loads(row["reasons_json"]))
    return MatchVerdict(
        posting_id=posting_id,
        score=row["score"],
        tier=Tier(row["tier"]),
        reasons=reasons,
        rejection_reason=row["rejection_reason"],
        profile_version=row["profile_version"],
        scored_at=row["scored_at"],
    )


def list_aliases(conn: sqlite3.Connection, canonical_id: str) -> tuple[PostingAliasRow, ...]:
    rows = conn.execute(
        "SELECT source, source_job_id, url, seen_at FROM posting_aliases "
        "WHERE canonical_id = ? ORDER BY seen_at DESC",
        (canonical_id,),
    ).fetchall()
    return tuple(
        PostingAliasRow(
            source=Source(row["source"]),
            source_job_id=row["source_job_id"],
            url=row["url"],
            seen_at=row["seen_at"],
        )
        for row in rows
    )


def count_active_canonical(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM postings WHERE is_canonical = 1 AND is_active = 1"
    ).fetchone()
    return int(row["n"])


def count_active_by_company(conn: sqlite3.Connection) -> dict[str, int]:
    """Active canonical posting count per company — `GET /companies` (WP07)."""
    rows = conn.execute(
        "SELECT company_slug, COUNT(*) AS n FROM postings "
        "WHERE is_canonical = 1 AND is_active = 1 GROUP BY company_slug"
    ).fetchall()
    return {row["company_slug"]: row["n"] for row in rows}


def deactivate_unseen(conn: sqlite3.Connection, source: Source, *, before: datetime) -> int:
    """Deactivate the postings of `source` last listed before `before`.

    For aggregators, whose searches list each employer's postings under the search's
    pseudo-board: `deactivate_missing` keys on the board and never reaches them.
    """
    cursor = conn.execute(
        "UPDATE postings SET is_active = 0 WHERE source = ? AND is_active = 1 AND last_seen_at < ?",
        (source.value, before.isoformat()),
    )
    return cursor.rowcount


def deactivate_missing(
    conn: sqlite3.Connection, source: Source, company_slug: str, seen_source_job_ids: set[str]
) -> int:
    """Deactivate this board's postings absent from the current run's results.

    blueprint/05-SEQUENCES.md §4: only ever called for a board that *did*
    return something — a run with zero postings never deactivates anything,
    because a zero-offer response is indistinguishable from a broken token
    and deactivating on it would silently empty the feed. The caller is
    responsible for that check; this function has no way to tell "empty
    result" from "everything genuinely disappeared" apart from it.
    """
    if not seen_source_job_ids:
        return 0
    placeholders = ",".join("?" for _ in seen_source_job_ids)
    cursor = conn.execute(
        f"UPDATE postings SET is_active = 0 "
        f"WHERE source = ? AND company_slug = ? AND is_active = 1 "
        f"AND source_job_id NOT IN ({placeholders})",
        (source.value, company_slug, *sorted(seen_source_job_ids)),
    )
    return cursor.rowcount


def newest_first_seen_at(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT MAX(first_seen_at) AS newest FROM postings WHERE is_canonical = 1 AND is_active = 1"
    ).fetchone()
    return row["newest"] if row is not None else None


__all__: Sequence[str] = (
    "Page",
    "PostingAliasRow",
    "PostingFilter",
    "PostingRow",
    "SortKey",
    "count_active_by_company",
    "count_active_canonical",
    "deactivate_missing",
    "get_posting_row",
    "get_verdict",
    "list_aliases",
    "list_postings",
    "mark_favorite",
    "mark_hidden",
    "newest_first_seen_at",
    "previous_content_hash",
    "record_alias",
    "resolve_dedup",
    "resolve_posting_id",
    "scoring_join",
    "set_triage",
    "upsert_posting",
)


def get_posting(conn: sqlite3.Connection, posting_id: str) -> Posting | None:
    """Rebuild the domain `Posting` from its rows — the LLM drain's only way back to one.

    `languages_required` is not persisted (nothing downstream of `normalize`
    reads it), so it comes back empty; `match` never looks at it.
    """
    row = conn.execute("SELECT * FROM postings WHERE posting_id = ?", (posting_id,)).fetchone()
    if row is None:
        return None
    locations = tuple(
        Location(
            city=loc["city"],
            country=loc["country"],
            region=loc["region"],
            remote_mode=RemoteMode(loc["remote_mode"]),
            raw=loc["raw"],
        )
        for loc in conn.execute(
            "SELECT city, country, region, remote_mode, raw FROM posting_locations "
            "WHERE posting_id = ?",
            (posting_id,),
        ).fetchall()
    )
    tech = frozenset(
        r["tech"]
        for r in conn.execute(
            "SELECT tech FROM posting_tech WHERE posting_id = ?", (posting_id,)
        ).fetchall()
    )
    return Posting(
        posting_id=row["posting_id"],
        fingerprint=row["fingerprint"],
        source=Source(row["source"]),
        company_slug=row["company_slug"],
        source_job_id=row["source_job_id"],
        url=row["url"],
        title=row["title"],
        title_raw=row["title_raw"],
        role_family=RoleFamily(row["role_family"]),
        seniority=Seniority(row["seniority"]),
        min_years=row["min_years"],
        phd_required=bool(row["phd_required"]),
        locations=locations,
        compensation=Compensation(
            amount_min=Decimal(row["salary_min"]) if row["salary_min"] is not None else None,
            amount_max=Decimal(row["salary_max"]) if row["salary_max"] is not None else None,
            currency=row["salary_currency"],
            period=row["salary_period"],
            bonus_mentioned=False,
            equity_mentioned=False,
            raw=None,
        ),
        visa_sponsorship=VisaStatus(row["visa_sponsorship"]),
        visa_evidence=row["visa_evidence"],
        tech=tech,
        languages_required=frozenset(),
        posted_at=row["posted_at"],
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        closes_at=row["closes_at"],
        content_hash=row["content_hash"],
        resolver_stage=row["resolver_stage"],
        normalize_version=row["normalize_version"],
    )


def is_active(conn: sqlite3.Connection, posting_id: str) -> bool:
    row = conn.execute(
        "SELECT is_active FROM postings WHERE posting_id = ?", (posting_id,)
    ).fetchone()
    return row is not None and bool(row["is_active"])


def update_resolution(conn: sqlite3.Connection, posting: Posting, verdict: MatchVerdict) -> None:
    """Rewrite an *existing* posting's resolved fields and verdict.

    `upsert_posting` deliberately does nothing for an unchanged `content_hash`
    (WP02 §4: never rescore an identical re-fetch) — but an LLM resolution
    changes the fields *without* changing the content, so it needs its own
    door. Dedup state (`is_canonical`, aliases, flags) is left exactly as it is.
    """
    row = conn.execute(
        "SELECT is_canonical, is_active FROM postings WHERE posting_id = ?", (posting.posting_id,)
    ).fetchone()
    if row is None:
        raise StorageError(f"update_resolution: no such posting {posting.posting_id!r}")
    _write_posting_row(conn, posting, verdict, is_canonical=bool(row["is_canonical"]))
    # `_write_posting_row` marks a posting active (right for a fresh collection, wrong
    # here): re-resolving an inactive posting must not resurrect it in the feed.
    conn.execute(
        "UPDATE postings SET is_active = ? WHERE posting_id = ?",
        (row["is_active"], posting.posting_id),
    )


def known_descriptions(
    conn: sqlite3.Connection, source: Source
) -> list[tuple[str, str, str, str | None, str]]:
    """`(company_slug, source_job_id, title_raw, location_raw, description)` of every active
    posting of `source` that has a description.

    For the collectors that pay one request per description (Workday, the rendered
    listings of `custom`): the runtime hands this back to them so a posting already
    read is not opened again.
    """
    rows = conn.execute(
        "SELECT p.company_slug, p.source_job_id, p.title_raw, p.location_raw, st.description "
        "FROM postings p JOIN posting_search_text st ON st.posting_id = p.posting_id "
        "WHERE p.source = ? AND p.is_active = 1 AND st.description != ''",
        (source.value,),
    ).fetchall()
    return [
        (
            str(r["company_slug"]),
            str(r["source_job_id"]),
            str(r["title_raw"]),
            r["location_raw"],
            str(r["description"]),
        )
        for r in rows
    ]


def record_raw_inputs(
    conn: sqlite3.Connection,
    posting_id: str,
    *,
    location_raw: str | None,
    posted_at_raw: str | None,
) -> None:
    """The two normalizer inputs `postings` would otherwise hold only parsed (migration 0005)."""
    conn.execute(
        "UPDATE postings SET location_raw = ?, posted_at_raw = ? WHERE posting_id = ?",
        (location_raw, posted_at_raw, posting_id),
    )


def posting_id_by_url(conn: sqlite3.Connection, url: str) -> str | None:
    """The collected posting behind an offer's URL — its own, or a republication's."""
    row = conn.execute(
        "SELECT posting_id FROM postings WHERE url = ? UNION ALL "
        "SELECT canonical_id FROM posting_aliases WHERE url = ? LIMIT 1",
        (url, url),
    ).fetchone()
    return str(row[0]) if row is not None else None
