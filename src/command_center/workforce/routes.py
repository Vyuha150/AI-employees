"""HTTP routes for the operational AI employees (all under /v1/outreach, /v1/reports, /v1/workforce).

Permissions: workforce:read (views), workforce:manage (uploads, edits, manual runs),
workforce:approve (starting a campaign: the human go-ahead before any client is called).
The Command Center sends the name of the person acting in `X-Acting-User`; it is recorded in the
audit trail next to the authenticated account.
"""

from __future__ import annotations

import base64
import binascii
from datetime import date
from typing import Any

from ..errors import PermissionDeniedError, ValidationFailedError
from ..http_api import OPT_STR, STR, ApiError, Ctx, Route, _date, _paged, obj
from .models import Channel, HandoffStatus
from .service import WorkforceService, to_plain

BOOL = {"type": "boolean"}
OPT_BOOL = {"type": ["boolean", "null"]}
MAX_FILE = 700_000            # bytes after decoding (the request body limit is 1 MB of base64)


def _wf(c: Ctx, perm: str = "workforce:read") -> WorkforceService:
    if not c.principal.has(perm):
        raise PermissionDeniedError(f"missing permission {perm!r}")
    wf = getattr(c.api.tenants.for_principal(c.principal), "workforce", None)
    if wf is None:
        raise ApiError(503, "INTERNAL_ERROR", "the workforce agents are not enabled on this server")
    return wf


def _actor(c: Ctx) -> str:
    acting = str(c.headers.get("x-acting-user") or "").strip()[:120]
    return f"{acting} via {c.principal.principal_id}" if acting else c.principal.principal_id


def _file(c: Ctx) -> tuple[str, bytes]:
    name = str(c.body["file_name"]).strip()
    try:
        data = base64.b64decode(c.body["file_base64"], validate=True)
    except (binascii.Error, ValueError):
        raise ApiError(422, "VALIDATION_FAILED", "file_base64 is not valid base64") from None
    if not data:
        raise ApiError(422, "VALIDATION_FAILED", "the file is empty")
    if len(data) > MAX_FILE:
        raise ApiError(422, "VALIDATION_FAILED", f"file too large (max {MAX_FILE // 1000} KB)")
    return name, data


def _rows(items: list, limit: int, offset: int) -> list:
    return [to_plain(x) for x in items[offset:offset + limit]]


# ---------------------------------------------------------------------------------------
# handlers
# ---------------------------------------------------------------------------------------
def _contacts(c: Ctx, limit: int, offset: int) -> list:
    wf = _wf(c)
    q = c.query
    want_status = q.get("status")
    want_outcome = q.get("outcome")
    text = (q.get("q") or "").strip().lower()
    items = wf.ctx.store.contacts.list(lambda x: (not q.get("campaign_id") or x.campaign_id == q["campaign_id"])
                                       and (not want_status or x.status.value == want_status)
                                       and (not want_outcome or (x.last_outcome and x.last_outcome.value == want_outcome))
                                       and (not text or text in x.name.lower() or text in x.phone
                                            or text in (x.company or "").lower()))
    items.sort(key=lambda x: (x.campaign_id, x.row_number))
    return _rows(items, limit, offset)


def _leads(c: Ctx, limit: int, offset: int) -> list:
    wf = _wf(c)
    want = c.query.get("status")
    items = wf.ctx.store.contacts.list(lambda x: x.handoff_status is not HandoffStatus.NONE
                                       and (not want or x.handoff_status.value == want))
    items.sort(key=lambda x: x.handoff_at or x.updated_at, reverse=True)
    return _rows(items, limit, offset)


def _campaigns(c: Ctx, limit: int, offset: int) -> list:
    wf = _wf(c)
    items = sorted(wf.ctx.store.campaigns.list(lambda x: x.kind != "INTAKE"), key=lambda x: x.created_at, reverse=True)
    return [to_plain(wf.campaign_view(x.campaign_id)) for x in items[offset:offset + limit]]


def _messages(c: Ctx, limit: int, offset: int) -> list:
    wf = _wf(c)
    direction = c.query.get("direction", "out")
    if direction not in ("in", "out"):
        raise ApiError(422, "VALIDATION_FAILED", "direction must be in or out")
    repo = wf.ctx.store.inbox if direction == "in" else wf.ctx.store.outbox
    key = (lambda m: m.received_at) if direction == "in" else (lambda m: m.created_at)
    purpose = c.query.get("purpose")
    items = repo.list(lambda m: not purpose or getattr(m, "purpose", None) is not None and m.purpose.value == purpose)
    items.sort(key=key, reverse=True)
    return _rows(items, limit, offset)


def _employees(c: Ctx, limit: int, offset: int) -> list:
    wf = _wf(c)
    team = c.query.get("team")
    active = c.query.get("active")
    items = wf.ctx.store.employees.list(lambda e: (not team or e.team == team)
                                        and (active is None or e.active == (active == "true")))
    items.sort(key=lambda e: (e.team, e.name))
    return _rows(items, limit, offset)


