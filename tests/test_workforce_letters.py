"""Offer letters and internship certificates."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from command_center.errors import InvalidTransitionError, ValidationFailedError
from command_center.workforce import letters
from command_center.workforce.documents import update_profile
from command_center.workforce.models import LetterKind

from .test_workforce import clock, make  # noqa: F401  (clock is a fixture)

OFFER, CERT = LetterKind.OFFER_LETTER, LetterKind.CERTIFICATE


@pytest.fixture
def wf(clock):  # noqa: F811
    return make(clock)


@pytest.fixture
def asha(wf):
    return wf.reports.add_employee(name="Asha <b>R", team="IT", email="asha@x.in", role="Web developer intern")


def days(wf, start, end):
    t = wf.ctx.today()
    return {"start_date": (t + timedelta(days=start)).isoformat(), "end_date": (t + timedelta(days=end)).isoformat()}


def test_offer_letter_is_numbered_stored_and_escaped(wf, asha):
    body = {**days(wf, 3, 63), "stipend": "Unpaid", "reporting_to": "Team lead"}
    doc = letters.issue(wf.ctx, asha.employee_id, OFFER, body, "boss")
    assert doc.number.endswith(f"/OL/{wf.ctx.today().year}/001")
    html = letters.render(wf.ctx, doc)
    for text in ("Asha &lt;b&gt;R", "Web developer intern", "Unpaid", "not an offer of employment", doc.number,
                 "Accepted by the intern", "Founder &amp; Director", 'class="art-top"'):
        assert text in html
    assert "<b>R" not in html and "DRAFT" not in html
    update_profile(wf.ctx, {"signatory_name": "A. Director", "signatory_title": "Director"}, "boss")
    assert "A. Director" in letters.render(wf.ctx, doc)


def test_stipend_letter_follows_the_company_wording(wf, asha):
    body = {"amount": "5,000", "duties": "Build <i>apps</i>.\nTest them.", "papers": "Offer Letter and NDA"}
    doc = letters.issue(wf.ctx, asha.employee_id, LetterKind.STIPEND_LETTER, body, "boss")
    html = letters.render(wf.ctx, doc)
    assert "/SL/" in doc.number
    for text in ("₹5,000/- (Rupees Five Thousand Only)", "Email: asha@x.in", "Build &lt;i&gt;apps", "<p>Test them.</p>",
                 "As your Offer Letter and NDA have already been shared", "Candidate Acceptance",
                 "outlined in your Offer Letter"):
        assert text in html
    html = letters.preview(wf.ctx, asha.employee_id, LetterKind.STIPEND_LETTER, {"amount": "7500.50"})
    assert "₹7,500.50/- (Rupees Seven Thousand Five Hundred and Fifty Paise Only)" in html
    assert "already been shared" not in html and "Offer Letter" not in html
    for amount in ("", "0", "free", "-5"):
        with pytest.raises(ValidationFailedError):
            letters.preview(wf.ctx, asha.employee_id, LetterKind.STIPEND_LETTER, {"amount": amount})


def test_certificate_only_after_the_internship_ends(wf, asha):
    with pytest.raises(ValidationFailedError) as e:
        letters.issue(wf.ctx, asha.employee_id, CERT, days(wf, -30, 1), "boss")
    assert "can be issued from that day" in str(e.value.errors if hasattr(e.value, "errors") else e.value)
    doc = letters.issue(wf.ctx, asha.employee_id, CERT, days(wf, -60, 0), "boss")
    html = letters.render(wf.ctx, doc)
    assert "/IC/" in doc.number and "This is to certify that" in html and "Terms" not in html


def test_missing_details_and_wrong_dates_are_refused(wf, asha):
    for body in ({"stipend": "Unpaid"}, days(wf, 1, 30), {**days(wf, 30, 1), "stipend": "Unpaid"},
                 {"start_date": "soon", "end_date": "later", "stipend": "x"}):
        with pytest.raises(ValidationFailedError):
            letters.issue(wf.ctx, asha.employee_id, OFFER, body, "boss")
    assert letters.listing(wf.ctx, asha.employee_id)["items"] == []


def test_preview_stores_nothing_and_cancel_never_reuses_a_number(wf, asha):
    body = {**days(wf, 1, 30), "stipend": "Unpaid"}
    assert "DRAFT" in letters.preview(wf.ctx, asha.employee_id, OFFER, body)
    assert letters.listing(wf.ctx, asha.employee_id)["items"] == []
    first = letters.issue(wf.ctx, asha.employee_id, OFFER, body, "boss")
    with pytest.raises(InvalidTransitionError, match="Cancel it first"):
        letters.issue(wf.ctx, asha.employee_id, OFFER, body, "boss")
    cancelled = letters.cancel(wf.ctx, first.document_id, "boss")
    with pytest.raises(InvalidTransitionError, match="cancelled"):
        letters.render(wf.ctx, cancelled)
    assert letters.issue(wf.ctx, asha.employee_id, OFFER, body, "boss").number.endswith("/002")


def test_a_reprint_keeps_the_details_as_issued(wf, asha):
    doc = letters.issue(wf.ctx, asha.employee_id, CERT, days(wf, -60, -1), "boss")
    wf.ctx.mutate(wf.ctx.store.employees, asha.employee_id, lambda e: replace(e, role="Other"))
    html = letters.render(wf.ctx, wf.ctx.store.letters.get(doc.document_id))
    assert "Web developer intern" in html and letters._day(date(2026, 1, 5)) == "5 January 2026"
