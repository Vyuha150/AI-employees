"""WorkforceService: the two operational AI employees for one organization, their incoming
messages, the periodic tick that drives them, and JSON views for the Command Center."""

from __future__ import annotations

import logging
import threading
from dataclasses import asdict, is_dataclass, replace
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Any, Mapping

from ..audit import EventType
from .base import AGENT_CLIENT, AGENT_LEGAL, AGENT_PRODUCT, AGENT_REPORTS, Context
from .models import CallStatus, CampaignStatus, Channel, ContactStatus, HandoffStatus, MessagePurpose, ReportStatus
from .ads import AdsService
from .interns import InternService
from .leave import LeaveService
from .legal import LegalService
from .models import IntakeStatus, StudyStatus
from .outreach import OutreachService
from .products import ProductService
from .reports import ReportsService, inbound_record, subject_day

log = logging.getLogger("command_center.workforce")

AGENTS = (
    {"agent_id": AGENT_CLIENT, "name": "Sales, Lead Generation & Marketing",
     "mission": "Call clients from the uploaded list, follow up, hand interested clients to the telecaller, "
                "send the director a daily call summary and review Meta ad results."},
    {"agent_id": AGENT_REPORTS, "name": "Operations & Delivery",
     "mission": "Collect daily progress reports, remind anyone who has not submitted, escalate missing reports, "
                "and track intern tasks and deadlines into a scored view of each intern's progress."},
    {"agent_id": AGENT_PRODUCT, "name": "Product & Business Analyst",
     "mission": "Research our products in the market, score their viability and list improvements, add-ons, KPIs "
                "and success criteria."},
    {"agent_id": AGENT_LEGAL, "name": "Legal, Compliance & Risk Officer",
     "mission": "Review each new client's requirements for legal issues and risks (including AI requirement "
                "calls), score them and produce a printable review on the company letterhead."},
)

STALE_JOB = timedelta(minutes=15)
EMAIL_WAIT_SECONDS = 10.0


