"""Offer letters and internship certificates on the company letterhead.

Each issued document gets a number (VIF/OL/2026/001, VIF/IC/2026/001) and is stored exactly as issued, so
it can be printed again or checked later. A mistake is cancelled, never edited: the number stays used.
Nothing is sent to the intern from here; the founder prints it or saves it as a PDF.
"""

from __future__ import annotations

import re
import threading
from dataclasses import replace
from datetime import date
from typing import Any, Mapping

from ..audit import EventType
from ..common import new_id
from ..errors import InvalidTransitionError, ValidationFailedError
from .base import Context
from .documents import _e, _page, get_profile
from .models import Employee, IssuedDocument, LetterKind

CODE = {LetterKind.OFFER_LETTER: "OL", LetterKind.CERTIFICATE: "IC"}
TITLE = {LetterKind.OFFER_LETTER: "Internship Offer Letter", LetterKind.CERTIFICATE: "Certificate of Internship"}
TEXT_FIELDS = {"name": 120, "designation": 120, "team": 120, "stipend": 200, "location": 200, "hours": 200,
               "reporting_to": 120, "terms": 4000, "work": 600}
DATE_FIELDS = ("issued_on", "start_date", "end_date", "accept_by")
REQUIRED = {
    LetterKind.OFFER_LETTER: {"name": "name", "designation": "role", "start_date": "start date", "end_date": "end date",
                              "stipend": "stipend (write Unpaid if there is none)", "terms": "terms"},
    LetterKind.CERTIFICATE: {"name": "name", "designation": "role", "start_date": "start date", "end_date": "end date"},
}
DEFAULT_TERMS = """\
This is an internship for learning and training. It is not an offer of employment.
You will submit a report of your work every working day.
You will keep all information about the organisation, its clients and its projects confidential, during and after the internship.
Work you create for the organisation during the internship belongs to the organisation.
Either side may end the internship by giving written notice.
A certificate will be issued after you complete the internship successfully."""

_lock = threading.Lock()


def _day(v: Any) -> str:
    d = date.fromisoformat(str(v))
    return f"{d.day} {d:%B %Y}"


def _details(ctx: Context, e: Employee, kind: LetterKind, body: Mapping[str, Any]) -> dict[str, str]:
    errors: list[str] = []
    out: dict[str, str] = {}
    start = {"name": e.name, "designation": e.role, "team": e.team, "start_date": e.start_date, "end_date": e.end_date,
             "issued_on": ctx.today(), "terms": DEFAULT_TERMS if kind is LetterKind.OFFER_LETTER else None}
    for key, limit in TEXT_FIELDS.items():
        raw = body[key] if body.get(key) is not None else start.get(key)
        text = str(raw or "").strip()
        if len(text) > limit:
            errors.append(f"{key}: at most {limit} characters")
        if text:
            out[key] = text
    for key in DATE_FIELDS:
        raw = body[key] if body.get(key) is not None else start.get(key)
        if not raw:
            continue
        try:
            out[key] = date.fromisoformat(str(raw)).isoformat()
        except ValueError:
            errors.append(f"{key}: use YYYY-MM-DD")
    errors += [f"{label} is required" for key, label in REQUIRED[kind].items() if not out.get(key)]
    if errors:
        raise ValidationFailedError("the letter is incomplete", errors)
    if out["end_date"] < out["start_date"]:
        raise ValidationFailedError("check the dates", ["the end date is before the start date"])
    if kind is LetterKind.CERTIFICATE and out["end_date"] > ctx.today().isoformat():
        raise ValidationFailedError("check the dates", [f"the internship ends on {_day(out['end_date'])}: a "
                                                        "certificate can be issued from that day"])
    if kind is LetterKind.OFFER_LETTER and out.get("accept_by", out["issued_on"]) < out["issued_on"]:
        raise ValidationFailedError("check the dates", ["the reply date is before the letter date"])
    return out


def _next_number(ctx: Context, kind: LetterKind, year: int) -> str:
    words = re.findall(r"[A-Za-z]+", ctx.settings.organization_name or "Company")
    prefix = f"{''.join(w[0] for w in words).upper()[:5]}/{CODE[kind]}/{year}/"
    used = [int(d.number.rsplit("/", 1)[1]) for d in ctx.store.letters.list(lambda d: d.number.startswith(prefix))]
    return f"{prefix}{max(used, default=0) + 1:03d}"


def preview(ctx: Context, employee_id: str, kind: LetterKind, body: Mapping[str, Any]) -> str:
    """The page as it would print, marked as a draft. Nothing is stored and no number is used."""
    e = ctx.store.employees.get(employee_id)
    return render(ctx, IssuedDocument("", ctx.organization_id, e.employee_id, kind, "DRAFT", ctx.now(), "",
                                      _details(ctx, e, kind, body)))


