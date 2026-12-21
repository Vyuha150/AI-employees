"""Offer, stipend, experience and recommendation letters and internship certificates on the letterhead.

Each issued document gets a number (VIF/OL/2026/001, VIF/IC/2026/001) and is stored exactly as issued, so
it can be printed again or checked later. A mistake is cancelled, never edited: the number stays used.
Nothing is sent to the intern from here; the founder prints it or saves it as a PDF.
"""

from __future__ import annotations

import re
import threading
from functools import lru_cache
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any, Mapping

import yaml

from ..audit import EventType
from ..common import new_id
from ..errors import InvalidTransitionError, ValidationFailedError
from ..resources import read_text
from .base import Context
from .documents import _e, _page, get_profile
from .models import Employee, IssuedDocument, LetterKind
from .money import in_words, inr, number

CODE = {LetterKind.OFFER_LETTER: "OL", LetterKind.CERTIFICATE: "IC", LetterKind.STIPEND_LETTER: "SL",
        LetterKind.NDA: "NDA", LetterKind.QUOTATION: "QT", LetterKind.INVOICE: "IN", LetterKind.MOU: "MOU",
        LetterKind.EXPERIENCE: "EL", LetterKind.RECOMMENDATION: "LR", LetterKind.RECEIPT: "RC",
        LetterKind.COMPLETION: "PC", LetterKind.MINUTES: "MM"}
INTERN_KINDS = (LetterKind.OFFER_LETTER, LetterKind.STIPEND_LETTER, LetterKind.CERTIFICATE, LetterKind.EXPERIENCE,
                LetterKind.RECOMMENDATION)
SERVED = (LetterKind.CERTIFICATE, LetterKind.EXPERIENCE, LetterKind.RECOMMENDATION)     # say when and where they worked
FINISHED = {LetterKind.CERTIFICATE: "a certificate", LetterKind.EXPERIENCE: "an experience letter"}
TITLE = {LetterKind.OFFER_LETTER: "Offer Letter", LetterKind.CERTIFICATE: "Certificate of Internship",
         LetterKind.STIPEND_LETTER: "Stipend and Acceptance Letter",
         LetterKind.EXPERIENCE: "Experience and Relieving Letter",
         LetterKind.RECOMMENDATION: "Letter of Recommendation"}
TEXT_FIELDS = {"name": 120, "designation": 120, "team": 120, "work": 600, "amount": 20, "email": 200, "phone": 40,
               "papers": 200, "track": 10, "summary": 3000, "skills": 3000, "duties": 4000, "terms": 15000}
DATE_FIELDS = ("issued_on", "start_date", "end_date", "accept_by")
REQUIRED = {
    LetterKind.OFFER_LETTER: {"name": "name", "designation": "role", "duties": "key responsibilities"},
    LetterKind.CERTIFICATE: {"name": "name", "designation": "role", "start_date": "start date", "end_date": "end date"},
    LetterKind.STIPEND_LETTER: {"name": "name", "designation": "role", "amount": "monthly stipend"},
    LetterKind.EXPERIENCE: {"name": "name", "designation": "role", "start_date": "start date", "end_date": "end date"},
    LetterKind.RECOMMENDATION: {"name": "name", "designation": "role", "start_date": "start date",
                                "summary": "why you recommend them"},
}
OFFER_TEXT = ("track", "summary", "skills", "duties", "terms")


@lru_cache(maxsize=1)
def offer_roles() -> tuple[dict[str, Any], ...]:
    """The starting text for each kind of role (config/offer_letter.yaml)."""
    raw = yaml.safe_load(read_text("config", "offer_letter.yaml"))
    return tuple({"key": r["key"], "label": r["label"], "track": r["track"], "terms": raw[f"{r['track']}_terms"],
                  **{k: r[k] for k in ("summary", "skills", "duties")},
                  **{k: r.get(k, []) for k in ("match", "also", "teams")}} for r in raw["roles"])


def offer_role(designation: str | None, team: str | None = None) -> dict[str, Any]:
    """The text that fits a role: by the words in the role, then by the team, then the general text. The form in
    the Command Center follows the same rule (offerRoleFor)."""
    words, group = (f" {' '.join(re.findall(r'[a-z0-9]+', (x or '').lower()))} " for x in (designation, team))
    for field, text in (("match", words), ("also", words), ("teams", group)):
        for r in offer_roles():
            if any(f" {w} " in text for w in r[field]):
                return r
    return offer_roles()[-1]


