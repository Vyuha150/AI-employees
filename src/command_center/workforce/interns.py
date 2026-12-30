"""Intern progress: tasks with due dates, and an AI review of how each intern is doing.

Deadlines come from two places:
  - tasks assigned by the founder or a team lead, each with a due date;
  - the intern's own plans: what they wrote under "Next" in a daily report is checked against what they
    report as done in the following reports.

The review measures, over a period (default the last 14 days):
  - tasks: done on time, done late, overdue and still open;
  - daily reports: on time, late, missing;
  - follow-through: share of planned items that later show up as done;
  - blockers raised.
The score (0-100) is computed from these numbers, so it is the same with or without Gemini. Gemini
(when configured) adds the written assessment: strengths, concerns and a recommendation for the director.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, Mapping
from urllib.parse import urlsplit

from ..audit import EventType
from ..common import new_id
from ..errors import NotFoundError, PermissionDeniedError, ValidationFailedError
from .ai import ask_json
from .base import AGENT_INTERNS, Context
from .models import DailyReport, Employee, InternReview, InternTask, MessagePurpose, ReportStatus, TaskStatus

log = logging.getLogger("command_center.workforce.interns")

OPEN_TASK = (TaskStatus.TODO, TaskStatus.IN_PROGRESS)
WEIGHTS = {"tasks": 0.40, "reports": 0.35, "follow_through": 0.25}
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset("a an the and or to of for on in with at by from is was are be will do did done today tomorrow "
                  "work worked working task tasks on it this that my our".split())

_str = {"type": "string"}
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"summary": _str, "strengths": {"type": "array", "items": _str},
                   "concerns": {"type": "array", "items": _str}, "recommendation": _str},
    "required": ["summary", "strengths", "concerns", "recommendation"],
}
REVIEW_SYSTEM = """You help a busy director judge an intern's work and progress quickly and fairly.
You get measured facts (tasks, deadlines, daily reports) and the intern's recent report summaries.
- summary: two or three sentences: how the intern is doing and the trend.
- strengths: up to 4 short points, backed by the facts.
- concerns: up to 4 short points (missed deadlines, missing reports, repeated blockers, plans that keep slipping).
- recommendation: one or two sentences the director can act on (for example: keep as is, give more ownership,
  check in about the blocker, set clearer deadlines, warning).
