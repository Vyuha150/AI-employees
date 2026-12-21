"""NDAs, MoUs, quotations, invoices, receipts, completion letters and meeting minutes on the letterhead.

They share the register, numbering and cancel rule of the offer letters (see letters.py): what was issued is
stored as issued and never edited. The agreement wording is a plain starting point that the founder can
change on every document; it is not legal advice. Nothing is sent to anyone from here.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any, Mapping

from ..errors import ValidationFailedError
from . import letters
from .base import Context
from .documents import _e, _page, get_profile
from .letters import _day, _signature
from .models import IssuedDocument, LetterKind
from .money import in_words, inr, number, plain, rounded

NDA, QUOTE, INVOICE, MOU = LetterKind.NDA, LetterKind.QUOTATION, LetterKind.INVOICE, LetterKind.MOU
RECEIPT, COMPLETION, MINUTES = LetterKind.RECEIPT, LetterKind.COMPLETION, LetterKind.MINUTES
KINDS = (NDA, QUOTE, INVOICE, MOU, RECEIPT, COMPLETION, MINUTES)
PRICED = (QUOTE, INVOICE)

# field: (label used in messages, longest text)
TEXT_FIELDS = {
    "party_name": ("name", 200), "party_address": ("address", 500), "contact_name": ("person signing", 120),
    "contact_title": ("their designation", 120), "party_gstin": ("client GSTIN", 20), "purpose": ("purpose", 2000),
    "duration": ("how long it lasts", 120), "jurisdiction": ("courts", 120), "our_part": ("what we will do", 3000),
    "their_part": ("what they will do", 3000), "money": ("costs", 1000), "subject": ("subject", 200),
    "reference": ("reference", 120), "place_of_supply": ("place of supply", 80),
    "payment_details": ("payment details", 600), "terms": ("terms", 6000),
    "amount": ("amount received", 20), "pay_mode": ("how it was paid", 60), "payment_ref": ("transaction number", 120),
    "venue": ("place", 200), "meeting_time": ("time", 60), "attendees": ("who attended", 2000),
    "absentees": ("who could not attend", 1000), "points": ("what was discussed", 8000),
    "decisions": ("decisions", 4000), "actions": ("action points", 4000),
}
DATE_FIELDS = {"issued_on": "document date", "start_date": "start date", "end_date": "end date",
               "valid_until": "valid until", "due_date": "due date", "paid_on": "date received",
               "meeting_date": "meeting date", "next_meeting": "next meeting"}
USED = {
    NDA: {"party_name", "party_address", "contact_name", "contact_title", "purpose", "duration", "jurisdiction",
          "terms", "issued_on"},
    MOU: {"party_name", "party_address", "contact_name", "contact_title", "purpose", "our_part", "their_part",
          "money", "jurisdiction", "terms", "issued_on", "start_date", "end_date"},
    QUOTE: {"party_name", "party_address", "contact_name", "party_gstin", "subject", "terms", "issued_on",
            "valid_until"},
    INVOICE: {"party_name", "party_address", "contact_name", "party_gstin", "subject", "reference", "place_of_supply",
              "payment_details", "terms", "issued_on", "due_date"},
    RECEIPT: {"party_name", "party_address", "subject", "reference", "amount", "pay_mode", "payment_ref", "paid_on",
              "issued_on"},
    COMPLETION: {"party_name", "party_address", "contact_name", "contact_title", "subject", "reference", "our_part",
                 "terms", "issued_on", "start_date", "end_date"},
    MINUTES: {"subject", "venue", "meeting_time", "attendees", "absentees", "purpose", "points", "decisions", "actions",
              "issued_on", "meeting_date", "next_meeting"},
}
REQUIRED = {
    NDA: ("party_name", "party_address", "purpose", "duration", "terms"),
    MOU: ("party_name", "party_address", "purpose", "our_part", "their_part", "start_date", "end_date", "terms"),
    QUOTE: ("party_name",),
    INVOICE: ("party_name", "party_address"),
    RECEIPT: ("party_name", "subject", "amount", "pay_mode", "paid_on"),
    COMPLETION: ("party_name", "subject", "our_part", "end_date"),
    MINUTES: ("subject", "meeting_date", "attendees", "points"),
}
TITLE = {NDA: "Non-Disclosure Agreement", MOU: "Memorandum of Understanding", QUOTE: "Quotation", INVOICE: "Invoice",
         RECEIPT: "Payment Receipt", COMPLETION: "Project Completion Letter", MINUTES: "Minutes of Meeting"}
# These record something that already happened.
PAST = {INVOICE: ("issued_on", "the invoice date is in the future"),
        RECEIPT: ("paid_on", "the date received is in the future"),
        COMPLETION: ("end_date", "the completion date is in the future"),
        MINUTES: ("meeting_date", "the meeting date is in the future")}
DEFAULT_TERMS = {
    NDA: """\
