"""Meta Ads review and the email check."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from command_center.errors import InvalidTransitionError, ValidationFailedError
from command_center.model_providers import ModelTurn, TokenUsage
from command_center.workforce.ads import MetaAds, ads_from_env, explain_error, flag, summarise
from command_center.workforce.ai import ModelHandle
from command_center.workforce.channels import channels_from_env
from command_center.workforce.models import StudyStatus

from .test_workforce import Clock, make

INSIGHTS = [
    {"campaign_id": "1", "campaign_name": "Admissions - Leads", "spend": "6000", "impressions": "40000",
     "reach": "25000", "clicks": "800",
     "actions": [{"action_type": "lead", "value": "40"}, {"action_type": "onsite_conversion.lead_grouped",
                                                          "value": "40"}]},
    {"campaign_id": "2", "campaign_name": "Brand video", "spend": "3000", "impressions": "60000", "reach": "50000",
     "clicks": "300", "actions": [{"action_type": "video_view", "value": "9000"}]},
    {"campaign_id": "3", "campaign_name": "WhatsApp enquiries", "spend": "1000", "impressions": "8000",
     "reach": "6000", "clicks": "120",
     "actions": [{"action_type": "onsite_conversion.messaging_conversation_started_7d", "value": "4"}]},
]
CAMPAIGNS = [
    {"id": "1", "name": "Admissions - Leads", "objective": "OUTCOME_LEADS", "effective_status": "ACTIVE",
     "daily_budget": "50000"},
    {"id": "2", "name": "Brand video", "objective": "OUTCOME_AWARENESS", "effective_status": "ACTIVE",
     "lifetime_budget": "1000000"},
    {"id": "3", "name": "WhatsApp enquiries", "effective_status": "PAUSED"},
]
ACCOUNT = {"name": "Vyuha Ads", "currency": "INR", "account_status": 1, "timezone_name": "Asia/Kolkata"}
AI_ANSWER = {
    "summary": "Lead ads work; the brand video spends without results.",
    "working": ["Admissions - Leads at 150 per lead"],
    "not_working": ["Brand video: no leads"],
    "recommendations": [
        {"campaign": "Admissions - Leads", "action": "SCALE", "reason": "Cheapest results", "next_step": "Raise budget 20%"},
        {"campaign": "Brand video", "action": "PAUSE", "reason": "No results", "next_step": "Pause"},
        {"campaign": "Invented campaign", "action": "SCALE", "reason": "x", "next_step": "x"},
    ],
    "budget_advice": "Move 3,000 from Brand video to Admissions.",
    "next_tests": ["Test a carousel", "Test a lookalike audience", "Test a shorter form", "Fourth test"],
}


class Resp:
    def __init__(self, status: int, body: dict):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class FakeHttp:
    """Answers like the Graph API: account, campaigns and insights (paged)."""

    def __init__(self, error: dict | None = None):
        self.calls: list[tuple[str, dict]] = []
        self.error = error

    def get(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        if self.error:
            return Resp(400, {"error": self.error})
        if url.endswith("/insights"):
            return Resp(200, {"data": INSIGHTS[:2], "paging": {"next": "https://graph.facebook.com/next-page"}})
        if url == "https://graph.facebook.com/next-page":
            return Resp(200, {"data": INSIGHTS[2:]})
        if url.endswith("/campaigns"):
            return Resp(200, {"data": CAMPAIGNS})
        return Resp(200, ACCOUNT)


class FakeAdsModel:
    name = "gemini"

    def generate_structured(self, session, prompt, schema):
        assert "Admissions - Leads" in prompt and "Spending with no results" in prompt
        return ModelTurn(json.dumps(AI_ANSWER), (), "end", TokenUsage(1, 1), "gemini", "m")


@pytest.fixture
def clock():
    return Clock(datetime(2026, 12, 16, 6, 0, tzinfo=timezone.utc))


def ads_service(clock, http=None, model=True):
    wf = make(clock)
    wf.ctx.channels.ads = MetaAds("token-123", "998877", client=http or FakeHttp())
    if model:
        wf.ctx.deep_model = ModelHandle(FakeAdsModel(), "gemini-3.8-flash")
    return wf


def test_numbers_and_rule_flags():
    totals, rows = summarise(INSIGHTS, CAMPAIGNS)
    assert [r["name"] for r in rows] == ["Admissions - Leads", "Brand video", "WhatsApp enquiries"]
    adm, brand, wa = rows
    assert adm["leads"] == 40 and adm["cost_per_result"] == 150.0 and adm["ctr"] == 2.0 and adm["cpc"] == 7.5
    assert adm["budget"] == 500.0 and adm["budget_type"] == "daily"          # paise -> rupees
    assert brand["results"] == 0 and brand["cost_per_result"] is None and brand["budget_type"] == "lifetime"
    assert wa["messages"] == 4 and wa["leads"] == 0 and wa["status"] == "PAUSED"
    assert totals["spend"] == 10000.0 and totals["results"] == 44 and totals["active"] == 2
    issues = {(f["campaign"], f["issue"]) for f in flag(totals, rows)}
    assert ("Brand video", "Spending with no results") in issues
    assert ("Brand video", "Low click-through rate") in issues               # 0.5% on 60k impressions
    assert ("WhatsApp enquiries", "Expensive results") not in issues         # 250 is under 1.5 x 227
    assert not any(c == "Admissions - Leads" for c, _ in issues)


def test_expensive_flag_uses_account_average():
    totals, rows = summarise(INSIGHTS, CAMPAIGNS)
    flags = {(f["campaign"], f["issue"]) for f in flag(totals, rows)}
    avg = totals["cost_per_result"]
    assert avg == round(10000 / 44, 2)
    expensive = {c for c, i in flags if i == "Expensive results"}
    assert expensive == {r["name"] for r in rows if r["cost_per_result"] and r["cost_per_result"] > 1.5 * avg}


def test_review_with_ai(clock):
    http = FakeHttp()
    wf = ads_service(clock, http)
    review = wf.ads.create(days=7, actor="founder")
    assert review.status is StudyStatus.DONE and review.by == "gemini", review.error
    assert review.since == date(2026, 12, 9) and review.until == date(2026, 12, 15)   # ends yesterday
    assert review.account["name"] == "Vyuha Ads" and review.totals["spend"] == 10000.0
    assert len(review.campaigns) == 3                                           # second page was read
    recs = review.result["recommendations"]
    assert [r["campaign"] for r in recs] == ["Admissions - Leads", "Brand video"]     # invented one dropped
    assert len(review.result["next_tests"]) == 3
    insights_call = next(p for u, p in http.calls if u.endswith("act_998877/insights"))
    assert json.loads(insights_call["time_range"]) == {"since": "2026-12-09", "until": "2026-12-15"}
    assert insights_call["access_token"] == "token-123"


def test_review_without_ai_uses_rules(clock):
    wf = ads_service(clock, model=False)
    review = wf.ads.create(days=30, actor="founder")
    assert review.status is StudyStatus.DONE and review.by == "rules"
    actions = {r["campaign"]: r["action"] for r in review.result["recommendations"]}
    assert actions["Brand video"] == "PAUSE" and actions["Admissions - Leads"] == "KEEP"


def test_meta_errors_end_the_review_with_a_clear_message(clock):
    wf = ads_service(clock, FakeHttp(error={"code": 190, "message": "Session has expired"}))
    review = wf.ads.create(days=7, actor="founder")
    assert review.status is StudyStatus.FAILED and "expired" in review.error
    assert "ads_read" in explain_error(403, {"error": {"code": 200, "message": "Permissions error"}})
    assert "rate limit" in explain_error(400, {"error": {"code": 17}})


def test_not_connected_and_bad_period(clock):
    wf = make(clock)
    assert wf.ads.status() == {"connected": False, "account_id": None,
                               "missing": ["META_ADS_ACCESS_TOKEN", "META_AD_ACCOUNT_ID"]}
    with pytest.raises(InvalidTransitionError):
        wf.ads.create(days=7, actor="founder")
    wf = ads_service(clock)
    with pytest.raises(ValidationFailedError):
        wf.ads.create(days=5, actor="founder")


def test_env_wiring_and_stale_reviews(clock):
    assert ads_from_env({"META_ADS_ACCESS_TOKEN": "t"}) is None
    ads = ads_from_env({"META_ADS_ACCESS_TOKEN": "secret-token", "META_AD_ACCOUNT_ID": "act_42"})
    assert ads.account_id == "act_42" and ads.api_version == "v23.0" and "secret-token" not in repr(ads)
    ch = channels_from_env({"META_ADS_ACCESS_TOKEN": "t", "META_AD_ACCOUNT_ID": "42"})
    assert ch.ads.account_id == "act_42" and ch.status()["meta_ads"] == "live"
    assert channels_from_env({}).status()["meta_ads"] == "off"

    wf = ads_service(clock)
    review = wf.ads.create(days=7, actor="founder", run=False)
    clock.now += timedelta(minutes=20)
    assert wf.close_stale_jobs() == 1
    assert wf.ctx.store.ad_reviews.get(review.review_id).status is StudyStatus.FAILED


def test_ads_and_test_email_routes(clock):
    from command_center.bootstrap import SERVICE_PERMISSIONS, SERVICE_ROLES

    from .api_helpers import Stack

    st = Stack(clock, orgs=("org_a",))
    cc = st.ccs["org_a"]
    cc.workforce = ads_service(clock)
    cc.workforce.in_background = lambda name, fn, *args: fn(*args)
    user = st.member("org_a", roles=SERVICE_ROLES, perms=SERVICE_PERMISSIONS)

    s, body, _ = st.call("GET", "/v1/ads/status", user)
    assert s == 200 and body["data"]["connected"] is True and body["data"]["account_id"] == "act_998877"
    s, body, _ = st.call("POST", "/v1/ads/reviews", user, {"days": 14})
    assert s == 200 and body["data"]["status"] == "DONE", body
    rid = body["data"]["review_id"]
    s, body, _ = st.call("GET", f"/v1/ads/reviews/{rid}", user)
    assert s == 200 and body["data"]["totals"]["spend"] == 10000.0
    s, body, _ = st.call("GET", "/v1/ads/reviews", user)
    assert s == 200 and [r["review_id"] for r in body["data"]] == [rid]
    s, body, _ = st.call("POST", "/v1/ads/reviews", user, {"days": 3})
    assert s == 422

    s, body, _ = st.call("POST", "/v1/workforce/channels/test-email", user, {"to": "Sir@Example.org"})
    assert s == 200 and body["data"] == {"status": "SENT", "simulated": False, "switched_off": False, "error": None,
                                         "to": "sir@example.org"}
    assert cc.workforce.ctx.channels.mailer.sent[-1][0] == "sir@example.org"
    s, body, _ = st.call("POST", "/v1/workforce/channels/test-email", user, {"to": "not-an-email"})
    assert s == 422

    cc.workforce.ctx.channels.ads = None
    s, body, _ = st.call("POST", "/v1/ads/reviews", user, {"days": 7})
    assert s == 409 and "not connected" in body["error"]["message"]
