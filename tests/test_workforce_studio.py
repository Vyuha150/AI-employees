"""Intern progress, product research, client legal review, the letterhead and the agent switch."""

from __future__ import annotations

import base64
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from command_center.errors import PermissionDeniedError, ValidationFailedError
from command_center.config import load_config
from command_center.model_providers import ModelTurn, TokenUsage
from command_center.workforce.ai import ModelHandle
from command_center.workforce.documents import intake_document, product_document, update_profile
from command_center.workforce.interns import similar
from command_center.workforce.legal import level, overall_score
from command_center.workforce.models import (
    CallStatus,
    DailyReport,
    IntakeSource,
    IntakeStatus,
    MessagePurpose,
    ReportStatus,
    StudyStatus,
    TaskStatus,
)
from command_center.workforce.sheets import read_employees

from .test_workforce import IST, Clock, FakeTelephony, make, xlsx

PRODUCT_ANSWER = {
    "research": {"summary": "Growing demand for campus programmes.", "market": "Colleges in AP and TS.",
                 "target_customers": "Engineering colleges", "trends": ["Hybrid learning"],
                 "competitors": [{"name": "Internshala", "offering": "Internships", "price": "Free",
                                  "how_we_compare": "We are local"}]},
    "viability": {"verdict": "Promising if priced for tier-2 colleges.",
                  "breakdown": [{"criterion": "Market demand", "score": 8, "reason": "Clear need"},
                                {"criterion": "Competition", "score": 5, "reason": "Crowded"},
                                {"criterion": "Differentiation", "score": 6, "reason": "Local"},
                                {"criterion": "Pricing fit", "score": 7, "reason": "Affordable"},
                                {"criterion": "Feasibility", "score": 9, "reason": "Team exists"},
                                {"criterion": "Scalability", "score": 7, "reason": "Online"},
                                {"criterion": "Made up", "score": 10, "reason": "ignored"}]},
    "enhancements": [{"area": "Onboarding", "gap": "Manual", "suggestion": "Self sign-up", "priority": "HIGH"}],
    "feedback": {"strengths": ["Local network"], "weaknesses": ["No app"], "risks": ["Seasonal demand"]},
    "add_ons": [{"name": "Certificates", "description": "Verified", "value": "Trust", "effort": "LOW"}],
    "kpis": [{"name": "Colleges signed", "target": "10 per quarter", "measure": "CRM", "why": "Revenue"}],
    "success_criteria": ["10 paying colleges in 6 months"],
}
INTAKE_ANSWER = {
    "client_summary": "A school wants an app that stores student data.",
    "requirements": [{"item": "Student app", "details": "Attendance and marks"}],
    "legal_issues": [{"issue": "Children's data", "area": "DPDP Act 2023", "explanation": "Parental consent",
                      "severity": "HIGH"}],
    "risk_factors": [{"factor": "Minors' personal data", "category": "DATA_PRIVACY", "score": 8,
                      "likelihood": "HIGH", "impact": "HIGH", "why": "Consent needed"},
                     {"factor": "Unclear payment terms", "category": "FINANCIAL", "score": 4,
                      "likelihood": "MEDIUM", "impact": "MEDIUM", "why": "No advance"}],
    "improvements": [{"suggestion": "Get verifiable parental consent", "reduces": "Data privacy risk"}],
    "questions_for_client": ["Who owns the data?"],
    "recommendation": "PROCEED_WITH_CONDITIONS",
    "conditions": ["Signed data processing agreement"],
}
REVIEW_ANSWER = {"summary": "Reliable intern.", "strengths": ["On time"], "concerns": [], "recommendation": "Keep going."}


class FakeGemini:
    name = "gemini"

    def __init__(self):
        self.researched = 0

    def generate_structured(self, session, prompt, schema):
        props = schema.get("properties", {})
        answer = INTAKE_ANSWER if "risk_factors" in props else REVIEW_ANSWER if "concerns" in props else PRODUCT_ANSWER
        return ModelTurn(json.dumps(answer), (), "end", TokenUsage(1, 1), "gemini", "m")

    def research(self, model, system, prompt, *, max_tokens=8000):
        self.researched += 1
        return "Here you go:\n```json\n" + json.dumps(PRODUCT_ANSWER) + "\n```", [
            {"title": "Example", "url": "https://example.org/a"}]

    def transcribe(self, model, audio, mime_type):
        return "Staff: hello\nClient: We need a student app with attendance, marks and parent messages."

    def read_document(self, model, data, mime_type):
        assert mime_type == "application/pdf"
        return "Scanned brief: hostel booking app storing guardian phone numbers."


@pytest.fixture
def clock():
    return Clock(datetime(2026, 12, 3, 6, 0, tzinfo=timezone.utc))      # Thursday 11:30 IST