def _create_campaign(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    name, data = _file(c)
    return to_plain(wf.outreach.create_campaign(name=c.body["name"], pitch=c.body.get("pitch") or "", filename=name,
                                                data=data, actor=_actor(c)))


def _simulate(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    return to_plain(wf.outreach.simulate_call(c.params["contact_id"], c.body["transcript"], _actor(c)))


def _call_now(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    ch = wf.ctx.channels
    if ch.telephony.simulated or not ch.public_base_url:
        raise ApiError(409, "CONFLICT", "calling is not configured yet (Plivo and CC_PUBLIC_BASE_URL); "
                                        "use simulate-call to test")
    ok, why = wf.outreach.can_call_now()
    if not ok:
        raise ApiError(409, "CONFLICT", f"cannot call now: {why}")
    contact = wf.ctx.store.contacts.get(c.params["contact_id"])
    camp = wf.ctx.store.campaigns.get(contact.campaign_id)
    if camp.status.value != "RUNNING":
        raise ApiError(409, "CONFLICT", "the campaign must be approved (running) before calling")
    call = wf.outreach.place_call(contact.contact_id)
    if call is None:
        raise ApiError(409, "CONFLICT", f"contact is {contact.status.value}; nothing to call")
    return to_plain(call)


def _inbound(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    try:
        channel = Channel(str(c.body["channel"]).upper())
    except ValueError:
        raise ApiError(422, "VALIDATION_FAILED", "channel must be WHATSAPP or EMAIL") from None
    sender = str(c.body["sender"]).strip()
    if channel is Channel.WHATSAPP and not wf.ctx.settings.whatsapp_enabled:
        raise ApiError(422, "VALIDATION_FAILED", "WhatsApp is turned off")
    if channel is Channel.WHATSAPP:
        from .sheets import normalize_phone
        sender = normalize_phone(sender) or ""
        if not sender:
            raise ApiError(422, "VALIDATION_FAILED", "sender must be a valid phone number")
    else:
        sender = sender.lower()
    return wf.receive(channel, sender, c.body["text"])


def _day(c: Ctx) -> Any:
    wf = _wf(c)
    day = _date(c.query["date"], "date") if c.query.get("date") else wf.ctx.today()
    from .studio_routes import _viewer
    viewer = _viewer(c)
    people = wf.interns.visible_employees(viewer) if viewer["role"] == "department_head" else None
    return to_plain(wf.reports.day_view(day, people))


def _escalate(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    day = date.fromisoformat(c.body["date"]) if c.body.get("date") else None
    return wf.reports.escalate(force=True, day=day)


def _employee_update(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    changes = dict(c.body)
    if "designation" in changes:             # "role" is refused in request bodies (it means the signed-in role)
        changes["role"] = changes.pop("designation")
    for key in ("start_date", "end_date", "on_leave_until"):
        if changes.get(key):
            changes[key] = _date(changes[key], key).isoformat()
    return to_plain(wf.reports.update_employee(c.params["employee_id"], changes, _actor(c)))


def _employee_add(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    b = c.body
    return to_plain(wf.reports.add_employee(name=b["name"], team=b["team"], phone=b.get("phone"), email=b.get("email"),
                                            is_team_lead=bool(b.get("is_team_lead")), actor=_actor(c),
                                            role=b.get("designation"),      # "role" is refused in request bodies
                                            start_date=_date(b["start_date"], "start_date") if b.get("start_date") else None,
                                            end_date=_date(b["end_date"], "end_date") if b.get("end_date") else None))


def _lead_update(c: Ctx) -> Any:
    wf = _wf(c, "workforce:manage")
    if c.body["status"] not in [s.value for s in HandoffStatus if s is not HandoffStatus.NONE]:
        raise ValidationFailedError("invalid lead status", ["status: OPEN, CONTACTED, WON or LOST"])
    return to_plain(wf.outreach.update_lead(c.params["contact_id"], c.body["status"], c.body.get("note"), _actor(c)))


# ---------------------------------------------------------------------------------------
# route table
# ---------------------------------------------------------------------------------------
def build_workforce_routes() -> list[Route]:
    from .studio_routes import build_studio_routes
    return _core_routes() + build_studio_routes()


def _core_routes() -> list[Route]:
    R = Route
    W = "workforce"
    upload = {"file_name": STR, "file_base64": STR}
    return [
        R("GET", "/v1/workforce/overview", lambda c: _wf(c).overview(), "AI employees: status, channels and today's numbers", W),
        R("POST", "/v1/workforce/tick", lambda c: _wf(c, "workforce:manage").tick(),
          "Run everything that is due now (normally automatic)", W, body=obj()),
        R("GET", "/v1/workforce/messages", _paged(_messages), "Messages sent (direction=out) or received (direction=in)",
          W, query=("direction", "purpose", "limit", "offset"), paginated=True, response="page"),
        # client caller
        R("GET", "/v1/outreach/campaigns", _paged(_campaigns), "Call campaigns (uploaded client lists)", W,
          query=("limit", "offset"), paginated=True, response="page"),
        R("POST", "/v1/outreach/campaigns", _create_campaign, "Upload a client list (.xlsx/.csv, base64) as a DRAFT campaign",
          W, body=obj({"name": STR, **upload}, {"pitch": OPT_STR})),
        R("GET", "/v1/outreach/campaigns/{campaign_id}", lambda c: to_plain(_wf(c).campaign_view(c.params["campaign_id"])),
          "Campaign with progress", W),
        R("POST", "/v1/outreach/campaigns/{campaign_id}/approve",
          lambda c: to_plain(_wf(c, "workforce:approve").outreach.approve(c.params["campaign_id"], _actor(c))),
          "Approve a campaign: calls start inside calling hours (workforce:approve)", W, body=obj()),
        R("POST", "/v1/outreach/campaigns/{campaign_id}/pause",
          lambda c: to_plain(_wf(c, "workforce:manage").outreach.pause(c.params["campaign_id"], _actor(c))),
          "Pause a running campaign", W, body=obj()),
        R("POST", "/v1/outreach/campaigns/{campaign_id}/resume",
          lambda c: to_plain(_wf(c, "workforce:approve").outreach.resume(c.params["campaign_id"], _actor(c))),
          "Resume a paused campaign", W, body=obj()),
        R("POST", "/v1/outreach/campaigns/{campaign_id}/cancel",
          lambda c: to_plain(_wf(c, "workforce:manage").outreach.cancel(c.params["campaign_id"], _actor(c))),
          "Cancel a campaign", W, body=obj()),
        R("GET", "/v1/outreach/contacts", _paged(_contacts), "Contacts (filter by campaign_id, status, outcome, q)", W,
          query=("campaign_id", "status", "outcome", "q", "limit", "offset"), paginated=True, response="page"),
        R("GET", "/v1/outreach/contacts/{contact_id}", lambda c: to_plain(_wf(c).contact_view(c.params["contact_id"])),
          "Contact with calls, transcripts and messages", W),
        R("POST", "/v1/outreach/contacts/{contact_id}/simulate-call", _simulate,
          "Test without a phone line: process a typed conversation like a real call", W,
          body=obj({"transcript": STR})),
        R("POST", "/v1/outreach/contacts/{contact_id}/call-now", _call_now,
          "Place a real call to this contact now (inside calling hours, approved campaign)", W, body=obj()),
        R("GET", "/v1/outreach/leads", _paged(_leads), "Interested clients handed to the telecaller", W,
          query=("status", "limit", "offset"), paginated=True, response="page"),
        R("PATCH", "/v1/outreach/leads/{contact_id}", _lead_update, "Update a lead (CONTACTED, WON, LOST) with a note",
          W, body=obj({"status": STR}, {"note": OPT_STR})),
        R("POST", "/v1/outreach/summary", lambda c: _wf(c, "workforce:manage").outreach.daily_summary(force=True),
          "Send today's call summary to the director now", W, body=obj()),
        # employee reports
        R("GET", "/v1/reports/employees", _paged(_employees), "Employees (filter by team, active)", W,
          query=("team", "active", "limit", "offset"), paginated=True, response="page"),
        R("POST", "/v1/reports/employees", _employee_add, "Add an employee", W,
          body=obj({"name": STR, "team": STR}, {"phone": OPT_STR, "email": OPT_STR, "is_team_lead": OPT_BOOL,
                                                "designation": OPT_STR, "start_date": OPT_STR, "end_date": OPT_STR})),
        R("POST", "/v1/reports/employees/import", lambda c: _wf(c, "workforce:manage").reports.import_roster(
            *_file(c), _actor(c)), "Import employees from .xlsx/.csv (base64); matches by phone or email", W,
          body=obj(upload)),
        R("PATCH", "/v1/reports/employees/{employee_id}", _employee_update,
          "Edit an employee (role, team, dates, contact details, team lead, active, leave)", W,
          body=obj({}, {"name": STR, "team": STR, "phone": OPT_STR, "email": OPT_STR, "is_team_lead": BOOL,
                        "active": BOOL, "on_leave_until": OPT_STR, "designation": OPT_STR,
                        "start_date": OPT_STR, "end_date": OPT_STR})),
        R("GET", "/v1/reports/day", _day, "Every employee's report status for one date (default today)", W,
          query=("date",)),
        R("POST", "/v1/reports/inbound", _inbound,
          "Record a report message received outside WhatsApp/email automation (or test one)", W,
          body=obj({"channel": STR, "sender": STR, "text": STR})),
        R("POST", "/v1/reports/{report_id}/excuse",
          lambda c: to_plain(_wf(c, "workforce:manage").reports.excuse(c.params["report_id"], _actor(c))),
          "Mark a report as excused (leave)", W, body=obj()),
        R("POST", "/v1/reports/requests/send", lambda c: _wf(c, "workforce:manage").reports.send_requests(force=True),
          "Send today's report requests now", W, body=obj()),
        R("POST", "/v1/reports/reminders/send", lambda c: _wf(c, "workforce:manage").reports.send_reminders(force=True),
          "Send reminders now to everyone who has not reported today", W, body=obj()),
        R("POST", "/v1/reports/escalate", _escalate,
          "Escalate missing reports now (default: previous working day)", W, body=obj({}, {"date": OPT_STR})),
    ]

