"""Client caller: calls clients from an uploaded list, follows up (email, or WhatsApp when on), hands interested clients
to the human telecaller and sends the director a daily summary.

Flow for one contact:
  PENDING --dial--> IN_CALL --result--> DONE (interested / not interested)
                                    +--> RETRY (no answer, busy, unclear) --after retry gap--> IN_CALL ...
                                    +--> DO_NOT_CALL (asked not to be called, wrong number)
Interested = asked about price, asked for a demo, or asked to be called back.

Guards:
- nothing is dialled until a manager approves the campaign (DRAFT -> RUNNING);
- calls only inside the configured calling hours and days, up to the daily limit and the number of
  calls allowed at once;
- a number marked DO_NOT_CALL in any campaign is never called again.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

from ..audit import EventType
from ..common import new_id
from ..errors import NotFoundError, ValidationFailedError
from .ai import CallVerdict, classify_call, classify_reply
from .base import AGENT_CLIENT, Context, bullet, is_working_day
from .channels import sign
from .models import (
    CallAttempt,
    CallOutcome,
    CallStatus,
    Campaign,
    CampaignStatus,
    Contact,
    ContactStatus,
    HandoffStatus,
    InterestReason,
    MessagePurpose,
)
from .sheets import read_contacts

log = logging.getLogger("command_center.workforce.outreach")

FINAL = (ContactStatus.DONE, ContactStatus.INVALID, ContactStatus.DO_NOT_CALL)
RETRYABLE = (CallOutcome.NO_ANSWER, CallOutcome.BUSY, CallOutcome.UNCLEAR, CallOutcome.FAILED)
LIVE_CALL = (CallStatus.PLACED, CallStatus.IN_PROGRESS)


INTAKE = "INTAKE"
REFUSED_LIMIT = 3                  # this many refused calls in a row pause the lists
INTAKE_CALL_SECONDS = 420          # requirement calls need longer than a sales call


class OutreachService:
    intake_handler: Any = None        # set by WorkforceService: (intake_id, transcript_text) -> None
    intake_failed: Any = None         # set by WorkforceService: (intake_id, reason) -> None

    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.s = ctx.store

    # ------------------------------------------------------------------ campaigns
    def create_campaign(self, *, name: str, pitch: str, filename: str, data: bytes, actor: str) -> dict[str, Any]:
        if not name.strip():
            raise ValidationFailedError("campaign name is required", ["name: required"])
        sheet = read_contacts(filename, data)
        if not sheet.rows:
            raise ValidationFailedError("no usable rows in the file", [f"row {x['row']}: {x['reason']}" for x in sheet.skipped[:50]])
        known = self._known_numbers()
        rows, skipped = [], list(sheet.skipped)
        for row in sheet.rows:
            if row["phone"] in known:
                skipped.append({"row": row["row_number"], "reason": f"{row['name']} ({row['phone']}) {known[row['phone']]}"})
            else:
                rows.append(row)
        skipped.sort(key=lambda x: x["row"])
        if not rows:
            raise ValidationFailedError("nobody in this file can be called",
                                        [f"row {x['row']}: {x['reason']}" for x in skipped[:50]])
        now = self.ctx.now()
        camp = Campaign(new_id("camp"), self.ctx.organization_id, name.strip()[:200], pitch.strip()[:2000], filename[:200],
                        CampaignStatus.DRAFT, actor, now, now)
        self.s.campaigns.add(camp)
        added = 0
        for row in rows:
            self.s.contacts.add(Contact(new_id("contact"), self.ctx.organization_id, camp.campaign_id, row["row_number"],
                                        row["name"][:200], row["phone"], now, now, company=row["company"],
                                        email=row["email"], extra=row["extra"]))
            added += 1
        camp = self.ctx.mutate(self.s.campaigns, camp.campaign_id,
                               lambda c: replace(c, total_contacts=added, skipped_rows=len(skipped)))
        self.ctx.record(EventType.CAMPAIGN_CREATED, object_type="campaign", object_id=camp.campaign_id, actor=actor,
                        payload={"name": camp.name, "contacts": added, "skipped": len(skipped), "file": filename},
                        new_state=camp.status)
        return {"campaign": camp, "columns": sheet.columns, "skipped_rows": skipped[:200]}

    def _blocked(self, phone: str) -> bool:
        return bool(self.s.contacts.list(lambda c: c.phone == phone and c.status is ContactStatus.DO_NOT_CALL))

    def _known_numbers(self) -> dict[str, str]:
        """Numbers a new list must not call, with the reason: asked not to be called, already a lead, or
        still waiting in another list."""
        camps = {c.campaign_id: c for c in self.s.campaigns.list()}
        live = (CampaignStatus.DRAFT, CampaignStatus.RUNNING, CampaignStatus.PAUSED)
        waiting, leads, blocked = {}, {}, {}
        for c in self.s.contacts.list():
            camp = camps.get(c.campaign_id)
            if c.status is ContactStatus.DO_NOT_CALL:
                blocked[c.phone] = "must not be called (asked not to be, or wrong number)"
            elif c.handoff_status in (HandoffStatus.OPEN, HandoffStatus.CONTACTED, HandoffStatus.WON):
                leads[c.phone] = "is already with the telecaller as a lead"
            elif c.status not in FINAL and camp is not None and camp.status in live:
                waiting[c.phone] = f"is already waiting in the list \"{camp.name}\""
        return {**waiting, **leads, **blocked}

    def _set_status(self, campaign_id: str, target: CampaignStatus, actor: str, allowed: Iterable[CampaignStatus],
                    **extra: Any) -> Campaign:
        allowed = tuple(allowed)
        prev = self.s.campaigns.get(campaign_id).status

        def change(c: Campaign) -> Campaign:
            if c.status not in allowed:
                raise ValidationFailedError(f"campaign is {c.status.value}; cannot move to {target.value}",
                                            [f"status: {c.status.value}"])
            return replace(c, status=target, updated_at=self.ctx.now(), **extra)
        camp = self.ctx.mutate(self.s.campaigns, campaign_id, change)
        self.ctx.record(EventType.CAMPAIGN_UPDATED, object_type="campaign", object_id=campaign_id, actor=actor,
                        previous_state=prev, new_state=target)
        return camp

    def approve(self, campaign_id: str, actor: str) -> Campaign:
        """The human go-ahead for the whole list. Calls start at the next tick inside calling hours."""
        return self._set_status(campaign_id, CampaignStatus.RUNNING, actor, (CampaignStatus.DRAFT,),
                                approved_by=actor, approved_at=self.ctx.now())

    def pause(self, campaign_id: str, actor: str) -> Campaign:
        return self._set_status(campaign_id, CampaignStatus.PAUSED, actor, (CampaignStatus.RUNNING,))

    def resume(self, campaign_id: str, actor: str) -> Campaign:
        camp = self._set_status(campaign_id, CampaignStatus.RUNNING, actor, (CampaignStatus.PAUSED,))
        self._maybe_complete(campaign_id)                 # the last call may have ended while it was paused
        return self.s.campaigns.get(camp.campaign_id)

    def cancel(self, campaign_id: str, actor: str) -> Campaign:
        return self._set_status(campaign_id, CampaignStatus.CANCELLED, actor,
                                (CampaignStatus.DRAFT, CampaignStatus.RUNNING, CampaignStatus.PAUSED))

    # ------------------------------------------------------------------ dialing
    def can_call_now(self, now: datetime | None = None) -> tuple[bool, str]:
        o, local = self.ctx.settings.outreach, self.ctx.local(now)
        if local.weekday() not in o.call_days:
            return False, "not a calling day"
        if not (o.call_start <= local.time() < o.call_end):
            return False, f"outside calling hours ({o.call_start:%H:%M}-{o.call_end:%H:%M})"
        return True, "ok"

    def calls_today(self, now: datetime | None = None) -> int:
        start = self.ctx.day_start(now)
        return len(self.s.calls.list(lambda c: c.created_at >= start and c.provider != "simulated"))

    def due_contacts(self, now: datetime) -> list[Contact]:
        running = {c.campaign_id: c for c in self.s.campaigns.list(lambda c: c.status is CampaignStatus.RUNNING)}
        due = self.s.contacts.list(lambda c: c.campaign_id in running and (
            c.status is ContactStatus.PENDING or (c.status is ContactStatus.RETRY and c.next_attempt_at is not None
                                                  and c.next_attempt_at <= now)))
        return sorted(due, key=lambda c: (c.status is not ContactStatus.PENDING, running[c.campaign_id].created_at,
                                          c.next_attempt_at or c.created_at, c.row_number))

    def dial_due(self) -> dict[str, Any]:
        """One dialing round: place as many calls as the limits allow."""
        now = self.ctx.now()
        ch = self.ctx.channels
        if ch.telephony.simulated or not ch.public_base_url:
            return {"placed": 0, "reason": "calling is not configured (Plivo credentials and CC_PUBLIC_BASE_URL)"}
        ok, why = self.can_call_now(now)
        if not ok:
            return {"placed": 0, "reason": why}
        o = self.ctx.settings.outreach
        left = o.daily_call_limit - self.calls_today(now)
        live = len(self.s.calls.list(lambda c: c.status in LIVE_CALL and c.provider != "simulated"))
        slots = min(left, o.max_concurrent_calls - live)
        if slots <= 0:
            return {"placed": 0, "reason": "daily limit reached" if left <= 0 else "maximum calls in progress"}
        placed = []
        for contact in self.due_contacts(now):
            if len(placed) >= slots:
                break
            call = self.place_call(contact.contact_id)
            if call is None:
                continue
            placed.append(call.call_id)
            if call.status is CallStatus.FAILED and self._stop_if_refused(call.error):
                return {"placed": len(placed), "call_ids": placed, "reason": "calling stopped: the phone line refuses calls"}
        return {"placed": len(placed), "call_ids": placed}

    def _stop_if_refused(self, error: str | None) -> bool:
        """Several calls in a row refused by the phone company means the account has a problem (no credit, KYC,
        wrong keys). Pause the lists, so the clients' attempts are not used up, and say why."""
        last = sorted(self.s.calls.list(lambda c: c.provider != "simulated"), key=lambda c: c.created_at)[-REFUSED_LIMIT:]
        if len(last) < REFUSED_LIMIT or not all(c.status is CallStatus.FAILED and not c.provider_call_id for c in last):
            return False
        for camp in self.s.campaigns.list(lambda c: c.status is CampaignStatus.RUNNING and c.kind != INTAKE):
            self.pause(camp.campaign_id, "system")
        self.ctx.alert(severity="CRITICAL", category="calling", title="Calling stopped: the phone line refuses calls",
                       description=f"{REFUSED_LIMIT} calls in a row were refused ({error or 'no reason given'}). Check the "
                                   "balance and status of the calling account, then press Resume on the list.",
                       agent=AGENT_CLIENT, dedupe_key=f"calls_refused:{self.ctx.today().isoformat()}")
        return True

    def place_call(self, contact_id: str) -> CallAttempt | None:
        ch, o = self.ctx.channels, self.ctx.settings.outreach
        first = self.s.contacts.get(contact_id)
        if first.status in (ContactStatus.PENDING, ContactStatus.RETRY) and self._blocked(first.phone):
            # Said no on a call from another list after this one was uploaded.
            self.ctx.mutate(self.s.contacts, contact_id, lambda c: replace(
                c, status=ContactStatus.DO_NOT_CALL, next_attempt_at=None, updated_at=self.ctx.now(),
                summary="Not called: this number must not be called (from another list)."))
            if self._is_intake(first):
                self._intake_over(first, "This number asked not to be called.")
            else:
                self._maybe_complete(first.campaign_id)
            return None
        claimed: dict[str, Contact] = {}

        def claim(c: Contact) -> Contact:
            if c.status not in (ContactStatus.PENDING, ContactStatus.RETRY):
                raise ValidationFailedError("contact is not waiting for a call", [f"status: {c.status.value}"])
            new = replace(c, status=ContactStatus.IN_CALL, attempts=c.attempts + 1, updated_at=self.ctx.now())
            claimed["c"] = new
            return new
        try:
            contact = self.ctx.mutate(self.s.contacts, contact_id, claim)
        except ValidationFailedError:
            return None
        call = CallAttempt(new_id("call"), self.ctx.organization_id, contact.campaign_id, contact.contact_id,
                           contact.attempts, ch.telephony.name, CallStatus.PLACED, self.ctx.now())
        self.s.calls.add(call)
        base, token = ch.public_base_url, sign(ch.webhook_secret, call.call_id)
        result = ch.telephony.place_call(
            to=contact.phone, call_id=call.call_id,
            time_limit=(max(o.max_call_seconds, INTAKE_CALL_SECONDS) if self._is_intake(contact) else o.max_call_seconds) + 30,
            answer_url=f"{base}/voice/plivo/answer?call_id={call.call_id}&sig={token}",
            hangup_url=f"{base}/voice/plivo/hangup?call_id={call.call_id}&sig={token}")
        if not result.ok:
            call = self.ctx.mutate(self.s.calls, call.call_id, lambda c: replace(
                c, status=CallStatus.FAILED, error=result.error, ended_at=self.ctx.now()))
            self._apply(contact.contact_id, call, CallVerdict(CallOutcome.FAILED, None, "The call could not be placed.",
                                                              None, "system"))
            return call
        call = self.ctx.mutate(self.s.calls, call.call_id, lambda c: replace(c, provider_call_id=result.provider_id))
        self.ctx.record(EventType.CALL_PLACED, object_type="call", object_id=call.call_id, agent=AGENT_CLIENT,
                        payload={"contact_id": contact.contact_id, "attempt": call.attempt_no})
        return call

    # ------------------------------------------------------------------ call events
    def call_answered(self, call_id: str, provider_call_id: str | None = None) -> CallAttempt:
        return self.ctx.mutate(self.s.calls, call_id, lambda c: None if c.status not in LIVE_CALL else replace(
            c, status=CallStatus.IN_PROGRESS, answered_at=c.answered_at or self.ctx.now(),
            provider_call_id=c.provider_call_id or provider_call_id))

    def call_finished(self, call_id: str, transcript: Sequence[Mapping[str, str]], *,
                      duration_seconds: int | None = None) -> CallAttempt:
        """The voice bot hands over the conversation when the call ends."""
        call = self.s.calls.get(call_id)
        if call.outcome is not None:
            return call                                   # already decided (duplicate report)
        turns = tuple({"role": str(t.get("role")), "text": str(t.get("text", ""))[:2000]}
                      for t in transcript if str(t.get("text", "")).strip())[:200]
        contact = self.s.contacts.get(call.contact_id)
        if self._is_intake(contact):
            return self._intake_finished(call, contact, turns, duration_seconds)
        # Kept first: reading it can take a while, and the stale sweep counts from the end of the call.
        self.ctx.mutate(self.s.calls, call_id, lambda c: replace(c, transcript=turns, ended_at=c.ended_at or self.ctx.now()))
        verdict = classify_call(self.ctx.model, turns, self._pitch(contact))
        now = self.ctx.now()
        decided: list[bool] = []

        def finish(c: CallAttempt) -> CallAttempt | None:
            decided[:] = [c.outcome is not None]
            return None if decided[0] else replace(
                c, status=CallStatus.COMPLETED, transcript=turns, ended_at=c.ended_at or now,
                duration_seconds=duration_seconds if duration_seconds is not None else c.duration_seconds,
                outcome=verdict.outcome, interest_reason=verdict.interest_reason, summary=verdict.summary,
                classified_by=verdict.by)
        call = self.ctx.mutate(self.s.calls, call_id, finish)
        if not decided[0]:
            self._apply(call.contact_id, call, verdict)
        return call

    def call_hangup(self, call_id: str, *, plivo_status: str, duration_seconds: int | None,
                    hangup_cause: str | None) -> CallAttempt:
        """Plivo's hangup callback. Unanswered calls are decided here; answered calls are decided by
        the transcript (the stale sweep covers a bot that never reported)."""
        status = (plivo_status or "").lower()
        transport = {"no-answer": CallOutcome.NO_ANSWER, "busy": CallOutcome.BUSY, "failed": CallOutcome.FAILED,
                     "cancel": CallOutcome.NO_ANSWER, "timeout": CallOutcome.NO_ANSWER,
                     "machine": CallOutcome.NO_ANSWER}.get(status)
        call = self.ctx.mutate(self.s.calls, call_id, lambda c: replace(
            c, ended_at=c.ended_at or self.ctx.now(), duration_seconds=duration_seconds,
            hangup_cause=(hangup_cause or status or None)))
        if call.outcome is None and transport is not None:
            call_status = {CallOutcome.NO_ANSWER: CallStatus.NO_ANSWER, CallOutcome.BUSY: CallStatus.BUSY}.get(
                transport, CallStatus.FAILED)
            call = self.ctx.mutate(self.s.calls, call_id, lambda c: replace(c, status=call_status, outcome=transport,
                                                                            classified_by="telephony"))
            text = {CallOutcome.NO_ANSWER: "No answer.", CallOutcome.BUSY: "Line busy."}.get(transport, "Call failed.")
            self._apply(call.contact_id, call, CallVerdict(transport, None, text, None, "telephony"))
        return call

    def sweep_stale(self) -> int:
        """Calls with no result after `stale_call_minutes` are closed as UNCLEAR (retried later)."""
        cutoff = self.ctx.now() - timedelta(minutes=self.ctx.settings.outreach.stale_call_minutes)
        stale = self.s.calls.list(lambda c: c.status in LIVE_CALL and c.outcome is None
                                 and (c.ended_at or c.created_at) < cutoff)
        for call in stale:
            call = self.ctx.mutate(self.s.calls, call.call_id, lambda c: replace(
                c, status=CallStatus.FAILED, outcome=CallOutcome.UNCLEAR, error="no result reported",
                ended_at=c.ended_at or self.ctx.now(), classified_by="system"))
            self._apply(call.contact_id, call, CallVerdict(CallOutcome.UNCLEAR, None, "The call ended without a result.",
                                                           None, "system"))
        return len(stale)

    def simulate_call(self, contact_id: str, transcript: str | Sequence[Mapping[str, str]], actor: str) -> CallAttempt:
        """Test the whole flow without a phone line: give the conversation as text
        ("AI: ...", "Client: ..." lines) and the call is processed exactly like a real one."""
        turns = parse_transcript(transcript) if isinstance(transcript, str) else list(transcript)
        if not turns:
            raise ValidationFailedError("transcript is empty", ["transcript: required"])
        contact = self.s.contacts.get(contact_id)
        if self._blocked(contact.phone):
            raise ValidationFailedError("this number must not be called again", ["choose another contact to test with"])
        if contact.status is ContactStatus.IN_CALL:
            raise ValidationFailedError("a call to this client is in progress", ["try again when it ends"])
        contact = self.ctx.mutate(self.s.contacts, contact_id, lambda c: replace(
            c, attempts=c.attempts + 1, status=ContactStatus.IN_CALL, updated_at=self.ctx.now()))
        call = CallAttempt(new_id("call"), self.ctx.organization_id, contact.campaign_id, contact_id, contact.attempts,
                           "simulated", CallStatus.IN_PROGRESS, self.ctx.now(), answered_at=self.ctx.now())
        self.s.calls.add(call)
        self.ctx.record(EventType.CALL_PLACED, object_type="call", object_id=call.call_id, actor=actor,
                        payload={"contact_id": contact_id, "simulated": True})
        return self.call_finished(call.call_id, turns)

    # ------------------------------------------------------------------ outcomes
    def _apply(self, contact_id: str, call: CallAttempt, v: CallVerdict) -> Contact:
        o, now = self.ctx.settings.outreach, self.ctx.now()

        def change(c: Contact) -> Contact:
            base = dict(last_outcome=v.outcome, summary=v.summary, updated_at=now)
            if v.outcome is CallOutcome.INTERESTED:
                return replace(c, status=ContactStatus.DONE, interest_reason=v.interest_reason,
                               callback_time=v.callback_time, next_attempt_at=None, **base)
            if v.outcome in (CallOutcome.WRONG_NUMBER, CallOutcome.DO_NOT_CALL):
                return replace(c, status=ContactStatus.DO_NOT_CALL, next_attempt_at=None, **base)
            if v.outcome is CallOutcome.NOT_INTERESTED:
                return replace(c, status=ContactStatus.DONE, next_attempt_at=None, **base)
            if c.attempts < o.max_attempts:
                return replace(c, status=ContactStatus.RETRY,
                               next_attempt_at=now + timedelta(hours=o.retry_after_hours), **base)
            return replace(c, status=ContactStatus.DONE, next_attempt_at=None, **base)
        before = self.s.contacts.get(contact_id)
        contact = self.ctx.mutate(self.s.contacts, contact_id, change)
        self.ctx.record(EventType.CALL_COMPLETED, object_type="call", object_id=call.call_id, agent=AGENT_CLIENT,
                        payload={"contact_id": contact_id, "outcome": v.outcome.value, "by": v.by,
                                 "interest_reason": v.interest_reason.value if v.interest_reason else None},
                        previous_state=before.status, new_state=contact.status)
        if v.outcome is CallOutcome.INTERESTED and contact.handoff_status is HandoffStatus.NONE:
            contact = self.hand_off(contact_id)
        if self._is_intake(contact):
            if contact.status in FINAL:
                self._intake_over(contact, "This is not the client's number, or they asked not to be called."
                                  if contact.status is ContactStatus.DO_NOT_CALL else
                                  f"The client could not be reached in {contact.attempts} calls. Ask for the call again, "
                                  "or type what they need.")
            return contact                       # intake calls: no follow-up messages, campaign stays open
        if self._wants_followup(contact, v.outcome):
            contact = self._follow_up(contact, v.outcome)
        self._maybe_complete(contact.campaign_id)
        return contact

    def _wants_followup(self, c: Contact, outcome: CallOutcome) -> bool:
        if c.followup_sent or outcome.value not in self.ctx.settings.outreach.followup_for:
            return False
        if outcome in RETRYABLE:
            return c.status is ContactStatus.DONE       # only after the last attempt
        return outcome not in (CallOutcome.DO_NOT_CALL, CallOutcome.WRONG_NUMBER)

    def _follow_up(self, c: Contact, outcome: CallOutcome) -> Contact:
        st = self.ctx.settings
        lines = {
            CallOutcome.INTERESTED: "Thank you for your interest. Our team member will call you shortly.",
            CallOutcome.NOT_INTERESTED: "Thank you for your time today. Feel free to reach out whenever you need us.",
            CallOutcome.UNCLEAR: "We tried to reach you today. Reply here if you would like to know more.",
            CallOutcome.NO_ANSWER: "We tried to call you. Reply here if you would like to know more.",
        }
        if outcome is CallOutcome.INTERESTED and c.callback_time:
            # They asked for a later time: "shortly" would promise the wrong thing.
            lines[outcome] = "Thank you for your interest. Our team member will call you back at the time you asked."
        elif outcome is CallOutcome.INTERESTED and c.interest_reason is InterestReason.WANTS_DETAILS:
            lines[outcome] = "Thank you for your interest. Our team member will share the details with you shortly."
        body = f"Hello {c.name}, this is {st.organization_name}. {lines.get(outcome, lines[CallOutcome.UNCLEAR])}"
        if st.whatsapp_enabled:
            self.ctx.send_whatsapp(c.phone, MessagePurpose.CLIENT_FOLLOWUP,
                                   {"contact_name": c.name, "organization_name": st.organization_name,
                                    "outcome": outcome.value},
                                   body, agent=AGENT_CLIENT, related=("contact", c.contact_id))
        elif c.email:
            self.ctx.send_email(c.email, MessagePurpose.CLIENT_FOLLOWUP, f"{st.organization_name}: thank you for your time",
                                body.replace("Reply here", "Reply to this email"), agent=AGENT_CLIENT,
                                related=("contact", c.contact_id))
        else:
            return c                             # no WhatsApp and no email address: nothing to send
        return self.ctx.mutate(self.s.contacts, c.contact_id, lambda x: replace(x, followup_sent=True))

    def hand_off(self, contact_id: str) -> Contact:
        st, now = self.ctx.settings, self.ctx.now()
        c = self.ctx.mutate(self.s.contacts, contact_id, lambda x: replace(
            x, handoff_status=HandoffStatus.OPEN, handoff_at=now, updated_at=now))
        camp = self.s.campaigns.get(c.campaign_id)
        reason = (c.interest_reason.value.replace("_", " ").lower() if c.interest_reason else "interested")
        body = (f"New interested client ({reason})\n"
                f"Name: {c.name}\nPhone: {c.phone}\n"
                + (f"Organisation: {c.company}\n" if c.company else "")
                + (f"Best time to call: {c.callback_time}\n" if c.callback_time else "")
                + f"Campaign: {camp.name}\nSummary: {c.summary or '-'}")
        self.ctx.notify(st.telecaller, MessagePurpose.TELECALLER_HANDOFF, f"New lead: {c.name} ({reason})", body,
                        {"contact_name": c.name, "phone": c.phone, "company": c.company or "-", "reason": reason,
                         "callback_time": c.callback_time or "-", "summary": c.summary or "-"},
                        agent=AGENT_CLIENT, related=("contact", c.contact_id))
        self.ctx.alert(severity="INFO", category="lead", title=f"Interested client: {c.name}",
                       description=body, agent=AGENT_CLIENT, related_type="contact", related_id=c.contact_id,
                       dedupe_key=f"lead:{c.contact_id}")
        self.ctx.record(EventType.LEAD_HANDED_OFF, object_type="contact", object_id=c.contact_id, agent=AGENT_CLIENT,
                        payload={"reason": reason, "telecaller": st.telecaller.name}, new_state=HandoffStatus.OPEN)
        return c

    def update_lead(self, contact_id: str, status: str, note: str | None, actor: str) -> Contact:
        target = HandoffStatus(status)
        if target is HandoffStatus.NONE:
            raise ValidationFailedError("invalid lead status", ["status: use OPEN, CONTACTED, WON or LOST"])
        prev = self.s.contacts.get(contact_id).handoff_status
        c = self.ctx.mutate(self.s.contacts, contact_id, lambda x: replace(
            x, handoff_status=target, handoff_note=(note or x.handoff_note), updated_at=self.ctx.now()))
        self.ctx.record(EventType.LEAD_UPDATED, object_type="contact", object_id=contact_id, actor=actor,
                        payload={"note": (note or "")[:500]}, previous_state=prev, new_state=target)
        return c

    def client_replied(self, contact: Contact, text: str, via: str = "WhatsApp") -> str:
        """A client answered our follow-up. Anything but a clear no goes to the telecaller."""
        v = classify_reply(self.ctx.model, text, self._pitch(contact))
        if v.outcome is CallOutcome.DO_NOT_CALL:
            lead = contact.handoff_status in (HandoffStatus.OPEN, HandoffStatus.CONTACTED)
            self.ctx.mutate(self.s.contacts, contact.contact_id, lambda c: replace(
                c, status=ContactStatus.DO_NOT_CALL, next_attempt_at=None, last_outcome=v.outcome,
                handoff_status=HandoffStatus.LOST if lead else c.handoff_status,
                handoff_note=f"Asked by {via} not to be contacted again." if lead else c.handoff_note,
                updated_at=self.ctx.now()))
            self._maybe_complete(contact.campaign_id)
            return "client_opt_out"
        if v.outcome is CallOutcome.INTERESTED and contact.handoff_status is HandoffStatus.NONE:
            self.ctx.mutate(self.s.contacts, contact.contact_id, lambda c: replace(
                c, status=ContactStatus.DONE, last_outcome=v.outcome, interest_reason=v.interest_reason,
                summary=f"Replied by {via}: {text[:300]}", callback_time=v.callback_time, next_attempt_at=None, updated_at=self.ctx.now()))
            self.hand_off(contact.contact_id)
            self._maybe_complete(contact.campaign_id)
            return "client_interested"
        if v.outcome is not CallOutcome.NOT_INTERESTED:
            self.ctx.notify(self.ctx.settings.telecaller, MessagePurpose.TELECALLER_HANDOFF, f"Reply from {contact.name}",
                            f"{contact.name} ({contact.phone}) replied by {via}:\n\n{text[:1500]}\n\n"
                            f"Before this: {contact.summary or '-'}",
                            {"contact_name": contact.name, "phone": contact.phone, "company": contact.company or "-",
                             "reason": "reply", "callback_time": "-", "summary": text[:300]},
                            agent=AGENT_CLIENT, related=("contact", contact.contact_id))
        return "client_reply"

    def _maybe_complete(self, campaign_id: str) -> None:
        open_ = self.s.contacts.list(lambda c: c.campaign_id == campaign_id and c.status not in FINAL)
        if not open_:
            try:
                self._set_status(campaign_id, CampaignStatus.COMPLETED, "system", (CampaignStatus.RUNNING,))
            except ValidationFailedError:
                pass

    def _pitch(self, contact: Contact) -> str:
        camp = self.s.campaigns.get(contact.campaign_id)
        return "\n".join(p for p in (self.ctx.settings.outreach.pitch, camp.pitch) if p and "PLACEHOLDER" not in p)

    # ------------------------------------------------------------------ voice bot instructions
    def call_brief(self, call_id: str) -> dict[str, Any]:
        """What the voice bot needs for one call: who it is calling and what to say."""
        call = self.s.calls.get(call_id)
        c = self.s.contacts.get(call.contact_id)
        st = self.ctx.settings
        o = st.outreach
        if self._is_intake(c):
            return self._intake_brief(call, c)
        pitch = self._pitch(c) or f"the programmes and services of {st.organization_name}"
        system = f"""You are {o.assistant_name}, an AI voice assistant calling on behalf of {st.organization_name}.
You are on a phone call with {c.name}{f' from {c.company}' if c.company else ''}.

What we offer:
{pitch}

How to run the call:
- Start in English. If the client speaks Telugu, Hindi or another Indian language, or asks for one, switch to it
  straight away and stay in it. Otherwise speak only English and do not mix in words from other languages.
- Keep every reply to one or two short sentences, and let the client talk.
- First greet them by name, say you are an AI assistant from {st.organization_name}, and ask if it is a good time.
- Introduce yourself only once. If they just say hello, or ask who is calling, answer in a few words and carry on;
  do not repeat the whole introduction.
- Explain the offer briefly and ask whether they would be interested.
- If they ask about price or fees, want a demo or meeting, or ask to be called back: say a team member will call
  them. If they have already said when, repeat that time back to confirm it; otherwise ask for the best time and
  wait for the answer. Then thank them and end the call.
- If they are not interested: thank them politely and end the call.
- If it is a wrong number, or they ask not to be called again: apologise, confirm you will not call again, end the call.
- Never invent prices, dates, discounts or promises. If you do not know something, say a team member will follow up.
- Never pressure or argue. Keep the whole call under {max(1, o.max_call_seconds // 60)} minutes.
- Ask one question at a time and always wait for the answer. Never ask a question and end the call in the same turn.
- To end the call, say goodbye and then call the end_call function."""
        return {"call_id": call.call_id, "contact_name": c.name, "system_instruction": system,
                "greeting": f"Greet {c.name} and introduce yourself now.", "max_call_seconds": o.max_call_seconds}

    # ------------------------------------------------------------------ director summary
    def daily_summary(self, *, force: bool = False) -> dict[str, Any] | None:
        now = self.ctx.now()
        local = self.ctx.local(now)
        o = self.ctx.settings.outreach
        if not force:
            if local.time() < o.summary_time or not is_working_day(local.date(), o.call_days):
                return None
            if not self.ctx.once(f"outreach_summary:{local.date().isoformat()}"):
                return None
        stats = self.day_stats(now)
        if stats["calls"] == 0 and not stats["interested"] and not force:
            return stats                                       # quiet day: nothing to report
        name = self.ctx.settings.telecaller.name
        telecaller = name if name and "PLACEHOLDER" not in name else "the telecaller"
        body = (f"Client calls summary for {local.date():%d %b %Y}\n"
                f"Calls placed: {stats['calls']} | Conversations: {stats['conversations']}\n"
                f"Interested: {len(stats['interested'])} | Not interested: {stats['not_interested']} | "
                f"No answer/busy: {stats['no_answer']} | Do not call: {stats['do_not_call']}\n\n"
                f"Interested clients (sent to {telecaller}):\n"
                + bullet([f"{i['name']} ({i['phone']}) - {i['reason']}: {i['summary']}" for i in stats["interested"]]))
        self.ctx.notify(self.ctx.settings.director, MessagePurpose.DIRECTOR_SUMMARY,
                        f"Client calls summary - {local.date():%d %b %Y}", body,
                        {"date": f"{local.date():%d %b %Y}", "calls": stats["calls"],
                         "interested": len(stats["interested"]), "summary": body[:900]}, agent=AGENT_CLIENT)
        return stats

    def day_stats(self, now: datetime | None = None) -> dict[str, Any]:
        start = self.ctx.day_start(now)
        # A call the phone company refused was never placed.
        calls = self.s.calls.list(lambda c: c.created_at >= start and not (c.status is CallStatus.FAILED and c.outcome is None))
        count = lambda *outs: sum(1 for c in calls if c.outcome in outs)
        contacts = {c.contact_id: c for c in self.s.contacts.list(lambda c: c.handoff_at is not None and c.handoff_at >= start)}
        interested = [{"contact_id": c.contact_id, "name": c.name, "phone": c.phone,
                       "reason": c.interest_reason.value.replace("_", " ").lower() if c.interest_reason else "interested",
                       "summary": c.summary or ""} for c in contacts.values()]
        return {"calls": len(calls), "conversations": sum(1 for c in calls if c.transcript),
                "interested": interested, "not_interested": count(CallOutcome.NOT_INTERESTED),
                "no_answer": count(CallOutcome.NO_ANSWER, CallOutcome.BUSY),
                "do_not_call": count(CallOutcome.DO_NOT_CALL, CallOutcome.WRONG_NUMBER),
                "talk_seconds": sum(c.duration_seconds or 0 for c in calls if c.transcript)}

    # ------------------------------------------------------------------ requirement calls (legal intake)
    def _is_intake(self, contact: Contact) -> bool:
        return bool(contact.extra.get("intake_id"))

    def _intake_over(self, contact: Contact, reason: str) -> None:
        if self.intake_failed is not None:
            self.intake_failed(contact.extra["intake_id"], reason)

    def _intake_campaign(self) -> Campaign:
        found = sorted(self.s.campaigns.list(lambda c: c.kind == INTAKE and c.status is not CampaignStatus.CANCELLED),
                       key=lambda c: c.created_at)
        if found:
            camp = found[0]
            if camp.status is not CampaignStatus.RUNNING:
                camp = self.ctx.mutate(self.s.campaigns, camp.campaign_id, lambda c: replace(
                    c, status=CampaignStatus.RUNNING, updated_at=self.ctx.now()))
            return camp
        now = self.ctx.now()
        camp = Campaign(new_id("camp"), self.ctx.organization_id, "New client requirement calls", "", "(legal intake)",
                        CampaignStatus.RUNNING, "system", now, now, approved_by="system (each call is requested by a "
                        "founder)", approved_at=now, kind=INTAKE)
        self.s.campaigns.add(camp)
        return camp

    def add_intake_contact(self, intake: Any) -> Contact:
        """Queue one requirement call. It is dialled in the next round inside calling hours."""
        camp = self._intake_campaign()
        now = self.ctx.now()
        existing = self.s.contacts.list(lambda c: c.campaign_id == camp.campaign_id and c.phone == intake.phone)
        extra = {"intake_id": intake.intake_id}
        if existing:
            return self.ctx.mutate(self.s.contacts, existing[0].contact_id, lambda c: replace(
                c, name=intake.client_name, company=intake.company, email=intake.email, extra=extra,
                status=ContactStatus.PENDING, attempts=0, next_attempt_at=None, last_outcome=None, summary=None,
                updated_at=now))
        row = len(self.s.contacts.list(lambda c: c.campaign_id == camp.campaign_id)) + 1
        contact = Contact(new_id("contact"), self.ctx.organization_id, camp.campaign_id, row, intake.client_name,
                          intake.phone, now, now, company=intake.company, email=intake.email, extra=extra)
        self.s.contacts.add(contact)
        self.ctx.mutate(self.s.campaigns, camp.campaign_id, lambda c: replace(c, total_contacts=c.total_contacts + 1))
        return contact

    def _intake_brief(self, call: CallAttempt, c: Contact) -> dict[str, Any]:
        st = self.ctx.settings
        o = st.outreach
        seconds = max(o.max_call_seconds, INTAKE_CALL_SECONDS)
        system = f"""You are {o.assistant_name}, an AI voice assistant calling on behalf of {st.organization_name}.
You are calling {c.name}{f' from {c.company}' if c.company else ''}, a new client who wants to work with us.
Your job is to understand exactly what they need, so our team can review it and prepare a proposal.

How to run the call:
- Start in English. If the client speaks Telugu, Hindi or another Indian language, or asks for one, switch to it
  straight away and stay in it. Otherwise speak only English and do not mix in words from other languages.
- Keep each reply short and let the client talk.
- Greet them by name, say you are an AI assistant from {st.organization_name}, and ask if it is a good time.
- Introduce yourself only once. If they just say hello, or ask who is calling, answer in a few words and carry on;
  do not repeat the whole introduction.
- Ask, one at a time: what they need from us; the scope and deliverables; who it is for; timeline and deadlines;
  budget and payment expectations; any data, content or people (for example students or minors) involved;
  any special conditions, approvals or contracts they expect.
- Ask short follow-up questions when an answer is vague. Repeat back the key points at the end.
- Never quote prices, commit to dates or give legal opinions. Say our team will send a proposal.
- Ask one question at a time and always wait for the answer. Never ask a question and end the call in the same turn.
- Keep the call under {seconds // 60} minutes. Thank them, say goodbye and then call the end_call function."""
        return {"call_id": call.call_id, "contact_name": c.name, "system_instruction": system,
                "greeting": f"Greet {c.name} and introduce yourself now.", "max_call_seconds": seconds}

    def _intake_finished(self, call: CallAttempt, contact: Contact, turns: tuple,
                         duration_seconds: int | None) -> CallAttempt:
        client_said = " ".join(t["text"] for t in turns if t["role"] != "assistant").strip()
        outcome = CallOutcome.INTERESTED if len(client_said) >= 15 else CallOutcome.UNCLEAR
        summary = "Requirements recorded for the legal and risk review." if outcome is CallOutcome.INTERESTED else \
            "The client did not describe their requirements."
        now = self.ctx.now()
        call = self.ctx.mutate(self.s.calls, call.call_id, lambda c: replace(
            c, status=CallStatus.COMPLETED, transcript=turns, ended_at=c.ended_at or now,
            duration_seconds=duration_seconds if duration_seconds is not None else c.duration_seconds,
            outcome=outcome, summary=summary, classified_by="intake"))
        if outcome is CallOutcome.UNCLEAR:
            self._apply(contact.contact_id, call, CallVerdict(outcome, None, summary, None, "intake"))
            return call
        self.ctx.mutate(self.s.contacts, contact.contact_id, lambda c: replace(
            c, status=ContactStatus.DONE, last_outcome=outcome, summary=summary, next_attempt_at=None, updated_at=now))
        self.ctx.record(EventType.CALL_COMPLETED, object_type="call", object_id=call.call_id, agent=AGENT_CLIENT,
                        payload={"contact_id": contact.contact_id, "outcome": "INTAKE_RECORDED"})
        if self.intake_handler is not None:
            text = "\n".join(f"{'AI' if t['role'] == 'assistant' else 'Client'}: {t['text']}" for t in turns)
            try:
                self.intake_handler(contact.extra["intake_id"], text)
            except Exception:
                log.exception("intake review failed after the call", extra={"call_id": call.call_id})
        return call