class WorkforceService:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.outreach = OutreachService(ctx)
        self.reports = ReportsService(ctx)
        self.interns = InternService(ctx)
        self.leave = LeaveService(ctx, self.interns, self.reports)
        self.products = ProductService(ctx)
        self.legal = LegalService(ctx, self.outreach)
        self.ads = AdsService(ctx)
        self.outreach.intake_handler = self.legal.call_completed
        self.outreach.intake_failed = self.legal.call_failed
        self._last_email_poll: datetime | None = None
        self._tick_lock = threading.Lock()
        self._email_lock = threading.Lock()

    # ------------------------------------------------------------------ slow AI jobs
    def in_background(self, name: str, fn: Any, *args: Any) -> None:
        """Run a slow AI job (research, legal review) off the request thread. A job interrupted by a
        restart is closed as FAILED by the tick (see `close_stale_jobs`)."""
        def run() -> None:
            try:
                fn(*args)
            except Exception:
                log.exception("background job failed", extra={"job": name})
        threading.Thread(target=run, name=f"wf-{name}", daemon=True).start()

    def close_stale_jobs(self) -> int:
        cutoff = self.ctx.now() - STALE_JOB
        n = 0
        for st in self.ctx.store.products.list(lambda x: x.status is StudyStatus.QUEUED and x.updated_at < cutoff):
            self.ctx.mutate(self.ctx.store.products, st.study_id, lambda x: None if x.status is not StudyStatus.QUEUED
                            else replace(x, status=StudyStatus.FAILED, error="Interrupted. Run it again.",
                                         updated_at=self.ctx.now()))
            n += 1
        for it in self.ctx.store.intakes.list(lambda x: x.status is IntakeStatus.REVIEWING and x.updated_at < cutoff):
            self.ctx.mutate(self.ctx.store.intakes, it.intake_id, lambda x: None if x.status is not IntakeStatus.REVIEWING
                            else replace(x, status=IntakeStatus.FAILED, error="Interrupted. Run the review again.",
                                         updated_at=self.ctx.now()))
            n += 1
        for ar in self.ctx.store.ad_reviews.list(lambda x: x.status is StudyStatus.QUEUED and x.updated_at < cutoff):
            self.ctx.mutate(self.ctx.store.ad_reviews, ar.review_id, lambda x: None if x.status is not StudyStatus.QUEUED
                            else replace(x, status=StudyStatus.FAILED, error="Interrupted. Run it again.",
                                         updated_at=self.ctx.now()))
            n += 1
        return n

    # ------------------------------------------------------------------ incoming messages
    def receive(self, channel: Channel, sender: str, text: str, *, subject: str | None = None,
                provider_id: str | None = None) -> dict[str, Any]:
        """Route one incoming WhatsApp message or email: employee -> daily report, client -> reply."""
        if provider_id and self.ctx.store.inbox.list(lambda m: m.provider_message_id == provider_id):
            return {"handled_as": "duplicate"}
        msg = inbound_record(self.ctx, channel, sender, text, subject=subject, provider_id=provider_id)
        emp = self.reports._find_employee(sender if channel is Channel.WHATSAPP else None,
                                          sender if channel is Channel.EMAIL else None)
        handled, matched = "ignored", (None, None)
        if emp is not None and emp.active:
            matched = ("employee", emp.employee_id)
            day = subject_day(subject, self.ctx.today()) if channel is Channel.EMAIL else None
            rep, ok = self.reports.submit(emp, text, channel.value.lower(), report_date=day)
            handled = "daily_report" if ok else "not_a_report"
            if ok and channel is Channel.WHATSAPP and rep is not None:
                self.ctx.send_whatsapp_text(sender, MessagePurpose.REPORT_ACK,
                                            f"Thanks {emp.name}, your report for {rep.report_date:%d %b} is recorded.",
                                            agent=AGENT_REPORTS, related=("report", rep.report_id))
        else:
            mine = (lambda c: c.phone == sender) if channel is Channel.WHATSAPP else (
                lambda c: (c.email or "").lower() == sender.strip().lower())
            contacts = sorted(self.ctx.store.contacts.list(mine), reverse=True,
                              key=lambda c: (c.handoff_status is not HandoffStatus.NONE, c.updated_at))
            if contacts:
                matched = ("contact", contacts[0].contact_id)
                handled = self.outreach.client_replied(
                    contacts[0], text, "WhatsApp" if channel is Channel.WHATSAPP else "email")
        stored = self.ctx.mutate(self.ctx.store.inbox, msg.message_id, lambda m: replace(
            m, matched_type=matched[0], matched_id=matched[1], handled_as=handled))
        self.ctx.record(EventType.MESSAGE_RECEIVED, object_type="message", object_id=stored.message_id,
                        agent=AGENT_REPORTS if matched[0] == "employee" else AGENT_CLIENT,
                        payload={"channel": channel.value, "handled_as": handled, "matched_type": matched[0]})
        return {"message_id": stored.message_id, "handled_as": handled, "matched_type": matched[0],
                "matched_id": matched[1]}

    # ------------------------------------------------------------------ periodic work
    def tick(self) -> dict[str, Any]:
        """Run everything that is due. Safe to call often: each job runs once per period."""
        if not self._tick_lock.acquire(blocking=False):
            return {"skipped": "tick already running"}
        try:
            out: dict[str, Any] = {}
            steps = (("stale_calls", self.outreach.sweep_stale), ("stale_jobs", self.close_stale_jobs), ("dial", self.outreach.dial_due),
                     ("call_summary", self.outreach.daily_summary), ("report_requests", self.reports.send_requests),
                     ("report_reminders", self.reports.send_reminders), ("report_escalation", self.reports.escalate),
                     ("email_inbox", self.read_inbox))
            for name, step in steps:
                try:
                    result = step()
                    if result:
                        out[name] = result
                except Exception as exc:          # one failing step never blocks the others
                    log.exception("workforce step failed", extra={"step": name})
                    out[name] = {"error": type(exc).__name__}
            return out
        finally:
            self._tick_lock.release()

    def read_inbox(self) -> dict[str, Any] | None:
        """Read new emails without holding up calls and reminders: a slow AI answer finishes in the background."""
        if not self._email_lock.acquire(blocking=False):
            return {"reading": True}
        out: dict[str, Any] = {}

        def work() -> None:
            try:
                out["result"] = self.poll_email()
            except Exception as exc:
                log.exception("reading email failed")
                out["result"] = {"error": type(exc).__name__}
            finally:
                self._email_lock.release()
        t = threading.Thread(target=work, name="wf-email", daemon=True)
        t.start()
        t.join(EMAIL_WAIT_SECONDS)
        return {"reading": True} if t.is_alive() else out.get("result")

    def poll_email(self, every: timedelta = timedelta(minutes=5)) -> dict[str, Any] | None:
        inbox = self.ctx.channels.inbox
        now = self.ctx.now()
        if inbox is None or (self._last_email_poll and now - self._last_email_poll < every):
            return None
        self._last_email_poll = now
        handled = 0
        for m in inbox.fetch_unseen():
            if not m["text"].strip():
                continue
            try:
                self.receive(Channel.EMAIL, m["from"], m["text"], subject=m["subject"], provider_id=m["id"] or None)
                handled += 1
            except Exception:                  # one bad email must not lose the others (already marked read)
                log.exception("email handling failed", extra={"sender": m["from"]})
        return {"emails": handled} if handled else None

    # ------------------------------------------------------------------ views
    def overview(self) -> dict[str, Any]:
        s, now = self.ctx.store, self.ctx.now()
        today = self.ctx.today(now)
        st = self.ctx.settings
        contacts = s.contacts.list()
        reports_today = s.reports.list(lambda r: r.report_date == today)
        ok, why = self.outreach.can_call_now(now)
        if self.ctx.channels.telephony.simulated or not self.ctx.channels.public_base_url:
            ok, why = False, "practice mode (calling number not connected yet)"
        unresolved = [name for name, ok in (("contacts.director", st.director.configured),
                                            ("contacts.telecaller", st.telecaller.configured),
                                            ("outreach.pitch", "PLACEHOLDER" not in st.outreach.pitch)) if not ok]
        return {
            "agents": list(AGENTS),
            "channels": {**self.ctx.channels.status(), **({} if st.whatsapp_enabled else {"whatsapp": "off"})},
            "ai": "gemini" if self.ctx.model is not None else "rules (no Gemini key)",
            "settings": {"source": st.source, "unresolved_placeholders": unresolved,
                         "call_hours": f"{st.outreach.call_start:%H:%M}-{st.outreach.call_end:%H:%M}",
                         "calling_now": ok, "calling_note": why,
                         "report_request_time": f"{st.reports.request_time:%H:%M}",
                         "report_deadline": f"{st.reports.deadline:%H:%M}",
                         "director": st.director.name, "telecaller": st.telecaller.name},
            "calls": {"campaigns_running": len(s.campaigns.list(lambda c: c.status is CampaignStatus.RUNNING)),
                      "campaigns_awaiting_approval": len(s.campaigns.list(lambda c: c.status is CampaignStatus.DRAFT)),
                      "contacts_waiting": sum(1 for c in contacts if c.status in (ContactStatus.PENDING, ContactStatus.RETRY)),
                      "open_leads": sum(1 for c in contacts if c.handoff_status is HandoffStatus.OPEN),
                      "in_progress": len(s.calls.list(lambda c: c.status in (CallStatus.PLACED, CallStatus.IN_PROGRESS))),
                      "today": self.outreach.day_stats(now)},
            "reports": {"date": today.isoformat(), "employees": len(s.employees.list(lambda e: e.active)),
                        "requested": sum(1 for r in reports_today if r.status is ReportStatus.REQUESTED),
                        "submitted": sum(1 for r in reports_today if r.status is ReportStatus.SUBMITTED),
                        "late": sum(1 for r in reports_today if r.status is ReportStatus.LATE),
                        "missing": sum(1 for r in reports_today if r.status is ReportStatus.MISSING),
                        "excused": sum(1 for r in reports_today if r.status is ReportStatus.EXCUSED)},
        }

    def campaign_view(self, campaign_id: str) -> dict[str, Any]:
        s = self.ctx.store
        camp = s.campaigns.get(campaign_id)
        contacts = s.contacts.list(lambda c: c.campaign_id == campaign_id)
        by_status: dict[str, int] = {}
        by_outcome: dict[str, int] = {}
        for c in contacts:
            by_status[c.status.value] = by_status.get(c.status.value, 0) + 1
            if c.last_outcome:
                by_outcome[c.last_outcome.value] = by_outcome.get(c.last_outcome.value, 0) + 1
        return {"campaign": camp, "by_status": by_status, "by_outcome": by_outcome,
                "interested": sum(1 for c in contacts if c.handoff_status is not HandoffStatus.NONE)}

    def contact_view(self, contact_id: str) -> dict[str, Any]:
        s = self.ctx.store
        c = s.contacts.get(contact_id)
        calls = sorted(s.calls.list(lambda x: x.contact_id == contact_id), key=lambda x: x.created_at)
        msgs = sorted(s.outbox.list(lambda m: m.related_type == "contact" and m.related_id == contact_id),
                      key=lambda m: m.created_at)
        replies = sorted(s.inbox.list(lambda m: m.matched_type == "contact" and m.matched_id == contact_id),
                         key=lambda m: m.received_at)
        return {"contact": c, "campaign": s.campaigns.get(c.campaign_id), "calls": calls, "messages": msgs,
                "replies": replies}


def to_plain(value: Any) -> Any:
    """Records -> JSON-ready values (enums as values, dates as ISO strings)."""
    if is_dataclass(value) and not isinstance(value, type):
        return {k: to_plain(v) for k, v in asdict(value).items()}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_plain(v) for v in value]
    return value