_lock = threading.Lock()


def _day(v: Any) -> str:
    d = date.fromisoformat(str(v))
    return f"{d.day} {d:%B %Y}"


def _details(ctx: Context, e: Employee, kind: LetterKind, body: Mapping[str, Any]) -> dict[str, str]:
    errors: list[str] = []
    out: dict[str, str] = {}
    start: dict[str, Any] = {"name": e.name, "designation": e.role, "issued_on": ctx.today()}
    if kind in SERVED:
        start |= {"team": e.team, "start_date": e.start_date, "end_date": e.end_date}
    else:
        start |= {"email": e.email, "phone": e.phone}
    if kind is LetterKind.OFFER_LETTER:
        role = offer_role(body.get("designation") or e.role, e.team)
        start |= {k: role[k] for k in OFFER_TEXT}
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
    if kind is LetterKind.STIPEND_LETTER and out.get("amount"):
        amount = number(out["amount"], "monthly stipend", errors, top=Decimal(10_000_000), places=2)
        if not amount and not errors:
            errors.append("monthly stipend: must be more than zero")
        out["amount"] = f"{amount:.2f}"
    if errors:
        raise ValidationFailedError("the letter is incomplete", errors)
    if out.get("end_date", "9999") < out.get("start_date", ""):
        raise ValidationFailedError("check the dates", ["the end date is before the start date"])
    if kind in FINISHED and out["end_date"] > ctx.today().isoformat():
        raise ValidationFailedError("check the dates", [f"the internship ends on {_day(out['end_date'])}: "
                                                        f"{FINISHED[kind]} can be issued from that day"])
    if kind is LetterKind.RECOMMENDATION and out["start_date"] > ctx.today().isoformat():
        raise ValidationFailedError("check the dates", ["they have not started yet"])
    if kind is LetterKind.OFFER_LETTER and out.get("accept_by", out["issued_on"]) < out["issued_on"]:
        raise ValidationFailedError("check the dates", ["the reply date is before the letter date"])
    return out


def _next_number(ctx: Context, kind: LetterKind, issued_on: str) -> str:
    year = issued_on[:4]
    if kind is LetterKind.INVOICE:                     # GST: one series per financial year, at most 16 characters
        start = int(year) - (issued_on[5:7] < "04")
        year = f"{start % 100:02d}-{(start + 1) % 100:02d}"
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
    return store_new(ctx, kind, _details(ctx, e, kind, body), actor, e)


def store_new(ctx: Context, kind: LetterKind, details: Mapping[str, Any], actor: str,
              intern: Employee | None = None) -> IssuedDocument:
    """Give the next number and keep the document. An intern has at most one live letter of each kind."""
    employee_id = intern.employee_id if intern else None
    with _lock:                                        # the database also refuses a repeated number
        if intern:
            live = ctx.store.letters.list(
                lambda d: d.employee_id == employee_id and d.kind is kind and not d.cancelled)
            if live:
                raise InvalidTransitionError(
                    f"{intern.name} already has {live[0].number}. Cancel it first to issue a new one.")
        doc = IssuedDocument(new_id("letter"), ctx.organization_id, employee_id, kind,
                             _next_number(ctx, kind, details["issued_on"]), ctx.now(), actor, details)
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
    return {"items": docs, "offer_roles": offer_roles(), "signatory": get_profile(ctx).signatory_name}


# ---------------------------------------------------------------------------------------
# the pages
# ---------------------------------------------------------------------------------------
def _signature(p: Any) -> str:
    """A line to sign on, also when no signatory has been set yet."""
    who = (f"<b>{_e(p.signatory_name)}</b><br>{_e(p.signatory_title)}" if p.signatory_name
           else "<b>Authorised Signatory</b>")
    return f"<div class='sign'><div class='line'></div>{who}<br>{_e(p.legal_name)}</div>"


def _paragraphs(text: str, role: str) -> str:
    """Plain lines as paragraphs, lines starting with "- " as bullet points."""
    out, bullets = "", ""
    for line in [*(x.strip() for x in text.replace("{role}", role).splitlines()), ""]:
        if line.startswith("- "):
            bullets += f"<li>{_e(line[2:].strip())}</li>"
            continue
        if bullets and line:
            out, bullets = out + f"<ul>{bullets}</ul>", ""
        if line:
            out += f"<p>{_e(line)}</p>"
    return out + (f"<ul>{bullets}</ul>" if bullets else "")


