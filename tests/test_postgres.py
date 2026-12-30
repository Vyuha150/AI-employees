"""Parts 24-27 against a real PostgreSQL server.

Set CC_TEST_DATABASE_URL to an admin DSN (e.g. "host=/tmp/pg port=5432 user=postgres dbname=postgres").
Each module run creates and drops its own database. Skipped when no server is configured.
"""

import os
import uuid
from dataclasses import replace
from datetime import timedelta

import pytest

psycopg = pytest.importorskip("psycopg")

from command_center.audit import AuditEvent, EventType  # noqa: E402
from command_center.common import ActorType, Principal  # noqa: E402
from command_center.errors import ConcurrencyError, PermissionDeniedError  # noqa: E402
from command_center.gateway import ActionStatus  # noqa: E402
from command_center.pg.database import Database, apply_migrations, ensure_organization  # noqa: E402
from command_center.pg.read_connectors import pg_read_connectors  # noqa: E402
from command_center.pg.repositories import PgRepositories  # noqa: E402
from command_center.policy import OrganizationPolicy  # noqa: E402
from command_center.resources import resource  # noqa: E402
from command_center.state_machines import ApprovalStatus, RunStatus  # noqa: E402
from command_center.system import CommandCenter  # noqa: E402

from .conftest import AGENT_DIR, FakeClock, action  # noqa: E402

pytestmark = pytest.mark.postgres
ADMIN = os.environ.get("CC_TEST_DATABASE_URL")
PERMS = frozenset({f"run_agent:{p.stem}" for p in AGENT_DIR.glob("*.yaml")} | {"auto_execute:GREEN"})


@pytest.fixture(scope="module")
def dsn():
    if not ADMIN:
        pytest.skip("CC_TEST_DATABASE_URL not set")
    try:
        admin = psycopg.connect(ADMIN, autocommit=True)
    except psycopg.Error as exc:
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    name = f"cc_test_{uuid.uuid4().hex[:10]}"
    admin.execute(f"CREATE DATABASE {name}")
    base = psycopg.conninfo.conninfo_to_dict(ADMIN)
    base["dbname"] = name
    yield psycopg.conninfo.make_conninfo(**base)
    admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    admin.close()


@pytest.fixture(scope="module")
def db(dsn):
    d = Database(dsn)
    assert apply_migrations(d) == ["0001_core.sql", "0002_operations.sql", "0003_api.sql", "0004_workforce.sql",
                                  "0005_workforce_studio.sql", "0006_workforce_ads.sql",
                                  "0007_workforce_letters.sql",
                                  "0008_workforce_business_documents.sql", "0009_workforce_leave.sql"]
    assert apply_migrations(d) == []                    # idempotent
    yield d
    d.close()


def tenant(db, slug, clock=None):
    pol = OrganizationPolicy.load()
    from dataclasses import replace
    pol = replace(pol, organization_id=slug)
    org = ensure_organization(db, slug, slug, pol.timezone, pol.currency)
    repos = PgRepositories(db, org, slug)
    cc = CommandCenter.build(policy=pol, repositories=repos, clock=clock or FakeClock(), sleep=lambda s: None)
    return cc, repos, org


def person(org, pid="founder", roles=("FOUNDER", "FINANCE_APPROVER")):
    return Principal(pid, org, ActorType.HUMAN, frozenset(roles), PERMS)