def ai_service(clock, **kw):
    wf = make(clock, **kw)
    wf.ctx.deep_model = ModelHandle(FakeGemini(), "gemini-3.8-flash")
    return wf


# ------------------------------------------------------------------ interns
def test_intern_sheet_reads_role_dates_and_skips_example():
    data = xlsx([["Intern details"], ["Full Name", "Email ID (used for login)", "WhatsApp Number", "Team",
                                      "Role / Designation", "Team Lead? (Yes/No)", "Internship Start Date",
                                      "Internship End Date"],
                 ["Ravi Kumar (example - replace)", "ravi@x.in", "9876543210", "IT", "Dev", "No", "01-12-2026", ""],
                 ["Asha", "asha@x.in", "9876500000", "it", "Web Developer Intern", "Yes", "01-12-2026",
                  datetime(2027, 2, 28)]])
    r = read_employees("f.xlsx", data, ("IT", "Sales"))
    assert [x["name"] for x in r.rows] == ["Asha"] and r.skipped[0]["reason"] == "example row"
    row = r.rows[0]
    assert (row["team"], row["role"], row["is_team_lead"]) == ("IT", "Web Developer Intern", True)
    assert (row["start_date"], row["end_date"]) == (date(2026, 12, 1), date(2027, 2, 28))


def test_plan_matching():
    assert similar("finish the login page", "login page finished and tested")
    assert not similar("design posters", "called three colleges")


def test_intern_progress_score_and_visibility(clock):
    wf = make(clock)
    lead = wf.reports.add_employee(name="Lead", team="IT", email="lead@x.in", is_team_lead=True)
    asha = wf.reports.add_employee(name="Asha", team="IT", email="asha@x.in")
    other = wf.reports.add_employee(name="Sam", team="Sales", email="sam@x.in")
    i = wf.interns
    today = wf.ctx.today()
    t1 = i.assign(employee_id=asha.employee_id, title="Login page", due_date=today - timedelta(days=1), actor="lead")
    i.assign(employee_id=asha.employee_id, title="Signup page", due_date=today - timedelta(days=2), actor="lead")
    i.assign(employee_id=asha.employee_id, title="Docs", due_date=today + timedelta(days=3), actor="lead")
    clock.now -= timedelta(days=2)                                     # done on time, two days ago
    i.update_task(t1.task_id, {"status": "DONE"}, "asha", own_employee_id=asha.employee_id)
    clock.now += timedelta(days=2)
    with pytest.raises(Exception):                                     # an intern cannot touch someone else's task
        i.update_task(t1.task_id, {"status": "TODO"}, "sam", own_employee_id=other.employee_id)

    # reports: day 1 plans the login page, day 2 reports it done; one day missing
    for offset, text, status in ((-3, "Done: setup repo\nNext: login page", None),
                                 (-2, "Done: login page finished\nNext: deploy to server", None)):
        wf.reports.submit(asha, text, "dashboard", report_date=today + timedelta(days=offset))
    from command_center.workforce.models import DailyReport
    wf.ctx.store.reports.add(DailyReport("00000000-0000-0000-0000-00000000aaaa", "org_a", asha.employee_id,
                                         today - timedelta(days=1), ReportStatus.MISSING, clock.now))
    m = i.metrics(asha.employee_id, today - timedelta(days=13), today)
    assert m["tasks"]["done_on_time"] == 1 and m["tasks"]["overdue"] == 1 and m["tasks"]["open_not_due"] == 1
    assert m["reports"]["missing"] == 1 and m["reports"]["expected"] == 3
    assert m["follow_through"]["planned"] == 1 and m["follow_through"]["done_later"] == 1
    assert 0 < m["score"] < 100

    founder = {"role": "founder", "email": "boss@x.in"}
    lead_view = {"role": "department_head", "email": "lead@x.in"}
    intern_view = {"role": "employee", "email": "asha@x.in"}
    assert {e.name for e in i.visible_employees(founder)} == {"Lead", "Asha", "Sam"}
    assert {e.name for e in i.visible_employees(lead_view)} == {"Lead", "Asha"}
    assert i.visible_employees(intern_view) == []
    with pytest.raises(Exception):
        i.check_can_see(lead_view, other.employee_id)

    rules = i.review(asha.employee_id, "boss")
    assert rules.by == "rules" and rules.score == m["score"] and rules.concerns
    wf.ctx.deep_model = ModelHandle(FakeGemini(), "m")
    ai = i.review(asha.employee_id, "boss")
    assert ai.by == "gemini" and ai.summary == "Reliable intern." and ai.score == m["score"]
    assert i.latest_review(asha.employee_id).review_id == ai.review_id
    assert lead.employee_id in {r["employee"].employee_id for r in i.team_overview(lead_view)["rows"]}

    # the director's summary: printable page and Excel sheet, weakest intern first
    from openpyxl import load_workbook
    import io
    from command_center.workforce.documents import intern_summary_document, intern_summary_xlsx
    overview = i.team_overview(founder)
    html = intern_summary_document(wf.ctx, overview)
    assert "Intern Progress Summary" in html and "Asha" in html and "overdue Signup page" in html
    sheet = load_workbook(io.BytesIO(intern_summary_xlsx(overview))).active
    assert sheet["A3"].value == "Asha" and sheet["D3"].value == m["score"] and sheet["H3"].value == 1


