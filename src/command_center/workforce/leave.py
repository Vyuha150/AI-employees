"""Leave: an intern asks from My Work, their team lead (or an executive or the founder) decides.

Approved days are not asked for a daily report, and a report already waiting or missing on those days
becomes excused, so leave never lowers the progress score.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Mapping

from ..audit import EventType
from ..common import new_id
from ..errors import PermissionDeniedError, ValidationFailedError
from .base import Context
from .interns import InternService, person_name
from .models import Employee, LeaveRequest, LeaveStatus, ReportStatus
from .reports import ReportsService

MAX_DAYS = 60
LATE_DAYS = 7                      # sick leave can be asked for up to a week afterwards
OPEN = (LeaveStatus.PENDING, LeaveStatus.APPROVED)


class LeaveService:
    def __init__(self, ctx: Context, interns: InternService, reports: ReportsService):
        self.ctx, self.s, self.interns, self.reports = ctx, ctx.store, interns, reports

    def for_employee(self, employee_id: str) -> list[LeaveRequest]:
        return sorted(self.s.leaves.list(lambda r: r.employee_id == employee_id), key=lambda r: r.start_date, reverse=True)

    def request(self, emp: Employee, *, start: date, end: date, reason: str, actor: str) -> LeaveRequest:
        reason = " ".join(reason.split())[:500]
        today = self.ctx.today()
        if end < start:
            raise ValidationFailedError("the last day is before the first day", ["end_date: before start_date"])
        if start < today - timedelta(days=LATE_DAYS):
            raise ValidationFailedError(f"leave can be asked for up to {LATE_DAYS} days back; ask your team lead",
                                        ["start_date: too far back"])
        if (end - start).days >= MAX_DAYS:
            raise ValidationFailedError(f"one request can cover up to {MAX_DAYS} days", ["end_date: too long"])
        if len(reason) < 3:
            raise ValidationFailedError("say why you need the leave", ["reason: required"])
        if any(r.status in OPEN and r.start_date <= end and r.end_date >= start for r in self.for_employee(emp.employee_id)):
            raise ValidationFailedError("you already asked for leave on some of these days", ["start_date: overlaps"])
        now = self.ctx.now()
        req = LeaveRequest(new_id("leave"), self.ctx.organization_id, emp.employee_id, start, end, reason,
                           LeaveStatus.PENDING, now, now)
        self.s.leaves.add(req)
        self.ctx.record(EventType.LEAVE_REQUESTED, object_type="leave_request", object_id=req.request_id, actor=actor,
                        payload={"employee_id": emp.employee_id, "start": start.isoformat(), "end": end.isoformat()})
        return req

    def _changeable(self, r: LeaveRequest) -> None:
        """A decision stands once the leave has begun; before that it can still be changed."""
        if r.status is LeaveStatus.CANCELLED:
            raise ValidationFailedError("this request was cancelled", ["status: cancelled"])
        if r.status is not LeaveStatus.PENDING and r.start_date <= self.ctx.today():
            raise ValidationFailedError("this leave was already decided and has started", ["status: already decided"])

    def cancel(self, request_id: str, emp: Employee, actor: str) -> LeaveRequest:
        if self.s.leaves.get(request_id).employee_id != emp.employee_id:
            raise PermissionDeniedError("this request is not yours")
        return self._set(request_id, LeaveStatus.CANCELLED, actor)

    def decide(self, request_id: str, viewer: Mapping[str, Any], *, approve: bool, actor: str,
               note: str | None = None) -> LeaveRequest:
        emp = self.interns.check_manages(viewer, self.s.leaves.get(request_id).employee_id)
        req = self._set(request_id, LeaveStatus.APPROVED if approve else LeaveStatus.REJECTED, actor,
                        decided_by=person_name(actor), decided_at=self.ctx.now(), decision_note=" ".join((note or "").split())[:300] or None)
        if approve:
            for rep in self.s.reports.list(lambda x: x.employee_id == emp.employee_id
                                           and req.start_date <= x.report_date <= req.end_date
                                           and x.status in (ReportStatus.REQUESTED, ReportStatus.MISSING)):
                self.reports.excuse(rep.report_id, actor)
        return req

    def _set(self, request_id: str, status: LeaveStatus, actor: str, **fields: Any) -> LeaveRequest:
        before: list[LeaveStatus] = []

        def change(r: LeaveRequest) -> LeaveRequest:
            self._changeable(r)
            before[:] = [r.status]
            return replace(r, status=status, updated_at=self.ctx.now(), **fields)
        req = self.ctx.mutate(self.s.leaves, request_id, change)
        self.ctx.record(EventType.LEAVE_DECIDED, object_type="leave_request", object_id=request_id, actor=actor,
                        payload={"employee_id": req.employee_id}, previous_state=before[0], new_state=req.status)
        return req

    def waiting(self, viewer: Mapping[str, Any]) -> dict[str, Any]:
        """What this manager still has to look at: leave to decide and finished tasks to check, plus who is away."""
        people = {e.employee_id: e for e in self.interns.managed(viewer) if e.active}
        who = lambda i: {"employee_name": people[i].name, "team": people[i].team}
        today = self.ctx.today()
        leaves = sorted(self.s.leaves.list(lambda r: r.employee_id in people and r.status in OPEN), key=lambda r: r.start_date)
        finished = sorted(self.s.tasks.list(lambda t: t.employee_id in people and t.to_check),
                          key=lambda t: t.completed_at or t.updated_at, reverse=True)
        return {"leave": [{**who(r.employee_id), "request": r} for r in leaves if r.status is LeaveStatus.PENDING],
                "finished": [{**who(t.employee_id), "task": t} for t in finished],
                "away": [{**who(r.employee_id), "request": r} for r in leaves
                         if r.status is LeaveStatus.APPROVED and r.end_date >= today]}