def test_full_governed_flow_persists(db):
    cc, repos, _ = tenant(db, "acme")
    p = person("acme")
    run = cc.runs.start(cc.runs.create_run("procurement", p, "restock").run_id)
    o = cc.gateway.submit(run.run_id, action("create_purchase_order", {"amount": 2000, "currency": "INR"}, risk="GREEN"))
    assert o.status is ActionStatus.PENDING_APPROVAL
    cc.approve(o.approval_id, person("acme", "fin", ("FINANCE_APPROVER",)))
    with pytest.raises(Exception):
        cc.execute_approved(o.approval_id, tool_name="create_purchase_order", action_type="create_purchase_order",
                            payload={"amount": 20000, "currency": "INR"})
    r = cc.execute_approved(o.approval_id, tool_name="create_purchase_order", action_type="create_purchase_order",
                            payload={"amount": 2000, "currency": "INR"})
    assert r.status is ActionStatus.EXECUTED
    # reload through a fresh adapter: everything round-trips through the codec
    fresh = PgRepositories(db, repos.org_uuid, "acme")
    assert fresh.approvals.get(o.approval_id).status is ApprovalStatus.EXECUTED
    assert fresh.runs.get(run.run_id).status is RunStatus.RUNNING
    fresh.audit.verify_chain()
    calls = fresh.tool_calls.list(run.run_id)
    assert [c["tool_name"] for c in calls] == ["create_purchase_order"] and calls[0]["mock"] is True
    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM approval_events WHERE organization_id = %s", (repos.org_uuid,))
        assert cur.fetchone()[0] >= 4
        cur.execute("SELECT count(*) FROM agents WHERE organization_id = %s", (repos.org_uuid,))
        assert cur.fetchone()[0] == 12


