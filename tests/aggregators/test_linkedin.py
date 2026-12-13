"""LinkedIn guest collector — WP13 §8. Fixtures cut out of live pages captured 2026-12-13."""

import re
from pathlib import Path

import httpx
import pytest
from factories_aggregators import TextSession

from jobtracker.collect.aggregators import linkedin
from jobtracker.collect.aggregators.linkedin import (
    LinkedInCollector,
    job_id_from_url,
    parse_cards,
    parse_job_page,
    read_offer,
)
from jobtracker.collect.base import ReusesDescriptions
from jobtracker.core.enums import Source
from jobtracker.core.errors import SourceBlocked, SourceSchemaChanged
from jobtracker.core.models import Board

pytestmark = pytest.mark.contract

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "payloads" / "linkedin"
SEARCH = (FIXTURES / "search.html").read_text()
JOB = (FIXTURES / "job.html").read_text()
FIRST_ID = "4478637729"


def _board(**extra: str) -> Board:
    return Board(
        company_slug="linkedin:quantitative-developer-london",
        company_name="linkedin search: quantitative developer",
        source=Source.LINKEDIN,
        token="quantitative developer",
        extra={"location": "London, England, United Kingdom", "max_pages": "1", **extra},
        sector="aggregator",
        hq_country="",
        priority=1,
        enabled=True,
    )


def test_cards_are_read_from_a_live_search_fragment() -> None:
    cards = parse_cards(SEARCH)
    assert len(cards) == 3
    first = cards[0]
    assert first.job_id == FIRST_ID
    assert first.company == "JPMorganChase"
    assert first.title.startswith("Quantitative Trading & Research")  # entities unescaped
    assert first.location == "Greater London, England, United Kingdom"
    assert first.posted_on == "2026-12-02"


def test_the_job_page_gives_title_company_place_description_and_criteria() -> None:
    job = parse_job_page(JOB, job_id=FIRST_ID)
    assert job.company == "JPMorganChase"
    assert job.location == "Greater London, England, United Kingdom"
    assert "<li>" in job.description_html and "Rates" in job.description_html
    assert job.criteria["Seniority level"] == "Mid-Senior level"
    assert job.url == f"https://www.linkedin.com/jobs/view/{FIRST_ID}"


def test_a_page_without_the_posting_is_a_schema_change() -> None:
    with pytest.raises(SourceSchemaChanged):
        parse_job_page("<html><body>Sign in to see this job</body></html>", job_id="1")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"https://uk.linkedin.com/jobs/view/quant-dev-at-acme-{FIRST_ID}?position=1", FIRST_ID),
        (f"https://www.linkedin.com/jobs/view/{FIRST_ID}/", FIRST_ID),
        (f"https://www.linkedin.com/jobs/search/?currentJobId={FIRST_ID}&keywords=x", FIRST_ID),
        (
            f"https://www.linkedin.com/jobs/collections/recommended/?currentJobId={FIRST_ID}",
            FIRST_ID,
        ),
        ("https://jobs.lever.co/acme/4478637729", None),
        ("https://www.linkedin.com/company/acme", None),
    ],
)
def test_job_ids_come_out_of_every_link_shape(url: str, expected: str | None) -> None:
    assert job_id_from_url(url) == expected


def test_fetch_lists_the_cards_and_reads_relevant_postings() -> None:
    session = TextSession([("seeMoreJobPostings", SEARCH), ("jobPosting/", JOB)])
    result = LinkedInCollector().fetch(_board(), session)
    assert len(result.postings) == 3
    first = result.postings[0]
    assert first.source is Source.LINKEDIN
    assert first.company_name == "JPMorganChase"
    assert first.url == f"https://www.linkedin.com/jobs/view/{FIRST_ID}"
    assert "Rates" in first.description_raw
    search_params = session.calls[0][1]
    assert search_params is not None
    assert search_params["keywords"] == "quantitative developer"
    assert search_params["location"] == "London, England, United Kingdom"
    assert search_params["start"] == "0"
    assert result.requests_made == 1 + 3
    assert not result.truncated


