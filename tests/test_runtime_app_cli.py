"""`jobtracker app add --url` with nothing else: the offer is read off its page (WP21)."""

from pathlib import Path

import pytest

from conftest import _API_TEST_ENV, STUB_PDF
from jobtracker.collect.offer_page import OfferPage
from jobtracker.core.db import connect
from jobtracker.runtime import app_cli
from jobtracker.runtime.cli import main
from jobtracker.store.applications import list_applications

pytestmark = pytest.mark.db

_LINKEDIN_URL = "https://uk.linkedin.com/jobs/view/quant-developer-at-acme-4478637729?trk=x"


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in _API_TEST_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("JT_DB_PATH", str(tmp_path / "jobtracker.db"))
    monkeypatch.setattr("jobtracker.career.offer.html_to_pdf", lambda _html: STUB_PDF)


def _offer(source: str, url: str = _LINKEDIN_URL) -> OfferPage:
    return OfferPage(
        url="https://www.linkedin.com/jobs/view/4478637729" if source == "linkedin" else url,
        title="Quantitative Developer",
        company="Acme Capital",
        location="London, England, United Kingdom",
        description_html="<p>Build the <b>C++</b> pricing library.</p>",
        source=source,
    )


def _applications(tmp_path: Path) -> list[object]:
    return list(list_applications(connect(tmp_path / "jobtracker.db")))


def test_a_linkedin_link_alone_records_the_application_and_typesets_the_offer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(app_cli, "read_linkedin_offer", lambda url: _offer("linkedin"))
    assert main(["app", "add", "--url", _LINKEDIN_URL]) == 0

    (application,) = list_applications(connect(tmp_path / "jobtracker.db"))
    assert application.company == "Acme Capital"
    assert application.title == "Quantitative Developer"
    assert application.location == "London, England, United Kingdom"
    assert application.dossier is not None
    offer_pdf = tmp_path / "career" / "applications" / application.dossier / "offer.pdf"
    assert offer_pdf.read_bytes() == STUB_PDF  # typeset: LinkedIn prints under a sign-in wall
    assert "read from the page (linkedin)" in capsys.readouterr().err


def test_typed_in_fields_win_over_the_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_cli, "read_linkedin_offer", lambda url: _offer("linkedin"))
    assert main(["app", "add", "--url", _LINKEDIN_URL, "--company", "Acme"]) == 0
    (application,) = list_applications(connect(tmp_path / "jobtracker.db"))
    assert (application.company, application.title) == ("Acme", "Quantitative Developer")


def test_another_site_is_printed_and_typeset_only_if_printing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "https://jobs.example.test/acme/123"
    monkeypatch.setattr(app_cli, "_read_offer", lambda u: _offer("json-ld", u))

    class _NoBrowser:
        def __enter__(self) -> "_NoBrowser":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def print_pdf(self, url: str) -> bytes:
            raise app_cli.CollectError("no browser here")

    monkeypatch.setattr(app_cli, "BrowserClient", _NoBrowser)
    assert main(["app", "add", "--url", url]) == 0
    (application,) = list_applications(connect(tmp_path / "jobtracker.db"))
    assert application.dossier is not None
    assert (tmp_path / "career" / "applications" / application.dossier / "offer.pdf").exists()
    assert "page not printable: offer archived (typeset)" in capsys.readouterr().err


def test_an_unreadable_page_asks_for_the_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(app_cli, "_read_offer", lambda u: None)
    assert main(["app", "add", "--url", "https://jobs.example.test/x"]) == 2
    assert "give --company and --title" in capsys.readouterr().err
    assert _applications(tmp_path) == []


def test_a_blank_printed_page_falls_back_to_the_text_read_off_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "https://acme.wd3.myworkdayjobs.com/External/job/Zurich/Quant_R1"
    monkeypatch.setattr(app_cli, "_read_offer", lambda u: _offer("json-ld", u))

    class _BlankPrinter:
        def __enter__(self) -> "_BlankPrinter":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def print_pdf(self, url: str) -> bytes:
            return b"%PDF-1.4 empty page"  # what Workday printed before it drew

    monkeypatch.setattr(app_cli, "BrowserClient", _BlankPrinter)
    assert main(["app", "add", "--url", url]) == 0
    (application,) = list_applications(connect(tmp_path / "jobtracker.db"))
    assert application.dossier is not None
    offer_pdf = tmp_path / "career" / "applications" / application.dossier / "offer.pdf"
    assert offer_pdf.read_bytes() == STUB_PDF  # typeset, not the blank print
    assert "page not printable: offer archived (typeset)" in capsys.readouterr().err