Confidential Information means any information shared by the Disclosing Party that is marked confidential or that a reasonable person would treat as confidential. It includes business plans, client details, personal data, designs, source code and documents.
The Receiving Party will use the Confidential Information only for the purpose stated above and will not share it with anyone else without written permission.
The Receiving Party will protect the Confidential Information with reasonable care and share it inside its own organisation only with people who need it and who are bound to keep it confidential.
These duties do not apply to information that is public, was already known, was received lawfully from someone else, or was developed independently.
If the law requires disclosure, the Receiving Party will tell the Disclosing Party first where the law allows it.
The Receiving Party will return or delete the Confidential Information when asked in writing.
This agreement does not transfer ownership of any information or intellectual property.""",
    MOU: """\
This MoU records the intention of both parties to work together. Apart from confidentiality, it does not create legally binding obligations.
Any paid work or financial commitment will be covered by a separate written agreement.
Each party will keep the other's confidential information private, during and after this MoU.
Neither party will use the other's name or logo without written permission.
Each party keeps ownership of what it already owns. Ownership of anything created together will be agreed in writing.
Either party may end this MoU by giving written notice to the other.
Changes to this MoU must be in writing and signed by both parties.""",
    QUOTE: "", INVOICE: "", RECEIPT: "", COMPLETION: "", MINUTES: "",
}
MAX_ITEMS, MAX_MONEY = 50, Decimal("999999999")
_GSTIN = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]$")


# ---------------------------------------------------------------------------------------
# money
# ---------------------------------------------------------------------------------------
def totals(d: Mapping[str, Any]) -> dict[str, Any]:
    lines = [rounded(Decimal(i["quantity"]) * Decimal(i["rate"])) for i in d["items"]]
    sub, pct = sum(lines, Decimal(0)), Decimal(d.get("gst_percent") or "0")
    if not pct:
        tax = []
    elif d.get("gst_type") == "IGST":
        tax = [(f"IGST {plain(pct)}%", rounded(sub * pct / 100))]
    else:
        tax = [(f"{name} {plain(pct / 2)}%", rounded(sub * pct / 200)) for name in ("CGST", "SGST")]
    return {"lines": lines, "subtotal": sub, "tax": tax, "total": sub + sum((t for _, t in tax), Decimal(0))}


# ---------------------------------------------------------------------------------------
# checking the form
# ---------------------------------------------------------------------------------------
def _items(raw: Any, errors: list[str]) -> list[dict[str, str]]:
    if not isinstance(raw, list) or not raw:
        errors.append("add at least one item")
        return []
    if len(raw) > MAX_ITEMS:
        errors.append(f"at most {MAX_ITEMS} items")
        return []
    out = []
    for n, item in enumerate(raw, 1):
        if not isinstance(item, Mapping):
            errors.append(f"item {n}: not valid")
            continue
        text, code = str(item.get("description") or "").strip(), str(item.get("code") or "").strip()
        if not text or len(text) > 500:
            errors.append(f"item {n}: needs a description of up to 500 characters")
        if code and not re.fullmatch(r"[0-9]{4,8}", code):
            errors.append(f"item {n}: the HSN/SAC code has 4 to 8 digits")
        qty = number(item.get("quantity"), f"item {n} quantity", errors, top=Decimal(1_000_000), places=3)
        rate = number(item.get("rate"), f"item {n} rate", errors, top=MAX_MONEY, places=2)
        out.append({"description": text, "code": code, "quantity": plain(qty), "rate": f"{rate:.2f}"})
    return out


def _details(ctx: Context, kind: LetterKind, body: Mapping[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    out: dict[str, Any] = {}
    start = {"terms": DEFAULT_TERMS[kind], "issued_on": ctx.today()}
    for key, (label, limit) in TEXT_FIELDS.items():
        raw = body[key] if body.get(key) is not None else start.get(key)
        text = str(raw or "").strip()
        if key not in USED[kind] or not text:
            continue
        if len(text) > limit:
            errors.append(f"{label}: at most {limit} characters")
        out[key] = text
    for key, label in DATE_FIELDS.items():
        raw = body.get(key) or start.get(key)
        if key not in USED[kind] or not raw:
            continue
        try:
            out[key] = date.fromisoformat(str(raw)).isoformat()
        except ValueError:
            errors.append(f"{label}: use YYYY-MM-DD")
    labels = {**{k: v[0] for k, v in TEXT_FIELDS.items()}, **DATE_FIELDS}
    errors += [f"{labels[k]} is required" for k in REQUIRED[kind] if not out.get(k)]
    if kind is NDA:
        out["mutual"] = bool(body.get("mutual"))
    if kind in PRICED:
        out["items"] = _items(body.get("items"), errors)
        _check_tax(ctx, kind, body, out, errors)
        if not errors:
            total = totals(out)["total"]
            if not total or total > MAX_MONEY:
                errors.append("the total is too large" if total else "the total is zero")
    for first, last, text in (("start_date", "end_date", "the end date is before the start date"),
                              ("issued_on", "valid_until", "the valid until date is before the document date"),
                              ("issued_on", "due_date", "the due date is before the document date"),
                              ("meeting_date", "next_meeting", "the next meeting is before this meeting")):
        if out.get(first) and out.get(last) and out[last] < out[first]:
            errors.append(text)
    if kind is RECEIPT and out.get("amount"):
        amount = number(out["amount"], "amount received", errors, top=MAX_MONEY, places=2)
        if not amount and not errors:
            errors.append("the amount received is zero")
        out["amount"] = f"{amount:.2f}"
    if kind in PAST and out.get(PAST[kind][0], "") > ctx.today().isoformat():
        errors.append(PAST[kind][1])
    if errors:
        raise ValidationFailedError(f"check the {'MoU' if kind is MOU else 'NDA' if kind is NDA else TITLE[kind].lower()}",
                                    errors)
    return out


def _check_tax(ctx: Context, kind: LetterKind, body: Mapping[str, Any], out: dict[str, Any],
               errors: list[str]) -> None:
    if out.get("party_gstin"):
        out["party_gstin"] = out["party_gstin"].upper().replace(" ", "")
        if not _GSTIN.match(out["party_gstin"]):
            errors.append("client GSTIN: should be 15 characters, like 37ABCDE1234F1Z5")
    pct = number(body.get("gst_percent") or "0", "GST %", errors, top=Decimal(40), places=2)
    if not pct:
        return
    if not get_profile(ctx).gst:
        errors.append("GST cannot be charged until the company GSTIN is set on the letterhead")
        return
    out["gst_percent"] = plain(pct)
    out["gst_type"] = "IGST" if body.get("gst_type") == "IGST" else "CGST_SGST"
    if kind is INVOICE:
        if out["gst_type"] == "IGST" and not out.get("place_of_supply"):
            errors.append("place of supply (state) is required for a client in another state")
        if any(not i["code"] for i in out["items"]):
            errors.append("every item needs an HSN/SAC code when GST is charged")


# ---------------------------------------------------------------------------------------
# issue, preview, list
# ---------------------------------------------------------------------------------------
def preview(ctx: Context, kind: LetterKind, body: Mapping[str, Any]) -> str:
    """The page as it would print, marked as a draft. Nothing is stored and no number is used."""
    return render(ctx, IssuedDocument("", ctx.organization_id, None, kind, "DRAFT", ctx.now(), "",
                                      _details(ctx, kind, body)))


def issue(ctx: Context, kind: LetterKind, body: Mapping[str, Any], actor: str) -> IssuedDocument:
    return letters.store_new(ctx, kind, _details(ctx, kind, body), actor)


def listing(ctx: Context) -> dict[str, Any]:
    docs = sorted(ctx.store.letters.list(lambda d: d.kind in KINDS), key=lambda d: d.created_at, reverse=True)
    p = get_profile(ctx)
    return {"items": [{"document": d, "total": f"{totals(d.details)['total']:.2f}" if d.kind in PRICED else d.details.get("amount")}
                      for d in docs],
            "default_terms": {k.value: v for k, v in DEFAULT_TERMS.items()},
            "signatory": p.signatory_name, "gst": p.gst, "address": p.address}


# ---------------------------------------------------------------------------------------
# the pages
# ---------------------------------------------------------------------------------------
def _lines(text: str | None) -> str:
    return "<br>".join(_e(x) for x in (text or "").splitlines())


def _ol(text: str) -> str:
    return "<ol>" + "".join(f"<li>{_e(t.strip())}</li>" for t in text.splitlines() if t.strip()) + "</ol>"


def _their_signature(d: Mapping[str, Any], note: str = "") -> str:
    who = f"<b>{_e(d.get('contact_name') or 'Authorised Signatory')}</b>"
    if d.get("contact_title"):
        who += f"<br>{_e(d['contact_title'])}"
    end = f"<br>{note}" if note else ""
    return f"<div class='sign'><div class='line'></div>{who}<br>{_e(d['party_name'])}{end}</div>"


def _parties(p: Any, d: Mapping[str, Any], us: str, them: str) -> str:
    ours = f", {_e(p.address)}" if p.address else ""
    theirs = " ".join(d["party_address"].split())
    return (f"<ol><li><b>{_e(p.legal_name)}</b>{ours} ({us}); and</li>"
            f"<li><b>{_e(d['party_name'])}</b>, {_e(theirs)} ({them}).</li></ol>")


def _agreement_end(p: Any, d: Mapping[str, Any]) -> str:
    courts = (f"<p>This document is governed by the laws of India. The courts at {_e(d['jurisdiction'])} will have "
              "jurisdiction.</p>" if d.get("jurisdiction") else "")
    return (f"{courts}<div class='closing'><p>Signed by both parties:</p>"
            f"<div class='signs'>{_signature(p)}{_their_signature(d)}</div></div>")


def _nda_body(p: Any, d: Mapping[str, Any]) -> str:
    us, them = ("“First Party”", "“Second Party”") if d["mutual"] else ("“Disclosing Party”", "“Receiving Party”")
    roles = ("<p>Either party may share information with the other. The party sharing it is the “Disclosing Party” "
             "and the party receiving it is the “Receiving Party”.</p>" if d["mutual"] else "")
    return f"""<div class="letter">
