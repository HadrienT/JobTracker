"""LinkedIn, logged out — blueprint/wp/WP13-aggregators.md §3.4, §8.

What a visitor without an account sees: the public job search, which pages its results
through `jobs-guest/jobs/api/seeMoreJobPostings/search` (HTML fragments of ten cards), and
each posting's own page at `jobs-guest/jobs/api/jobPosting/<id>`. **No account, no
cookie**: nothing here can cost the maintainer a LinkedIn account. Shape verified against
the live site on 2026-12-13.

The maintainer decided on 2026-12-13 to collect it although its `robots.txt` disallows
`/jobs-guest/` (WP13 §8): so no `RobotsGate` here, unlike Indeed. What is kept is the rest
of the fragile-source discipline:

- the wide jitter and the long interval of `sources.yaml`, and a few pages a query;
- a block is a stop: 429/403 or a challenge page → `SourceBlocked`, the breaker opens and
  nothing is retried this cycle — no evasion, no escalation to a browser;
- one detail request only for a title the prefilter keeps and a posting not already
  stored with its description (`known`, handed in by the runtime).

The cards and the page are parsed by their class names (`base-search-card__title`,
`show-more-less-html__markup`…): there is no JSON or JSON-LD on these pages. A page with
none of them is `SourceSchemaChanged`, never a quiet zero.
"""

from __future__ import annotations

import html
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from jobtracker.collect.aggregators.common import raise_if_challenge, slugify_employer
from jobtracker.collect.aggregators.impersonation import CurlCffiClient
from jobtracker.collect.http import HttpSession
from jobtracker.collect.offer_page import OfferPage
from jobtracker.collect.prefilter import looks_relevant
from jobtracker.core.clock import utc_now
from jobtracker.core.enums import Source
from jobtracker.core.errors import SourceBlocked, SourceSchemaChanged, SourceUnavailable
from jobtracker.core.hashing import content_hash
from jobtracker.core.logging import get_logger
from jobtracker.core.models import Board, CollectResult, RawPosting

_logger = get_logger(__name__)

_BASE = "https://www.linkedin.com"
SEARCH_URL = f"{_BASE}/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL_URL = f"{_BASE}/jobs-guest/jobs/api/jobPosting/"
PAGE_SIZE = 10  # cards per search fragment; `start` moves by this much

_CARD_SPLIT = re.compile(r"<li[\s>]")
_URN = re.compile(r'data-entity-urn="urn:li:jobPosting:(\d+)"')
_TAGS = re.compile(r"<[^>]+>")
_SPACES = re.compile(r"\s+")
_JOB_ID_IN_URL = re.compile(r"(?:/jobs/view/(?:[^/?#]*-)?|currentJobId=|jobPosting[:/])(\d{6,})")


def _class_block(fragment: str, css_class: str) -> str | None:
    """Inner HTML of the first element whose class list holds `css_class`."""
    match = re.search(
        rf'<(\w+)[^>]*class="[^"]*\b{re.escape(css_class)}\b[^"]*"[^>]*>(.*?)</\1>',
        fragment,
        re.DOTALL,
    )
    return match.group(2) if match else None


def _text(fragment: str | None) -> str | None:
    if fragment is None:
        return None
    text = _SPACES.sub(" ", html.unescape(_TAGS.sub(" ", fragment))).strip()
    return text or None


@dataclass(frozen=True)
class Card:
    job_id: str
    title: str
    company: str
    location: str | None
    posted_on: str | None


@dataclass(frozen=True)
class JobPage:
    """A posting's own page: what the collector and `app add --url` read from it."""

    job_id: str
    title: str
    company: str
    location: str | None
    description_html: str
    criteria: Mapping[str, str]

    @property
    def url(self) -> str:
        return f"{_BASE}/jobs/view/{self.job_id}"


def parse_cards(fragment: str) -> list[Card]:
    """The cards of one search fragment, in page order; a card missing a field is skipped."""
    cards = []
    for chunk in _CARD_SPLIT.split(fragment)[1:]:
        urn = _URN.search(chunk)
        title = _text(_class_block(chunk, "base-search-card__title"))
        company = _text(_class_block(chunk, "base-search-card__subtitle"))
        if urn is None or title is None or company is None:
            _logger.info("collect_posting_skipped", source="linkedin", reason="missing_field")
            continue
        posted = re.search(r'<time[^>]*datetime="([^"]+)"', chunk)
        cards.append(
            Card(
                job_id=urn.group(1),
                title=title,
                company=company,
                location=_text(_class_block(chunk, "job-search-card__location")),
                posted_on=posted.group(1) if posted else None,
            )
        )
    return cards


def parse_job_page(page: str, *, job_id: str) -> JobPage:
    """A posting's guest page → `JobPage`; `SourceSchemaChanged` when it is not one."""
    title = _text(_class_block(page, "topcard__title"))
    company = _text(_class_block(page, "topcard__org-name-link")) or _text(
        _class_block(page, "topcard__flavor")
    )
    description = _class_block(page, "show-more-less-html__markup")
    if title is None or company is None or description is None:
        raise SourceSchemaChanged(f"linkedin: posting {job_id} has no title/company/description")
    location = _text(_class_block(page, "topcard__flavor--bullet"))
    criteria = {}
    for item in re.findall(
        r'<li class="description__job-criteria-item">(.*?)</li>', page, re.DOTALL
    ):
        name = _text(_class_block(item, "description__job-criteria-subheader"))
        value = _text(_class_block(item, "description__job-criteria-text"))
        if name and value:
            criteria[name] = value
    return JobPage(
        job_id=job_id,
        title=title,
        company=company,
        location=location,
        description_html=description.strip(),
        criteria=criteria,
    )


