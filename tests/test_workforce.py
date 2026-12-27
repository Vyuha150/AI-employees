"""The two operational AI employees: the client caller and the daily report collector."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import io
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from importlib import resources

import pytest
import yaml

from command_center.errors import ValidationFailedError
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
    MessagePurpose,
    ReportStatus,
)
from command_center.workforce.reports import subject_day
from command_center.workforce.service import WorkforceService
from command_center.workforce.settings import parse_settings
from command_center.workforce.sheets import match_team, normalize_phone, read_contacts, read_employees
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
    raw["whatsapp_enabled"] = True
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


def test_voice_call_session_builds_without_a_call(clock):
    pytest.importorskip("pipecat")
    from command_center.workforce.voice import CallSession
    tel = FakeTelephony()
    wf = make(clock, tel=tel)
    camp = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="a")["campaign"]
    wf.outreach.approve(camp.campaign_id, "Director")
    call_id = wf.outreach.dial_due()["call_ids"][0]
    brief = wf.outreach.call_brief(call_id)

    class FakeSocket:                                     # never used: nothing is run
        client_state = None
        application_state = None

    import asyncio

    async def build():                                    # pipecat objects are created inside an event loop
        return CallSession(FakeSocket(), call_id, {"stream_id": "st-1", "call_id": "plivo-1"}, brief,
                           {"GEMINI_API_KEY": "not-a-real-key"})
    s = asyncio.run(build())
    names = [type(p).__name__ for p in s.pipeline.processors]
    assert any("GeminiLive" in n for n in names)
    assert s.tools.standard_tools[0].name == "end_call"
    s.add_turn("client", {"content": "  What is the price?  "})
    s.add_turn("assistant", {"content": [{"type": "text", "text": "It starts at ten thousand."}]})
    s.add_turn("client", {"content": ""})
    assert s.transcript == [{"role": "client", "text": "What is the price?"},
                            {"role": "assistant", "text": "It starts at ten thousand."}]
    wf.outreach.call_finished(call_id, s.transcript, duration_seconds=40)
    assert wf.ctx.store.calls.get(call_id).outcome is CallOutcome.INTERESTED


def test_silent_call_is_retried(clock):
    tel = FakeTelephony()
    wf = make(clock, tel=tel)
    camp = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="a")["campaign"]
    wf.outreach.approve(camp.campaign_id, "Director")
    call_id = wf.outreach.dial_due()["call_ids"][0]
    call = wf.outreach.call_finished(call_id, [], duration_seconds=5)
    assert wf.ctx.store.contacts.get(call.contact_id).status is ContactStatus.RETRY


@pytest.mark.parametrize("text, done, planned, blockers", [
    ("Done: met 3 colleges. Tomorrow: send proposals. Blocker: waiting for brochure print.",
     ["met 3 colleges"], ["send proposals"], ["waiting for brochure print"]),
    ("1. Fixed login page; deployed staging\n2. Payment page\n3. None",
     ["Fixed login page", "deployed staging"], ["Payment page"], []),
    ("Completed:\n- client deck\n- 2 calls\nPlan:\n- follow ups\nIssues: no",
     ["client deck", "2 calls"], ["follow ups"], []),
    ("Visited two schools and collected feedback forms today", ["Visited two schools and collected feedback forms today"],
     [], []),
])
def test_report_rules_reader(text, done, planned, blockers):
    r = parse_report(None, text, "A", "Sales")
    assert r.is_report and list(r.done) == done and list(r.planned) == planned and list(r.blockers) == blockers
    assert r.summary


GMAIL_REPLY = (b"From: Asha <asha@x.org>\r\nTo: reports@vyuha.org\r\nSubject: Re: Daily report for 03 Dec\r\n"
               b"Message-ID: <a1@mail.gmail.com>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
               b"Done: 3 college visits\r\nTomorrow: proposals\r\n\r\nOn Wed, 3 Dec 2026 at 17:30, Vyuha <reports@\r\n"
               b"vyuha.org> wrote:\r\n> Hi Asha, please reply with today's work report\r\n")
OUTLOOK_REPLY = (b"From: Ben <BEN@x.org>\r\nSubject: RE: Daily report\r\nMessage-ID: <b2@outlook>\r\n"
                 b"Content-Type: text/plain\r\n\r\nFixed the payment page; deployed to staging\r\n\r\n"
                 b"From: Vyuha <reports@vyuha.org>\r\nSent: Wednesday, December 3, 2026 5:30 PM\r\n"
                 b"Subject: Daily report\r\n\r\nHi Ben, please reply with today's work report\r\n")
HTML_REPLY = (b"From: cara@x.org\r\nSubject: Re: report\r\nMessage-ID: <c3@x>\r\nContent-Type: text/html\r\n\r\n"
              b"<div>Done: social media posts &amp; 2 reels</div><div>Next: campus event plan</div>"
              b"<div class=gmail_quote>On Wed wrote:</div>")


class FakeImap:
    boxes: dict = {}

    def __init__(self, host, port, ssl_context=None):
        self.msgs = FakeImap.boxes
        self.seen: set = set()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, password):
        pass

    def select(self, box):
        pass

    def search(self, charset, criterion):
        return "OK", [b" ".join(k for k in self.msgs if k not in self.seen)]

    def fetch(self, num, what):
        return "OK", [(b"1 (RFC822)", self.msgs[num]), b")"]

    def store(self, num, flags, flag):
        self.seen.add(num)


def test_email_replies_are_read_as_reports(clock, monkeypatch):
    from command_center.workforce import channels as chmod
    from command_center.workforce.channels import ImapInbox, strip_quoted
    FakeImap.boxes = {b"1": GMAIL_REPLY, b"2": OUTLOOK_REPLY, b"3": HTML_REPLY,
                      b"4": b"From: spam@x.com\r\nSubject: offer\r\nMessage-ID: <s@x>\r\n\r\nBuy cheap things now please\r\n"}
    monkeypatch.setattr(chmod.imaplib, "IMAP4_SSL", FakeImap)
    wf = make(clock)
    wf.ctx.channels.inbox = ImapInbox("imap.example.org", 993, "reports@vyuha.org", "pw")
    for name, email_ in (("Asha", "asha@x.org"), ("Ben", "ben@x.org"), ("Cara", "cara@x.org")):
        wf.reports.add_employee(name=name, team="Sales", email=email_, actor="a")
    clock.set(17, 35)
    wf.reports.send_requests()
    clock.set(18, 0)
    assert wf.poll_email() == {"emails": 4}
    assert wf.poll_email() is None                                   # not again within 5 minutes
    reps = {wf.ctx.store.employees.get(r.employee_id).name: r for r in wf.ctx.store.reports.list()}
    assert reps["Asha"].status is ReportStatus.SUBMITTED and list(reps["Asha"].planned) == ["proposals"]
    assert "wrote" not in (reps["Asha"].raw_text or "")
    assert list(reps["Ben"].done) == ["Fixed the payment page", "deployed to staging"]
    assert "please reply" not in (reps["Ben"].raw_text or "")
    assert list(reps["Cara"].done) == ["social media posts & 2 reels"]
    spam = [m for m in wf.ctx.store.inbox.list() if m.sender == "spam@x.com"][0]
    assert spam.handled_as == "ignored"
    assert strip_quoted("ok\n\nSent from my iPhone") == "ok"


# ------------------------------------------------------------------ found in the demo run
def test_one_line_transcript_keeps_the_clients_words():
    from command_center.workforce.outreach import parse_transcript
    turns = parse_transcript("AI: Hello, this is Alex from Vyuha. Client: Yes, we need a website, send details.")
    assert turns == [{"role": "assistant", "text": "Hello, this is Alex from Vyuha."},
                     {"role": "client", "text": "Yes, we need a website, send details."}]
    # a colon inside what someone says is not a new speaker
    assert parse_transcript("AI: hi\nClient: tell the agent: call later")[1]["text"] == "tell the agent: call later"


def test_summary_and_followup_wording_without_a_telecaller(clock):
    class Fake:
        name = "gemini"

        def generate_structured(self, session, prompt, schema):
            return ModelTurn(json.dumps({"outcome": "INTERESTED", "interest_reason": "CALL_BACK",
                                         "summary": "Busy, call next week", "callback_time": "next week"}),
                             (), "end", TokenUsage(1, 1), "gemini", "m")

    wf = make(clock, sett=settings(telecaller={"name": "PLACEHOLDER", "phone": None, "email": None}),
              model=ModelHandle(Fake(), "m"))
    out = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="Devesh")
    wf.outreach.approve(out["campaign"].campaign_id, "Director")
    ravi = sorted(wf.ctx.store.contacts.list(), key=lambda c: c.row_number)[0]
    wf.outreach.simulate_call(ravi.contact_id, "AI: Hello\nClient: busy now, call me next week", "Devesh")
    bodies = [m.body for m in wf.ctx.store.outbox.list()]
    assert any("call you back at the time you asked" in b for b in bodies)
    assert not any("call you shortly" in b for b in bodies)
    wf.outreach.daily_summary(force=True)
    summary = [m.body for m in wf.ctx.store.outbox.list() if m.purpose is MessagePurpose.DIRECTOR_SUMMARY][0]
    assert "sent to the telecaller" in summary and "PLACEHOLDER" not in summary


def test_sheet_team_joins_an_existing_team(clock):
    wf = make(clock)
    wf.reports.add_employee(name="Asha", team="Web", phone="9811111111", email=None, is_team_lead=True, actor="boss")
    wf.reports.import_roster("e.csv", b"Name,Team,Email\nVamsi,web team,vamsi@x.org\n", "boss")
    assert {e.team for e in wf.ctx.store.employees.list()} == {"Web"}


def test_send_me_details_is_its_own_interest_reason(clock):
    v = classify_call(None, [{"role": "assistant", "text": "Hello"},
                             {"role": "user", "text": "Okay, please send me the details on WhatsApp"}], "")
    assert v.outcome is CallOutcome.INTERESTED and v.interest_reason is InterestReason.WANTS_DETAILS
    wf = make(clock)
    out = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="Devesh")
    wf.outreach.approve(out["campaign"].campaign_id, "Director")
    ravi = sorted(wf.ctx.store.contacts.list(), key=lambda c: c.row_number)[0]
    wf.outreach.simulate_call(ravi.contact_id, "AI: Hello\nClient: send me the brochure please", "Devesh")
    assert wf.ctx.store.contacts.get(ravi.contact_id).interest_reason is InterestReason.WANTS_DETAILS
    assert any("share the details with you" in m.body for m in wf.ctx.store.outbox.list())


def test_example_rows_in_a_client_list_are_skipped():
    res = read_contacts("c.csv", b"Name,Phone\nRavi Kumar (example - delete),9848022334\nAsha,9811111111\n")
    assert [r["name"] for r in res.rows] == ["Asha"]
    assert res.skipped == [{"row": 2, "reason": "example row"}]


def test_overview_says_practice_mode_without_a_calling_number(clock):
    s = make(clock).overview()["settings"]
    assert s["calling_now"] is False and "practice mode" in s["calling_note"]


def test_smtp_mailer_logs_in_encrypts_and_reports_failures(monkeypatch):
    from command_center.workforce import channels as chmod
    from command_center.workforce.channels import SmtpMailer
    seen: list = []

    class FakeSmtp:
        def __init__(self, host, port, timeout=None, context=None):
            seen.append(("connect", host, port, "ssl" if context else "plain"))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            seen.append(("close",))

        def starttls(self, context=None):
            seen.append(("starttls",))

        def login(self, user, password):
            if password != "app-pw":
                raise chmod.smtplib.SMTPAuthenticationError(535, b"bad")
            seen.append(("login", user))

        def send_message(self, msg):
            seen.append(("send", msg["From"], msg["To"], msg["Subject"], msg.get_content().strip()))

    monkeypatch.setattr(chmod.smtplib, "SMTP", FakeSmtp)
    monkeypatch.setattr(chmod.smtplib, "SMTP_SSL", FakeSmtp)
    ok = SmtpMailer("smtp.example.org", 587, False, "reports@vyuha.org", "app-pw", "Vyuha <reports@vyuha.org>")
    assert ok.send("asha@x.org", "Daily report", "Please send today's report").ok
    assert seen == [("connect", "smtp.example.org", 587, "plain"), ("starttls",), ("login", "reports@vyuha.org"),
                    ("send", "Vyuha <reports@vyuha.org>", "asha@x.org", "Daily report", "Please send today's report")]
    seen.clear()
    assert SmtpMailer("smtp.example.org", 465, True, "reports@vyuha.org", "app-pw").send("a@x.org", "s", "b").ok
    assert seen[0] == ("connect", "smtp.example.org", 465, "ssl") and ("starttls",) not in seen
    bad = SmtpMailer("smtp.example.org", 587, False, "reports@vyuha.org", "wrong").send("a@x.org", "s", "b")
    assert not bad.ok and bad.error == "email failed: SMTPAuthenticationError"


def _wa_off():
    s = settings()
    return replace(s, whatsapp_enabled=False)


def test_whatsapp_off_sends_nothing_on_whatsapp_and_uses_email(clock):
    wf = make(clock, sett=_wa_off())
    wf.reports.add_employee(name="Asha", team="Sales", phone="9811111111", email="asha@x.org", actor="a")
    clock.set(17, 35)
    wf.reports.send_requests()
    out = wf.ctx.store.outbox.list()
    assert out and all(m.channel is Channel.EMAIL for m in out)
    camp = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="Devesh")
    wf.outreach.approve(camp["campaign"].campaign_id, "Director")
    ravi = sorted(wf.ctx.store.contacts.list(), key=lambda c: c.row_number)[0]
    wf.outreach.simulate_call(ravi.contact_id, "AI: Hello\nClient: what is the price?", "Devesh")
    assert not [m for m in wf.ctx.store.outbox.list() if m.channel is Channel.WHATSAPP]
    handoff = [m for m in wf.ctx.store.outbox.list() if m.purpose is MessagePurpose.TELECALLER_HANDOFF]
    assert handoff and handoff[0].channel is Channel.EMAIL and handoff[0].to == "telecaller@example.org"
    assert wf.overview()["channels"]["whatsapp"] == "off"


def test_whatsapp_is_off_by_default():
    raw = yaml.safe_load(resources.files("command_center").joinpath("resources/config/workforce.yaml").read_text())
    assert parse_settings(raw).whatsapp_enabled is False


def test_rules_keep_the_callback_time():
    v = classify_call(None, [{"role": "user", "text": "What would it cost? Can someone call me tomorrow morning?"}], "")
    assert v.outcome is CallOutcome.INTERESTED and v.callback_time == "tomorrow morning"
    assert classify_call(None, [{"role": "user", "text": "busy now, call me after 4 pm"}], "").callback_time == "after 4 pm"
    assert classify_call(None, [{"role": "user", "text": "what is the price"}], "").callback_time is None


def test_nothing_is_said_after_the_goodbye():
    pytest.importorskip("pipecat")
    import asyncio

    from pipecat.frames.frames import InputTextRawFrame, InterruptionFrame, TTSAudioRawFrame
    from pipecat.processors.frame_processor import FrameDirection

    from command_center.workforce.voice import _after_goodbye_filter

    async def run() -> list[str]:
        f, out = _after_goodbye_filter(), []

        async def push(frame, direction=FrameDirection.DOWNSTREAM):
            out.append(type(frame).__name__)
        f.push_frame = push

        async def nothing():                               # no pipeline is running here
            return None
        f._start_interruption = nothing
        audio = TTSAudioRawFrame(audio=b"\0\0", sample_rate=24000, num_channels=1)
        for step in (audio, InputTextRawFrame(text="(note to the model)"), InterruptionFrame()):
            await f.process_frame(step, FrameDirection.DOWNSTREAM)
        f.call_is_ending()                                # asked to end before saying goodbye
        await f.process_frame(audio, FrameDirection.DOWNSTREAM)
        f.call_is_ending()
        await f.process_frame(audio, FrameDirection.DOWNSTREAM)
        return out
    assert asyncio.run(run()) == ["TTSAudioRawFrame", "InterruptionFrame", "TTSAudioRawFrame"]


def test_call_brief_follows_the_clients_language(clock):
    wf = make(clock, tel=FakeTelephony())
    camp = wf.outreach.create_campaign(name="Dec", pitch="", filename="c.xlsx", data=CLIENTS, actor="a")["campaign"]
    wf.outreach.approve(camp.campaign_id, "Director")
    brief = wf.outreach.call_brief(wf.outreach.dial_due()["call_ids"][0])["system_instruction"]
    assert "Telugu" in brief and "Introduce yourself only once" in brief


# ------------------------------------------------------------------ found in the full intern rehearsal
def test_repeated_people_and_bad_dates_in_a_sheet_are_reported_not_merged():
    rows = [["Name", "Team", "Email", "Phone", "Start Date", "End Date"],
            ["Asha", "IT", "asha@x.org", "9811111111", "21-12-2026", "08-01-2027"],
            ["Asha Two", "IT", "ASHA@x.org", "9811111112", "", ""], ["Ben", "IT", "", "98111 11111", "", ""],
            ["Cara", "IT", "cara@x.org", "", "08-01-2027", "21-12-2026"], ["Dev", "IT", "dev@x.org", "", "soon", ""]]
    got = read_employees("a.xlsx", xlsx(rows))
    assert [r["name"] for r in got.rows] == ["Asha"]
    assert [(s["row"], s["reason"].split(": ")[1]) for s in got.skipped] == [
        (3, "same email as row 2"), (4, "same phone number as row 2"), (5, "the end date is before the start date"),
        (6, "start date not understood, use DD-MM-YYYY")]


def test_reports_are_only_asked_during_the_internship_and_when_reachable(clock):
    mail = FakeMailer()
    wf = make(clock, mail=mail)
    r, today = wf.reports, wf.ctx.today()
    add = lambda name, **k: r.add_employee(name=name, team="IT", actor="a", **k)
    add("Now", email="now@x.org", start_date=today, end_date=today)
    add("Finished", email="old@x.org", end_date=today - timedelta(days=1))
    add("Later", email="new@x.org", start_date=today + timedelta(days=1))
    wf.ctx.settings = dataclasses.replace(wf.ctx.settings, whatsapp_enabled=False)
    add("Phone only", phone="+919811111119")
    assert r.send_requests(force=True) == {"date": today.isoformat(), "requested": 1, "excused": 0, "no_email": 1}
    assert [m[0] for m in mail.sent] == ["now@x.org"]
    rows = {x["employee"].name: x["reachable"] for x in r.day_view(today)["rows"]}
    assert rows == {"Now": True, "Phone only": False}
    assert r.escalate(force=True, day=today)["missing"] == ["Now"]
    assert "Not asked, no email on the list:\n- Phone only" in mail.sent[-1][2]


def test_email_reply_goes_to_the_day_in_its_subject(clock):
    wf = make(clock, mail=FakeMailer())
    e = wf.reports.add_employee(name="Asha", team="IT", email="asha@x.org", actor="a")
    first = wf.ctx.today()
    wf.reports.send_requests(force=True)
    clock.set(18, 0, day_offset=1)
    wf.reports.send_requests(force=True)
    text = "Finished the login page today. Tomorrow: write the tests."
    wf.receive(Channel.EMAIL, "asha@x.org", text, subject=f"Re: Daily report for {first:%d %b}")
    done = [x.report_date for x in wf.ctx.store.reports.list(lambda x: x.employee_id == e.employee_id and x.submitted_at)]
    assert done == [first]
    assert subject_day("Re: Daily report for 31 Dec", date(2027, 1, 2)) == date(2026, 12, 31)
    assert subject_day("hello", first) is None and subject_day("Daily report for 31 Feb", first) is None


def test_importing_again_does_not_bring_back_someone_who_left(clock):
    wf = make(clock)
    data = b"Name,Team,Email\nAsha,IT,asha@x.org\n"
    wf.reports.import_roster("a.csv", data, "a")
    e = wf.ctx.store.employees.list()[0]
    wf.reports.update_employee(e.employee_id, {"active": False}, "a")
    wf.reports.import_roster("a.csv", data, "a")
    assert not wf.ctx.store.employees.get(e.employee_id).active
    with pytest.raises(ValidationFailedError, match="end date"):
        wf.reports.update_employee(e.employee_id, {"start_date": "2026-12-20", "end_date": "2026-12-01"}, "a")


# ------------------------------------------------------------------ problems found in the client rehearsal
class RefusingTelephony(FakeTelephony):
    def place_call(self, **kw) -> SendResult:
        self.placed.append(kw)
        return SendResult(False, error="insufficient balance")


def client_list(wf, name, rows, approve=True):
    data = ("Name,Phone,Email\n" + "\n".join(rows)).encode()
    out = wf.outreach.create_campaign(name=name, pitch="", filename="l.csv", data=data, actor="a")
    if approve:
        wf.outreach.approve(out["campaign"].campaign_id, "a")
    return out


def contacts_of(wf, out):
    cid = out["campaign"].campaign_id
    return sorted(wf.ctx.store.contacts.list(lambda c: c.campaign_id == cid), key=lambda c: c.row_number)


def status_of(wf, out):
    return wf.ctx.store.campaigns.get(out["campaign"].campaign_id).status


def test_client_sheet_accepts_real_office_files():
    two = read_contacts("c.csv", b"Name;Phone\nRavi;98480 11111 / 98480 22222\nSita;9848033333 or 12\n").rows
    assert [r["phone"] for r in two] == ["+919848011111", "+919848033333"]
    assert two[0]["extra"] == {"Other phone": "+919848022222"} and two[1]["extra"] == {}
    assert read_contacts("c.csv", "Name\tPhone\nRavi\t9848011111\n".encode("utf-16")).rows[0]["name"] == "Ravi"
    with pytest.raises(ValueError, match="could not be opened"):
        read_contacts("c.xlsx", b"not really excel")


def test_a_number_that_said_stop_is_not_called_from_another_list(clock):
    tel = FakeTelephony()
    wf = make(clock, tel=tel)
    a = client_list(wf, "A", ["Ravi,9848011111,", "Sita,9848022222,"])
    b = client_list(wf, "B", ["Mohan,9848033333,"])
    # The same person is in list B from before the check at upload existed.
    ravi_b = replace(contacts_of(wf, b)[0], contact_id="old", phone="+919848011111")
    wf.ctx.store.contacts.add(ravi_b)
    wf.outreach.simulate_call(contacts_of(wf, a)[0].contact_id, "Client: do not call me again", "a")
    for _ in range(3):
        wf.outreach.dial_due()
        for c in wf.ctx.store.calls.list(lambda c: c.outcome is None and c.provider == "plivo"):
            wf.outreach.call_finished(c.call_id, [{"role": "client", "text": "not interested"}])
    assert sorted(p["to"] for p in tel.placed) == ["+919848022222", "+919848033333"]
    assert wf.ctx.store.contacts.get("old").status is ContactStatus.DO_NOT_CALL
    assert status_of(wf, b) is CampaignStatus.COMPLETED
    with pytest.raises(ValidationFailedError):
        wf.outreach.simulate_call("old", "Client: what is the price?", "a")


def test_a_new_list_leaves_out_leads_waiting_and_blocked_people(clock):
    wf = make(clock)
    a = client_list(wf, "Schools", ["Ravi,9848011111,", "Sita,9848022222,", "Stop,9848033333,"])
    ravi, _, stop = contacts_of(wf, a)
    wf.outreach.simulate_call(ravi.contact_id, "Client: what is the price?", "a")
    wf.outreach.simulate_call(stop.contact_id, "Client: stop calling me", "a")
    rows = ["Ravi,9848011111,", "Sita,9848022222,", "Stop,9848033333,"]
    b = client_list(wf, "B", [*rows, "New,9848044444,"])
    assert [c.name for c in contacts_of(wf, b)] == ["New"]
    reasons = [x["reason"] for x in b["skipped_rows"]]
    assert "already with the telecaller" in reasons[0] and 'waiting in the list "Schools"' in reasons[1]
    assert "must not be called" in reasons[2]
    with pytest.raises(ValidationFailedError, match="nobody in this file"):
        client_list(wf, "C", rows)
    wf.outreach.cancel(a["campaign"].campaign_id, "a")               # a cancelled list no longer holds its people
    assert [c.name for c in contacts_of(wf, client_list(wf, "D", rows))] == ["Sita"]


def test_refused_calls_pause_the_lists_instead_of_using_up_attempts(clock):
    tel = RefusingTelephony()
    wf = make(clock, tel=tel)
    a = client_list(wf, "A", [f"P{n},98480111{n:02d}," for n in range(8)])
    wf.outreach.dial_due()
    out = wf.outreach.dial_due()
    assert "refuses calls" in out["reason"] and status_of(wf, a) is CampaignStatus.PAUSED
    assert len(tel.placed) == 3 and wf.outreach.dial_due()["placed"] == 0
    assert sum(c.status is ContactStatus.PENDING for c in contacts_of(wf, a)) == 5
    assert wf.outreach.day_stats()["calls"] == 0


def test_a_list_paused_during_its_last_call_completes_on_resume(clock):
    wf = make(clock, tel=FakeTelephony())
    a = client_list(wf, "A", ["Ravi,9848011111,"])
    wf.outreach.dial_due()
    wf.outreach.pause(a["campaign"].campaign_id, "a")
    call = wf.ctx.store.calls.list()[0]
    wf.outreach.call_finished(call.call_id, [{"role": "client", "text": "not interested"}])
    assert status_of(wf, a) is CampaignStatus.PAUSED
    assert wf.outreach.resume(a["campaign"].campaign_id, "a").status is CampaignStatus.COMPLETED


def test_client_email_replies_reach_the_telecaller(clock):
    mail = FakeMailer()
    sett = dataclasses.replace(settings(), whatsapp_enabled=False)
    wf = make(clock, mail=mail, sett=sett)
    a = client_list(wf, "A", ["Ravi,9848011111,Ravi@Acme.in", "Sita,9848022222,sita@b.in", "Tara,9848033333,tara@c.in"])
    ravi, sita, tara = contacts_of(wf, a)
    wf.outreach.simulate_call(ravi.contact_id, "Client: what is the price?", "a")
    wf.outreach.simulate_call(sita.contact_id, "Client: not interested", "a")
    mail.sent.clear()
    assert wf.receive(Channel.EMAIL, "ravi@acme.in", "Please ring my office line")["handled_as"] == "client_reply"
    assert mail.sent[0][:2] == ("telecaller@example.org", "Reply from Ravi") and "office line" in mail.sent[0][2]
    assert wf.receive(Channel.EMAIL, "sita@b.in", "Actually, what is the price?")["handled_as"] == "client_interested"
    assert "Replied by email" in wf.ctx.store.contacts.get(sita.contact_id).summary
    assert wf.receive(Channel.EMAIL, "tara@c.in", "Do not call me")["handled_as"] == "client_opt_out"
    assert wf.ctx.store.contacts.get(tara.contact_id).status is ContactStatus.DO_NOT_CALL
    assert status_of(wf, a) is CampaignStatus.COMPLETED                # nobody is left to call
    wf.receive(Channel.EMAIL, "ravi@acme.in", "Stop calling me")
    assert wf.ctx.store.contacts.get(ravi.contact_id).handoff_status.value == "LOST"
    assert wf.receive(Channel.EMAIL, "stranger@x.in", "hello")["handled_as"] == "ignored"


def test_a_slow_reading_of_the_call_is_not_swept_away(clock, monkeypatch):
    wf = make(clock, tel=FakeTelephony())
    a = client_list(wf, "A", ["Ravi,9848011111,"])
    wf.outreach.dial_due()
    call = wf.ctx.store.calls.list()[0]
    clock.now += timedelta(minutes=14)
    import command_center.workforce.outreach as outreach

    def slow(model, turns, pitch):
        clock.now += timedelta(minutes=5)
        assert wf.outreach.sweep_stale() == 0                          # counted from the end of the call
        clock.now += timedelta(minutes=11)
        assert wf.outreach.sweep_stale() == 1                          # really lost: decided once
        return classify_call(model, turns, pitch)
    monkeypatch.setattr(outreach, "classify_call", slow)
    done = wf.outreach.call_finished(call.call_id, [{"role": "client", "text": "what is the price?"}])
    assert done.outcome is CallOutcome.UNCLEAR and done.transcript
    assert contacts_of(wf, a)[0].status is ContactStatus.RETRY


def test_not_interested_wins_over_the_word_price():
    v = classify_call(None, [{"role": "client", "text": "I am not interested, the price is too high"}], "")
    assert v.outcome is CallOutcome.NOT_INTERESTED


def test_a_stuck_email_does_not_hold_up_calls(clock, monkeypatch):
    import threading

    import command_center.workforce.service as service
    monkeypatch.setattr(service, "EMAIL_WAIT_SECONDS", 0.05)
    free, read = threading.Event(), []

    class SlowInbox:
        def fetch_unseen(self, limit=50):
            free.wait(10)
            read.append(1)
            return []
    tel = FakeTelephony()
    wf = make(clock, tel=tel)
    wf.ctx.channels.inbox = SlowInbox()
    assert wf.tick()["email_inbox"] == {"reading": True}
    client_list(wf, "A", ["Ravi,9848011111,"])
    out = wf.tick()                                                    # still reading: calls go on
    assert out["dial"]["placed"] == 1 and out["email_inbox"] == {"reading": True} and not read
    free.set()
    assert wf._email_lock.acquire(timeout=5) and read == [1]
    wf._email_lock.release()


# ------------------------------------------------------------------ people added by hand from the Team page
def test_adding_one_person_keeps_role_and_dates_and_refuses_bad_details(clock):
    wf = make(clock)
    e = wf.reports.add_employee(name="Deepa", team="Web", phone="98111 11111", email="deepa@x.org", actor="boss",
                                role="Web developer intern", start_date=date(2026, 12, 1), end_date=date(2027, 2, 28))
    assert (e.role, e.start_date, e.end_date) == ("Web developer intern", date(2026, 12, 1), date(2027, 2, 28))
    with pytest.raises(ValidationFailedError, match="phone"):
        wf.reports.add_employee(name="Ravi", team="Web", phone="123", email="ravi@x.org", actor="boss")
    with pytest.raises(ValidationFailedError, match="end date"):
        wf.reports.add_employee(name="Ravi", team="Web", email="ravi@x.org", actor="boss",
                                start_date=date(2027, 1, 2), end_date=date(2027, 1, 1))


def test_import_says_which_people_were_in_the_sheet(clock):
    wf = make(clock)
    other = wf.reports.add_employee(name="Sample", team="Web", email="sample@x.org", actor="boss")
    out = wf.reports.import_roster("e.csv", b"Name,Team,Email\nVamsi,Web,vamsi@x.org\n", "boss")
    assert len(out["employee_ids"]) == 1 and other.employee_id not in out["employee_ids"]


def test_team_names_match_on_whole_words_only():
    known = ("IT", "Sales", "College Club")
    for raw in ("Digital Marketing", "Recruitment", "Quality", "Security"):
        assert match_team(raw, known) == raw
    assert [match_team(t, known) for t in ("IT team", "it", "sales", "Club")] == ["IT", "IT", "Sales", "College Club"]