Be specific and fair; never invent facts beyond what is given. A name does not tell you whether someone is a man or
a woman: use their name or "they", never "he" or "she"."""


def person_name(actor: str) -> str:
    """"Kiran (department_head) via <account id>" as people should read it: "Kiran"."""
    return re.sub(r"(\s*\([a-z_]+\))?(\s+via\s+\S+)?$", "", actor.strip()) or actor


def clean_link(raw: Any) -> str | None:
    """A web address an intern gives as proof of work. Anything but a plain http(s) link is refused, because
    managers click it."""
    link = str(raw or "").strip()
    if not link:
        return None
    try:
        parts = urlsplit(link)
        ok = parts.scheme in ("http", "https") and "." in (parts.hostname or "") and "@" not in parts.netloc
    except ValueError:
        ok = False
    if not ok or len(link) > 500 or any(ch.isspace() or ord(ch) < 32 for ch in link):
        raise ValidationFailedError("the link must be a full web address starting with https://", ["link: invalid"])
    return link


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 2}


def similar(a: str, b: str) -> bool:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / min(len(wa), len(wb)) >= 0.5


def label(score: int) -> str:
    return "On track" if score >= 75 else "Needs attention" if score >= 50 else "At risk"


class InternService:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.s = ctx.store

    # ------------------------------------------------------------------ who is asking
    def employee_by_email(self, email: str | None) -> Employee | None:
        email = (email or "").strip().lower()
        if not email:
            return None
        found = self.s.employees.list(lambda e: (e.email or "").lower() == email)
        return found[0] if found else None

    def visible_employees(self, viewer: Mapping[str, Any]) -> list[Employee]:
        """Founder and executives see everyone; a team lead sees their own team; anyone else nobody."""
        role = viewer.get("role")
        everyone = self.s.employees.list()
        if role in ("founder", "executive", None):
            return everyone
        if role == "department_head":
            me = self.employee_by_email(viewer.get("email"))
            if me is None or not me.is_team_lead:
                return []
            return [e for e in everyone if e.team == me.team]
        return []

    def check_can_see(self, viewer: Mapping[str, Any], employee_id: str) -> Employee:
        for e in self.visible_employees(viewer):
            if e.employee_id == employee_id:
                return e
        raise PermissionDeniedError("this intern is not in your team")

    def managed(self, viewer: Mapping[str, Any]) -> list[Employee]:
        """The people whose work and leave this person decides on: everyone they see except themselves."""
        me = str(viewer.get("email") or "").lower()
        return [e for e in self.visible_employees(viewer) if not (me and (e.email or "").lower() == me)]

    def check_manages(self, viewer: Mapping[str, Any], employee_id: str) -> Employee:
        for e in self.managed(viewer):
            if e.employee_id == employee_id:
                return e
        raise PermissionDeniedError("someone else has to decide this: it is your own, or not in your team")

    # ------------------------------------------------------------------ tasks
    def assign(self, *, employee_id: str, title: str, due_date: date, actor: str,
               description: str | None = None) -> InternTask:
        emp = self.s.employees.find(employee_id)
        if emp is None:
            raise NotFoundError(f"employee {employee_id!r} not found")
        if not title.strip():
            raise ValidationFailedError("task title is required", ["title: required"])
        now = self.ctx.now()
        task = InternTask(new_id("task"), self.ctx.organization_id, employee_id, title.strip()[:300], due_date,
                          TaskStatus.TODO, actor, now, now, description=(description or "").strip()[:3000] or None)
        self.s.tasks.add(task)
        self.ctx.record(EventType.INTERN_TASK_ASSIGNED, object_type="intern_task", object_id=task.task_id, actor=actor,
                        payload={"employee_id": employee_id, "title": task.title, "due_date": due_date.isoformat()})
        return task

    def tell_about_task(self, task: InternTask, assigned_by: str | None = None) -> None:
        """Email the intern about a new task. Replies are read as daily reports, so it asks them not to reply."""
        emp = self.s.employees.find(task.employee_id)
        if emp is None or not emp.active or not emp.email:
            return
        lines = [f"Hello {emp.name},", "", "You have a new task" + (f" from {assigned_by}" if assigned_by else "") + ":", "",
                 task.title, f"Due: {task.due_date:%A, %d %B %Y}"]
        if task.description:
            lines += ["", task.description]
        lines += ["", "Open My Work on the website to see it, and change its status there as you go.",
                  "Please do not reply to this email: replies are filed as daily reports."]
        self.ctx.send_email(emp.email, MessagePurpose.TASK_ASSIGNED, f"New task: {' '.join(task.title.split())}",
                            "\n".join(lines), agent="operations", related=("intern_task", task.task_id))

    def update_task(self, task_id: str, changes: Mapping[str, Any], actor: str, *,
                    own_employee_id: str | None = None) -> InternTask:
        """Managers may change anything; an intern (own_employee_id set) only status and note on their own task."""
        task = self.s.tasks.get(task_id)
        if own_employee_id is not None:
            if task.employee_id != own_employee_id:
                raise PermissionDeniedError("this task is not assigned to you")
            changes = {k: v for k, v in changes.items() if k in ("status", "note", "link")}
        fields: dict[str, Any] = {}
        if "status" in changes:
            try:
                fields["status"] = TaskStatus(str(changes["status"]).upper())
            except ValueError:
                raise ValidationFailedError("invalid status", ["status: TODO, IN_PROGRESS, DONE or CANCELLED"]) from None
        if "note" in changes:
            fields["note"] = (str(changes["note"] or "").strip()[:1000]) or None
        if "link" in changes:
            fields["link"] = clean_link(changes["link"])
        if "title" in changes and str(changes["title"]).strip():
            fields["title"] = str(changes["title"]).strip()[:300]
        if "description" in changes:
            fields["description"] = (str(changes["description"] or "").strip()[:3000]) or None
        if changes.get("due_date"):
            fields["due_date"] = date.fromisoformat(str(changes["due_date"]))
        now = self.ctx.now()

        def change(t: InternTask) -> InternTask:
            new = replace(t, **fields, updated_at=now)
            if new.status is TaskStatus.DONE and t.status is not TaskStatus.DONE:
                # A manager who marks it done has seen the work; an intern's finished task waits to be checked.
                by_intern = own_employee_id is not None
                new = replace(new, completed_at=now, sent_back=False, checked_at=None if by_intern else now,
                              checked_by=None if by_intern else person_name(actor))
            elif new.status is not TaskStatus.DONE:
                new = replace(new, completed_at=None, checked_at=None, checked_by=None)
                if own_employee_id is None and t.status is TaskStatus.DONE and new.status in OPEN_TASK:
                    new = replace(new, sent_back=True, seen_at=None)          # the intern is told it came back
            return new
        updated = self.ctx.mutate(self.s.tasks, task_id, change)
        self.ctx.record(EventType.INTERN_TASK_UPDATED, object_type="intern_task", object_id=task_id, actor=actor,
                        payload={k: str(v) for k, v in fields.items()}, previous_state=task.status,
                        new_state=updated.status)
        return updated

    def mark_seen(self, employee_id: str, task_ids: list[str]) -> int:
        """The intern has had these tasks on screen, so they are no longer new."""
        mine = self.s.tasks.list(lambda t: t.employee_id == employee_id and t.seen_at is None and t.task_id in set(task_ids))
        for t in mine:
            self.ctx.mutate(self.s.tasks, t.task_id, lambda x: replace(x, seen_at=self.ctx.now()))
        return len(mine)

    def check_task(self, task_id: str, viewer: Mapping[str, Any], actor: str) -> InternTask:
        """A manager has looked at the finished work."""
        self.check_manages(viewer, self.s.tasks.get(task_id).employee_id)

        def change(t: InternTask) -> InternTask | None:
            if t.status is not TaskStatus.DONE:
                raise ValidationFailedError("this task is not finished", ["status: not DONE"])
            return replace(t, checked_at=self.ctx.now(), checked_by=person_name(actor)) if t.to_check else None
        task = self.ctx.mutate(self.s.tasks, task_id, change)
        self.ctx.record(EventType.INTERN_TASK_UPDATED, object_type="intern_task", object_id=task_id, actor=actor,
                        payload={"checked": True})
        return task

    def tasks_for(self, employee_id: str) -> list[InternTask]:
        return sorted(self.s.tasks.list(lambda t: t.employee_id == employee_id),
                      key=lambda t: (t.status not in OPEN_TASK, t.due_date))

    # ------------------------------------------------------------------ measurement
    def metrics(self, employee_id: str, start: date, end: date, *, all_tasks: list[InternTask] | None = None,
                all_reports: list[DailyReport] | None = None) -> dict[str, Any]:
        """all_tasks / all_reports: this person's records when the caller already loaded them (team view)."""
        today = self.ctx.today()
        if all_tasks is None:
            all_tasks = self.s.tasks.list(lambda t: t.employee_id == employee_id)
        tasks = [t for t in all_tasks
                 if t.status is not TaskStatus.CANCELLED and (start <= t.due_date <= end
                 or (t.status in OPEN_TASK and (t.due_date < start or t.due_date > end)))]
        done_on_time = done_late = overdue = open_ = 0
        overdue_titles = []
        for t in tasks:
            if t.status is TaskStatus.DONE:
                finished = self.ctx.today(t.completed_at) if t.completed_at else t.due_date
                if finished <= t.due_date:
                    done_on_time += 1
                else:
                    done_late += 1
            elif t.due_date < today:
                overdue += 1
                overdue_titles.append(f"{t.title} (due {t.due_date:%d %b})")
            else:
                open_ += 1
        due = done_on_time + done_late + overdue
        task_rate = (done_on_time + 0.5 * done_late) / due if due else None

        if all_reports is None:
            all_reports = self.s.reports.list(lambda r: r.employee_id == employee_id and start <= r.report_date <= end)
        reports = sorted((r for r in all_reports if start <= r.report_date <= end), key=lambda r: r.report_date)
        counted = [r for r in reports if r.status is not ReportStatus.EXCUSED
                   and not (r.status is ReportStatus.REQUESTED and r.report_date >= today)]
        on_time = sum(1 for r in counted if r.status is ReportStatus.SUBMITTED)
        late = sum(1 for r in counted if r.status is ReportStatus.LATE)
        missing = sum(1 for r in counted if r.status in (ReportStatus.MISSING, ReportStatus.REQUESTED))
        report_rate = (on_time + 0.5 * late) / len(counted) if counted else None

        followed, planned_total, slipped = self._follow_through(reports)
        follow_rate = followed / planned_total if planned_total else None
        blockers = [b for r in reports for b in r.blockers]

        parts = {"tasks": task_rate, "reports": report_rate, "follow_through": follow_rate}
        used = {k: v for k, v in parts.items() if v is not None}
        score = round(sum(WEIGHTS[k] * v for k, v in used.items()) / sum(WEIGHTS[k] for k in used) * 100) \
            if used else 0
        return {
            "period": {"start": start.isoformat(), "end": end.isoformat()},
            "score": score, "label": label(score) if used else "No data yet",
            "tasks": {"due": due, "done_on_time": done_on_time, "done_late": done_late, "overdue": overdue,
                      "open_not_due": open_, "overdue_titles": overdue_titles[:10],
                      "rate": None if task_rate is None else round(task_rate * 100)},
            "reports": {"expected": len(counted), "on_time": on_time, "late": late, "missing": missing,
                        "rate": None if report_rate is None else round(report_rate * 100)},
            "follow_through": {"planned": planned_total, "done_later": followed, "slipped": slipped[:10],
                               "rate": None if follow_rate is None else round(follow_rate * 100)},
            "blockers": {"count": len(blockers), "recent": blockers[-5:]},
        }

    @staticmethod
    def _follow_through(reports: list[DailyReport]) -> tuple[int, int, list[str]]:
        """Planned items checked against the 'done' items of the next three reports that came in."""
        submitted = [r for r in reports if r.submitted_at is not None]
        followed = total = 0
        slipped: list[str] = []
        for i, r in enumerate(submitted):
            later = submitted[i + 1:i + 4]
            if not later:
                continue                       # too recent to judge
            for item in r.planned:
                total += 1
                if any(similar(item, d) for x in later for d in x.done):
                    followed += 1
                else:
                    slipped.append(f"{item} (planned {r.report_date:%d %b})")
        return followed, total, slipped

    # ------------------------------------------------------------------ views
    def team_overview(self, viewer: Mapping[str, Any], days: int = 14, team: str | None = None,
                      include_left: bool = False) -> dict[str, Any]:
        end = self.ctx.today()
        start = end - timedelta(days=days - 1)
        rows = []
        people = [e for e in sorted(self.visible_employees(viewer), key=lambda e: (e.team, e.name))
                  if (e.active or include_left) and not (team and e.team != team)]
        ids = {e.employee_id for e in people}
        # one read per table for the whole team instead of three per person
        tasks: dict[str, list[InternTask]] = {}
        for t in self.s.tasks.list(lambda t: t.employee_id in ids):
            tasks.setdefault(t.employee_id, []).append(t)
        reports: dict[str, list[DailyReport]] = {}
        for r in self.s.reports.list(lambda r: r.employee_id in ids and start <= r.report_date <= end):
            reports.setdefault(r.employee_id, []).append(r)
        latest: dict[str, InternReview] = {}
        for rv in self.s.reviews.list(lambda r: r.employee_id in ids):
            if rv.employee_id not in latest or rv.created_at >= latest[rv.employee_id].created_at:
                latest[rv.employee_id] = rv
        for e in people:
            m = self.metrics(e.employee_id, start, end, all_tasks=tasks.get(e.employee_id, []),
                             all_reports=reports.get(e.employee_id, []))
            last = latest.get(e.employee_id)
            rows.append({"employee": e, "metrics": m, "latest_review": last})
        return {"period": {"start": start.isoformat(), "end": end.isoformat(), "days": days}, "rows": rows}

    def latest_review(self, employee_id: str) -> InternReview | None:
        found = sorted(self.s.reviews.list(lambda r: r.employee_id == employee_id), key=lambda r: r.created_at)
        return found[-1] if found else None

    def detail(self, employee_id: str, days: int = 14) -> dict[str, Any]:
        e = self.s.employees.get(employee_id)
        end = self.ctx.today()
        start = end - timedelta(days=days - 1)
        reports = sorted(self.s.reports.list(lambda r: r.employee_id == employee_id and start <= r.report_date <= end),
                         key=lambda r: r.report_date, reverse=True)
        reviews = sorted(self.s.reviews.list(lambda r: r.employee_id == employee_id), key=lambda r: r.created_at,
                         reverse=True)
        return {"employee": e, "metrics": self.metrics(employee_id, start, end), "tasks": self.tasks_for(employee_id),
                "reports": reports, "reviews": reviews[:10]}

    # ------------------------------------------------------------------ AI review
    def review(self, employee_id: str, actor: str, days: int = 14) -> InternReview:
        e = self.s.employees.get(employee_id)
        end = self.ctx.today()
        start = end - timedelta(days=days - 1)
        m = self.metrics(employee_id, start, end)
        recent = sorted(self.s.reports.list(lambda r: r.employee_id == employee_id and start <= r.report_date <= end
                                            and r.summary), key=lambda r: r.report_date)[-10:]
        tasks = [t for t in self.tasks_for(employee_id) if t.status is not TaskStatus.CANCELLED][:20]
        data = None
        # Someone is waiting on the page for this short write-up: the fast model answers in seconds, the
        # deep one is only the backup (it can take minutes when it is busy).
        handle, backup = (self.ctx.model, self.ctx.deep_model) if self.ctx.model else (self.ctx.deep_model, None)
        if handle is not None:
            facts = {"intern": e.name, "team": e.team, "role": e.role, "metrics": m,
                     "tasks": [{"title": t.title, "due": t.due_date.isoformat(), "status": t.status.value,
                                "completed": t.completed_at.date().isoformat() if t.completed_at else None}
                               for t in tasks],
                     "recent_reports": [f"{r.report_date:%d %b}: {r.summary}" for r in recent]}
            import json
            data = ask_json(handle, REVIEW_SYSTEM, json.dumps(facts, default=str), REVIEW_SCHEMA, backup)
        if data is not None:
            texts = lambda k: tuple(str(x).strip()[:300] for x in (data.get(k) or []) if str(x).strip())[:4]
            strengths, concerns = texts("strengths"), texts("concerns")
            summary, rec, by = str(data.get("summary") or "")[:800], str(data.get("recommendation") or "")[:500], "gemini"
        else:
            strengths, concerns, summary, rec = self._rules_text(e, m)
            by = "rules"
        review = InternReview(new_id("review"), self.ctx.organization_id, employee_id, start, end, self.ctx.now(), actor,
                              m["score"], metrics=m, strengths=strengths, concerns=concerns, recommendation=rec,
                              summary=summary, by=by)
        self.s.reviews.add(review)
        self.ctx.record(EventType.INTERN_REVIEWED, object_type="employee", object_id=employee_id, actor=actor,
                        agent=AGENT_INTERNS, payload={"score": m["score"], "by": by})
        return review

    @staticmethod
    def _rules_text(e: Employee, m: Mapping[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...], str, str]:
        t, r, f, b = m["tasks"], m["reports"], m["follow_through"], m["blockers"]
        strengths, concerns = [], []
        if t["due"] and t["done_on_time"] == t["due"]:
            strengths.append(f"Finished all {t['due']} tasks on time.")
        elif t["done_on_time"]:
            strengths.append(f"Finished {t['done_on_time']} of {t['due']} tasks on time.")
        if r["expected"] and r["on_time"] == r["expected"]:
            strengths.append("Sent every daily report on time.")
        if f["planned"] and f["rate"] is not None and f["rate"] >= 70:
            strengths.append(f"Follows through on plans ({f['rate']}% of planned work got done).")
        if t["overdue"]:
            concerns.append(f"{t['overdue']} overdue task(s): " + "; ".join(t["overdue_titles"][:3]) + ".")
        if t["done_late"]:
            concerns.append(f"{t['done_late']} task(s) finished after the due date.")
        if r["missing"]:
            concerns.append(f"{r['missing']} daily report(s) missing.")
        if r["late"]:
            concerns.append(f"{r['late']} daily report(s) sent late.")
        if f["planned"] and f["rate"] is not None and f["rate"] < 50:
            concerns.append(f"Plans often slip: only {f['rate']}% of planned work was reported done.")
        if b["count"] >= 2:
            concerns.append(f"Raised {b['count']} blockers; check whether they were resolved.")
        score = m["score"]
        summary = f"{e.name} ({e.team}) scores {score}/100: {m['label'].lower()}."
        if score >= 75:
            rec = "Keep going as is; consider giving more ownership."
        elif score >= 50:
            rec = "Check in this week about the points above and agree clear deadlines."
        else:
            rec = "Needs a direct conversation: missed deadlines and reports are affecting the work."
        return tuple(strengths[:4]), tuple(concerns[:4]), summary, rec


__all__ = ["InternService", "label", "similar"]
