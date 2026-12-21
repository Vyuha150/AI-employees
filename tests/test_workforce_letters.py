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
    body = {"duties": "As {role}, you will <i>build</i> apps."}
    doc = letters.issue(wf.ctx, asha.employee_id, OFFER, body, "boss")
    assert doc.number.endswith(f"/OL/{wf.ctx.today().year}/001")
    html = letters.render(wf.ctx, doc)
    for text in ("Asha &lt;b&gt;R", "Web developer intern", "Subject: Offer of Appointment", doc.number,
                 "<h3>1. Designation</h3>", "<h3>2. Technical Areas</h3>", "<b>Frontend Development</b>",
                 "<li>complete assigned deliverables within agreed timelines.</li></ul>", "<h3>18. Termination</h3>",
                 "<h3>19. Acceptance</h3>", "ACCEPTANCE OF OFFER", "Email: asha@x.in",
                 "As Web developer intern, you will &lt;i&gt;build", "Founder &amp; Director", 'class="art-top"'):
        assert text in html
    assert "Asha <b>R" not in html and "DRAFT" not in html
    update_profile(wf.ctx, {"signatory_name": "A. Director", "signatory_title": "Director"}, "boss")
    assert "A. Director" in letters.render(wf.ctx, doc)


def test_offer_letter_sections_can_be_changed_and_renumber(wf, asha):
    body = {"skills": "", "summary": "", "terms": "# Conduct\nBe kind.\n- one\n- two\nAfter.", "accept_by": "2099-01-01",
            **days(wf, 1, 30)}
    html = letters.preview(wf.ctx, asha.employee_id, OFFER, body)
    for text in ("<h3>2. Key Responsibilities</h3>", "<h3>3. Conduct</h3><p>Be kind.</p><ul><li>one</li><li>two</li></ul>"
                 "<p>After.</p>", "<h3>4. Acceptance</h3>", "by 1 January 2099", "Period: from"):
        assert text in html
    assert "Technical Areas" not in html and "GitHub &amp; Repository" not in html


@pytest.mark.parametrize("role, team, key", [
    ("Full Stack & AI Application Developer", None, "full_stack"), ("AI/ML Intern", "IT", "ai"),
    ("Web Developer Intern", "IT", "web"), ("Web Designer", "IT", "design"), ("Back-end developer", "IT", "backend"),
    ("Software Developer", "Other", "full_stack"), ("Social Media Intern", "Marketing", "marketing"),
    ("Influencer Marketing Intern", "Marketing", "influencer"), ("Content Writer", "Marketing", "content"),
    ("Sales Intern", "Sales", "sales"), ("Intern", "CSR", "csr"), ("Intern", "College Club", "campus"),
    ("HR Intern", "Other", "hr"), ("Intern", "Operations", "operations"), (None, "IT", "full_stack"),
    ("Email maintainer", "Other", "general"), (None, None, "general")])
def test_offer_text_is_chosen_by_role_then_team(role, team, key):
    assert letters.offer_role(role, team)["key"] == key


def test_every_role_prints_a_complete_letter(wf, asha):
    assert len({r["key"] for r in letters.offer_roles()}) == len(letters.offer_roles()) == 14
    for r in letters.offer_roles():
        html = letters.preview(wf.ctx, asha.employee_id, OFFER, {
            "designation": "Some Intern", **{k: r[k] for k in letters.OFFER_TEXT}})
        assert "As Some Intern, you will be responsible" in html and "{role}" not in html
        technical = r["track"] == "technical"
        assert ("Technical Areas" in html) is technical and ("GitHub &amp; Repository" in html) is technical
        assert ("<h3>19. Acceptance" if technical else "<h3>16. Acceptance") in html
    html = letters.preview(wf.ctx, asha.employee_id, OFFER, {"designation": "Sales Intern"})      # chosen by itself
    assert "Lead Generation" in html and "source code" not in html and "software, AI" not in html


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
    for body in ({"duties": " "}, {"designation": ""}, days(wf, 30, 1), {"start_date": "soon"}):
        with pytest.raises(ValidationFailedError):
            letters.issue(wf.ctx, asha.employee_id, OFFER, body, "boss")
    assert letters.listing(wf.ctx, asha.employee_id)["items"] == []


def test_preview_stores_nothing_and_cancel_never_reuses_a_number(wf, asha):
    body = days(wf, 1, 30)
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


def test_experience_letter_needs_a_finished_internship(wf, asha):
    kind = LetterKind.EXPERIENCE
    with pytest.raises(ValidationFailedError) as e:
        letters.preview(wf.ctx, asha.employee_id, kind, days(wf, -30, 5))
    assert "an experience letter can be issued from that day" in str(vars(e.value))
    doc = letters.issue(wf.ctx, asha.employee_id, kind, {**days(wf, -30, 0), "work": "- Built <the> site\nTested it"}, "boss")
    html = letters.render(wf.ctx, doc)
    assert "/EL/" in doc.number and "<li>Built &lt;the&gt; site</li><li>Tested it</li>" in html and "relieved" in html


def test_recommendation_uses_the_founders_own_words(wf, asha):
    kind = LetterKind.RECOMMENDATION
    with pytest.raises(ValidationFailedError) as e:
        letters.preview(wf.ctx, asha.employee_id, kind, days(wf, -30, 5))
    assert "why you recommend them is required" in str(vars(e.value))
    body = {"summary": "Asha is careful & quick."}
    now = letters.preview(wf.ctx, asha.employee_id, kind, {**days(wf, -30, 5), **body})
    assert "has been working with" in now and "careful &amp; quick" in now and "/LR/" not in now
    assert "worked with" in letters.preview(wf.ctx, asha.employee_id, kind, {**days(wf, -30, 0), **body})
