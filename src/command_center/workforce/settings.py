"""Workforce settings (workforce.yaml): schedules, limits, people and WhatsApp templates.

Read from `$CC_CONFIG_DIR/workforce.yaml` when it exists, otherwise from the packaged defaults.
Validation fails closed: a malformed time, day or limit raises ConfigurationError with every problem.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, time
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from ..errors import ConfigurationError
from ..resources import read_text, resource

LETTERHEAD_KEYS = ("legal_name", "tagline", "address", "phone", "email", "website", "registration", "gst",
                   "signatory_name", "signatory_title", "brand_color", "logo_file")
DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


@dataclass(frozen=True)
class Person:
    name: str
    phone: str | None = None
    email: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.name and self.name != "PLACEHOLDER" and (self.phone or self.email))


@dataclass(frozen=True)
class Template:
    name: str
    language: str
    params: tuple[str, ...]


@dataclass(frozen=True)
class OutreachSettings:
    assistant_name: str
    pitch: str
    call_start: time
    call_end: time
    call_days: frozenset[int]
    max_attempts: int
    retry_after_hours: float
    max_concurrent_calls: int
    daily_call_limit: int
    max_call_seconds: int
    stale_call_minutes: int
    summary_time: time
    followup_for: frozenset[str]


@dataclass(frozen=True)
class ReportSettings:
    teams: tuple[str, ...]
    working_days: frozenset[int]
    request_time: time
    deadline: time
    reminder_times: tuple[time, ...]
    escalate_time: time
    escalate_to_team_lead_first: bool
    channels: tuple[str, ...]
    holidays: frozenset[date]


@dataclass(frozen=True)
class WorkforceSettings:
    organization_name: str
    timezone: str
    language: str
    director: Person
    telecaller: Person
    outreach: OutreachSettings
    reports: ReportSettings
    templates: Mapping[str, Template] = field(default_factory=dict)
    whatsapp_enabled: bool = False          # off: nothing is sent or received on WhatsApp
    letterhead: Mapping[str, str] = field(default_factory=dict)   # printed documents, until edited in the app
    placeholders: tuple[str, ...] = ()
    source: str = "packaged defaults"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def _time(v: Any, where: str, errors: list[str]) -> time:
    try:
        h, m = str(v).split(":")
        return time(int(h), int(m))
    except (ValueError, TypeError):
        errors.append(f"{where}: expected HH:MM, got {v!r}")
        return time(0, 0)


def _days(v: Any, where: str, errors: list[str]) -> frozenset[int]:
    out = set()
    for d in v or ():
        if str(d).upper() not in DAYS:
            errors.append(f"{where}: unknown day {d!r} (use {', '.join(DAYS)})")
        else:
            out.add(DAYS.index(str(d).upper()))
    if not out:
        errors.append(f"{where}: at least one day is required")
    return frozenset(out)


def _int(raw: Mapping[str, Any], key: str, where: str, errors: list[str], minimum: int = 1) -> int:
    try:
        v = int(raw[key])
    except (KeyError, TypeError, ValueError):
        errors.append(f"{where}.{key}: integer required")
        return minimum
    if v < minimum:
        errors.append(f"{where}.{key}: must be >= {minimum}")
    return v


def _person(raw: Any) -> Person:
    raw = raw or {}
    return Person(str(raw.get("name") or ""), raw.get("phone") or None, raw.get("email") or None)


def parse_settings(raw: Mapping[str, Any], source: str = "packaged defaults") -> WorkforceSettings:
    errors: list[str] = []
    tz = str(raw.get("timezone") or "")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        errors.append(f"timezone: unknown IANA timezone {tz!r}")
    o = raw.get("outreach") or {}
    hours = o.get("call_hours") or {}
    outreach = OutreachSettings(
        assistant_name=str(o.get("assistant_name") or "Assistant"),
        pitch=str(o.get("pitch") or "").strip(),
        call_start=_time(hours.get("start"), "outreach.call_hours.start", errors),
        call_end=_time(hours.get("end"), "outreach.call_hours.end", errors),
        call_days=_days(o.get("call_days"), "outreach.call_days", errors),
        max_attempts=_int(o, "max_attempts", "outreach", errors),
        retry_after_hours=float(o.get("retry_after_hours") or 24),
        max_concurrent_calls=_int(o, "max_concurrent_calls", "outreach", errors),
        daily_call_limit=_int(o, "daily_call_limit", "outreach", errors, minimum=0),
        max_call_seconds=_int(o, "max_call_seconds", "outreach", errors, minimum=30),
        stale_call_minutes=_int(o, "stale_call_minutes", "outreach", errors),
        summary_time=_time(o.get("summary_time", "19:30"), "outreach.summary_time", errors),
        followup_for=frozenset((o.get("followup") or {}).get("send_for") or ()),
    )
    if outreach.call_end <= outreach.call_start:
        errors.append("outreach.call_hours: end must be after start")
    letterhead = {str(k): str(v or "").strip() for k, v in (raw.get("letterhead") or {}).items()}
    for k in sorted(set(letterhead) - set(LETTERHEAD_KEYS)):
        errors.append(f"letterhead.{k}: unknown setting")
    logo_file = letterhead.get("logo_file")
    if logo_file and not resource("letterhead", Path(logo_file).name).is_file():
        errors.append(f"letterhead.logo_file: {logo_file!r} is not one of the packaged logos")
    r = raw.get("reports") or {}
    holidays = set()
    for h in r.get("holidays") or ():
        try:
            holidays.add(date.fromisoformat(str(h)))
        except ValueError:
            errors.append(f"reports.holidays: {h!r} is not an ISO date")
    channels = tuple(str(c).upper() for c in (r.get("channels") or ("WHATSAPP", "EMAIL")))
    for c in channels:
        if c not in ("WHATSAPP", "EMAIL"):
            errors.append(f"reports.channels: unknown channel {c!r}")
    reports = ReportSettings(
        teams=tuple(str(t) for t in (r.get("teams") or ())),
        working_days=_days(r.get("working_days"), "reports.working_days", errors),
        request_time=_time(r.get("request_time"), "reports.request_time", errors),
        deadline=_time(r.get("deadline"), "reports.deadline", errors),
        reminder_times=tuple(sorted(_time(t, "reports.reminder_times", errors) for t in (r.get("reminder_times") or ()))),
        escalate_time=_time(r.get("escalate_time"), "reports.escalate_time", errors),
        escalate_to_team_lead_first=bool(r.get("escalate_to_team_lead_first", True)),
        channels=channels,
        holidays=frozenset(holidays),
    )
    if reports.deadline <= reports.request_time:
        errors.append("reports.deadline must be after reports.request_time")
    templates: dict[str, Template] = {}
    for purpose, t in (raw.get("whatsapp_templates") or {}).items():
        if t is None:
            continue
        if not isinstance(t, Mapping) or not t.get("name"):
            errors.append(f"whatsapp_templates.{purpose}: needs at least a name")
            continue
        templates[str(purpose)] = Template(str(t["name"]), str(t.get("language") or "en"),
                                           tuple(str(p) for p in (t.get("params") or ())))
    if errors:
        raise ConfigurationError("workforce settings are invalid:\n  - " + "\n  - ".join(errors))
    contacts = raw.get("contacts") or {}
    return WorkforceSettings(
        organization_name=str(raw.get("organization_name") or ""), timezone=tz,
        language=str(raw.get("language") or "en"), director=_person(contacts.get("director")),
        telecaller=_person(contacts.get("telecaller")), outreach=outreach, reports=reports, templates=templates,
        whatsapp_enabled=bool(raw.get("whatsapp_enabled", False)),
        letterhead=letterhead, placeholders=tuple(raw.get("placeholders") or ()), source=source)


def load_settings(config_dir: str | Path | None = None, env: Mapping[str, str] | None = None) -> WorkforceSettings:
    env = os.environ if env is None else env
    base = config_dir or env.get("CC_CONFIG_DIR")
    if base:
        path = Path(base) / "workforce.yaml"
        if path.is_file():
            return parse_settings(yaml.safe_load(path.read_text(encoding="utf-8")) or {}, str(path))
    return parse_settings(yaml.safe_load(read_text("config", "workforce.yaml")) or {})
