"""Shared plumbing for the workforce services: time, safe updates, audit and message delivery."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Mapping, Sequence, TypeVar

from ..audit import AuditLogger, EventType
from ..common import ActorType, Clock, new_id, utc_now
from ..errors import ConcurrencyError
from .ai import ModelHandle
from .channels import Channels, SendResult
from .models import Channel, DeliveryStatus, MessagePurpose, OutboundMessage
from .settings import Person, WorkforceSettings
from .store import WorkforceStore

log = logging.getLogger("command_center.workforce")
T = TypeVar("T")

# The workforce jobs belong to the organisation's existing agents (no separate agents):
#   client calls, leads and follow-ups -> Sales, Lead Generation & Marketing
#   daily reports and intern progress  -> Operations & Delivery
AGENT_CLIENT = "sales_director"
AGENT_REPORTS = "operations"
AGENT_PRODUCT = "product_analyst"
AGENT_LEGAL = "legal_risk"
AGENT_INTERNS = AGENT_REPORTS


@dataclass
class Context:
    """Everything a workforce service needs for one organization."""

    organization_id: str
    store: WorkforceStore
    settings: WorkforceSettings
    channels: Channels
    audit: AuditLogger | None = None
    alerts: Any = None                     # core AlertService
    idempotency: Any = None                # core idempotency store (once-per-day jobs)
    model: ModelHandle | None = None       # fast model: reading calls and reports
    deep_model: ModelHandle | None = None  # stronger model: product research, legal review, intern reviews
    clock: Clock = utc_now

    # -- time ------------------------------------------------------------------------
    def now(self) -> datetime:
        return self.clock()

    def local(self, when: datetime | None = None) -> datetime:
        return (when or self.now()).astimezone(self.settings.tz)

    def today(self, when: datetime | None = None) -> date:
        return self.local(when).date()

    def at(self, day: date, t: time) -> datetime:
        """Local wall-clock time on `day`, as an aware datetime."""
        return datetime.combine(day, t, tzinfo=self.settings.tz)

    def day_start(self, when: datetime | None = None) -> datetime:
        return self.at(self.today(when), time(0, 0))

    # -- once-per-key jobs --------------------------------------------------------------
    def once(self, key: str) -> bool:
        """True the first time `key` is claimed (across processes when the store is PostgreSQL)."""
        if self.idempotency is None:
            seen = self.__dict__.setdefault("_once", set())
            if key in seen:
                return False
            seen.add(key)
            return True
        claimed, _ = self.idempotency.claim(self.organization_id, f"workforce:{key}")
        return claimed

    # -- records ---------------------------------------------------------------------
    def mutate(self, repo: Any, record_id: str, change: Callable[[T], T | None], attempts: int = 5) -> T:
        """Re-read and apply `change` until the optimistic version check passes. `change` may
        return None to leave the record as it is."""
        for _ in range(attempts):
            current = repo.get(record_id)
            new = change(current)
            if new is None or new == current:
                return current
            try:
                return repo.update(new, current.version)
            except ConcurrencyError:
                continue
        raise ConcurrencyError(f"could not update {record_id} after {attempts} attempts")

    def record(self, event: EventType, *, object_type: str, object_id: str, agent: str | None = None,
               actor: str | None = None, payload: Mapping[str, Any] | None = None,
               previous_state: Any = None, new_state: Any = None) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(event, organization_id=self.organization_id,
                              actor_type=ActorType.HUMAN if actor else (ActorType.AGENT if agent else ActorType.SYSTEM),
                              actor_id=actor or agent or "workforce", agent_id=agent, object_type=object_type,
                              object_id=object_id, payload=payload, previous_state=previous_state,
                              new_state=new_state)
        except Exception:                      # audit failure must be visible but not lose the business action
            log.exception("audit write failed", extra={"event": str(event), "object_id": object_id})

    def alert(self, *, severity: str, category: str, title: str, description: str, agent: str,
              related_type: str | None = None, related_id: str | None = None, dedupe_key: str | None = None) -> None:
        if self.alerts is None:
            return
        try:
            self.alerts.create(organization_id=self.organization_id, severity=severity, category=category, title=title,
                               description=description, source_agent=agent, related_object_type=related_type,
                               related_object_id=related_id, dedupe_key=dedupe_key, actor_type=ActorType.AGENT,
                               actor_id=agent)
        except Exception:
            log.exception("alert creation failed", extra={"title": title})

    # -- messages --------------------------------------------------------------------
    def _store_message(self, channel: Channel, to: str, purpose: MessagePurpose, body: str, result: SendResult | None,
                       *, subject: str | None, template: str | None, related: tuple[str, str] | None,
                       agent: str, skip_reason: str | None = None) -> OutboundMessage:
        if result is None:
            status, error = DeliveryStatus.SKIPPED, skip_reason
        elif not result.ok:
            status, error = DeliveryStatus.FAILED, result.error
        else:
            status, error = (DeliveryStatus.SIMULATED if result.simulated else DeliveryStatus.SENT), None
        msg = OutboundMessage(new_id("msg"), self.organization_id, channel, to, purpose, body, status, self.now(),
                              subject=subject, template=template,
                              provider_message_id=result.provider_id if result else None, error=error,
                              related_type=related[0] if related else None, related_id=related[1] if related else None)
        self.store.outbox.add(msg)
        self.record(EventType.MESSAGE_SENT, object_type="message", object_id=msg.message_id, agent=agent,
                    payload={"channel": channel.value, "purpose": purpose.value, "status": status.value,
                             "related_type": msg.related_type, "related_id": msg.related_id},
                    new_state=status)
        return msg

    def send_whatsapp(self, phone: str | None, purpose: MessagePurpose, values: Mapping[str, Any], body: str, *,
                      agent: str, related: tuple[str, str] | None = None) -> OutboundMessage | None:
        """WhatsApp needs an approved template for business-initiated messages. Without one the
        message is recorded as SKIPPED (callers then fall back to email). With WhatsApp turned off
        nothing is sent or recorded."""
        if not phone or not self.settings.whatsapp_enabled:
            return None
        tpl = self.settings.templates.get(purpose.value)
        if tpl is None:
            return self._store_message(Channel.WHATSAPP, phone, purpose, body, None, subject=None, template=None,
                                       related=related, agent=agent,
                                       skip_reason=f"no approved WhatsApp template configured for {purpose.value}")
        params = [str(values.get(p, "")) for p in tpl.params]
        result = self.channels.whatsapp.send_template(phone, tpl.name, tpl.language, params)
        return self._store_message(Channel.WHATSAPP, phone, purpose, body, result, subject=None, template=tpl.name,
                                   related=related, agent=agent)

    def send_whatsapp_text(self, phone: str, purpose: MessagePurpose, body: str, *, agent: str,
                           related: tuple[str, str] | None = None) -> OutboundMessage | None:
        """Free-form reply: only valid within 24 hours of the person's last message to us."""
        if not self.settings.whatsapp_enabled:
            return None
        result = self.channels.whatsapp.send_text(phone, body)
        return self._store_message(Channel.WHATSAPP, phone, purpose, body, result, subject=None, template=None,
                                   related=related, agent=agent)

    def send_email(self, address: str | None, purpose: MessagePurpose, subject: str, body: str, *, agent: str,
                   related: tuple[str, str] | None = None) -> OutboundMessage | None:
        if not address:
            return None
        result = self.channels.mailer.send(address, subject, body)
        return self._store_message(Channel.EMAIL, address, purpose, body, result, subject=subject, template=None,
                                   related=related, agent=agent)

    def notify(self, person: Person, purpose: MessagePurpose, subject: str, body: str, values: Mapping[str, Any], *,
               agent: str, related: tuple[str, str] | None = None) -> list[OutboundMessage]:
        """Reach a person: WhatsApp when it is on and a template exists, and email when WhatsApp was not delivered
        or the person has no phone. Returns every message record created."""
        out: list[OutboundMessage] = []
        wa = self.send_whatsapp(person.phone, purpose, values, body, agent=agent, related=related)
        if wa is not None:
            out.append(wa)
        if wa is None or wa.status in (DeliveryStatus.SKIPPED, DeliveryStatus.FAILED):
            em = self.send_email(person.email, purpose, subject, body, agent=agent, related=related)
            if em is not None:
                out.append(em)
        if not out:                            # keep a visible record so the dashboard shows what was missed
            log.warning("nobody to notify", extra={"purpose": purpose.value, "person": person.name})
            out.append(self._store_message(Channel.EMAIL, person.name or "(not set)", purpose, body, None,
                                           subject=subject, template=None, related=related, agent=agent,
                                           skip_reason="no phone or email configured for this person"))
        return out


def is_working_day(day: date, days: frozenset[int], holidays: frozenset[date] = frozenset()) -> bool:
    return day.weekday() in days and day not in holidays


def previous_working_day(day: date, days: frozenset[int], holidays: frozenset[date]) -> date | None:
    d = day - timedelta(days=1)
    for _ in range(14):
        if is_working_day(d, days, holidays):
            return d
        d -= timedelta(days=1)
    return None


def bullet(items: Sequence[str]) -> str:
    return "\n".join(f"- {i}" for i in items) if items else "- (none)"


__all__ = ["AGENT_CLIENT", "AGENT_INTERNS", "AGENT_LEGAL", "AGENT_PRODUCT", "AGENT_REPORTS", "Context", "bullet", "is_working_day", "previous_working_day", "replace"]