def job_id_from_url(url: str) -> str | None:
    """`…/jobs/view/quant-developer-at-acme-4478637729?…` → `4478637729`; None if not LinkedIn."""
    if "linkedin.com" not in url:
        return None
    match = _JOB_ID_IN_URL.search(url)
    return match.group(1) if match else None


def read_offer(url: str) -> OfferPage | None:
    """The posting a LinkedIn link points to, read from its guest page; None if not LinkedIn.

    For `jobtracker app add --url` (WP21): one request, no account. A refusal raises
    `SourceBlocked`, a page without the posting `SourceSchemaChanged`.
    """
    job_id = job_id_from_url(url)
    if job_id is None:
        return None
    detail = f"{DETAIL_URL}{job_id}"
    response = CurlCffiClient().request("GET", detail, headers={"Accept": "text/html"})
    if response.status_code in (403, 429, 999):  # 999: LinkedIn's own "go away"
        raise SourceBlocked(f"linkedin answered {response.status_code} for {detail}")
    if response.status_code != 200:
        raise SourceUnavailable(f"linkedin answered {response.status_code} for {detail}")
    raise_if_challenge(response.text, url=detail)
    job = parse_job_page(response.text, job_id=job_id)
    return OfferPage(
        url=job.url,
        title=job.title,
        company=job.company,
        location=job.location,
        description_html=job.description_html,
        source="linkedin",
    )


@dataclass
class LinkedInCollector:
    source = Source.LINKEDIN
    # source_job_id → description already stored: such a posting costs no detail request.
    known: Mapping[str, str] = field(default_factory=dict)

    def with_known_descriptions(self, known: Mapping[str, str]) -> LinkedInCollector:
        return LinkedInCollector(known=known)

    def fetch(self, board: Board, session: HttpSession) -> CollectResult:
        started = time.monotonic()
        fetched_at = utc_now()
        max_pages = int(board.extra.get("max_pages", "2"))
        max_details = int(board.extra.get("max_details", "15"))

        cards: dict[str, Card] = {}
        requests_made = 0
        truncated = False
        for page in range(max_pages):
            params = {"keywords": board.token, "start": str(page * PAGE_SIZE)}
            for key in ("location", "geoId", "f_TPR", "f_E", "sortBy"):
                if board.extra.get(key):
                    params[key] = board.extra[key]
            fragment = session.get_text(SEARCH_URL, params=params)
            if not fragment:
                truncated = page == 0 or truncated
                break
            requests_made += 1
            raise_if_challenge(fragment, url=SEARCH_URL)
            found = parse_cards(fragment)
            if not found:
                if page == 0 and "base-card" in fragment:
                    raise SourceSchemaChanged(
                        f"linkedin: cards present but none parsed for {board.token!r}"
                    )
                break  # past the last result: LinkedIn answers an empty fragment
            for card in found:
                cards.setdefault(card.job_id, card)
            if len(found) < PAGE_SIZE:
                break

        postings = []
        details = 0
        for card in cards.values():
            description = self.known.get(card.job_id, "")
            location = card.location
            criteria: Mapping[str, str] = {}
            if not description and looks_relevant(card.title) and details < max_details:
                page_html = session.get_text(f"{DETAIL_URL}{card.job_id}")
                if not page_html:
                    truncated = True
                else:
                    requests_made += 1
                    details += 1
                    raise_if_challenge(page_html, url=DETAIL_URL)
                    job = parse_job_page(page_html, job_id=card.job_id)
                    description, criteria = job.description_html, job.criteria
                    location = location or job.location
            postings.append(_posting(card, description, location, criteria, fetched_at))

        return CollectResult(
            board=board,
            postings=tuple(postings),
            requests_made=requests_made,
            duration_ms=int((time.monotonic() - started) * 1000),
            truncated=truncated,
        )


def _posting(
    card: Card,
    description: str,
    location: str | None,
    criteria: Mapping[str, str],
    fetched_at: datetime,
) -> RawPosting:
    payload = {
        "job_id": card.job_id,
        "title": card.title,
        "company": card.company,
        "location": location,
        "posted_on": card.posted_on,
        "criteria": dict(criteria),
    }
    return RawPosting(
        source=Source.LINKEDIN,
        company_slug=slugify_employer(card.company),
        company_name=card.company,
        source_job_id=card.job_id,
        url=f"{_BASE}/jobs/view/{card.job_id}",
        title_raw=card.title,
        description_raw=description,
        location_raw=location,
        department_raw=criteria.get("Job function"),
        posted_at_raw=card.posted_on,
        payload=json.dumps(payload).encode("utf-8"),
        fetched_at=fetched_at,
        content_hash=content_hash(card.title, description, location),
    )