<p>This agreement is made on {_day(d["issued_on"])} between:</p>{_parties(p, d, us, them)}{roles}
<p><b>Purpose:</b> {_lines(d["purpose"])}</p>
<p><b>Duration:</b> the duty of confidentiality lasts for {_e(d["duration"])}.</p>
<p><b>Terms</b></p>{_ol(d["terms"])}{_agreement_end(p, d)}</div>"""


def _mou_body(p: Any, d: Mapping[str, Any]) -> str:
    money = f"<h3>Costs</h3><p>{_lines(d['money'])}</p>" if d.get("money") else ""
    return f"""<div class="letter">
<p>This Memorandum of Understanding (MoU) is made on {_day(d["issued_on"])} between:</p>
{_parties(p, d, "“First Party”", "“Second Party”")}
<h3>Purpose</h3><p>{_lines(d["purpose"])}</p>
<h3>What {_e(p.legal_name)} will do</h3>{_ol(d["our_part"])}
<h3>What {_e(d["party_name"])} will do</h3>{_ol(d["their_part"])}{money}
<h3>Period</h3><p>This MoU is valid from {_day(d["start_date"])} to {_day(d["end_date"])}.</p>
<h3>Terms</h3>{_ol(d["terms"])}{_agreement_end(p, d)}</div>"""


def _priced_body(p: Any, d: Mapping[str, Any], kind: LetterKind) -> str:
    t = totals(d)
    to = [f"<b>{_e(d['party_name'])}</b>", _lines(d.get("party_address")),
          f"Attn: {_e(d['contact_name'])}" if d.get("contact_name") else "",
          f"GSTIN: {_e(d['party_gstin'])}" if d.get("party_gstin") else ""]
    facts = [("Valid until", _day(d["valid_until"]) if d.get("valid_until") else ""),
             ("Due date", _day(d["due_date"]) if d.get("due_date") else ""), ("Reference", _e(d.get("reference"))),
             ("Place of supply", _e(d.get("place_of_supply"))),
             ("Reverse charge", "No" if kind is INVOICE and d.get("gst_percent") else "")]
    right = "<br>".join(f"{k}: <b>{v}</b>" for k, v in facts if v)
    coded = any(i["code"] for i in d["items"])
    head = [("#", "", 7), ("Description", "", 0), ("HSN/SAC", "", 13), ("Qty", "num", 10), ("Rate (₹)", "num", 18),
            ("Amount (₹)", "num", 20)]
    if not coded:
        del head[2]
    heads = "".join(f"<th class='{c}'{f' style=width:{w}%' if w else ''}>{h}</th>" for h, c, w in head)
    rows = ""
    for n, (i, amount) in enumerate(zip(d["items"], t["lines"]), 1):
        code = f"<td>{_e(i['code'])}</td>" if coded else ""
        rows += (f"<tr><td>{n}</td><td>{_lines(i['description'])}</td>{code}<td class='num'>{_e(i['quantity'])}</td>"
                 f"<td class='num'>{inr(Decimal(i['rate']))}</td><td class='num'>{inr(amount)}</td></tr>")
    span = len(head) - 1
    for label, value in ([("Subtotal", t["subtotal"]), *t["tax"]] if t["tax"] else []):
        rows += f"<tr><td class='num' colspan='{span}'>{label}</td><td class='num'>{inr(value)}</td></tr>"
    rows += (f"<tr class='total'><td class='num' colspan='{span}'>Total</td>"
             f"<td class='num'>₹ {inr(t['total'])}</td></tr>")
    subject = f"<p><b>Subject:</b> {_e(d['subject'])}</p>" if d.get("subject") else ""
    pay = f"<p><b>Payment details</b><br>{_lines(d['payment_details'])}</p>" if d.get("payment_details") else ""
    terms = f"<p><b>Terms</b></p>{_ol(d['terms'])}" if d.get("terms") else ""
    accept = _their_signature(d, "Accepted by the client") if kind is QUOTE else ""
    return f"""<div class="letter">
