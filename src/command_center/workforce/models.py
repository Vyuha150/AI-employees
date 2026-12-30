"""Records for the two operational AI employees.

Client caller: a Campaign is one uploaded client list. Each row becomes a Contact. Every dial is a
CallAttempt. Interested contacts are handed to the human telecaller (handoff fields on Contact).

Employee reports: an Employee belongs to a team. Each working day every active employee gets one
DailyReport, which moves REQUESTED -> SUBMITTED (or LATE / MISSING / EXCUSED).

Every message sent or received on any channel is stored (OutboundMessage, InboundMessage), so the
Command Center can show exactly what went out, to whom and whether it was real or simulated.

All records are frozen dataclasses with `organization_id` and `version`, the shape the shared
repositories (in-memory and PostgreSQL) require.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Mapping


# ---------------------------------------------------------------------------------------
# client caller
# ---------------------------------------------------------------------------------------
class CampaignStatus(StrEnum):
    DRAFT = "DRAFT"              # uploaded; a manager must approve before any call is placed
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"      # every contact reached a final state
    CANCELLED = "CANCELLED"


class ContactStatus(StrEnum):
    PENDING = "PENDING"          # not called yet
    IN_CALL = "IN_CALL"          # a call is placed or in progress
    RETRY = "RETRY"              # no answer / busy / unclear; will be called again after the retry gap
    DONE = "DONE"                # final outcome reached
    INVALID = "INVALID"          # unusable phone number
    DO_NOT_CALL = "DO_NOT_CALL"  # asked not to be contacted, or wrong number


class CallOutcome(StrEnum):
    INTERESTED = "INTERESTED"            # asked for price, wants a demo, or asked to be called back
    NOT_INTERESTED = "NOT_INTERESTED"
    NO_ANSWER = "NO_ANSWER"
    BUSY = "BUSY"
    UNCLEAR = "UNCLEAR"                  # conversation happened but no clear answer
    WRONG_NUMBER = "WRONG_NUMBER"
    DO_NOT_CALL = "DO_NOT_CALL"
    FAILED = "FAILED"                    # technical failure


class InterestReason(StrEnum):
    PRICE = "PRICE"
    DEMO = "DEMO"
    CALL_BACK = "CALL_BACK"
    WANTS_DETAILS = "WANTS_DETAILS"       # asked for details to be sent
    OTHER = "OTHER"


class CallStatus(StrEnum):
    PLACED = "PLACED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    NO_ANSWER = "NO_ANSWER"
    BUSY = "BUSY"
    FAILED = "FAILED"


class HandoffStatus(StrEnum):
    NONE = "NONE"
    OPEN = "OPEN"                # telecaller notified, not yet contacted
    CONTACTED = "CONTACTED"
    WON = "WON"
    LOST = "LOST"


@dataclass(frozen=True)
class Campaign:
    campaign_id: str
    organization_id: str
    name: str
    pitch: str                                   # what this campaign offers; feeds the call script
    source_file: str
    status: CampaignStatus
    created_by: str
    created_at: datetime
    updated_at: datetime
    total_contacts: int = 0
    skipped_rows: int = 0
    approved_by: str | None = None
    approved_at: datetime | None = None
    kind: str = "SALES"                          # SALES (client list) | INTAKE (legal requirement calls)
    version: int = 0


@dataclass(frozen=True)
class Contact:
    contact_id: str
    organization_id: str
    campaign_id: str
    row_number: int
    name: str
    phone: str                                   # E.164, e.g. +919876543210
    created_at: datetime
    updated_at: datetime
    company: str | None = None
    email: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)       # any other spreadsheet columns
    status: ContactStatus = ContactStatus.PENDING
    attempts: int = 0
    next_attempt_at: datetime | None = None
    last_outcome: CallOutcome | None = None
    interest_reason: InterestReason | None = None
    summary: str | None = None
    callback_time: str | None = None             # what the client said, e.g. "tomorrow after 4 pm"
    followup_sent: bool = False
    handoff_status: HandoffStatus = HandoffStatus.NONE
    handoff_at: datetime | None = None
    handoff_note: str | None = None
    version: int = 0


@dataclass(frozen=True)
class CallAttempt:
    call_id: str
    organization_id: str
    campaign_id: str
    contact_id: str
    attempt_no: int
    provider: str                                # plivo | simulated | dry_run
    status: CallStatus
    created_at: datetime
    provider_call_id: str | None = None
    answered_at: datetime | None = None
    ended_at: datetime | None = None
    duration_seconds: int | None = None
    hangup_cause: str | None = None
    transcript: tuple[Mapping[str, str], ...] = ()      # ({"role": "assistant"|"client", "text": ...}, ...)
    outcome: CallOutcome | None = None
    interest_reason: InterestReason | None = None
    summary: str | None = None
    classified_by: str | None = None             # gemini | rules
    error: str | None = None
    version: int = 0


# ---------------------------------------------------------------------------------------
# employee reports
# ---------------------------------------------------------------------------------------
class ReportStatus(StrEnum):
    REQUESTED = "REQUESTED"
    SUBMITTED = "SUBMITTED"
    LATE = "LATE"                # submitted after the deadline
    MISSING = "MISSING"          # escalated: nothing received
    EXCUSED = "EXCUSED"          # on leave / holiday


@dataclass(frozen=True)
class Employee:
    employee_id: str
    organization_id: str
    name: str
    team: str
    created_at: datetime
    updated_at: datetime
    phone: str | None = None                     # E.164
    email: str | None = None
    is_team_lead: bool = False
    active: bool = True
    on_leave_until: date | None = None
    role: str | None = None                      # designation, e.g. "Web developer intern"
    start_date: date | None = None
    end_date: date | None = None
    version: int = 0


@dataclass(frozen=True)
class DailyReport:
    report_id: str
    organization_id: str
    employee_id: str
    report_date: date
    status: ReportStatus
    requested_at: datetime
    reminders_sent: int = 0
    last_reminder_at: datetime | None = None
    submitted_at: datetime | None = None
    channel: str | None = None                   # whatsapp | email | manual
    raw_text: str | None = None
    done: tuple[str, ...] = ()
    planned: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    summary: str | None = None
    parsed_by: str | None = None                 # gemini | rules
    escalated_at: datetime | None = None
    version: int = 0


# ---------------------------------------------------------------------------------------
# messages
# ---------------------------------------------------------------------------------------
class Channel(StrEnum):
    WHATSAPP = "WHATSAPP"
    EMAIL = "EMAIL"


class MessagePurpose(StrEnum):
    CLIENT_FOLLOWUP = "CLIENT_FOLLOWUP"
    TELECALLER_HANDOFF = "TELECALLER_HANDOFF"
    DIRECTOR_SUMMARY = "DIRECTOR_SUMMARY"
    REPORT_REQUEST = "REPORT_REQUEST"
    REPORT_REMINDER = "REPORT_REMINDER"
    REPORT_ESCALATION = "REPORT_ESCALATION"
    REPORT_ACK = "REPORT_ACK"
    TASK_ASSIGNED = "TASK_ASSIGNED"
    TEST = "TEST"                # one-off check that a channel works


class DeliveryStatus(StrEnum):
    SENT = "SENT"                # accepted by the provider
    SIMULATED = "SIMULATED"      # channel not configured: recorded, nothing left the system
    SKIPPED = "SKIPPED"          # no address or no approved template for this purpose
    FAILED = "FAILED"


@dataclass(frozen=True)
class OutboundMessage:
    message_id: str
    organization_id: str
    channel: Channel
    to: str
    purpose: MessagePurpose
    body: str
    status: DeliveryStatus
    created_at: datetime
    subject: str | None = None
    template: str | None = None
    provider_message_id: str | None = None
    error: str | None = None
    related_type: str | None = None              # contact | employee | report | campaign
    related_id: str | None = None
    version: int = 0


@dataclass(frozen=True)
class InboundMessage:
    message_id: str
    organization_id: str
    channel: Channel
    sender: str                                  # phone (E.164) or email address
    body: str
    received_at: datetime
    provider_message_id: str | None = None
    subject: str | None = None
    matched_type: str | None = None              # employee | contact | None (unknown sender)
    matched_id: str | None = None
    handled_as: str | None = None                # daily_report | client_reply | ignored
    version: int = 0


# ---------------------------------------------------------------------------------------
# intern tasks and progress reviews
# ---------------------------------------------------------------------------------------
class TaskStatus(StrEnum):
    TODO = "TODO"
    IN_PROGRESS = "IN_PROGRESS"
    DONE = "DONE"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True)
class InternTask:
    task_id: str
    organization_id: str
    employee_id: str
    title: str
    due_date: date
    status: TaskStatus
    assigned_by: str
    created_at: datetime
    updated_at: datetime
    description: str | None = None
    completed_at: datetime | None = None
    note: str | None = None                      # latest progress note from the intern
    link: str | None = None                      # the intern's proof of work (GitHub, Drive, a live page)
    seen_at: datetime | None = None              # when the intern first had it on screen; empty = new to them
    sent_back: bool = False                      # a finished task the manager reopened
    checked_at: datetime | None = None           # when a manager checked the finished work
    checked_by: str | None = None
    version: int = 0

    @property
    def to_check(self) -> bool:
        return self.status is TaskStatus.DONE and self.checked_at is None


class LeaveStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"      # taken back by the intern


@dataclass(frozen=True)
class LeaveRequest:
    request_id: str
    organization_id: str
    employee_id: str
    start_date: date
    end_date: date                               # last day away (included)
    reason: str
    status: LeaveStatus
    created_at: datetime
    updated_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_note: str | None = None
    version: int = 0


@dataclass(frozen=True)
class InternReview:
    """The AI's assessment of one intern over a period. Visible to the founder and team leads only."""
    review_id: str
    organization_id: str
    employee_id: str
    period_start: date
    period_end: date
    created_at: datetime
    created_by: str
    score: int                                   # 0-100
    metrics: Mapping[str, Any] = field(default_factory=dict)
    strengths: tuple[str, ...] = ()
    concerns: tuple[str, ...] = ()
    recommendation: str = ""
    summary: str = ""
    by: str = "rules"                            # gemini | rules
    version: int = 0