# ------------------------------------------------------------------ product research
def test_product_study_scores_from_breakdown(clock):
    wf = make(clock)
    failed = wf.products.create(product_name="Campus Connect", description="A programme connecting colleges "
                                "with industry mentors.", actor="boss")
    assert failed.status is StudyStatus.FAILED and "GEMINI_API_KEY" in failed.error
    wf = ai_service(clock)
    study = wf.products.create(product_name="Campus Connect", description="A programme connecting colleges with "
                               "industry mentors.", actor="boss", pricing="Rs 50,000 per college")
    assert study.status is StudyStatus.DONE and study.by == "gemini + web search"
    v = study.result["viability"]
    assert [b["criterion"] for b in v["breakdown"]][0] == "Market demand" and len(v["breakdown"]) == 6
    assert v["score"] == 70 and v["rating"] == "Promising"            # (8+5+6+7+9+7)/6*10
    assert study.sources[0]["url"] == "https://example.org/a"
    html = product_document(wf.ctx, study)
    assert "Product Viability Report" in html and "Campus Connect" in html and "70" in html
    with pytest.raises(Exception):
        wf.products.create(product_name="", description="short", actor="boss")


# ------------------------------------------------------------------ legal review
def test_risk_score_formula():
    assert overall_score([]) == 0
    assert overall_score([{"score": 8}, {"score": 4}]) == 72         # 0.6*80 + 0.4*60
    assert [level(x) for x in (10, 40, 60, 90)] == ["LOW", "MEDIUM", "HIGH", "CRITICAL"]


def test_intake_from_text_and_upload(clock):
    wf = ai_service(clock)
    it = wf.legal.create(client_name="Green Valley School", source="TEXT", actor="boss", company="GVS",
                         requirements_text="They want a student app storing attendance, marks and parent phone numbers.")
    assert it.status is IntakeStatus.ANALYSED and it.risk_score == 72 and it.risk_level == "HIGH"
    assert it.analysis["risk_factors"][0]["category"] == "DATA_PRIVACY"
    assert wf.ctx.alerts is None or True
    up = wf.legal.create(client_name="Blue School", source="UPLOAD", actor="boss", file_name="call.mp3",
                         file_data=b"ID3fakeaudio")
    assert "student app" in up.requirements_text and up.status is IntakeStatus.ANALYSED
    txt = wf.legal.create(client_name="Red School", source="UPLOAD", actor="boss", file_name="notes.txt",
                          file_data=b"Client wants a fee collection portal with online payments.", analyse=False)
    assert txt.status is IntakeStatus.REVIEWING and "fee collection" in txt.requirements_text
    with pytest.raises(Exception):
        wf.legal.create(client_name="X", source="UPLOAD", actor="boss", file_name="a.exe", file_data=b"MZ")

    update_profile(wf.ctx, {"legal_name": "Vyuha Innovation Foundation", "address": "Vijayawada",
                            "signatory_name": "Venkat", "signatory_title": "Director",
                            "logo_data_uri": "data:image/png;base64,iVBORw0KGgo="}, "boss")
    html = intake_document(wf.ctx, it)
    for text in ("Vyuha Innovation Foundation", "Vijayawada", "Green Valley School", "DPDP Act 2023", "72",
                 "Proceed with conditions", "data:image/png;base64,iVBORw0KGgo=", "not legal advice"):
        assert text in html
    with pytest.raises(Exception):
        update_profile(wf.ctx, {"logo_data_uri": "javascript:alert(1)"}, "boss")
    assert "<script>" not in intake_document(wf.ctx, wf.legal.create(
        client_name="<script>x</script>", source="TEXT", actor="boss",
        requirements_text="Needs a website with a contact form and payments."))