def _skills_table(text: str, column: str) -> str:
    rows = ""
    for line in filter(None, (x.strip() for x in text.splitlines())):
        area, colon, detail = line.partition(":")
        rows += (f"<tr><td><b>{_e(area.strip())}</b></td><td>{_e(detail.strip())}</td></tr>" if colon
                 else f"<tr><td colspan='2'>{_e(line)}</td></tr>")
    return (f"<table><thead><tr><th style='width:24%'>Area</th><th>{column}</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>")


def _offer_body(p: Any, d: Mapping[str, str]) -> str:
    """Follows the offer letter the company already uses, section by section. Roles outside technology (track
    "general") get neutral headings."""
    org, name, role = _e(p.legal_name), _e(d["name"]), _e(d["designation"])
    reach = "".join(f"<br>{k}: {_e(d[f])}" for k, f in (("Email", "email"), ("Mobile", "phone")) if d.get(f))
    general = d.get("track") == "general"
    period = ""
    if d.get("start_date"):
        until = f" to {_day(d['end_date'])}" if d.get("end_date") else ""
        period = f"<p>Period: from {_day(d['start_date'])}{until}.</p>"
    sections = [("Designation", f"<p><b>{role}</b></p>{period}")]
    if d.get("skills"):
        areas, column = (("areas", "Responsibilities") if general
                         else ("technical areas", "Technologies / Responsibilities"))
        sections.append(("Areas of Work" if general else "Technical Areas",
                         f"<p>Your role may involve working across the following {areas}:</p>"
                         + _skills_table(d["skills"], column)))
    sections.append(("Key Responsibilities", _paragraphs(d["duties"], d["designation"])))
    for part in re.split(r"(?m)^\s*# ", "\n" + d.get("terms", ""))[1:]:
        title, _, text = part.partition("\n")
        sections.append((title.strip(), _paragraphs(text, d["designation"])))
    reply = f" by {_day(d['accept_by'])}" if d.get("accept_by") else ""
    aim = ("initiatives" if general else
           "technology, innovation, software, AI, and digital development initiatives")
    sections.append(("Acceptance", f"""<p>We are pleased to offer you the position of <b>{role}</b> at {org} and look
forward to your contribution to the Foundation's {aim}.</p><p>Please sign and return a copy of this letter{reply} as confirmation of your acceptance.</p>"""))
    numbered = "".join(f"<h3>{n}. {_e(title)}</h3>{text}" for n, (title, text) in enumerate(sections, 1))
    return f"""<div class="letter offer">
<p>To<br><b>{name}</b>{reach}</p>
<p><b>Subject: Offer of Appointment – {role}</b></p>
<p>Dear <b>{name}</b>,</p>
<p>{org} is pleased to offer you the position of <b>{role}</b> with the Foundation.</p>
{_paragraphs(d.get("summary", ""), d["designation"])}
{numbered}
<div class="closing"><p>For <b>{org}</b></p>{_signature(p)}</div>
<div class="closing accept"><h3>ACCEPTANCE OF OFFER</h3>
<p>I, <b>{name}</b>, hereby acknowledge that I have read and understood the terms of this Offer Letter and accept the
offer for the position of <b>{role}</b> at {org}.</p>
<p><b>Name:</b> {name}</p><p><b>Signature:</b> __________________________</p>
<p><b>Date:</b> _______________________________</p></div></div>"""


