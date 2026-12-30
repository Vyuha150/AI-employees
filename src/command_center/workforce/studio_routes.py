"""HTTP routes for intern progress, product research, client legal review, Meta Ads reviews, the email
check and the letterhead.

The Command Center signs in people and calls these through its server with the shared service account.
It sends who is acting in X-Acting-User (name), X-Acting-Email and X-Acting-Role. Those headers decide
which interns a person may see (founder and executives: everyone; team leads: their own team) and
which intern "me" is; the Command Center has already checked the role may use the route at all.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import replace
from datetime import date
from typing import Any

from ..errors import ValidationFailedError
from ..http_api import OPT_STR, STR, STR_LIST, ApiError, Ctx, Route, _paged, obj
from .documents import (PROFILE_FIELDS, get_profile, intake_document, intern_summary_document, intern_summary_xlsx,
                        product_document, update_profile)
from . import business_docs, letters
from .ai import form_report
from .models import IntakeSource, IntakeStatus, StudyStatus
from .routes import BOOL, _actor, _rows, _wf
from .service import to_plain

INT_OPT = {"type": ["integer", "null"]}
AUDIO_MAX = 10_000_000             # bytes after decoding


def _viewer(c: Ctx) -> dict[str, Any]:
    role = str(c.headers.get("x-acting-role") or "").strip().lower() or None
    email = str(c.headers.get("x-acting-email") or "").strip().lower() or None
    return {"role": role, "email": email}


def _days(c: Ctx) -> int:
    return max(1, min(120, c.q_int("days", 14, 120)))


def _due(raw: Any) -> date:
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        raise ApiError(422, "VALIDATION_FAILED", "dates must be YYYY-MM-DD") from None


def _upload(c: Ctx) -> tuple[str | None, bytes | None]:
    if not c.body.get("file_base64"):
        return None, None
    try:
        data = base64.b64decode(c.body["file_base64"], validate=True)
    except (binascii.Error, ValueError):
        raise ApiError(422, "VALIDATION_FAILED", "file_base64 is not valid base64") from None
    if len(data) > AUDIO_MAX:
        raise ApiError(422, "VALIDATION_FAILED", f"file too large (max {AUDIO_MAX // 1_000_000} MB)")
    return str(c.body.get("file_name") or "upload"), data


# ---------------------------------------------------------------------------------------
# interns (managers)
# ---------------------------------------------------------------------------------------
def _overview(c: Ctx) -> Any:
    wf = _wf(c)
    return to_plain(wf.interns.team_overview(_viewer(c), _days(c), c.query.get("team") or None,
                                             include_left=c.query.get("left") == "1"))


def _summary(c: Ctx) -> Any:
    """Printable summary (html) and Excel sheet (base64) of the interns the caller may see."""
    import base64

    wf = _wf(c)
    overview = wf.interns.team_overview(_viewer(c), _days(c), c.query.get("team") or None)
    stamp = overview["period"]["end"]
    return {"html": intern_summary_document(wf.ctx, overview),
            "file_name": f"intern-progress-{stamp}.xlsx",
            "file_base64": base64.b64encode(intern_summary_xlsx(overview)).decode()}


def _intern(c: Ctx) -> Any:
    wf = _wf(c)
    wf.interns.check_can_see(_viewer(c), c.params["employee_id"])
    return to_plain(wf.interns.detail(c.params["employee_id"], _days(c)))


def _review(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    wf.interns.check_can_see(_viewer(c), c.params["employee_id"])
    days = int(c.body.get("days") or 14)
    return to_plain(wf.interns.review(c.params["employee_id"], _actor(c), max(1, min(120, days))))


def _assign(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    if _due(c.body["due_date"]) < wf.ctx.today():
        raise ApiError(422, "VALIDATION_FAILED", "the due date is in the past")
    wf.interns.check_can_see(_viewer(c), c.params["employee_id"])
    task = wf.interns.assign(employee_id=c.params["employee_id"], title=c.body["title"],
                             due_date=_due(c.body["due_date"]), actor=_actor(c), description=c.body.get("description"))
    wf.in_background("task-email", wf.interns.tell_about_task, task)     # a slow mail server never holds up the page
    return to_plain(task)


def _task_update(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    task = wf.ctx.store.tasks.get(c.params["task_id"])
    wf.interns.check_can_see(_viewer(c), task.employee_id)
    return to_plain(wf.interns.update_task(task.task_id, dict(c.body), _actor(c)))


def _waiting(c: Ctx) -> Any:
    return to_plain(_wf(c).leave.waiting(_viewer(c)))


def _task_check(c: Ctx) -> Any:
    return to_plain(_wf(c, "workforce:manage").interns.check_task(c.params["task_id"], _viewer(c), _actor(c)))


def _leave_decide(c: Ctx) -> Any:
    return to_plain(_wf(c, "workforce:manage").leave.decide(c.params["request_id"], _viewer(c), approve=c.body["approve"],
                                                            actor=_actor(c), note=c.body.get("note")))


# ---------------------------------------------------------------------------------------
# me (the signed-in intern)
# ---------------------------------------------------------------------------------------
def _me_employee(c: Ctx) -> Any:
    wf = _wf(c)
    me = wf.interns.employee_by_email(_viewer(c)["email"])
    if me is None:
        raise ApiError(404, "NOT_FOUND", "your account is not on the intern list yet; ask your team lead to add "
                                         "your email")
    if not me.active:
        raise ApiError(403, "FORBIDDEN", "your internship is marked as ended; ask your team lead if this is wrong")
    return wf, me


def _me(c: Ctx) -> Any:
    wf, me = _me_employee(c)
    reports = sorted(wf.ctx.store.reports.list(lambda r: r.employee_id == me.employee_id),
                     key=lambda r: r.report_date, reverse=True)[:30]
    today = wf.ctx.today()
    return to_plain({"employee": me, "today": today.isoformat(), "tasks": wf.interns.tasks_for(me.employee_id),
                     "reports": reports,
                     "leave": wf.leave.for_employee(me.employee_id)[:20],
                     "on_leave_today": wf.reports.on_leave(me, today),
                     "today_report": next((r for r in reports if r.report_date == today), None),
                     "deadline": f"{wf.ctx.settings.reports.deadline:%H:%M}"})


def _me_report(c: Ctx) -> Any:
    wf, me = _me_employee(c)
    # The form already separates done / next / blockers, so nothing has to be read by the AI: it saves at once.
    parsed = form_report(*(str(c.body.get(k) or "") for k in ("done", "planned", "blockers")))
    if not c.body.get("done") or not str(c.body["done"]).strip():
        raise ValidationFailedError("tell us what you did today", ["done: required"])
    # "Today's report" always means today, even when an older report is still missing.
    report_date = _due(c.body["date"]) if c.body.get("date") else wf.ctx.today()
    rep, ok = wf.reports.submit(me, parsed.summary, "dashboard", report_date=report_date, actor=_actor(c),
                                parsed=parsed)
    if not ok or rep is None:
        raise ValidationFailedError("the report looks empty", ["done: describe your work in a few words"])
    return to_plain(rep)


def _me_seen(c: Ctx) -> Any:
    wf, me = _me_employee(c)
    return {"seen": wf.interns.mark_seen(me.employee_id, c.body["task_ids"][:500])}


def _me_leave(c: Ctx) -> Any:
    wf, me = _me_employee(c)
    return to_plain(wf.leave.request(me, start=_due(c.body["start_date"]), end=_due(c.body["end_date"]),
                                     reason=c.body["reason"], actor=_actor(c)))


def _me_leave_cancel(c: Ctx) -> Any:
    wf, me = _me_employee(c)
    return to_plain(wf.leave.cancel(c.params["request_id"], me, _actor(c)))


def _me_task(c: Ctx) -> Any:
    wf, me = _me_employee(c)
    return to_plain(wf.interns.update_task(c.params["task_id"], dict(c.body), _actor(c),
                                           own_employee_id=me.employee_id))


# ---------------------------------------------------------------------------------------
# product research
# ---------------------------------------------------------------------------------------
def _studies(c: Ctx, limit: int, offset: int) -> list:
    wf = _wf(c)
    items = sorted(wf.ctx.store.products.list(), key=lambda s: s.created_at, reverse=True)
    return _rows(items, limit, offset)


def _study_create(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    b = c.body
    study = wf.products.create(product_name=b["product_name"], description=b["description"], actor=_actor(c),
                               target_users=b.get("target_users"), pricing=b.get("pricing"), stage=b.get("stage"),
                               competitors=b.get("competitors"), run=False)
    wf.in_background("product-study", wf.products.run, study.study_id)
    return to_plain(wf.ctx.store.products.get(study.study_id))


def _study_rerun(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    sid = c.params["study_id"]
    study = wf.ctx.mutate(wf.ctx.store.products, sid, lambda s: None if s.status is StudyStatus.QUEUED else
                          replace(s, status=StudyStatus.QUEUED, error=None,
                                                            updated_at=wf.ctx.now()))
    wf.in_background("product-study", wf.products.run, sid)
    return to_plain(wf.ctx.store.products.get(study.study_id))


# ---------------------------------------------------------------------------------------
# client legal review
# ---------------------------------------------------------------------------------------
def _intakes(c: Ctx, limit: int, offset: int) -> list:
    wf = _wf(c)
    items = sorted(wf.ctx.store.intakes.list(), key=lambda s: s.created_at, reverse=True)
    return _rows(items, limit, offset)


def _intake_create(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    b = c.body
    source = str(b.get("source") or "TEXT").upper()
    if source == IntakeSource.AI_CALL.value:
        raise ApiError(422, "VALIDATION_FAILED", "use POST /v1/legal/intakes/call to request an AI call")
    name, data = _upload(c)
    intake = wf.legal.create(client_name=b["client_name"], source=source, actor=_actor(c),
                             requirements_text=b.get("requirements_text") or "", company=b.get("company"),
                             phone=b.get("phone"), email=b.get("email"), file_name=name, file_data=data,
                             analyse=False)
    wf.in_background("intake-review", wf.legal.analyse, intake.intake_id)
    return to_plain(wf.ctx.store.intakes.get(intake.intake_id))


def _intake_call(c: Ctx) -> Any:
    wf = _wf(c, "workforce:approve")
    b = c.body
    return to_plain(wf.legal.create(client_name=b["client_name"], source="AI_CALL", actor=_actor(c),
                                    requirements_text=b.get("requirements_text") or "", company=b.get("company"),
                                    phone=b["phone"], email=b.get("email")))


def _intake_rerun(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    iid = c.params["intake_id"]
    intake = wf.ctx.store.intakes.get(iid)
    if not intake.requirements_text.strip():
        raise ApiError(409, "CONFLICT", "nothing to review yet: the client's requirements are empty")
    intake = wf.ctx.mutate(wf.ctx.store.intakes, iid, lambda i: replace(
        i, status=IntakeStatus.REVIEWING, error=None, updated_at=wf.ctx.now()))
    wf.in_background("intake-review", wf.legal.analyse, iid)
    return to_plain(wf.ctx.store.intakes.get(iid))


def _intake_simulate(c: Ctx) -> Any:
    """Test the AI requirement call without a phone line: the typed conversation is processed like a real call."""
    wf = _wf(c, "workforce:manage")
    intake = wf.ctx.store.intakes.get(c.params["intake_id"])
    if not intake.contact_id:
        raise ApiError(409, "CONFLICT", "this client was not set up for an AI call")
    wf.outreach.simulate_call(intake.contact_id, c.body["transcript"], _actor(c))
    return to_plain(wf.ctx.store.intakes.get(intake.intake_id))


def _intake_view(c: Ctx) -> Any:
    wf = _wf(c)
    intake = wf.ctx.store.intakes.get(c.params["intake_id"])
    calls = []
    if intake.contact_id:
        calls = sorted(wf.ctx.store.calls.list(lambda x: x.contact_id == intake.contact_id), key=lambda x: x.created_at)
    return to_plain({"intake": intake, "calls": calls})


# ---------------------------------------------------------------------------------------
# Meta Ads review
# ---------------------------------------------------------------------------------------
def _ad_reviews(c: Ctx, limit: int, offset: int) -> list:
    wf = _wf(c)
    items = sorted(wf.ctx.store.ad_reviews.list(), key=lambda s: s.created_at, reverse=True)
    return _rows(items, limit, offset)


def _ad_review_create(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    review = wf.ads.create(days=int(c.body.get("days") or 7), actor=_actor(c), run=False)
    wf.in_background("ad-review", wf.ads.run, review.review_id)
    return to_plain(wf.ctx.store.ad_reviews.get(review.review_id))


# ---------------------------------------------------------------------------------------
# email check
# ---------------------------------------------------------------------------------------
def _test_email(c: Ctx) -> Any:
    """Send one short email to check the SMTP account works (nothing else is sent)."""
    from .models import MessagePurpose
    from .sheets import normalize_email

    wf = _wf(c, "workforce:approve")
    to = normalize_email(c.body.get("to"))
    if not to:
        raise ApiError(422, "VALIDATION_FAILED", "to: a valid email address is required")
    msg = wf.ctx.send_email(to, MessagePurpose.TEST, "Test email from the AI Employees",
                            "This is a test email from the AI Employees.\n\nIf you can read it, outgoing email "
                            "works: daily report requests, reminders and summaries will be delivered.",
                            agent="operations")
    return {"status": msg.status.value, "simulated": wf.ctx.channels.mailer.simulated,
            "switched_off": not wf.ctx.channels.email_enabled, "error": msg.error,
            "to": to}


# ---------------------------------------------------------------------------------------
# route table
# ---------------------------------------------------------------------------------------
# ---------------------------------------------------------------------------------------
# offer letters and certificates (founder and executives)
# ---------------------------------------------------------------------------------------
def _letters_wf(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    if _viewer(c)["role"] not in ("founder", "executive"):
        raise ApiError(403, "FORBIDDEN", "Only the founder and executives can issue company documents")
    return wf


def _kind(c: Ctx, allowed: tuple) -> Any:
    for k in allowed:
        if k.value == c.body["kind"]:
            return k
    raise ApiError(422, "VALIDATION_FAILED", f"kind must be one of {', '.join(k.value for k in allowed)}")


def _letter_create(c: Ctx) -> Any:
    wf = _letters_wf(c)
    body = {k: v for k, v in c.body.items() if k not in ("employee_id", "kind", "preview")}
    kind = _kind(c, letters.INTERN_KINDS)
    if c.body.get("preview"):
        return {"html": letters.preview(wf.ctx, c.body["employee_id"], kind, body)}
    doc = letters.issue(wf.ctx, c.body["employee_id"], kind, body, _actor(c))
    return {**to_plain(doc), "html": letters.render(wf.ctx, doc)}


def _document_create(c: Ctx) -> Any:
    wf = _letters_wf(c)
    kind = _kind(c, business_docs.KINDS)
    if c.body.get("preview"):
        return {"html": business_docs.preview(wf.ctx, kind, c.body)}
    doc = business_docs.issue(wf.ctx, kind, c.body, _actor(c))
    return {**to_plain(doc), "html": business_docs.render(wf.ctx, doc)}


def build_studio_routes() -> list[Route]:
    R = Route
    W = "workforce"
    upload_opt = {"file_name": OPT_STR, "file_base64": OPT_STR}
    return [
        # interns
        R("GET", "/v1/interns/overview", _overview,
          "Every intern you may see with progress score, tasks, reports and follow-through (days, team)", W,
          query=("days", "team", "left")),
        R("GET", "/v1/interns/summary", _summary,
          "Progress summary of the interns you may see: printable page and Excel sheet (days, team)", W,
          query=("days", "team")),
        R("GET", "/v1/interns/waiting", _waiting,
          "What waits for this manager: leave to decide, finished tasks to check, and who is away", W),
        R("POST", "/v1/interns/leave/{request_id}/decision", _leave_decide, "Approve or reject a leave request", W,
          body=obj({"approve": BOOL}, {"note": OPT_STR})),
        R("POST", "/v1/interns/tasks/{task_id}/check", _task_check, "Mark a finished task as checked", W, body=obj()),
        R("GET", "/v1/interns/{employee_id}", _intern, "One intern: metrics, tasks, reports and AI reviews", W,
          query=("days",)),
        R("POST", "/v1/interns/{employee_id}/review", _review, "Run the AI progress review for an intern now", W,
          body=obj({}, {"days": INT_OPT})),
        R("POST", "/v1/interns/{employee_id}/tasks", _assign, "Assign a task with a due date", W,
          body=obj({"title": STR, "due_date": STR}, {"description": OPT_STR})),
        R("PATCH", "/v1/interns/tasks/{task_id}", _task_update, "Edit a task (title, due date, status, note)", W,
          body=obj({}, {"title": STR, "description": OPT_STR, "due_date": STR, "status": STR, "note": OPT_STR, "link": OPT_STR})),
        R("GET", "/v1/my-work", _me, "The signed-in intern: tasks, recent reports and today's report", W),
        R("POST", "/v1/my-work/report", _me_report, "Submit today's report from the dashboard", W,
          body=obj({"done": STR}, {"planned": OPT_STR, "blockers": OPT_STR, "date": OPT_STR})),
        R("PATCH", "/v1/my-work/tasks/{task_id}", _me_task,
          "Update the status, note or proof link of one of my tasks", W,
          body=obj({}, {"status": STR, "note": OPT_STR, "link": OPT_STR})),
        R("POST", "/v1/my-work/tasks/seen", _me_seen, "These tasks have been on my screen", W,
          body=obj({"task_ids": STR_LIST})),
        R("POST", "/v1/my-work/leave", _me_leave, "Ask for leave", W,
          body=obj({"start_date": STR, "end_date": STR, "reason": STR})),
        R("POST", "/v1/my-work/leave/{request_id}/cancel", _me_leave_cancel, "Take back my leave request", W, body=obj()),
        # product research
        R("GET", "/v1/products/studies", _paged(_studies), "Product research studies", W, query=("limit", "offset"),
          paginated=True, response="page"),
        R("POST", "/v1/products/studies", _study_create,
          "Research a product: viability score, improvements, feedback, add-ons and KPIs (runs in the background)",
          W, body=obj({"product_name": STR, "description": STR},
                      {"target_users": OPT_STR, "pricing": OPT_STR, "stage": OPT_STR, "competitors": OPT_STR})),
        R("GET", "/v1/products/studies/{study_id}", lambda c: to_plain(_wf(c).ctx.store.products.get(c.params["study_id"])),
          "One study", W),
        R("POST", "/v1/products/studies/{study_id}/rerun", _study_rerun, "Run the study again", W, body=obj()),
        R("GET", "/v1/products/studies/{study_id}/document",
          lambda c: {"html": product_document(_wf(c).ctx, _wf(c).ctx.store.products.get(c.params["study_id"]))},
          "Printable report on the letterhead (HTML)", W),
        # client legal review
        R("GET", "/v1/legal/intakes", _paged(_intakes), "New-client requirement reviews", W, query=("limit", "offset"),
          paginated=True, response="page"),
        R("POST", "/v1/legal/intakes", _intake_create,
          "Review a new client's requirements from text or an uploaded recording/transcript (runs in the background)",
          W, body=obj({"client_name": STR, "source": STR},
                      {"requirements_text": OPT_STR, "company": OPT_STR, "phone": OPT_STR, "email": OPT_STR,
                       **upload_opt})),
        R("POST", "/v1/legal/intakes/call", _intake_call,
          "Have the AI call a new client to collect their requirements (workforce:approve)", W,
          body=obj({"client_name": STR, "phone": STR},
                   {"company": OPT_STR, "email": OPT_STR, "requirements_text": OPT_STR})),
        R("GET", "/v1/legal/intakes/{intake_id}", _intake_view, "One review with its call transcript", W),
        R("POST", "/v1/legal/intakes/{intake_id}/rerun", _intake_rerun, "Run the review again", W, body=obj()),
        R("POST", "/v1/legal/intakes/{intake_id}/simulate-call", _intake_simulate,
          "Test without a phone line: process a typed conversation as the requirement call", W,
          body=obj({"transcript": STR})),
        R("GET", "/v1/legal/intakes/{intake_id}/document",
          lambda c: {"html": intake_document(_wf(c).ctx, _wf(c).ctx.store.intakes.get(c.params["intake_id"]))},
          "Printable review on the letterhead (HTML)", W),
        # Meta Ads
        R("GET", "/v1/ads/status", lambda c: _wf(c).ads.status(), "Whether the Meta ad account is connected", W),
        R("GET", "/v1/ads/reviews", _paged(_ad_reviews), "Meta Ads reviews", W, query=("limit", "offset"),
          paginated=True, response="page"),
        R("POST", "/v1/ads/reviews", _ad_review_create,
          "Review Meta ad results for the last 7, 14, 30 or 90 days (read only; runs in the background)", W,
          body=obj({}, {"days": INT_OPT})),
        R("GET", "/v1/ads/reviews/{review_id}",
          lambda c: to_plain(_wf(c).ctx.store.ad_reviews.get(c.params["review_id"])), "One Meta Ads review", W),
        # email check
        R("POST", "/v1/workforce/channels/test-email", _test_email,
          "Send one test email to check the email account (workforce:approve)", W, body=obj({"to": STR})),
        # offer letters and certificates
        R("GET", "/v1/workforce/letters/of/{employee_id}",
          lambda c: to_plain(letters.listing(_letters_wf(c).ctx, c.params["employee_id"])),
          "Letters and certificates of one intern", W),
        R("POST", "/v1/workforce/letters", _letter_create,
          "Issue a letter or certificate for an intern (see kind), or preview it as a draft", W,
          body=obj({"employee_id": STR, "kind": {"type": "string", "enum": [k.value for k in letters.INTERN_KINDS]}},
                   {"preview": {"type": "boolean"},
                    **{k: OPT_STR for k in (*letters.TEXT_FIELDS, *letters.DATE_FIELDS)}})),
        R("GET", "/v1/workforce/letters/{document_id}/document",
          lambda c: {"html": business_docs.render(_letters_wf(c).ctx, _wf(c).ctx.store.letters.get(c.params["document_id"]))},
          "Print any issued document again (HTML)", W),
        R("POST", "/v1/workforce/letters/{document_id}/cancel",
          lambda c: to_plain(letters.cancel(_letters_wf(c).ctx, c.params["document_id"], _actor(c))),
          "Cancel any issued document; its number is not used again", W, body=obj()),
        # company documents (printed and cancelled through the letters routes above)
        R("GET", "/v1/workforce/documents", lambda c: to_plain(business_docs.listing(_letters_wf(c).ctx)),
          "Issued company documents, with the standard terms", W),
        R("POST", "/v1/workforce/documents", _document_create,
          "Issue a company document (see kind), or preview it as a draft", W,
          body=obj({"kind": {"type": "string", "enum": [k.value for k in business_docs.KINDS]}},
                   {"preview": {"type": "boolean"}, "mutual": {"type": "boolean"},
                    "items": {"type": "array", "items": {"type": "object"}}, "gst_percent": OPT_STR, "gst_type": OPT_STR,
                    **{k: OPT_STR for k in (*business_docs.TEXT_FIELDS, *business_docs.DATE_FIELDS)}})),
        # letterhead
        R("GET", "/v1/workforce/letterhead", lambda c: to_plain(get_profile(_wf(c).ctx)),
          "Company details printed on documents", W),
        R("PUT", "/v1/workforce/letterhead",
          lambda c: to_plain(update_profile(_wf(c, "workforce:manage").ctx, dict(c.body), _actor(c))),
          "Update the letterhead (name, address, logo as a data URI, signatory)", W,
          body=obj({}, {k: OPT_STR for k in PROFILE_FIELDS})),
    ]


__all__ = ["build_studio_routes"]
