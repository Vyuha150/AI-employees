"""Employee report collector: asks every employee for a daily progress report on WhatsApp and email,
reads the replies, reminds anyone who has not answered, and escalates to the team lead and the
director the next working morning.

Daily cycle (times from workforce.yaml, in the organization's timezone):
  request_time   -> every active employee gets a request (on leave / holiday -> EXCUSED)
  reply arrives  -> Gemini reads it into done / planned / blockers -> SUBMITTED (LATE after the deadline)
  reminder_times -> employees still REQUESTED get a reminder
  escalate_time  -> (next working morning) still REQUESTED -> MISSING; team leads and the director are told
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

from ..audit import EventType
from ..common import new_id
from ..errors import ValidationFailedError
from .ai import parse_report
from .base import AGENT_REPORTS, Context, bullet, is_working_day, previous_working_day
from .models import Channel, DailyReport, Employee, InboundMessage, MessagePurpose, ReportStatus
from .settings import Person
from .sheets import match_team, normalize_email, normalize_phone, read_employees

OPEN = (ReportStatus.REQUESTED, ReportStatus.MISSING)


class ReportsService:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.s = ctx.store

    # ------------------------------------------------------------------ roster
    def _known_teams(self) -> tuple[str, ...]:
        """Configured teams, then teams people are already in, so 'web team' joins the existing 'Web' team
        instead of starting a second one."""
        teams = list(self.ctx.settings.reports.teams)
        for e in self.s.employees.list():
            if e.team and e.team not in teams:
                teams.append(e.team)
        return tuple(teams)

    def import_roster(self, filename: str, data: bytes, actor: str) -> dict[str, Any]:
        sheet = read_employees(filename, data, self._known_teams())
        created = updated = 0
        for row in sheet.rows:
            existing = self._find_employee(row["phone"], row["email"])
            if existing is None:
                self.add_employee(actor=actor, **row)
                created += 1
            else:
                self.ctx.mutate(self.s.employees, existing.employee_id, lambda e: replace(
                    e, name=row["name"], team=row["team"], phone=row["phone"] or e.phone,
                    email=row["email"] or e.email, is_team_lead=row["is_team_lead"], active=True,
                    role=row.get("role") or e.role, start_date=row.get("start_date") or e.start_date,
                    end_date=row.get("end_date") or e.end_date, updated_at=self.ctx.now()))
                updated += 1
        self.ctx.record(EventType.EMPLOYEE_UPDATED, object_type="roster", object_id=filename[:100], actor=actor,
                        payload={"created": created, "updated": updated, "skipped": len(sheet.skipped)})
        return {"created": created, "updated": updated, "skipped_rows": sheet.skipped, "columns": sheet.columns}

    def add_employee(self, *, name: str, team: str, phone: str | None = None, email: str | None = None,
                     is_team_lead: bool = False, actor: str = "system", role: str | None = None,
                     start_date: date | None = None, end_date: date | None = None) -> Employee:
        phone, email = normalize_phone(phone) if phone else None, normalize_email(email) if email else None
        if not name.strip():
            raise ValidationFailedError("employee needs a name", ["name: required"])
        if not phone and not email:
            raise ValidationFailedError("employee needs a valid phone number or email", ["phone/email: required"])
        if self._find_employee(phone, email) is not None:
            raise ValidationFailedError("an employee with this phone number or email already exists",
                                        ["phone/email: duplicate"])
        now = self.ctx.now()
        emp = Employee(new_id("emp"), self.ctx.organization_id, name.strip()[:200],
                       match_team(team, self._known_teams()), now, now, phone, email, bool(is_team_lead),
                       role=(role or "").strip()[:120] or None, start_date=start_date, end_date=end_date)
        self.s.employees.add(emp)
        self.ctx.record(EventType.EMPLOYEE_UPDATED, object_type="employee", object_id=emp.employee_id, actor=actor,
                        payload={"action": "added", "team": emp.team})
        return emp

    def update_employee(self, employee_id: str, changes: dict[str, Any], actor: str) -> Employee:
        allowed = {"name", "team", "phone", "email", "is_team_lead", "active", "on_leave_until", "role", "start_date",
                   "end_date"}
        bad = set(changes) - allowed
        if bad:
            raise ValidationFailedError("unknown employee fields", [f"{b}: not editable" for b in sorted(bad)])
        fields: dict[str, Any] = {}
        if "name" in changes:
            fields["name"] = str(changes["name"]).strip()[:200]
        if "team" in changes:
            fields["team"] = match_team(str(changes["team"]), self._known_teams())
        if "phone" in changes:
            fields["phone"] = normalize_phone(changes["phone"]) if changes["phone"] else None
            if changes["phone"] and fields["phone"] is None:
                raise ValidationFailedError("invalid phone number", ["phone: invalid"])
        if "email" in changes:
            fields["email"] = normalize_email(changes["email"]) if changes["email"] else None
            if changes["email"] and fields["email"] is None:
                raise ValidationFailedError("invalid email", ["email: invalid"])
        for k in ("is_team_lead", "active"):
            if k in changes:
                fields[k] = bool(changes[k])
        if "role" in changes:
            fields["role"] = (str(changes["role"] or "").strip()[:120]) or None
        for k in ("start_date", "end_date"):
            if k in changes:
                fields[k] = date.fromisoformat(changes[k]) if changes[k] else None
        if "on_leave_until" in changes:
            fields["on_leave_until"] = date.fromisoformat(changes["on_leave_until"]) if changes["on_leave_until"] else None

        def change(e: Employee) -> Employee:
            new = replace(e, updated_at=self.ctx.now(), **fields)
            if not new.phone and not new.email:
                raise ValidationFailedError("employee needs a phone number or email", ["phone/email: required"])
            return new
        emp = self.ctx.mutate(self.s.employees, employee_id, change)
        self.ctx.record(EventType.EMPLOYEE_UPDATED, object_type="employee", object_id=employee_id, actor=actor,
                        payload={"changed": sorted(fields)})
        return emp

    def _find_employee(self, phone: str | None, email: str | None) -> Employee | None:
        for e in self.s.employees.list():
            if (phone and e.phone == phone) or (email and e.email and e.email.lower() == email.lower()):
                return e
        return None

    # ------------------------------------------------------------------ daily cycle
    def _working(self, day: date) -> bool:
        r = self.ctx.settings.reports
        return is_working_day(day, r.working_days, r.holidays)

    def _report_for(self, employee_id: str, day: date) -> DailyReport | None:
        found = self.s.reports.list(lambda r: r.employee_id == employee_id and r.report_date == day)
        return found[0] if found else None

    def send_requests(self, *, force: bool = False) -> dict[str, Any] | None:
        now = self.ctx.now()
        local, r = self.ctx.local(now), self.ctx.settings.reports
        day = local.date()
        if not force:
            if not self._working(day) or local.time() < r.request_time:
                return None
            if not self.ctx.once(f"reports_request:{day.isoformat()}"):
                return None
        sent = excused = 0
        for emp in self.s.employees.list(lambda e: e.active):
            if self._report_for(emp.employee_id, day) is not None:
                continue
            on_leave = emp.on_leave_until is not None and emp.on_leave_until >= day
            rep = DailyReport(new_id("report"), self.ctx.organization_id, emp.employee_id, day,
                              ReportStatus.EXCUSED if on_leave else ReportStatus.REQUESTED, now)
            self.s.reports.add(rep)
            if on_leave:
                excused += 1
                continue
            self._reach(emp, MessagePurpose.REPORT_REQUEST, f"Daily report for {day:%d %b}",
                        f"Hi {emp.name}, please reply with today's work report ({day:%d %b}):\n"
                        f"1. What you completed today\n2. What you plan for tomorrow\n3. Any blockers\n"
                        f"Please send it by {r.deadline:%I:%M %p}.", rep)
            sent += 1
        self.ctx.record(EventType.REPORT_REQUESTED, object_type="report_day", object_id=day.isoformat(),
                        agent=AGENT_REPORTS, payload={"requested": sent, "excused": excused})
        return {"date": day.isoformat(), "requested": sent, "excused": excused}

    def send_reminders(self, *, force: bool = False) -> dict[str, Any] | None:
        now = self.ctx.now()
        local, r = self.ctx.local(now), self.ctx.settings.reports
        day = local.date()
        if not self._working(day) and not force:
            return None
        due = [t for t in r.reminder_times if local.time() >= t]
        if not force:
            if not due or not self.ctx.once(f"reports_remind:{day.isoformat()}:{due[-1]:%H%M}"):
                return None
        reminded = 0
        employees = {e.employee_id: e for e in self.s.employees.list()}
        for rep in self.s.reports.list(lambda x: x.report_date == day and x.status is ReportStatus.REQUESTED):
            emp = employees.get(rep.employee_id)
            if emp is None or not emp.active:
                continue
            self._reach(emp, MessagePurpose.REPORT_REMINDER, f"Reminder: daily report for {day:%d %b}",
                        f"Hi {emp.name}, a reminder to send today's work report ({day:%d %b}). "
                        f"A few lines on what you did, what's next and any blockers is enough.", rep)
            self.ctx.mutate(self.s.reports, rep.report_id, lambda x: replace(
                x, reminders_sent=x.reminders_sent + 1, last_reminder_at=now))
            reminded += 1
        return {"date": day.isoformat(), "reminded": reminded}

    def escalate(self, *, force: bool = False, day: date | None = None) -> dict[str, Any] | None:
        """Next working morning: whatever is still missing goes to team leads and the director."""
        now = self.ctx.now()
        local, r = self.ctx.local(now), self.ctx.settings.reports
        if day is None:
            if not force and (not self._working(local.date()) or local.time() < r.escalate_time):
                return None
            day = previous_working_day(local.date(), r.working_days, r.holidays)
            if day is None:
                return None
        if not force and not self.ctx.once(f"reports_escalate:{day.isoformat()}"):
            return None
        employees = {e.employee_id: e for e in self.s.employees.list()}
        reports = self.s.reports.list(lambda x: x.report_date == day)
        missing: list[Employee] = []
        for rep in reports:
            if rep.status is ReportStatus.REQUESTED:
                self.ctx.mutate(self.s.reports, rep.report_id, lambda x: replace(
                    x, status=ReportStatus.MISSING, escalated_at=now))
                if rep.employee_id in employees:
                    missing.append(employees[rep.employee_id])
        submitted = [x for x in reports if x.status in (ReportStatus.SUBMITTED, ReportStatus.LATE)]
        late = [x for x in reports if x.status is ReportStatus.LATE]
        blockers = [(employees[x.employee_id].name, b) for x in submitted if x.employee_id in employees
                    for b in x.blockers]
        by_team: dict[str, list[Employee]] = defaultdict(list)
        for e in missing:
            by_team[e.team].append(e)
        if r.escalate_to_team_lead_first:
            for team, people in by_team.items():
                for lead in [e for e in employees.values() if e.team == team and e.is_team_lead and e.active]:
                    names = [p.name for p in people if p.employee_id != lead.employee_id]
                    if names:
                        self.ctx.notify(Person(lead.name, lead.phone, lead.email), MessagePurpose.REPORT_ESCALATION,
                                        f"{team}: daily reports missing for {day:%d %b}",
                                        f"Hi {lead.name}, these {team} members did not send their report for "
                                        f"{day:%d %b}:\n{bullet(names)}",
                                        {"lead_name": lead.name, "team": team, "date": f"{day:%d %b}",
                                         "names": ", ".join(names)}, agent=AGENT_REPORTS)
        body = (f"Daily reports for {day:%d %b %Y}\n"
                f"Received: {len(submitted)} (late: {len(late)}) | Missing: {len(missing)} | "
                f"Excused: {sum(1 for x in reports if x.status is ReportStatus.EXCUSED)}\n\n"
                f"Missing reports:\n" + bullet([f"{e.name} ({e.team})" for e in missing])
                + "\n\nBlockers raised:\n" + bullet([f"{n}: {b}" for n, b in blockers]))
        if reports:
            self.ctx.notify(self.ctx.settings.director, MessagePurpose.REPORT_ESCALATION,
                            f"Daily reports - {day:%d %b %Y}: {len(missing)} missing", body,
                            {"date": f"{day:%d %b %Y}", "received": len(submitted), "missing": len(missing),
                             "names": ", ".join(e.name for e in missing) or "none"}, agent=AGENT_REPORTS)
        if missing:
            self.ctx.alert(severity="WARNING", category="daily_reports",
                           title=f"{len(missing)} daily report(s) missing for {day:%d %b}", description=body,
                           agent=AGENT_REPORTS, related_type="report_day", related_id=day.isoformat(),
                           dedupe_key=f"reports_missing:{day.isoformat()}")
        self.ctx.record(EventType.REPORT_ESCALATED, object_type="report_day", object_id=day.isoformat(),
                        agent=AGENT_REPORTS, payload={"missing": len(missing), "received": len(submitted)})
        return {"date": day.isoformat(), "missing": [e.name for e in missing], "received": len(submitted)}

    def _reach(self, emp: Employee, purpose: MessagePurpose, subject: str, body: str, rep: DailyReport) -> None:
        values = {"employee_name": emp.name, "report_date": f"{rep.report_date:%d %b}",
                  "deadline": f"{self.ctx.settings.reports.deadline:%I:%M %p}", "team": emp.team}
        channels = self.ctx.settings.reports.channels
        related = ("report", rep.report_id)
        if "WHATSAPP" in channels and self.ctx.settings.whatsapp_enabled:
            self.ctx.send_whatsapp(emp.phone, purpose, values, body, agent=AGENT_REPORTS, related=related)
        if "EMAIL" in channels or not self.ctx.settings.whatsapp_enabled:
            self.ctx.send_email(emp.email, purpose, subject, body + "\n\nJust reply to this email with your report.",
                                agent=AGENT_REPORTS, related=related)

    # ------------------------------------------------------------------ incoming reports
    def submit(self, employee: Employee, text: str, channel: str, *, report_date: date | None = None,
               actor: str | None = None) -> tuple[DailyReport | None, bool]:
        """Record a report message. Returns (report, accepted); accepted is False when the message is
        not a work report (for example just "ok")."""
        now = self.ctx.now()
        local = self.ctx.local(now)
        parsed = parse_report(self.ctx.model, text, employee.name, employee.team)
        if not parsed.is_report:
            return None, False
        rep = None
        if report_date is not None:
            rep = self._report_for(employee.employee_id, report_date)
        else:
            # the newest open request (today, or yesterday's if it is still being chased), else today's
            open_ = sorted(self.s.reports.list(lambda r: r.employee_id == employee.employee_id and r.status in OPEN
                                               and r.report_date >= local.date() - timedelta(days=3)),
                           key=lambda r: r.report_date, reverse=True)
            rep = open_[0] if open_ else self._report_for(employee.employee_id, local.date())
        day = rep.report_date if rep else (report_date or local.date())
        if rep is None:
            rep = DailyReport(new_id("report"), self.ctx.organization_id, employee.employee_id, day,
                              ReportStatus.REQUESTED, now)
            self.s.reports.add(rep)
        deadline = self.ctx.at(day, self.ctx.settings.reports.deadline)
        status = ReportStatus.LATE if now > deadline else ReportStatus.SUBMITTED
        prev = rep.status

        def change(r: DailyReport) -> DailyReport:
            merged = r.submitted_at is not None
            return replace(
                r, status=r.status if merged and r.status in (ReportStatus.SUBMITTED, ReportStatus.LATE) else status,
                submitted_at=r.submitted_at or now, channel=channel,
                raw_text=((r.raw_text + "\n\n") if merged and r.raw_text else "") + text[:5000],
                done=(r.done + parsed.done) if merged else parsed.done,
                planned=(r.planned + parsed.planned) if merged else parsed.planned,
                blockers=(r.blockers + parsed.blockers) if merged else parsed.blockers,
                summary=parsed.summary or r.summary, parsed_by=parsed.by)
        rep = self.ctx.mutate(self.s.reports, rep.report_id, change)
        self.ctx.record(EventType.REPORT_SUBMITTED, object_type="report", object_id=rep.report_id,
                        agent=None if actor else AGENT_REPORTS, actor=actor,
                        payload={"employee_id": employee.employee_id, "channel": channel, "by": parsed.by,
                                 "blockers": len(parsed.blockers)}, previous_state=prev, new_state=rep.status)
        if parsed.blockers:
            self.ctx.alert(severity="WATCH", category="blocker", title=f"Blocker from {employee.name} ({employee.team})",
                           description="\n".join(parsed.blockers), agent=AGENT_REPORTS, related_type="report",
                           related_id=rep.report_id, dedupe_key=f"blocker:{rep.report_id}")
        return rep, True

    def excuse(self, report_id: str, actor: str) -> DailyReport:
        prev = self.s.reports.get(report_id).status
        rep = self.ctx.mutate(self.s.reports, report_id, lambda r: replace(r, status=ReportStatus.EXCUSED))
        self.ctx.record(EventType.REPORT_SUBMITTED, object_type="report", object_id=report_id, actor=actor,
                        payload={"excused": True}, previous_state=prev, new_state=rep.status)
        return rep

    # ------------------------------------------------------------------ views
    def day_view(self, day: date) -> dict[str, Any]:
        employees = {e.employee_id: e for e in self.s.employees.list()}
        reports = {r.employee_id: r for r in self.s.reports.list(lambda r: r.report_date == day)}
        rows = []
        for e in sorted(employees.values(), key=lambda e: (e.team, e.name)):
            if not e.active and e.employee_id not in reports:
                continue
            rows.append({"employee": e, "report": reports.get(e.employee_id)})
        counts: dict[str, int] = defaultdict(int)
        for r in reports.values():
            counts[r.status.value] += 1
        return {"date": day.isoformat(), "rows": rows, "counts": dict(counts), "working_day": self._working(day)}


def inbound_record(ctx: Context, channel: Channel, sender: str, text: str, *, subject: str | None = None,
                   provider_id: str | None = None) -> InboundMessage:
    msg = InboundMessage(new_id("in"), ctx.organization_id, channel, sender, text[:10000], ctx.now(),
                         provider_message_id=provider_id, subject=subject)
    ctx.store.inbox.add(msg)
    return msg


__all__ = ["ReportsService", "inbound_record"]