def test_audit_is_append_only_in_the_database(db):
    cc, repos, org = tenant(db, "append-only")
    cc.runs.create_run("cfo", person("append-only"), "x")
    with db.cursor() as cur:
        for sql in ("UPDATE audit_events SET actor_id = 'x' WHERE organization_id = %s",
                    "DELETE FROM audit_events WHERE organization_id = %s"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(sql, (org,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute("TRUNCATE audit_events CASCADE")
    with pytest.raises(PermissionDeniedError):
        repos.audit.append(AuditEvent("e", cc.clock(), "other-org", ActorType.SYSTEM, "s", None, None,
                                      EventType.CONFIGURATION_CHANGED, "x", "y"))


def test_approval_binding_immutable_in_database(db):
    cc, repos, org = tenant(db, "binding")
    p = person("binding")
    run = cc.runs.start(cc.runs.create_run("procurement", p, "x").run_id)
    o = cc.gateway.submit(run.run_id, action("create_purchase_order", {"amount": 5, "currency": "INR"}, risk="AMBER"))
    with db.cursor() as cur:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute("UPDATE approvals SET payload_hash = repeat('0', 64) WHERE id = %s", (o.approval_id,))
        with pytest.raises(psycopg.errors.CheckViolation):     # self-approval blocked by constraint
            cur.execute("UPDATE approvals SET approved_by = requested_by WHERE id = %s", (o.approval_id,))


def test_cross_organization_references_rejected(db):
    cc_a, repos_a, org_a = tenant(db, "tenant-a")
    cc_b, repos_b, org_b = tenant(db, "tenant-b")
    run_a = cc_a.runs.create_run("cfo", person("tenant-a"), "x")
    with db.cursor() as cur:
        with pytest.raises(psycopg.errors.ForeignKeyViolation):   # org B row pointing at org A's run
            cur.execute("INSERT INTO kpi_snapshots (id, organization_id, kpi_key, value, unit, observed_at, "
                        "source_reference, recorded_by, run_id, record, created_at) VALUES "
                        "(gen_random_uuid(), %s, 'k', 1, 'u', 'now', 'src', 'cfo', %s, '{}', now())",
                        (org_b, run_a.run_id))
    assert repos_b.runs.find(run_a.run_id) is None
    assert repos_b.runs.list() == []
    with pytest.raises(PermissionDeniedError):
        repos_b.runs.add(run_a)


def test_optimistic_concurrency(db):
    cc, repos, _ = tenant(db, "concurrency")
    run = cc.runs.create_run("cfo", person("concurrency"), "x")
    stale = repos.runs.get(run.run_id)
    cc.runs.start(run.run_id)
    from dataclasses import replace
    with pytest.raises(ConcurrencyError):
        repos.runs.update(replace(stale, objective="changed"), expected_version=stale.version)


def test_idempotency_and_scheduler_in_postgres(db):
    from datetime import datetime, timezone
    clock = FakeClock(datetime(2026, 11, 23, 1, 0, tzinfo=timezone.utc))
    cc, repos, _ = tenant(db, "sched", clock)
    assert repos.idempotency.claim("sched", "k1")[0] and not repos.idempotency.claim("sched", "k1")[0]
    seen = []
    s = cc.scheduler(lambda job, when: seen.append(job.job_id) or "ref")
    s.sync_jobs()
    clock.advance(hours=1, minutes=5)
    s.tick()
    s2 = cc.scheduler(lambda job, when: seen.append(job.job_id) or "ref")     # a second scheduler instance
    from dataclasses import replace
    j = repos.scheduled_jobs.get("daily_brief")
    repos.scheduled_jobs.update(replace(j, watermark=clock() - timedelta(hours=2)), expected_version=j.version)
    s2.tick()
    assert seen.count("daily_brief") == 1


def test_read_connectors_use_views_and_never_invent(db):
    cc, repos, org = tenant(db, "reads")
    conns = pg_read_connectors(db, org, lambda a: cc.registry.get_profile(a).knowledge_scopes)
    from command_center.executors import ToolInvocation
    inv = ToolInvocation("reads", "cfo", "r", "read_customers", "read_customers", {})
    assert conns["read_customers"].fetch(inv).status.value == "UNAVAILABLE"
    with db.cursor() as cur:
        cur.execute("CREATE TABLE connector.customer_src (organization_id uuid, record_id text, name text, "
                    "updated_at timestamptz)")
        cur.execute("INSERT INTO connector.customer_src VALUES (%s, 'c-1', 'Acme', now())", (org,))
        cur.execute("CREATE VIEW connector.customers AS SELECT * FROM connector.customer_src")
    r = conns["read_customers"].fetch(inv)
    assert r.status.value == "OK" and r.source_ids == ("db:customers:c-1",) and r.data["records"][0]["name"] == "Acme"


RLS_STUB = """
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
END $$;
CREATE SCHEMA IF NOT EXISTS auth;
CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS
  $$ SELECT nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;
GRANT USAGE ON SCHEMA auth TO authenticated, anon;
GRANT EXECUTE ON FUNCTION auth.uid() TO authenticated, anon;
"""


def test_supabase_rls_isolates_tenants(db):
    cc_a, repos_a, org_a = tenant(db, "rls-a")
    cc_b, repos_b, org_b = tenant(db, "rls-b")
    cc_a.tasks.create_from_contract({"title": "A task", "objective": "o", "description": "d", "owner": "cfo",
                                     "priority": "P2", "expected_output": "e", "completion_criteria": ["c"],
                                     "risk_level": "GREEN"}, organization_id="rls-a", created_by="cfo",
                                    actor_type=ActorType.AGENT)
    cc_b.tasks.create_from_contract({"title": "B task", "objective": "o", "description": "d", "owner": "cfo",
                                     "priority": "P2", "expected_output": "e", "completion_criteria": ["c"],
                                     "risk_level": "GREEN"}, organization_id="rls-b", created_by="cfo",
                                    actor_type=ActorType.AGENT)
    user_a = str(uuid.uuid4())
    with db.cursor() as cur:
        cur.execute(RLS_STUB)
        cur.execute(resource("migrations", "supabase", "0101_rls.sql").read_text())
        cur.execute("INSERT INTO organization_members (organization_id, user_id) VALUES (%s, %s)", (org_a, user_a))
    with db.transaction() as cur:
        cur.execute("SET LOCAL ROLE authenticated")
        cur.execute("SELECT set_config('request.jwt.claim.sub', %s, true)", (user_a,))
        cur.execute("SELECT title FROM tasks")
        assert [r[0] for r in cur.fetchall()] == ["A task"]           # never org B
        cur.execute("SELECT count(*) FROM audit_events")
        assert cur.fetchone()[0] == 0                                  # no audit:read permission
        cur.execute("SAVEPOINT s1")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute("UPDATE approvals SET status = 'APPROVED'")
        cur.execute("ROLLBACK TO SAVEPOINT s1")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute("INSERT INTO permissions (organization_id, role_id, permission) VALUES (%s, %s, 'x')",
                        (org_a, str(uuid.uuid4())))


def test_workforce_agents_persist_in_postgres(db):
    """Client caller and daily reports on the real tables: survives a restart (new store objects)."""
    from datetime import datetime, timezone

    from command_center.workforce.base import Context
    from command_center.workforce.models import CampaignStatus, Channel, ContactStatus, ReportStatus
    from command_center.workforce.service import WorkforceService
    from command_center.workforce.store import WorkforceStore

    from .test_workforce import CLIENTS, Clock, make, settings

    _, _, org = tenant(db, "org_wf")
    clock = Clock(datetime(2026, 12, 3, 12, 30, tzinfo=timezone.utc))     # Thursday 18:00 IST
    ch = make(clock).ctx.channels

    def service():
        return WorkforceService(Context("org_wf", WorkforceStore.postgres(db, org, "org_wf"), settings(), ch,
                                        clock=clock))
    wf = service()
    camp = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="a")["campaign"]
    wf.outreach.approve(camp.campaign_id, "Director")
    first = sorted(wf.ctx.store.contacts.list(), key=lambda c: c.row_number)[0]
    wf.outreach.simulate_call(first.contact_id, "Client: can you show me a demo?", "a")
    emp = wf.reports.add_employee(name="Asha", team="Sales", email="asha@x.org", actor="a")
    wf.reports.send_requests(force=True)
    wf.receive(Channel.EMAIL, "asha@x.org",
               "Done: 3 college visits. Tomorrow: proposals.")

    again = service()                                     # fresh objects, same database
    assert again.ctx.store.campaigns.get(camp.campaign_id).status is CampaignStatus.RUNNING
    c = again.ctx.store.contacts.get(first.contact_id)
    assert c.status is ContactStatus.DONE and c.handoff_status.value == "OPEN"
    assert len(again.ctx.store.calls.list(lambda x: x.contact_id == first.contact_id)) == 1
    rep = again.ctx.store.reports.list(lambda r: r.employee_id == emp.employee_id)[0]
    assert rep.status is ReportStatus.SUBMITTED and rep.done
    assert again.ctx.store.outbox.list() and again.ctx.store.inbox.list()
    # a duplicate phone in the same campaign is refused by the database constraint as well
    with pytest.raises(Exception):
        again.ctx.store.contacts.add(replace(c, contact_id=str(uuid.uuid4()), version=0))


def test_intern_product_and_legal_records_persist_in_postgres(db):
    """Tasks, reviews, product studies, legal intakes and the letterhead on the real tables."""
    from datetime import datetime, timezone

    from command_center.workforce.ai import ModelHandle
    from command_center.workforce.base import Context
    from command_center.workforce.documents import get_profile, update_profile
    from command_center.workforce.models import IntakeStatus, StudyStatus, TaskStatus
    from command_center.workforce.service import WorkforceService
    from command_center.workforce.store import WorkforceStore

    from .test_workforce import Clock, make, settings
    from .test_workforce_studio import FakeGemini

    _, _, org = tenant(db, "org_studio")
    clock = Clock(datetime(2026, 12, 3, 6, 0, tzinfo=timezone.utc))
    ch = make(clock).ctx.channels

    def service():
        return WorkforceService(Context("org_studio", WorkforceStore.postgres(db, org, "org_studio"), settings(), ch,
                                        deep_model=ModelHandle(FakeGemini(), "m"), clock=clock))
    wf = service()
    asha = wf.reports.add_employee(name="Asha", team="IT", email="asha@x.org", role="Dev intern")
    task = wf.interns.assign(employee_id=asha.employee_id, title="Login", due_date=wf.ctx.today(), actor="lead")
    wf.interns.update_task(task.task_id, {"status": "DONE"}, "asha", own_employee_id=asha.employee_id)
    leave = wf.leave.request(asha, start=wf.ctx.today(), end=wf.ctx.today(), reason="Exam", actor="asha")
    wf.leave.decide(leave.request_id, {"role": "founder"}, approve=True, actor="boss")
    review = wf.interns.review(asha.employee_id, "boss")
    study = wf.products.create(product_name="Campus Connect", description="Mentorship for colleges and students.",
                               actor="boss")
    intake = wf.legal.create(client_name="GVS", source="TEXT", actor="boss",
                             requirements_text="Student app with attendance and parent phone numbers.")
    call_intake = wf.legal.create(client_name="Rao", source="AI_CALL", actor="boss", phone="9848011111")
    update_profile(wf.ctx, {"legal_name": "Vyuha", "address": "Vijayawada"}, "boss")
    update_profile(wf.ctx, {"phone": "0866 000000"}, "boss")

    again = service()
    assert again.ctx.store.employees.get(asha.employee_id).role == "Dev intern"
    assert again.ctx.store.tasks.get(task.task_id).status is TaskStatus.DONE
    assert again.reports.on_leave(asha, again.ctx.today()) and again.leave.waiting({"role": "founder"})["finished"]
    assert again.interns.latest_review(asha.employee_id).review_id == review.review_id
    assert again.ctx.store.products.get(study.study_id).status is StudyStatus.DONE
    assert again.ctx.store.intakes.get(intake.intake_id).risk_level == "HIGH"
    assert again.ctx.store.intakes.get(call_intake.intake_id).status is IntakeStatus.AWAITING_CALL
    p = get_profile(again.ctx)
    assert (p.legal_name, p.address, p.phone) == ("Vyuha", "Vijayawada", "0866 000000")


def test_service_account_membership_in_postgres(db):
    from command_center.bootstrap import SERVICE_ROLES, ensure_service_member
    from command_center.pg.membership import PgMembershipDirectory

    tenant(db, "org_svc")
    uid = str(uuid.uuid4())
    ensure_service_member({"CC_SERVICE_USER_ID": uid}, "org_svc", None, db)
    ensure_service_member({"CC_SERVICE_USER_ID": uid}, "org_svc", None, db)      # idempotent
    ms = [m for m in PgMembershipDirectory(db).memberships(uid) if m.organization_id == "org_svc"]
    assert len(ms) == 1 and set(SERVICE_ROLES) <= set(ms[0].roles)
    assert "workforce:approve" in ms[0].permissions


def test_letters_persist_and_numbers_cannot_repeat(db):
    from dataclasses import replace

    from command_center.workforce import business_docs, letters
    from command_center.workforce.models import LetterKind
    from command_center.workforce.service import WorkforceService
    from command_center.workforce.base import Context
    from command_center.workforce.store import WorkforceStore

    from .test_workforce import Channels, FakeMailer, Telephony, WhatsApp, settings
    org = ensure_organization(db, "org_letters", "org_letters", "Asia/Kolkata", "INR")
    ch = Channels(Telephony(), WhatsApp(), FakeMailer(), None, "https://x.example", "s" * 24, "a", "v")
    ctx = Context("org_letters", WorkforceStore.postgres(db, org, "org_letters"), settings(), ch)
    wf = WorkforceService(ctx)
    e = wf.reports.add_employee(name="Asha", team="IT", email="asha@x.in", role="Intern")
    body = {"start_date": "2026-01-01", "end_date": "2026-02-01"}
    doc = letters.issue(ctx, e.employee_id, LetterKind.CERTIFICATE, body, "boss")
    back = ctx.store.letters.get(doc.document_id)
    assert back.kind is LetterKind.CERTIFICATE and back.details["start_date"] == "2026-01-01"
    assert "Asha" in letters.render(ctx, back)
    with pytest.raises(Exception):                     # the database is the last guard
        ctx.store.letters.add(replace(doc, document_id=str(uuid.uuid4())))
    quote = business_docs.issue(ctx, LetterKind.QUOTATION, {
        "party_name": "GVS", "items": [{"description": "App", "quantity": "2", "rate": "1500.50"}]}, "boss")
    back = ctx.store.letters.get(quote.document_id)                 # no intern, nested items survive the database
    assert back.employee_id is None and "3,001.00" in business_docs.render(ctx, back)
    assert letters.cancel(ctx, doc.document_id, "boss").cancelled
    assert letters.issue(ctx, e.employee_id, LetterKind.CERTIFICATE, body, "boss").number.endswith("/002")