# ---------------------------------------------------------------------------------------
# product research (Product & Business Analyst)
# ---------------------------------------------------------------------------------------
class StudyStatus(StrEnum):
    QUEUED = "QUEUED"
    DONE = "DONE"
    FAILED = "FAILED"


@dataclass(frozen=True)
class ProductStudy:
    study_id: str
    organization_id: str
    product_name: str
    description: str
    status: StudyStatus
    created_by: str
    created_at: datetime
    updated_at: datetime
    target_users: str | None = None
    pricing: str | None = None
    stage: str | None = None                     # idea | built | live
    competitors: str | None = None
    result: Mapping[str, Any] = field(default_factory=dict)   # research, score, enhancements, feedback, add-ons, KPIs
    sources: tuple[Mapping[str, str], ...] = ()
    error: str | None = None
    by: str | None = None                        # gemini (with web search) | gemini | none
    version: int = 0


# ---------------------------------------------------------------------------------------
# Meta Ads review (Sales, Lead Generation & Marketing)
# ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class AdReview:
    review_id: str
    organization_id: str
    status: StudyStatus                          # QUEUED while reading Meta and reviewing
    created_by: str
    created_at: datetime
    updated_at: datetime
    days: int
    since: date
    until: date
    account_id: str | None = None
    account: Mapping[str, Any] = field(default_factory=dict)      # name, currency, status, timezone
    totals: Mapping[str, Any] = field(default_factory=dict)
    campaigns: tuple[Mapping[str, Any], ...] = ()                 # one row per campaign that ran
    flags: tuple[Mapping[str, str], ...] = ()                     # problems found by fixed rules
    result: Mapping[str, Any] = field(default_factory=dict)       # summary, working, not working, actions
    by: str | None = None                        # gemini | rules
    error: str | None = None
    version: int = 0


