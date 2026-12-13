"""One offer's own page, read for `jobtracker app add --url` — blueprint/wp/WP21-applications.md.

An application to an offer JobTracker never collected starts from its link alone. Most job
pages carry a schema.org `JobPosting` in a `<script type="application/ld+json">` block
(Greenhouse, Lever, Ashby, Workday, SmartRecruiters, most company sites: Google for Jobs reads
it), so that block gives the title, employer, place and description without one selector per
site. LinkedIn has none: `collect/aggregators/linkedin.py` reads its guest page instead.

Pure: the caller fetches the page.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

_LD_JSON = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_META = re.compile(r"<meta\s+[^>]*>", re.IGNORECASE)
_ATTR = re.compile(r'(\w[\w:-]*)\s*=\s*"([^"]*)"')


@dataclass(frozen=True)
class OfferPage:
    """What an application needs from the offer: who, what, where, and its text (HTML)."""

    url: str
    title: str
    company: str | None
    location: str | None
    description_html: str
    source: str  # "linkedin", "json-ld", "meta"


def parse_offer_page(page: str, *, url: str) -> OfferPage | None:
    """The offer on `page`: its JSON-LD `JobPosting`, else its OpenGraph title; None if neither."""
    posting = next(_job_postings(page), None)
    if posting is not None:
        title = _str(posting.get("title"))
        if title:
            return OfferPage(
                url=url,
                title=title,
                company=_organization(posting.get("hiringOrganization")),
                location=_place(posting.get("jobLocation")),
                description_html=_str(posting.get("description")) or "",
                source="json-ld",
            )
    meta = _meta(page)
    title = meta.get("og:title") or meta.get("twitter:title")
    if not title:
        return None
    return OfferPage(
        url=url,
        title=title,
        company=meta.get("og:site_name"),
        location=None,
        description_html=meta.get("og:description") or meta.get("description") or "",
        source="meta",
    )


def _job_postings(page: str) -> Iterator[dict[str, Any]]:
    for block in _LD_JSON.findall(page):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        yield from _walk(data)


def _walk(data: Any) -> Iterator[dict[str, Any]]:
    if isinstance(data, list):
        for item in data:
            yield from _walk(item)
    elif isinstance(data, dict):
        kind = data.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        if "JobPosting" in kinds:
            yield data
        if "@graph" in data:
            yield from _walk(data["@graph"])


def _str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = html.unescape(value).strip()
    return text or None


def _organization(value: Any) -> str | None:
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        return _str(value.get("name"))
    return _str(value)


def _place(value: Any) -> str | None:
    places = value if isinstance(value, list) else [value]
    labels = []
    for place in places:
        if not isinstance(place, dict):
            continue
        address = place.get("address")
        if isinstance(address, dict):
            parts = [
                _str(address.get(key))
                for key in ("addressLocality", "addressRegion", "addressCountry")
            ]
            country = address.get("addressCountry")
            if isinstance(country, dict):
                parts[2] = _str(country.get("name"))
            label = ", ".join(dict.fromkeys(p for p in parts if p))
        else:
            label = _str(address) or _str(place.get("name")) or ""
        if label:
            labels.append(label)
    return " / ".join(dict.fromkeys(labels)) or None


def _meta(page: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for tag in _META.findall(page[:200_000]):
        attrs = dict(_ATTR.findall(tag))
        key = attrs.get("property") or attrs.get("name")
        content = attrs.get("content")
        if key and content:
            found.setdefault(key.lower(), html.unescape(content).strip())
    return found