def test_a_stored_description_costs_no_detail_request() -> None:
    session = TextSession([("seeMoreJobPostings", SEARCH), ("jobPosting/", JOB)])
    collector = LinkedInCollector().with_known_descriptions({FIRST_ID: "already read"})
    result = collector.fetch(_board(), session)
    assert result.postings[0].description_raw == "already read"
    assert [url for url, _ in session.calls].count(f"{linkedin.DETAIL_URL}{FIRST_ID}") == 0
    assert isinstance(LinkedInCollector(), ReusesDescriptions)


def test_details_are_capped_per_query() -> None:
    session = TextSession([("seeMoreJobPostings", SEARCH), ("jobPosting/", JOB)])
    result = LinkedInCollector().fetch(_board(max_details="1"), session)
    assert sum(1 for url, _ in session.calls if "jobPosting/" in url) == 1
    assert [bool(p.description_raw) for p in result.postings] == [True, False, False]


def test_an_irrelevant_title_gets_no_detail_request() -> None:
    fragment = re.sub(
        r'(<h3 class="base-search-card__title">).*?(</h3>)',
        r"\1 Office Receptionist \2",
        SEARCH,
        flags=re.DOTALL,
    )
    session = TextSession([("seeMoreJobPostings", fragment)])
    result = LinkedInCollector().fetch(_board(), session)
    assert len(result.postings) == 3  # kept, scored on the title alone
    assert all(p.description_raw == "" for p in result.postings)


def test_paging_stops_at_a_short_page() -> None:
    session = TextSession([("seeMoreJobPostings", SEARCH), ("jobPosting/", JOB)])
    LinkedInCollector().fetch(_board(max_pages="5"), session)
    assert sum(1 for url, _ in session.calls if "seeMoreJobPostings" in url) == 1


def test_a_challenge_is_a_block_never_an_empty_board() -> None:
    session = TextSession([("seeMoreJobPostings", "<html>Just a moment... cf-chl</html>")])
    with pytest.raises(SourceBlocked):
        LinkedInCollector().fetch(_board(), session)


def test_cards_in_an_unknown_shape_are_a_schema_change() -> None:
    session = TextSession([("seeMoreJobPostings", '<li><div class="base-card">?</div></li>')])
    with pytest.raises(SourceSchemaChanged):
        LinkedInCollector().fetch(_board(), session)


def test_an_empty_fragment_is_the_end_of_the_results() -> None:
    session = TextSession([("seeMoreJobPostings", "\n")])
    result = LinkedInCollector().fetch(_board(), session)
    assert result.postings == ()
    assert not result.truncated


def test_a_spent_budget_is_truncated() -> None:
    session = TextSession([("seeMoreJobPostings", "")])
    assert LinkedInCollector().fetch(_board(), session).truncated


class _Client:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.urls: list[str] = []

    def request(self, method: str, url: str, **_: object) -> httpx.Response:
        self.urls.append(url)
        return self.response


def test_read_offer_reads_the_guest_page_of_any_link_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client(httpx.Response(200, text=JOB))
    monkeypatch.setattr(linkedin, "CurlCffiClient", lambda: client)
    offer = read_offer(f"https://uk.linkedin.com/jobs/view/quant-at-jpm-{FIRST_ID}?trk=x")
    assert offer is not None
    assert (offer.source, offer.company) == ("linkedin", "JPMorganChase")
    assert client.urls == [f"{linkedin.DETAIL_URL}{FIRST_ID}"]


def test_read_offer_ignores_other_links_and_says_when_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert read_offer("https://jobs.lever.co/acme/123") is None
    monkeypatch.setattr(linkedin, "CurlCffiClient", lambda: _Client(httpx.Response(429)))
    with pytest.raises(SourceBlocked):
        read_offer(f"https://www.linkedin.com/jobs/view/{FIRST_ID}")