def issue(ctx: Context, employee_id: str, kind: LetterKind, body: Mapping[str, Any], actor: str) -> IssuedDocument:
    e = ctx.store.employees.get(employee_id)
    details = _details(ctx, e, kind, body)
    with _lock:                                        # the database also refuses a repeated number
        live = ctx.store.letters.list(lambda d: d.employee_id == employee_id and d.kind is kind and not d.cancelled)
        if live:
            raise InvalidTransitionError(f"{e.name} already has {live[0].number}. Cancel it first to issue a new one.")
        doc = IssuedDocument(new_id("letter"), ctx.organization_id, employee_id, kind,
                             _next_number(ctx, kind, int(details["issued_on"][:4])), ctx.now(), actor, details)
        ctx.store.letters.add(doc)
    ctx.record(EventType.DOCUMENT_ISSUED, object_type="issued_document", object_id=doc.document_id, actor=actor,
               payload={"number": doc.number, "kind": kind.value, "employee_id": employee_id})
    return doc


def cancel(ctx: Context, document_id: str, actor: str) -> IssuedDocument:
    doc = ctx.store.letters.get(document_id)
    if doc.cancelled:
        return doc
    doc = ctx.mutate(ctx.store.letters, document_id, lambda d: replace(d, cancelled=True))
    ctx.record(EventType.DOCUMENT_CANCELLED, object_type="issued_document", object_id=document_id, actor=actor,
               payload={"number": doc.number})
    return doc


def listing(ctx: Context, employee_id: str) -> dict[str, Any]:
    ctx.store.employees.get(employee_id)
    docs = sorted(ctx.store.letters.list(lambda d: d.employee_id == employee_id), key=lambda d: d.created_at,
                  reverse=True)
    return {"items": docs, "default_terms": DEFAULT_TERMS, "signatory": get_profile(ctx).signatory_name}


# ---------------------------------------------------------------------------------------
# the pages
# ---------------------------------------------------------------------------------------
def _signature(p: Any) -> str:
    """A line to sign on, also when no signatory has been set yet."""
    who = (f"<b>{_e(p.signatory_name)}</b><br>{_e(p.signatory_title)}" if p.signatory_name
           else "<b>Authorised Signatory</b>")
    return f"<div class='sign'><div class='line'></div>{who}<br>{_e(p.legal_name)}</div>"


def _offer_body(p: Any, d: Mapping[str, str]) -> str:
    org = _e(p.legal_name)
    rows = [("Role", _e(d["designation"])), ("Team", _e(d.get("team"))),
            ("Duration", f"{_day(d['start_date'])} to {_day(d['end_date'])}"), ("Stipend", _e(d["stipend"])),
            ("Place of work", _e(d.get("location"))), ("Working hours", _e(d.get("hours"))),
            ("Reporting to", _e(d.get("reporting_to")))]
    table = "".join(f"<tr><th style='width:28%'>{k}</th><td>{v}</td></tr>" for k, v in rows if v)
    terms = "".join(f"<li>{_e(t.strip())}</li>" for t in d["terms"].splitlines() if t.strip())
    reply = f" by {_day(d['accept_by'])}" if d.get("accept_by") else ""
    return f"""<div class="letter">
<p>To,<br><b>{_e(d["name"])}</b></p>
<p>Dear {_e(d["name"])},</p>
<p>We are pleased to offer you an internship with <b>{org}</b>. The details are below.</p>
<table><tbody>{table}</tbody></table>
<p><b>Terms</b></p><ol>{terms}</ol>
<p>Please sign and return a copy of this letter{reply} to accept. We look forward to working with you.</p>
<div class="signs">{_signature(p)}
<div class="sign"><div class="line"></div><b>{_e(d["name"])}</b><br>Accepted by the intern<br>Date: </div></div></div>"""


def _certificate_body(p: Any, d: Mapping[str, str]) -> str:
    team = f" in the <b>{_e(d['team'])}</b> team" if d.get("team") else ""
    work = f"<p class='work'>{_e(d['work'])}</p>" if d.get("work") else ""
    return f"""<div class="certificate">
<p>This is to certify that</p>
<p class="who">{_e(d["name"])}</p>
<p>has completed an internship with <b>{_e(p.legal_name)}</b><br>as <b>{_e(d["designation"])}</b>{team}<br>
from <b>{_day(d["start_date"])}</b> to <b>{_day(d["end_date"])}</b>.</p>
{work}
<p>We thank {_e(d["name"])} for the contribution and wish them success in the future.</p>
{_signature(p)}</div>"""


def render(ctx: Context, doc: IssuedDocument) -> str:
    if doc.cancelled:
        raise InvalidTransitionError(f"{doc.number} was cancelled and cannot be printed")
    p, d = get_profile(ctx), doc.details
    body = _offer_body(p, d) if doc.kind is LetterKind.OFFER_LETTER else _certificate_body(p, d)
    return _page(p, TITLE[doc.kind], doc.number, date.fromisoformat(d["issued_on"]), body, "", sign=False,
                 draft=doc.number == "DRAFT")
