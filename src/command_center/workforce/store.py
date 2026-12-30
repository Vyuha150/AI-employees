"""Storage for workforce records: in memory (development, tests) or PostgreSQL (migrations 0004 to 0009).

Both use the shared repository contract (add / get / find / update with optimistic versioning /
list). The PostgreSQL tables follow the same layout as the core tables: organization-scoped rows,
the full record as JSONB, a version column and a few indexed columns for lookups.
"""

from __future__ import annotations

from typing import Any

from ..storage import InMemoryRepository
from .models import (
    AdReview,
    CallAttempt,
    Campaign,
    ClientIntake,
    Contact,
    DailyReport,
    Employee,
    InboundMessage,
    InternReview,
    InternTask,
    IssuedDocument,
    LeaveRequest,
    OrgProfile,
    OutboundMessage,
    ProductStudy,
)

REPOS = {
    # name: (table, record class, id field, indexed columns)
    "campaigns": ("wf_campaigns", Campaign, "campaign_id", lambda r: {"status": r.status.value, "created_at": r.created_at}),
    "contacts": ("wf_contacts", Contact, "contact_id",
                 lambda r: {"campaign_id": r.campaign_id, "phone": r.phone, "status": r.status.value,
                            "next_attempt_at": r.next_attempt_at, "created_at": r.created_at}),
    "calls": ("wf_calls", CallAttempt, "call_id",
              lambda r: {"contact_id": r.contact_id, "status": r.status.value, "created_at": r.created_at}),
    "employees": ("wf_employees", Employee, "employee_id",
                  lambda r: {"team": r.team, "phone": r.phone, "email": r.email, "created_at": r.created_at}),
    "reports": ("wf_daily_reports", DailyReport, "report_id",
                lambda r: {"employee_id": r.employee_id, "report_date": r.report_date, "status": r.status.value,
                           "created_at": r.requested_at}),
    "outbox": ("wf_outbound_messages", OutboundMessage, "message_id",
               lambda r: {"channel": r.channel.value, "purpose": r.purpose.value, "created_at": r.created_at}),
    "inbox": ("wf_inbound_messages", InboundMessage, "message_id",
              lambda r: {"channel": r.channel.value, "sender": r.sender, "created_at": r.received_at}),
    "tasks": ("wf_intern_tasks", InternTask, "task_id",
              lambda r: {"employee_id": r.employee_id, "status": r.status.value, "due_date": r.due_date,
                         "created_at": r.created_at}),
    "leaves": ("wf_leave_requests", LeaveRequest, "request_id",
               lambda r: {"employee_id": r.employee_id, "status": r.status.value, "start_date": r.start_date,
                          "end_date": r.end_date, "created_at": r.created_at}),
    "reviews": ("wf_intern_reviews", InternReview, "review_id",
                lambda r: {"employee_id": r.employee_id, "created_at": r.created_at}),
    "products": ("wf_product_studies", ProductStudy, "study_id",
                 lambda r: {"status": r.status.value, "created_at": r.created_at}),
    "intakes": ("wf_client_intakes", ClientIntake, "intake_id",
                lambda r: {"status": r.status.value, "created_at": r.created_at}),
    "ad_reviews": ("wf_ad_reviews", AdReview, "review_id",
                   lambda r: {"status": r.status.value, "created_at": r.created_at}),
    "letters": ("wf_issued_documents", IssuedDocument, "document_id",
                lambda r: {"employee_id": r.employee_id, "number": r.number, "created_at": r.created_at}),
    "org_profile": ("wf_org_profile", OrgProfile, "profile_id", lambda r: {"created_at": r.updated_at}),
}


class WorkforceStore:
    """Holds one repository per record type for one organization."""

    def __init__(self, repos: dict[str, Any]):
        for name in REPOS:
            setattr(self, name, repos[name])

    @classmethod
    def in_memory(cls) -> "WorkforceStore":
        return cls({name: InMemoryRepository(spec[2]) for name, spec in REPOS.items()})

    @classmethod
    def postgres(cls, db: Any, org_uuid: str, org_slug: str) -> "WorkforceStore":
        from ..pg.repositories import PgRepository, TableSpec
        repos = {}
        for name, (table, rec_cls, id_field, columns) in REPOS.items():
            repos[name] = PgRepository(db, org_uuid, org_slug, TableSpec(table, rec_cls, id_field, columns))
        return cls(repos)