<div class="parties"><div>{'Bill to' if kind is INVOICE else 'To'},<br>{'<br>'.join(x for x in to if x)}</div>
<div class="facts">{right}</div></div>{subject}
<table><thead><tr>{heads}</tr></thead><tbody>{rows}</tbody></table>
<p><b>In words:</b> {in_words(t['total'])}</p>{pay}{terms}
<div class="signs">{_signature(p)}{accept}</div></div>"""


def _receipt_body(p: Any, d: Mapping[str, Any]) -> str:
    amount = Decimal(d["amount"])
    rows = [("Received from", f"<b>{_e(d['party_name'])}</b>"
             + (f"<br>{_lines(d['party_address'])}" if d.get("party_address") else "")),
            ("Amount", f"<b>₹ {inr(amount)}</b><br>{in_words(amount)}"), ("Paid for", _e(d["subject"])),
            ("Date received", _day(d["paid_on"])), ("Paid by", _e(d["pay_mode"])),
            ("Transaction number", _e(d.get("payment_ref"))), ("Invoice or order", _e(d.get("reference")))]
    table = "".join(f"<tr><td style='width:30%'>{k}</td><td>{v}</td></tr>" for k, v in rows if v)
    return f"""<div class="letter"><p>We have received the following payment with thanks.</p>
