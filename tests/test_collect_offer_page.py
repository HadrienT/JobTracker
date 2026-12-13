"""`collect.offer_page`: an offer's page → company, title, place, text (WP21 `app add --url`)."""

import json

import pytest

from jobtracker.collect.offer_page import parse_offer_page

pytestmark = pytest.mark.contract


def _ld(data: object) -> str:
    script = f'<script type="application/ld+json">{json.dumps(data)}</script>'
    return f"<html><head>{script}</head></html>"


_POSTING = {
    "@context": "https://schema.org",
    "@type": "JobPosting",
    "title": "Quant Developer &amp; Researcher",
    "description": "<p>Build pricing libraries in C++.</p>",
    "hiringOrganization": {"@type": "Organization", "name": "Acme Capital"},
    "jobLocation": [
        {"@type": "Place", "address": {"addressLocality": "London", "addressCountry": "GB"}},
        {
            "@type": "Place",
            "address": {"addressLocality": "Zurich", "addressCountry": {"name": "Switzerland"}},
        },
    ],
}


def test_a_json_ld_job_posting_gives_everything() -> None:
    offer = parse_offer_page(_ld(_POSTING), url="https://x.test/1")
    assert offer is not None
    assert offer.source == "json-ld"
    assert offer.title == "Quant Developer & Researcher"
    assert offer.company == "Acme Capital"
    assert offer.location == "London, GB / Zurich, Switzerland"
    assert "C++" in offer.description_html


def test_the_posting_is_found_inside_a_graph_and_among_other_blocks() -> None:
    page = (
        _ld({"@type": "Organization", "name": "Acme"})
        + '<script type="application/ld+json">{not json</script>'
        + _ld({"@context": "https://schema.org", "@graph": [{"@type": "WebPage"}, _POSTING]})
    )
    offer = parse_offer_page(page, url="https://x.test/1")
    assert offer is not None and offer.company == "Acme Capital"


def test_without_json_ld_the_opengraph_title_is_used() -> None:
    page = (
        '<html><head><meta property="og:title" content="Quant Developer">'
        '<meta property="og:site_name" content="Acme">'
        '<meta name="description" content="Pricing &amp; risk"></head></html>'
    )
    offer = parse_offer_page(page, url="https://x.test/1")
    assert offer is not None
    assert (offer.source, offer.title, offer.company) == ("meta", "Quant Developer", "Acme")
    assert offer.description_html == "Pricing & risk"


def test_a_page_with_neither_is_none() -> None:
    assert parse_offer_page("<html><title>Careers</title></html>", url="https://x.test") is None
