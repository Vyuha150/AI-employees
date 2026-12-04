"""The two operational AI employees: the client caller and the daily report collector."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from importlib import resources

import pytest
import yaml

from command_center.model_providers import ModelTurn, TokenUsage
from command_center.workforce.ai import ModelHandle, classify_call, parse_report
from command_center.workforce.base import Context
from command_center.workforce.channels import (
    Channels,
    Mailer,
    SendResult,
    Telephony,
    WhatsApp,
    parse_whatsapp_webhook,
    sign,
    verify_meta_signature,
    verify_signed,
)
from command_center.workforce.models import (
    CallOutcome,
    CallStatus,
    CampaignStatus,
    Channel,
    ContactStatus,
    DeliveryStatus,
    InterestReason,
    ReportStatus,
)
from command_center.workforce.service import WorkforceService
from command_center.workforce.settings import parse_settings
from command_center.workforce.sheets import normalize_phone, read_contacts, read_employees
from command_center.workforce.store import WorkforceStore

IST = timezone(timedelta(hours=5, minutes=30))


class Clock:
    def __init__(self, when: datetime):
        self.now = when

    def __call__(self) -> datetime:
        return self.now

    def set(self, h: int, m: int = 0, day_offset: int = 0) -> None:
        base = self.now.astimezone(IST)
        self.now = (base.replace(hour=h, minute=m, second=0, microsecond=0) + timedelta(days=day_offset)).astimezone(
            timezone.utc)


class FakeTelephony(Telephony):
    name = "plivo"
    simulated = False

    def __init__(self):
        self.placed: list[dict] = []

    def place_call(self, **kw) -> SendResult:
        self.placed.append(kw)
        return SendResult(True, provider_id=f"plivo-{len(self.placed)}")


class FakeMailer(Mailer):
    simulated = False

    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

    def send(self, to: str, subject: str, body: str) -> SendResult:
        self.sent.append((to, subject, body))
        return SendResult(True, provider_id=f"mail-{len(self.sent)}")


def settings(**contacts):
    raw = yaml.safe_load(resources.files("command_center").joinpath("resources/config/workforce.yaml").read_text())
    raw["contacts"] = {
        "director": {"name": "Director", "phone": "+919800000001", "email": "director@example.org"},
        "telecaller": {"name": "Telecaller", "phone": "+919800000002", "email": "telecaller@example.org"},
        **contacts,
    }
    raw["outreach"]["pitch"] = "We run CSR programmes with colleges."
    return parse_settings(raw)


def make(clock, *, tel=None, mail=None, model=None, sett=None) -> WorkforceService:
    ch = Channels(tel or Telephony(), WhatsApp(), mail or FakeMailer(), None, "https://cc.example.org",
                  "webhook-secret-0123456789", "app-secret", "verify-me")
    return WorkforceService(Context("org_a", WorkforceStore.in_memory(), sett or settings(), ch, model=model,
                                    clock=clock))


def xlsx(rows) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    for r in rows:
        wb.active.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


CLIENTS = xlsx([
    ["Client list - December"],
    ["Name", "Company", "Mobile Number", "Email"],
    ["Ravi Kumar", "Acme", "98480 22334", "ravi@acme.in"],
    ["Sita", "Beta", "+91 90000 11111", None],
    ["Dup", "Beta", "9000011111", None],
    ["Bad", "X", "12345", None],
])


@pytest.fixture
def clock():
    return Clock(datetime(2026, 12, 3, 6, 0, tzinfo=timezone.utc))      # Thursday 11:30 IST


# ------------------------------------------------------------------ sheets
def test_phone_normalisation():
    assert normalize_phone("98480 22334") == "+919848022334"
    assert normalize_phone("091-98480-22334") == "+919848022334"
    assert normalize_phone(9848022334.0) == "+919848022334"
    assert normalize_phone("12345") is None


def test_contact_sheet_finds_header_and_reports_bad_rows():
    res = read_contacts("clients.xlsx", CLIENTS)
    assert [r["phone"] for r in res.rows] == ["+919848022334", "+919000011111"]
    assert len(res.skipped) == 2
    csv = b"name,phone\nA,9848022334\n"
    assert read_contacts("c.csv", csv).rows[0]["name"] == "A"


def test_employee_sheet_matches_teams():
    data = b"Name,Team,WhatsApp,Email,Team Lead\nAsha,sales,9811111111,asha@x.org,yes\nBen,it,,ben@x.org,\n"
    res = read_employees("e.csv", data, ("IT", "Sales"))
    assert [(r["name"], r["team"]) for r in res.rows] == [("Asha", "Sales"), ("Ben", "IT")]


# ------------------------------------------------------------------ client caller
def test_campaign_flow_simulated_calls(clock):
    wf = make(clock)
    out = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="Devesh")
    camp = out["campaign"]
    assert camp.status is CampaignStatus.DRAFT and len(out["skipped_rows"]) == 2
    assert len(wf.ctx.store.contacts.list()) == 2
    wf.outreach.approve(camp.campaign_id, "Director")
    ravi, sita = sorted(wf.ctx.store.contacts.list(), key=lambda c: c.row_number)

    call = wf.outreach.simulate_call(ravi.contact_id, "AI: Hello\nClient: What is the price for this?", "Devesh")
    assert call.outcome is CallOutcome.INTERESTED
    ravi = wf.ctx.store.contacts.get(ravi.contact_id)
    assert ravi.interest_reason is InterestReason.PRICE and ravi.status is ContactStatus.DONE
    assert ravi.handoff_status is not None
    sent_to = [m.to for m in wf.ctx.store.outbox.list()]
    assert "telecaller@example.org" in sent_to                          # WhatsApp has no template -> email

    wf.outreach.simulate_call(sita.contact_id, "Client: Not interested, please don't call me again", "Devesh")
    sita = wf.ctx.store.contacts.get(sita.contact_id)
    assert sita.status in (ContactStatus.DONE, ContactStatus.DO_NOT_CALL)
    assert wf.ctx.store.campaigns.get(camp.campaign_id).status is CampaignStatus.COMPLETED


def test_dialer_respects_hours_limits_and_signs_urls(clock):
    tel = FakeTelephony()
    wf = make(clock, tel=tel)
    camp = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="a")["campaign"]
    assert wf.outreach.dial_due()["placed"] == 0                       # still a draft
    wf.outreach.approve(camp.campaign_id, "Director")
    clock.set(21)
    assert "outside calling hours" in wf.outreach.dial_due()["reason"]
    clock.set(11)
    res = wf.outreach.dial_due()
    assert res["placed"] == 2 and len(tel.placed) == 2
    url = tel.placed[0]["answer_url"]
    call_id = url.split("call_id=")[1].split("&")[0]
    assert verify_signed("webhook-secret-0123456789", call_id, url.split("sig=")[1])

    wf.outreach.call_hangup(call_id, plivo_status="no-answer", duration_seconds=0, hangup_cause="NO_ANSWER")
    call = wf.ctx.store.calls.get(call_id)
    assert call.outcome is CallOutcome.NO_ANSWER
    c = wf.ctx.store.contacts.get(call.contact_id)
    assert c.status is ContactStatus.RETRY and c.next_attempt_at > clock()


def test_voice_bot_transcript_decides_outcome(clock):
    tel = FakeTelephony()
    wf = make(clock, tel=tel)
    camp = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="a")["campaign"]
    wf.outreach.approve(camp.campaign_id, "Director")
    call_id = wf.outreach.dial_due()["call_ids"][0]
    wf.outreach.call_answered(call_id, "plivo-1")
    brief = wf.outreach.call_brief(call_id)
    assert "AI assistant" in brief["system_instruction"] and "end_call" in brief["system_instruction"]
    wf.outreach.call_finished(call_id, [{"role": "assistant", "text": "Hi"},
                                        {"role": "client", "text": "Can you show me a demo next week?"}],
                              duration_seconds=70)
    wf.outreach.call_hangup(call_id, plivo_status="completed", duration_seconds=72, hangup_cause="NORMAL")
    call = wf.ctx.store.calls.get(call_id)
    assert call.outcome is CallOutcome.INTERESTED and call.status is CallStatus.COMPLETED
    assert wf.ctx.store.contacts.get(call.contact_id).interest_reason is InterestReason.DEMO


def test_gemini_verdict_is_used_and_bad_answers_fall_back():
    class Fake:
        name = "gemini"

        def __init__(self, text):
            self.text = text

        def generate_structured(self, session, prompt, schema):
            return ModelTurn(self.text, (), "end", TokenUsage(1, 1), "gemini", "m")

    good = ModelHandle(Fake(json.dumps({"outcome": "INTERESTED", "interest_reason": "CALL_BACK",
                                        "summary": "Call back Monday", "callback_time": "Monday 11am"})), "m")
    v = classify_call(good, [{"role": "client", "text": "busy now"}], "Ravi")
    assert (v.outcome, v.interest_reason, v.by) == (CallOutcome.INTERESTED, InterestReason.CALL_BACK, "gemini")
    bad = ModelHandle(Fake("sorry, no"), "m")
    assert classify_call(bad, [{"role": "client", "text": "how much does it cost"}], "Ravi").by == "rules"
    r = parse_report(None, "Done: fixed the login page\nTomorrow: deploy\nBlocker: waiting for server access", "A", "IT")
    assert r.is_report and r.blockers


# ------------------------------------------------------------------ daily reports
def test_report_cycle_request_submit_remind_escalate(clock):
    mail = FakeMailer()
    wf = make(clock, mail=mail)
    r = wf.reports
    asha = r.add_employee(name="Asha", team="Sales", phone="+919811111111", email="asha@x.org", is_team_lead=True,
                          actor="a")
    ben = r.add_employee(name="Ben", team="Sales", email="ben@x.org", actor="a")
    r.add_employee(name="Cara", team="IT", email="cara@x.org", actor="a")

    clock.set(17, 0)
    assert r.send_requests() is None                                    # too early
    clock.set(17, 35)
    assert r.send_requests()["requested"] == 3
    assert r.send_requests() is None                                    # once per day
    assert len(mail.sent) == 3

    got = wf.receive(Channel.WHATSAPP, "+919811111111", "Completed 3 client meetings. Tomorrow: proposals.")
    assert got["handled_as"] == "daily_report"
    got = wf.receive(Channel.EMAIL, "cara@x.org", "ok")
    assert got["handled_as"] == "not_a_report"

    clock.set(19, 40)
    assert r.send_reminders()["reminded"] == 2
    clock.set(9, 5, day_offset=1)
    esc = r.escalate()
    assert sorted(esc["missing"]) == ["Ben", "Cara"]
    day = wf.ctx.store.reports.list(lambda x: x.employee_id == ben.employee_id)[0]
    assert day.status is ReportStatus.MISSING
    assert any(m[0] == "director@example.org" for m in mail.sent)
    assert any(m[0] == "asha@x.org" and "Ben" in m[2] for m in mail.sent)     # team lead first
    assert r.day_view(day.report_date)["counts"]["SUBMITTED"] == 1
    assert asha.is_team_lead


def test_nobody_to_notify_is_recorded(clock):
    sett = settings(telecaller={"name": "PLACEHOLDER", "phone": None, "email": None})
    wf = make(clock, sett=sett)
    camp = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="a")["campaign"]
    wf.outreach.approve(camp.campaign_id, "Director")
    c = sorted(wf.ctx.store.contacts.list(), key=lambda c: c.row_number)[0]
    wf.outreach.simulate_call(c.contact_id, "Client: please call me back tomorrow", "a")
    skipped = [m for m in wf.ctx.store.outbox.list() if m.status is DeliveryStatus.SKIPPED]
    assert any("no phone or email" in (m.error or "") for m in skipped)
    assert "contacts.telecaller" in wf.overview()["settings"]["unresolved_placeholders"]


# ------------------------------------------------------------------ webhooks
def test_signatures():
    assert verify_signed("s", "call_1", sign("s", "call_1"))
    assert not verify_signed("s", "call_2", sign("s", "call_1"))
    body = b'{"a":1}'
    good = "sha256=" + hmac.new(b"app", body, hashlib.sha256).hexdigest()
    assert verify_meta_signature("app", body, good)
    assert not verify_meta_signature("app", body + b" ", good)
    payload = {"entry": [{"changes": [{"value": {"messages": [
        {"from": "919811111111", "id": "wamid.1", "type": "text", "text": {"body": "hello"}}]}}]}]}
    assert parse_whatsapp_webhook(payload)[0]["from"] == "+919811111111"


def test_voice_endpoints(clock):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from command_center.workforce.voice import create_voice_app
    tel = FakeTelephony()
    wf = make(clock, tel=tel)
    camp = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="a")["campaign"]
    wf.outreach.approve(camp.campaign_id, "Director")
    wf.reports.add_employee(name="Asha", team="Sales", phone="+919811111111", actor="a")
    wf.outreach.dial_due()
    client = TestClient(create_voice_app(lambda: wf, {}))
    answer = tel.placed[0]["answer_url"].replace("https://cc.example.org", "")
    r = client.post(answer, data={"CallUUID": "plivo-1"})
    assert r.status_code == 200 and "<Stream" in r.text and "wss://cc.example.org/voice/plivo/ws" in r.text
    assert client.post(answer.replace("sig=", "sig=x"), data={}).status_code == 403
    hang = tel.placed[1]["hangup_url"].replace("https://cc.example.org", "")
    assert client.post(hang, data={"CallStatus": "busy", "Duration": "0"}).status_code == 204

    assert client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "verify-me",
                                                    "hub.challenge": "42"}).text == "42"
    body = json.dumps({"entry": [{"changes": [{"value": {"messages": [
        {"from": "919811111111", "id": "wamid.9", "type": "text",
         "text": {"body": "Finished the client deck. Tomorrow: follow-ups."}}]}}]}]}).encode()
    sig = "sha256=" + hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
    assert client.post("/webhooks/whatsapp", content=body, headers={"x-hub-signature-256": "sha256=bad"}).status_code == 403
    assert client.post("/webhooks/whatsapp", content=body, headers={"x-hub-signature-256": sig}).status_code == 200
    assert wf.ctx.store.inbox.list()[0].handled_as == "daily_report"


# ------------------------------------------------------------------ HTTP routes (service account)
def test_routes_through_http_api(clock):
    from .api_helpers import Stack
    from command_center.bootstrap import SERVICE_PERMISSIONS, SERVICE_ROLES

    st = Stack(clock, orgs=("org_a",))
    cc = st.ccs["org_a"]
    cc.workforce = make(clock)
    user = st.member("org_a", roles=SERVICE_ROLES, perms=SERVICE_PERMISSIONS)
    hdr = {"X-Acting-User": "Devesh (founder)"}
    s, body, _ = st.call("POST", "/v1/outreach/campaigns", user, {
        "name": "Dec", "file_name": "c.xlsx", "file_base64": base64.b64encode(CLIENTS).decode()}, headers=hdr)
    assert s == 200, body
    cid = body["data"]["campaign"]["campaign_id"]
    s, body, _ = st.call("POST", f"/v1/outreach/campaigns/{cid}/approve", user, {}, headers=hdr)
    assert s == 200, body
    s, body, _ = st.call("GET", "/v1/outreach/contacts", user, query={"campaign_id": cid})
    contacts = body["data"]
    s, body, _ = st.call("POST", f"/v1/outreach/contacts/{contacts[0]['contact_id']}/simulate-call", user,
                         {"transcript": "Client: send me the price list"}, headers=hdr)
    assert s == 200, body
    s, body, _ = st.call("GET", "/v1/outreach/leads", user)
    assert len(body["data"]) == 1
    s, body, _ = st.call("GET", "/v1/workforce/overview", user)
    assert s == 200 and "agents" in body["data"]

    reader = st.member("org_a", roles=("VIEWER",), perms=["workforce:read"])
    s, _, _ = st.call("POST", f"/v1/outreach/campaigns/{cid}/pause", reader, {})
    assert s == 403