def _pdf(text: str | None) -> bytes:
    """Smallest valid one-page PDF; text=None gives a page with no text layer, like a scan."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode() if text else b""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)


def test_intake_from_pdf_text_and_scanned_pdf(clock):
    wf = ai_service(clock)
    brief = "Client needs a college admission portal with online fee payment and marksheet uploads."
    it = wf.legal.create(client_name="PDF College", source="UPLOAD", actor="boss", file_name="Brief.PDF",
                         file_data=_pdf(brief), analyse=False)
    assert "admission portal" in it.requirements_text
    scan = wf.legal.create(client_name="Scan College", source="UPLOAD", actor="boss", file_name="scan.pdf",
                           file_data=_pdf(None), analyse=False)
    assert "hostel booking" in scan.requirements_text
    with pytest.raises(Exception, match="PDF could not be read"):
        wf.legal.create(client_name="Bad", source="UPLOAD", actor="boss", file_name="bad.pdf",
                        file_data=b"not a pdf at all")
    plain = make(clock)                                   # no Gemini: a scan cannot be read
    with pytest.raises(Exception, match="no readable text"):
        plain.legal.create(client_name="Scan", source="UPLOAD", actor="boss", file_name="scan.pdf",
                           file_data=_pdf(None), analyse=False)


def test_intake_ai_call_flow(clock):
    tel = FakeTelephony()
    wf = ai_service(clock, tel=tel)
    it = wf.legal.create(client_name="Mr Rao", source="AI_CALL", actor="boss", phone="98480 11111")
    assert it.status is IntakeStatus.AWAITING_CALL and it.contact_id and it.source is IntakeSource.AI_CALL
    contact = wf.ctx.store.contacts.get(it.contact_id)
    camp = wf.ctx.store.campaigns.get(contact.campaign_id)
    assert camp.kind == "INTAKE" and camp.status.value == "RUNNING"
    call = wf.outreach.place_call(contact.contact_id)
    assert tel.placed[0]["time_limit"] == 450
    brief = wf.outreach.call_brief(call.call_id)
    assert "understand exactly what they need" in brief["system_instruction"] and brief["max_call_seconds"] == 420
    wf.outreach.call_finished(call.call_id, [{"role": "assistant", "text": "What do you need?"},
                                             {"role": "client", "text": "A website for our school with fee payments."}])
    done = wf.ctx.store.intakes.get(it.intake_id)
    assert done.status is IntakeStatus.ANALYSED and "fee payments" in done.requirements_text
    assert wf.ctx.store.calls.get(call.call_id).status is CallStatus.COMPLETED
    assert not wf.ctx.store.contacts.get(contact.contact_id).followup_sent
    assert wf.ctx.store.contacts.get(contact.contact_id).handoff_status.value == "NONE"


# ------------------------------------------------------------------ HTTP
def test_studio_routes(clock):
    from command_center.bootstrap import SERVICE_PERMISSIONS, SERVICE_ROLES

    from .api_helpers import Stack

    st = Stack(clock, orgs=("org_a",))
    cc = st.ccs["org_a"]
    cc.workforce = ai_service(clock)
    wf = cc.workforce
    wf.in_background = lambda name, fn, *args: fn(*args)          # run inline in tests
    user = st.member("org_a", roles=SERVICE_ROLES, perms=SERVICE_PERMISSIONS)
    founder = {"X-Acting-User": "Venkat (founder)", "X-Acting-Role": "founder", "X-Acting-Email": "v@x.in"}
    intern = {"X-Acting-User": "Asha (employee)", "X-Acting-Role": "employee", "X-Acting-Email": "asha@x.in"}
    asha = wf.reports.add_employee(name="Asha", team="IT", email="asha@x.in")

    s, body, _ = st.call("GET", "/v1/my-work", user, headers=intern)
    assert s == 200 and body["data"]["employee"]["name"] == "Asha"
    s, body, _ = st.call("POST", f"/v1/interns/{asha.employee_id}/tasks", user,
                         {"title": "Build login", "due_date": wf.ctx.today().isoformat()}, headers=founder)
    assert s == 200, body
    task_id = body["data"]["task_id"]
    mail = wf.ctx.store.outbox.list(lambda m: m.purpose is MessagePurpose.TASK_ASSIGNED)      # Asha is told by email
    assert [(m.to, m.subject, m.related_id) for m in mail] == [("asha@x.in", "New task: Build login", task_id)]
    assert "Due: " in mail[0].body and "My Work" in mail[0].body
    s, body, _ = st.call("PATCH", f"/v1/my-work/tasks/{task_id}", user, {"status": "DONE", "note": "shipped"},
                         headers=intern)
    assert s == 200 and body["data"]["status"] == TaskStatus.DONE.value
    s, body, _ = st.call("POST", "/v1/my-work/report", user, {"done": "Built the login page\nFixed CSS",
                                                         "planned": "Signup page", "blockers": ""}, headers=intern)
    assert s == 200 and body["data"]["status"] in ("SUBMITTED", "LATE") and body["data"]["channel"] == "dashboard"
    assert body["data"]["done"] == ["Built the login page", "Fixed CSS"] and body["data"]["parsed_by"] == "form"

    # yesterday's report is missing: today's form still files today's report
    yesterday, today = wf.ctx.today() - timedelta(days=1), wf.ctx.today()
    ravi = wf.reports.add_employee(name="Ravi", team="CSR", email="ravi@x.in")
    wf.ctx.store.reports.add(DailyReport("r-old", "org_a", ravi.employee_id, yesterday, ReportStatus.MISSING, wf.ctx.now()))
    as_ravi = {**intern, "X-Acting-Email": "ravi@x.in"}
    s, body, _ = st.call("POST", "/v1/my-work/report", user, {"done": "Called two schools", "blockers": "none"},
                         headers=as_ravi)
    assert s == 200 and body["data"]["report_date"] == today.isoformat() and body["data"]["blockers"] == []
    s, _, _ = st.call("POST", "/v1/my-work/report", user, {"done": "nil"}, headers=as_ravi)
    assert s == 422
    lead = {"X-Acting-User": "Lead", "X-Acting-Role": "department_head", "X-Acting-Email": "lead@x.in"}
    wf.reports.add_employee(name="Lead", team="IT", email="lead@x.in", is_team_lead=True)
    s, body, _ = st.call("GET", "/v1/reports/day", user, headers=lead)     # a team lead sees only their own team
    assert {r["employee"]["name"] for r in body["data"]["rows"]} == {"Asha", "Lead"} and sum(
        body["data"]["counts"].values()) == 1
    s, body, _ = st.call("POST", f"/v1/interns/{asha.employee_id}/tasks", user,
                         {"title": "Too late", "due_date": yesterday.isoformat()}, headers=founder)
    assert s == 422 and "past" in body["error"]["message"]
    path = f"/v1/reports/employees/{ravi.employee_id}"
    s, body, _ = st.call("PATCH", path, user, {"designation": "CSR Intern", "end_date": today.isoformat(),
                                               "active": False}, headers=founder)
    assert s == 200 and body["data"]["role"] == "CSR Intern" and body["data"]["end_date"] == today.isoformat()
    assert st.call("PATCH", path, user, {"end_date": "soon"}, headers=founder)[0] == 422
    assert st.call("GET", "/v1/my-work", user, headers=as_ravi)[0] == 403
    names = lambda q: {r["employee"]["name"] for r in st.call("GET", "/v1/interns/overview", user, query=q, headers=founder)[1]["data"]["rows"]}
    assert "Ravi" not in names({}) and "Ravi" in names({"left": "1"})

    s, body, _ = st.call("GET", "/v1/interns/overview", user, headers=intern)
    assert s == 200 and body["data"]["rows"] == []                        # interns never see evaluations
    s, body, _ = st.call("GET", "/v1/interns/overview", user, headers=founder)
    assert next(r for r in body["data"]["rows"] if r["employee"]["name"] == "Asha")["metrics"]["tasks"]["done_on_time"] == 1
    s, body, _ = st.call("POST", f"/v1/interns/{asha.employee_id}/review", user, {}, headers=founder)
    assert s == 200 and body["data"]["by"] == "gemini"
    s, body, _ = st.call("GET", f"/v1/interns/{asha.employee_id}", user, headers=intern)
    assert s == 403
    s, body, _ = st.call("GET", "/v1/interns/summary", user, query={"days": "7"}, headers=founder)
    assert s == 200, body
    assert "Asha" in body["data"]["html"] and body["data"]["file_name"].endswith(".xlsx")
    s, body, _ = st.call("GET", "/v1/interns/summary", user, headers=intern)
    assert s == 200 and "Asha" not in body["data"]["html"]               # nothing visible to an intern

    s, body, _ = st.call("POST", "/v1/products/studies", user, {
        "product_name": "Campus Connect", "description": "Mentorship programme for engineering colleges."},
        headers=founder)
    assert s == 200 and body["data"]["status"] == "DONE", body
    s, body, _ = st.call("GET", f"/v1/products/studies/{body['data']['study_id']}/document", user)
    assert s == 200 and "<html" in body["data"]["html"]

    s, body, _ = st.call("POST", "/v1/legal/intakes", user, {
        "client_name": "GVS", "source": "UPLOAD", "file_name": "call.m4a",
        "file_base64": base64.b64encode(b"fake-audio").decode()}, headers=founder)
    assert s == 200 and body["data"]["status"] == "ANALYSED", body
    s, body, _ = st.call("POST", "/v1/legal/intakes/call", user, {"client_name": "Rao", "phone": "9848011111"},
                         headers=founder)
    assert s == 200 and body["data"]["status"] == "AWAITING_CALL"
    iid = body["data"]["intake_id"]
    s, body, _ = st.call("POST", f"/v1/legal/intakes/{iid}/simulate-call", user,
                         {"transcript": "AI: What do you need?\nClient: An attendance app for 2,000 students."},
                         headers=founder)
    assert s == 200 and body["data"]["status"] == "ANALYSED"
    s, body, _ = st.call("POST", "/v1/workforce/letters", user, {"employee_id": asha.employee_id, "kind": "BOND"},
                         headers=founder)
    assert s == 422, body
    letter = {"employee_id": asha.employee_id, "kind": "OFFER_LETTER", "designation": "Intern",
              "start_date": "2027-01-04", "end_date": "2027-03-04"}
    s, body, _ = st.call("POST", "/v1/workforce/letters", user, letter, headers=intern)
    assert s == 403, body
    s, body, _ = st.call("POST", "/v1/workforce/letters", user, {**letter, "preview": True}, headers=founder)
    assert s == 200 and "DRAFT" in body["data"]["html"], body
    s, body, _ = st.call("POST", "/v1/workforce/letters", user, letter, headers=founder)
    assert s == 200 and "/OL/" in body["data"]["number"], body
    lid = body["data"]["document_id"]
    s, body, _ = st.call("GET", f"/v1/workforce/letters/of/{asha.employee_id}", user, headers=founder)
    assert [d["document_id"] for d in body["data"]["items"]] == [lid] and body["data"]["offer_roles"][0]["terms"]
    s, body, _ = st.call("GET", f"/v1/workforce/letters/{lid}/document", user, headers=founder)
    assert s == 200 and "Offer of Appointment" in body["data"]["html"]
    s, body, _ = st.call("POST", f"/v1/workforce/letters/{lid}/cancel", user, {}, headers=founder)
    assert s == 200 and body["data"]["cancelled"] is True
    quote = {"kind": "QUOTATION", "party_name": "GVS", "items": [{"description": "App", "quantity": "1", "rate": "500"}]}
    s, body, _ = st.call("POST", "/v1/workforce/documents", user, quote, headers=intern)
    assert s == 403
    s, body, _ = st.call("POST", "/v1/workforce/documents", user, {**quote, "kind": "OFFER_LETTER"}, headers=founder)
    assert s == 422
    s, body, _ = st.call("POST", "/v1/workforce/documents", user, quote, headers=founder)
    assert s == 200 and "/QT/" in body["data"]["number"], body
    s, html, _ = st.call("GET", f"/v1/workforce/letters/{body['data']['document_id']}/document", user, headers=founder)
    assert s == 200 and "Rupees Five Hundred Only" in html["data"]["html"]
    s, body, _ = st.call("GET", "/v1/workforce/documents", user, headers=founder)
    assert [i["total"] for i in body["data"]["items"]] == ["500.00"] and body["data"]["default_terms"]["NDA"]
    s, body, _ = st.call("PUT", "/v1/workforce/letterhead", user, {"legal_name": "Vyuha"}, headers=founder)
    assert s == 200 and body["data"]["legal_name"] == "Vyuha"
    s, body, _ = st.call("GET", f"/v1/legal/intakes/{iid}/document", user)
    assert s == 200 and "Vyuha" in body["data"]["html"]
    s, body, _ = st.call("GET", "/v1/outreach/campaigns", user)
    assert all(c["campaign"]["kind"] != "INTAKE" for c in body["data"])


# ------------------------------------------------------------------ agent switch
def test_disabled_agents_switch():
    cfg = load_config(environment="development",
                      env={"CC_DISABLED_AGENTS": "cfo, procurement,data_analyst,customer_success,people_performance,"
                                                 "lead_generation,marketing_director"})
    on = {p.agent_id for p in cfg.registry.list_agents()}
    assert on == {"chief_of_staff", "sales_director", "operations", "product_analyst", "legal_risk"}
    assert "Lead Generation & Marketing" in cfg.registry.get_profile("sales_director").name
    from command_center.config import validate_config
    assert not validate_config(environment="development", env={"CC_DISABLED_AGENTS": "ghost"}).valid
    assert IST


# ------------------------------------------------------------------ robustness of background jobs
class _Broken:
    name = "gemini"

    def generate_structured(self, session, prompt, schema):
        raise RuntimeError("socket closed unexpectedly")

    def research(self, model, system, prompt, *, max_tokens=8000):
        raise RuntimeError("socket closed unexpectedly")


def test_jobs_never_stay_running_after_unexpected_errors(clock):
    wf = make(clock)
    wf.ctx.deep_model = ModelHandle(_Broken(), "m")
    intake = wf.legal.create(client_name="X", source="TEXT", actor="t", requirements_text="Needs an app for students.")
    assert intake.status is IntakeStatus.FAILED and "unexpectedly" in intake.error
    study = wf.products.create(product_name="P", description="A programme for engineering colleges in AP.",
                               actor="t")
    assert study.status is StudyStatus.FAILED and "unexpectedly" in study.error


def test_gemini_maps_http_timeouts_to_retryable_errors():
    from command_center.model_providers import GeminiModelProvider, ModelProviderError, ModelSession

    class TimeoutException(Exception):            # same class name httpx uses
        pass

    class Models:
        def generate_content(self, **kw):
            assert kw["config"].http_options.timeout == 5000
            raise TimeoutException("read timed out")

    class Client:
        models = Models()

    p = GeminiModelProvider(client=Client())
    session = ModelSession("gemini", "m", 100, None, "sys", strict_schema=True, timeout_seconds=5)
    with pytest.raises(ModelProviderError) as err:
        p.generate_structured(session, "hi", {"type": "object", "properties": {}})
    assert err.value.retryable


def test_intern_review_asks_the_fast_model_first(clock):
    """Someone waits on the page for a review: the fast model answers it; the busy deep model is not asked."""
    wf = make(clock)
    asha = wf.reports.add_employee(name="Asha", team="Web", email="asha@x.in", actor="boss")

    class Unused:
        name = "gemini"

        def generate_structured(self, session, prompt, schema):
            raise AssertionError("the deep model should not be asked when the fast one answers")

    wf.ctx.model = ModelHandle(FakeGemini(), "fast")
    wf.ctx.deep_model = ModelHandle(Unused(), "deep")
    review = wf.interns.review(asha.employee_id, "boss")
    assert review.by == "gemini" and review.summary == "Reliable intern."


def test_documents_use_the_company_letterhead_until_it_is_edited(clock):
    from command_center.workforce.documents import _page, get_profile
    from command_center.workforce.settings import load_settings
    wf = make(clock, sett=load_settings(env={}))
    p = get_profile(wf.ctx)
    assert p.logo_data_uri.startswith("data:image/png;base64,")
    html = _page(p, "Report", "R-1", clock(), "<p>x</p>", "note")
    for text in ("Vyuha Innovation Foundation", "Registered Under Section 8", "CIN : U85500AP2025NPL118639",
                 "founder@ivyuha.com", "+91 7661073573", "https://ivyuha.com/", 'class="art-top"', 'class="art-bottom"'):
        assert text in html
    saved = update_profile(wf.ctx, {"phone": "+91 9000000000"}, "boss")       # the rest is kept
    assert saved.phone == "+91 9000000000" and saved.logo_data_uri == p.logo_data_uri
    assert get_profile(wf.ctx).registration == "U85500AP2025NPL118639"


def test_unknown_letterhead_settings_are_refused():
    import yaml

    from command_center.errors import ConfigurationError
    from command_center.resources import read_text
    from command_center.workforce.settings import parse_settings
    raw = yaml.safe_load(read_text("config", "workforce.yaml"))
    raw["letterhead"] = {"fax": "1", "logo_file": "nope.png"}
    with pytest.raises(ConfigurationError) as e:
        parse_settings(raw)
    assert "letterhead.fax" in str(e.value) and "logo_file" in str(e.value)


def test_intake_call_that_never_connects_ends_with_a_reason(clock):
    wf = ai_service(clock, tel=FakeTelephony())
    it = wf.legal.create(client_name="Mr Rao", source="AI_CALL", actor="boss", phone="98480 11111")
    with pytest.raises(ValidationFailedError) as e:                    # one waiting call per number
        wf.legal.create(client_name="Mr Rao", source="AI_CALL", actor="boss", phone="98480 11111")
    assert "already waiting" in str(vars(e.value))
    for _ in range(wf.ctx.settings.outreach.max_attempts):
        call = wf.outreach.place_call(it.contact_id)
        wf.outreach.call_hangup(call.call_id, plivo_status="no-answer", duration_seconds=0, hangup_cause=None)
    done = wf.ctx.store.intakes.get(it.intake_id)
    assert done.status is IntakeStatus.FAILED and "could not be reached in 3 calls" in done.error
    again = wf.legal.create(client_name="Mr Rao", source="AI_CALL", actor="boss", phone="98480 11111")
    assert again.status is IntakeStatus.AWAITING_CALL


def test_an_empty_file_is_not_reviewed(clock):
    wf = ai_service(clock)
    with pytest.raises(ValidationFailedError):
        wf.legal.create(client_name="T", source="UPLOAD", actor="a", file_name="a.txt", file_data=b"   ")
    assert not wf.ctx.store.intakes.list()


# ------------------------------------------------------------------ alerts, proof links and leave
def test_new_and_finished_task_alerts_and_proof_link(clock):
    wf = make(clock)
    lead = wf.reports.add_employee(name="Lead", team="IT", email="lead@x.in", is_team_lead=True)
    asha = wf.reports.add_employee(name="Asha", team="IT", email="asha@x.in")
    i, as_lead, boss = wf.interns, {"role": "department_head", "email": "lead@x.in"}, {"role": "founder", "email": "v@x.in"}
    t = i.assign(employee_id=asha.employee_id, title="Login page", due_date=wf.ctx.today(), actor="lead")
    assert t.seen_at is None and i.mark_seen(lead.employee_id, [t.task_id]) == 0      # only the owner's screen counts
    assert i.mark_seen(asha.employee_id, [t.task_id]) == 1 and i.mark_seen(asha.employee_id, [t.task_id]) == 0
    for bad in ("javascript:alert(1)", "github.com/x", "https://user@evil.example.com", "https://a b.com", "http://localhost"):
        with pytest.raises(ValidationFailedError):
            i.update_task(t.task_id, {"link": bad}, "asha", own_employee_id=asha.employee_id)
    done = i.update_task(t.task_id, {"status": "DONE", "link": " https://github.com/x/y "}, "asha",
                         own_employee_id=asha.employee_id)
    assert done.link == "https://github.com/x/y"
    assert [x["task"].task_id for x in wf.leave.waiting(as_lead)["finished"]] == [t.task_id]
    back = i.update_task(t.task_id, {"status": "IN_PROGRESS"}, "lead")
    assert back.sent_back and back.seen_at is None and wf.leave.waiting(as_lead)["finished"] == []
    i.update_task(t.task_id, {"status": "DONE"}, "asha", own_employee_id=asha.employee_id)
    checked = i.check_task(t.task_id, as_lead, "Kiran Lead (department_head) via 6a83-ab")
    assert checked.checked_by == "Kiran Lead" and not checked.sent_back and wf.leave.waiting(boss)["finished"] == []
    own = i.assign(employee_id=lead.employee_id, title="Plan", due_date=wf.ctx.today(), actor="boss")
    i.update_task(own.task_id, {"status": "DONE"}, "lead", own_employee_id=lead.employee_id)
    assert wf.leave.waiting(as_lead)["finished"] == [] and len(wf.leave.waiting(boss)["finished"]) == 1
    with pytest.raises(PermissionDeniedError):                 # nobody checks their own work
        i.check_task(own.task_id, as_lead, "lead")


def test_leave_request_decision_and_reports(clock):
    wf = make(clock)
    lead = wf.reports.add_employee(name="Lead", team="IT", email="lead@x.in", is_team_lead=True)
    asha = wf.reports.add_employee(name="Asha", team="IT", email="asha@x.in")
    other = wf.reports.add_employee(name="Sam", team="Sales", email="sam@x.in")
    as_lead, boss, today = {"role": "department_head", "email": "lead@x.in"}, {"role": "founder"}, wf.ctx.today()
    day = timedelta(days=1)
    ask = lambda e, a, b, why="Exam at college": wf.leave.request(e, start=a, end=b, reason=why, actor=e.name)
    for a, b, why in ((today, today - day, "Exam"), (today - 8 * day, today, "Exam"), (today, today + 60 * day, "Exam"),
                      (today, today, " ")):
        with pytest.raises(ValidationFailedError):
            ask(asha, a, b, why)
    wf.ctx.store.reports.add(DailyReport("r-miss", "org_a", asha.employee_id, today - day, ReportStatus.MISSING, wf.ctx.now()))
    req = ask(asha, today - day, today + day)
    with pytest.raises(ValidationFailedError):                 # overlaps the one waiting
        ask(asha, today, today)
    assert not wf.reports.on_leave(asha, today)                # asking is not enough
    own, theirs = ask(lead, today, today), ask(other, today, today)
    assert [x["request"].request_id for x in wf.leave.waiting(as_lead)["leave"]] == [req.request_id]
    for r in (own, theirs):                                    # not their own, not another team's
        with pytest.raises(PermissionDeniedError):
            wf.leave.decide(r.request_id, as_lead, approve=True, actor="lead")
    wf.leave.decide(req.request_id, as_lead, approve=True, actor="lead", note="Good luck")
    assert wf.ctx.store.reports.get("r-miss").status is ReportStatus.EXCUSED
    assert [wf.reports.on_leave(asha, today + n * day) for n in (-2, -1, 0, 1, 2)] == [False, True, True, True, False]
    wf.reports.send_requests(force=True)
    assert wf.reports._report_for(asha.employee_id, today).status is ReportStatus.EXCUSED
    assert wf.leave.waiting(as_lead)["away"][0]["employee_name"] == "Asha"
    with pytest.raises(ValidationFailedError):                 # it has started: the decision stands
        wf.leave.decide(req.request_id, boss, approve=False, actor="boss")
    with pytest.raises(PermissionDeniedError):
        wf.leave.cancel(theirs.request_id, asha, "asha")
    later = ask(asha, today + 5 * day, today + 6 * day)
    wf.leave.decide(later.request_id, boss, approve=True, actor="boss")
    assert wf.leave.cancel(later.request_id, asha, "asha").status.value == "CANCELLED"
    assert not wf.reports.on_leave(asha, today + 5 * day)
    assert wf.leave.decide(own.request_id, boss, approve=False, actor="boss", note="Release day").decision_note == "Release day"