# ---------------------------------------------------------------------------------------
# new-client intake and legal risk review (Legal, Compliance & Risk Officer)
# ---------------------------------------------------------------------------------------
class IntakeSource(StrEnum):
    TEXT = "TEXT"                # typed or pasted requirements
    UPLOAD = "UPLOAD"            # uploaded call recording or transcript
    AI_CALL = "AI_CALL"          # our AI called the client and asked about their requirements


class IntakeStatus(StrEnum):
    AWAITING_CALL = "AWAITING_CALL"
    REVIEWING = "REVIEWING"      # the AI is reviewing the requirements
    ANALYSED = "ANALYSED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class ClientIntake:
    intake_id: str
    organization_id: str
    client_name: str
    source: IntakeSource
    status: IntakeStatus
    created_by: str
    created_at: datetime
    updated_at: datetime
    company: str | None = None
    phone: str | None = None
    email: str | None = None
    requirements_text: str = ""                  # what the client asked for (typed, transcribed or from the call)
    file_name: str | None = None
    contact_id: str | None = None                # the call contact, for AI_CALL intakes
    analysis: Mapping[str, Any] = field(default_factory=dict)
    risk_score: int | None = None                # 0 (no risk) - 100 (very high)
    risk_level: str | None = None                # LOW | MEDIUM | HIGH | CRITICAL
    by: str | None = None
    error: str | None = None
    version: int = 0


@dataclass(frozen=True)
class OrgProfile:
    """Letterhead details printed on generated documents. One record per organization."""
    profile_id: str
    organization_id: str
    updated_at: datetime
    legal_name: str = ""
    tagline: str = ""
    address: str = ""
    phone: str = ""
    email: str = ""
    website: str = ""
    registration: str = ""                       # CIN / registration number
    gst: str = ""
    signatory_name: str = ""
    signatory_title: str = ""
    logo_data_uri: str = ""                      # data:image/png;base64,... (max ~300 KB)
    brand_color: str = "#212a33"
    version: int = 0


# ---------------------------------------------------------------------------------------
# issued documents: offer letters, certificates, NDAs, quotations, invoices and MoUs
# ---------------------------------------------------------------------------------------
class LetterKind(StrEnum):
    OFFER_LETTER = "OFFER_LETTER"
    CERTIFICATE = "CERTIFICATE"
    STIPEND_LETTER = "STIPEND_LETTER"
    NDA = "NDA"
    QUOTATION = "QUOTATION"
    INVOICE = "INVOICE"
    MOU = "MOU"
    EXPERIENCE = "EXPERIENCE"                    # experience and relieving letter
    RECOMMENDATION = "RECOMMENDATION"
    RECEIPT = "RECEIPT"
    COMPLETION = "COMPLETION"                    # project completion letter
    MINUTES = "MINUTES"


@dataclass(frozen=True)
class IssuedDocument:
    """A document as it was issued. Never edited: a mistake is cancelled and issued again."""
    document_id: str
    organization_id: str
    employee_id: str | None                      # the intern, for offer letters and certificates
    kind: LetterKind
    number: str                                  # VIF/OL/2026/001
    created_at: datetime
    created_by: str
    details: Mapping[str, Any] = field(default_factory=dict)
    cancelled: bool = False
    version: int = 0