def _stipend_body(p: Any, d: Mapping[str, str]) -> str:
    """Follows the wording of the stipend letter the company already uses."""
    org, name, role = _e(p.legal_name), _e(d["name"]), _e(d["designation"])
    amount = Decimal(d["amount"])
    money = f"₹{inr(amount).removesuffix('.00')}/- ({in_words(amount)})"
    reach = "".join(f"<br>{k}: {_e(d[f])}" for k, f in (("Email", "email"), ("Contact", "phone")) if d.get(f))
    duties = "".join(f"<p>{_e(x.strip())}</p>" for x in d.get("duties", "").splitlines() if x.strip())
    papers = _e(d.get("papers"))
    shared = (f"<p>As your {papers} have already been shared with you, this letter serves as the official confirmation "
              "of your monthly stipend and appointment.</p>" if papers else
              "<p>This letter serves as the official confirmation of your monthly stipend and appointment.</p>")
    read = (f" I confirm that I have received and understood the terms and conditions mentioned in my {papers}."
            if papers else "")
    under = " and the applicable terms and conditions outlined in your Offer Letter" if "offer letter" in papers.lower() else ""
    return f"""<div class="letter">
<p>To:<br><b>{name}</b>{reach}</p>
<p><b>Subject: Stipend Confirmation and Acceptance of Appointment – {role}</b></p>
<p>Dear {name},</p>
<p>Greetings from {org}.</p>
<p>We are pleased to confirm your appointment as a <b>{role}</b> at {org}. Following your selection, we are offering
you a monthly stipend of <b>{money}</b>.</p>
{duties}
<p>The stipend will be paid monthly, subject to your active engagement{under}.</p>
{shared}
<p><b>Acceptance</b></p>
<p>I, <b>{name}</b>, hereby acknowledge and accept the monthly stipend of {money} for the position of {role} at
{org}.{read} I agree to abide by the organization's policies, maintain confidentiality, and fulfil my assigned
responsibilities.</p>
<div class="signs">{_signature(p)}
<div class="sign"><div class="line"></div><b>{name}</b><br>Candidate Acceptance<br>Date: </div></div></div>"""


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


def _experience_body(p: Any, d: Mapping[str, str]) -> str:
    org, name, role = _e(p.legal_name), _e(d["name"]), _e(d["designation"])
    team = f" in the <b>{_e(d['team'])}</b> team" if d.get("team") else ""
    work = f"<p>During this period, their work included:</p>{_bullets(d['work'])}" if d.get("work") else ""
    return f"""<div class="letter">
<p><b>To whomsoever it may concern</b></p>
<p>This is to certify that <b>{name}</b> worked with <b>{org}</b> as <b>{role}</b>{team} from
<b>{_day(d["start_date"])}</b> to <b>{_day(d["end_date"])}</b>.</p>{work}
<p>{name} has been relieved of their responsibilities at {org} with effect from the close of work on
{_day(d["end_date"])}.</p>
<p>We thank {name} for their contribution and wish them success in the future.</p>
{_signature(p)}</div>"""


def _recommendation_body(p: Any, d: Mapping[str, str]) -> str:
    org, name, role = _e(p.legal_name), _e(d["name"]), _e(d["designation"])
    team = f" in the {_e(d['team'])} team" if d.get("team") else ""
    done = d.get("end_date") and d["end_date"] <= d["issued_on"]
    period = (f"worked with <b>{org}</b> as <b>{role}</b>{team} from {_day(d['start_date'])} to {_day(d['end_date'])}"
              if done else f"has been working with <b>{org}</b> as <b>{role}</b>{team} since {_day(d['start_date'])}")
    work = f"<p>Their work included:</p>{_bullets(d['work'])}" if d.get("work") else ""
    return f"""<div class="letter">
<p><b>To whomsoever it may concern</b></p>
<p>I am pleased to recommend <b>{name}</b>, who {period}.</p>{work}
{_paragraphs(d["summary"], d["designation"])}
<p>I recommend {name} for further studies and professional opportunities, and wish them every success.</p>
{_signature(p)}</div>"""


def _bullets(text: str) -> str:
    return "<ul>" + "".join(f"<li>{_e(x)}</li>" for x in (y.strip(" -•\t") for y in text.splitlines()) if x) + "</ul>"


def check_printable(doc: IssuedDocument) -> None:
    if doc.cancelled:
        raise InvalidTransitionError(f"{doc.number} was cancelled and cannot be printed")


def render(ctx: Context, doc: IssuedDocument) -> str:
    check_printable(doc)
    p, d = get_profile(ctx), doc.details
    body = {LetterKind.OFFER_LETTER: _offer_body, LetterKind.STIPEND_LETTER: _stipend_body,
            LetterKind.CERTIFICATE: _certificate_body, LetterKind.EXPERIENCE: _experience_body,
            LetterKind.RECOMMENDATION: _recommendation_body}[doc.kind](p, d)
    return _page(p, TITLE[doc.kind], doc.number, date.fromisoformat(d["issued_on"]), body, "", sign=False,
                 draft=doc.number == "DRAFT")