<table><tbody>{table}</tbody></table>{_signature(p)}</div>"""


def _completion_body(p: Any, d: Mapping[str, Any]) -> str:
    to = "<br>".join(x for x in (f"Attn: {_e(d['contact_name'])}" if d.get("contact_name") else "",
                                 f"<b>{_e(d['party_name'])}</b>", _lines(d.get("party_address"))) if x)
    began = f" It was started on {_day(d['start_date'])}." if d.get("start_date") else ""
    ref = f"<p><b>Reference:</b> {_e(d['reference'])}</p>" if d.get("reference") else ""
    notes = f"<p><b>After completion</b></p>{_ol(d['terms'])}" if d.get("terms") else ""
    return f"""<div class="letter"><p>To,<br>{to}</p>
<p><b>Subject: Completion of {_e(d["subject"])}</b></p>{ref}
<p>We are pleased to inform you that <b>{_e(d["subject"])}</b> was completed on <b>{_day(d["end_date"])}</b>.{began}</p>
<p><b>Work completed and delivered</b></p>{_ol(d["our_part"])}{notes}
<p>Please sign below to confirm that you have received the work listed above. Thank you for working with us.</p>
<div class="signs">{_signature(p)}{_their_signature(d, "Work received")}</div></div>"""


def _minutes_body(p: Any, d: Mapping[str, Any]) -> str:
    names = lambda key: _e(", ".join(x.strip(" ,") for x in d.get(key, "").splitlines() if x.strip(" ,")))
    facts = [("Meeting", f"<b>{_e(d['subject'])}</b>"),
             ("Date and time", _day(d["meeting_date"]) + (f", {_e(d['meeting_time'])}" if d.get("meeting_time") else "")),
             ("Place", _e(d.get("venue"))), ("Attended", names("attendees")), ("Absent", names("absentees"))]
    head = "".join(f"<tr><td style='width:24%'>{k}</td><td>{v}</td></tr>" for k, v in facts if v)
    part = lambda title, key: f"<h3>{title}</h3>{_ol(d[key])}" if d.get(key) else ""
    actions = ""
    for line in filter(None, (x.strip() for x in d.get("actions", "").splitlines())):
        what, who, when = (*(x.strip() for x in line.split("|", 2)), "", "")[:3]
        actions += f"<tr><td>{_e(what)}</td><td>{_e(who)}</td><td>{_e(when)}</td></tr>"
    if actions:
        actions = ("<h3>Action points</h3><table><thead><tr><th>What</th><th style='width:24%'>Who</th>"
                   f"<th style='width:20%'>By when</th></tr></thead><tbody>{actions}</tbody></table>")
    after = f"<p><b>Next meeting:</b> {_day(d['next_meeting'])}</p>" if d.get("next_meeting") else ""
    return f"""<div class="letter"><table><tbody>{head}</tbody></table>
{part("Agenda", "purpose")}{part("Discussion", "points")}{part("Decisions", "decisions")}{actions}
<div class="closing">{after}{_signature(p)}</div></div>"""


def render(ctx: Context, doc: IssuedDocument) -> str:
    """Any issued document, including offer letters and certificates."""
    if doc.kind not in KINDS:
        return letters.render(ctx, doc)
    letters.check_printable(doc)
    p, d = get_profile(ctx), doc.details
    if doc.kind in PRICED:
        body = _priced_body(p, d, doc.kind)
    else:
        body = {NDA: _nda_body, MOU: _mou_body, RECEIPT: _receipt_body, COMPLETION: _completion_body,
                MINUTES: _minutes_body}[doc.kind](p, d)
    title = "Tax Invoice" if doc.kind is INVOICE and d.get("gst_percent") else TITLE[doc.kind]
    return _page(p, title, doc.number, date.fromisoformat(d["issued_on"]), body, "", sign=False,
                 draft=doc.number == "DRAFT")