def parse_transcript(text: str) -> list[dict[str, str]]:
    """'AI: hello\\nClient: price?' -> [{"role": "assistant", ...}, {"role": "client", ...}]. Lines without a
    speaker continue the previous turn; a transcript with no speakers is treated as the client talking."""
    turns: list[dict[str, str]] = []
    # A transcript pasted on one line ("AI: hello. Client: yes ...") is split before each speaker label that
    # follows the end of a sentence, so the client's words are not folded into the AI's turn.
    text = re.sub(r"(?<=[.!?\"')])\s+(?=(?:AI|Bot|Assistant|Agent|Client|Customer|Caller|Them|User)\s*:)", "\n",
                  text or "", flags=re.I)
    for line in text.splitlines():
        m = re.match(r"^\s*(ai|bot|assistant|agent|us|client|customer|caller|them|user)\s*:\s*(.*)$", line, re.I)
        if m:
            role = "assistant" if m.group(1).lower() in ("ai", "bot", "assistant", "agent", "us") else "client"
            turns.append({"role": role, "text": m.group(2).strip()})
        elif line.strip():
            if turns:
                turns[-1]["text"] = (turns[-1]["text"] + " " + line.strip()).strip()
            else:
                turns.append({"role": "client", "text": line.strip()})
    return [t for t in turns if t["text"]]


def require(repo: Any, record_id: str, what: str) -> Any:
    found = repo.find(record_id)
    if found is None:
        raise NotFoundError(f"{what} {record_id!r} not found")
    return found
