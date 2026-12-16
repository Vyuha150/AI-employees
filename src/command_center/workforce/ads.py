"""Meta Ads review (Sales, Lead Generation & Marketing): reads the ad account's results and says what to change.

For each review the agent:
  1. reads the ad account, its campaigns (status and budget) and campaign results for the chosen period
     from the Meta Marketing API (read only: nothing is changed in the ad account);
  2. works out spend, reach, clicks, CTR, CPC, leads, messages and cost per result per campaign;
  3. flags problems with fixed rules (spending with no results, low CTR, expensive results);
  4. asks Gemini what is working, what is not, and what to do with each campaign (scale, keep, fix, pause).
     Without Gemini the rule flags alone become the recommendations.

Environment (values are secrets):
  META_ADS_ACCESS_TOKEN   System User access token with the ads_read permission
  META_AD_ACCOUNT_ID      ad account id, with or without the act_ prefix
  META_API_VERSION        optional, default v23.0
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any, Mapping, Sequence

from ..audit import EventType
from ..common import new_id
from ..errors import InvalidTransitionError, ValidationFailedError
from .ai import ask_json
from .base import AGENT_CLIENT, Context
from .models import AdReview, StudyStatus

log = logging.getLogger("command_center.workforce.ads")

PERIODS = (7, 14, 30, 90)
LEAD_ACTIONS = ("lead", "onsite_conversion.lead_grouped", "offsite_conversion.fb_pixel_lead", "leadgen_grouped")
MESSAGE_ACTIONS = ("onsite_conversion.messaging_conversation_started_7d",)
LOW_CTR = 0.8                       # percent
MIN_IMPRESSIONS = 1000              # below this a CTR says little
EXPENSIVE = 1.5                     # cost per result this many times the account average


class MetaAdsError(Exception):
    """The Meta API refused or could not be reached; the message is safe to show."""


# ---------------------------------------------------------------------------------------
# Marketing API client (read only)
# ---------------------------------------------------------------------------------------
@dataclass
class MetaAds:
    access_token: str = field(repr=False)
    account_id: str
    api_version: str = "v23.0"
    client: Any = None                       # injected httpx.Client (tests)

    def __post_init__(self) -> None:
        raw = self.account_id.strip()
        self.account_id = raw if raw.startswith("act_") else f"act_{raw}"

    def _get(self, path: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if self.client is None:
            import httpx
            self.client = httpx.Client(timeout=30.0)
        url = path if path.startswith("https://") else f"https://graph.facebook.com/{self.api_version}/{path}"
        try:
            r = self.client.get(url, params={**params, "access_token": self.access_token})
        except Exception as exc:
            raise MetaAdsError(f"Meta could not be reached ({type(exc).__name__}). Try again.") from None
        if r.status_code >= 300:
            raise MetaAdsError(explain_error(r.status_code, _json(r)))
        return _json(r)

    def _all(self, path: str, params: Mapping[str, Any], limit: int = 1000) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = self._get(path, params)
        while True:
            out.extend(page.get("data") or [])
            nxt = (page.get("paging") or {}).get("next")
            if not nxt or len(out) >= limit:
                return out[:limit]
            page = self._get(nxt, {})

    def account(self) -> dict[str, Any]:
        return self._get(self.account_id, {"fields": "name,currency,account_status,timezone_name"})

    def campaigns(self) -> list[dict[str, Any]]:
        return self._all(f"{self.account_id}/campaigns",
                         {"fields": "id,name,objective,effective_status,daily_budget,lifetime_budget", "limit": 200})

    def insights(self, since: date, until: date) -> list[dict[str, Any]]:
        return self._all(f"{self.account_id}/insights", {
            "level": "campaign", "limit": 200,
            "fields": "campaign_id,campaign_name,spend,impressions,reach,clicks,ctr,cpc,actions",
            "time_range": json.dumps({"since": since.isoformat(), "until": until.isoformat()})})


def _json(r: Any) -> dict[str, Any]:
    try:
        data = r.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def explain_error(status: int, body: Mapping[str, Any]) -> str:
    err = body.get("error") if isinstance(body.get("error"), Mapping) else {}
    code, msg = err.get("code"), str(err.get("message") or "")[:200]
    if code == 190:
        return "The Meta access token has expired or was revoked. Create a new System User token and update it."
    if code in (10, 200, 294) or (isinstance(code, int) and 200 <= code < 300):
        return "The Meta token cannot read this ad account. Give the System User the ads_read permission and " \
               "assign it to the ad account."
    if code in (4, 17, 32, 613, 80004):
        return "Meta's rate limit was reached. Try again in a few minutes."
    if code == 100:
        return f"Meta rejected the request (check the ad account id): {msg}"
    return f"Meta error {status}: {msg}" if msg else f"Meta error {status}"


def ads_from_env(env: Mapping[str, str]) -> MetaAds | None:
    token, account = (env.get("META_ADS_ACCESS_TOKEN") or "").strip(), (env.get("META_AD_ACCOUNT_ID") or "").strip()
    if not token or not account:
        return None
    return MetaAds(token, account, (env.get("META_API_VERSION") or "").strip() or "v23.0")


# ---------------------------------------------------------------------------------------
# numbers
# ---------------------------------------------------------------------------------------
def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _count(actions: Any, names: Sequence[str]) -> int:
    by = {str(a.get("action_type")): _num(a.get("value")) for a in actions or () if isinstance(a, Mapping)}
    if names is LEAD_ACTIONS and "lead" in by:          # "lead" already includes the others
        return int(by["lead"])
    return int(sum(by.get(n, 0) for n in names))


def _budget(c: Mapping[str, Any]) -> tuple[float | None, str | None]:
    """Campaign budget in currency units (Meta sends the smallest unit, e.g. paise)."""
    for key, kind in (("daily_budget", "daily"), ("lifetime_budget", "lifetime")):
        if _num(c.get(key)) > 0:
            return round(_num(c[key]) / 100, 2), kind
    return None, None


def summarise(insights: Sequence[Mapping[str, Any]], campaigns: Sequence[Mapping[str, Any]]) -> tuple[dict, list]:
    """Totals and one row per campaign that ran in the period (highest spend first)."""
    info = {str(c.get("id")): c for c in campaigns}
    rows = []
    for i in insights:
        cid = str(i.get("campaign_id") or "")
        c = info.get(cid, {})
        spend, impressions, clicks = _num(i.get("spend")), int(_num(i.get("impressions"))), int(_num(i.get("clicks")))
        leads, messages = _count(i.get("actions"), LEAD_ACTIONS), _count(i.get("actions"), MESSAGE_ACTIONS)
        results = leads + messages
        budget, kind = _budget(c)
        rows.append({
            "campaign_id": cid, "name": str(i.get("campaign_name") or c.get("name") or cid)[:200],
            "status": str(c.get("effective_status") or "UNKNOWN"), "objective": c.get("objective"),
            "budget": budget, "budget_type": kind,
            "spend": round(spend, 2), "impressions": impressions, "reach": int(_num(i.get("reach"))),
            "clicks": clicks, "ctr": round(clicks / impressions * 100, 2) if impressions else 0.0,
            "cpc": round(spend / clicks, 2) if clicks else None,
            "leads": leads, "messages": messages, "results": results,
            "cost_per_result": round(spend / results, 2) if results else None,
        })
    rows.sort(key=lambda r: r["spend"], reverse=True)
    spend = round(sum(r["spend"] for r in rows), 2)
    impressions, clicks = sum(r["impressions"] for r in rows), sum(r["clicks"] for r in rows)
    results = sum(r["results"] for r in rows)
    totals = {"campaigns": len(rows), "active": sum(1 for r in rows if r["status"] == "ACTIVE"), "spend": spend,
              "impressions": impressions, "reach": sum(r["reach"] for r in rows), "clicks": clicks,
              "ctr": round(clicks / impressions * 100, 2) if impressions else 0.0,
              "cpc": round(spend / clicks, 2) if clicks else None,
              "leads": sum(r["leads"] for r in rows), "messages": sum(r["messages"] for r in rows),
              "results": results, "cost_per_result": round(spend / results, 2) if results else None}
    return totals, rows


def flag(totals: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Problems found by fixed rules, so they show even when the AI is unavailable."""
    out = []
    avg = totals.get("cost_per_result")
    for r in rows:
        if r["spend"] <= 0:
            continue
        if r["results"] == 0 and totals["spend"] and r["spend"] >= 0.1 * totals["spend"]:
            out.append({"campaign": r["name"], "severity": "HIGH", "issue": "Spending with no results",
                        "detail": f"Spent {r['spend']:,.2f} with no leads or messages in this period."})
        if r["impressions"] >= MIN_IMPRESSIONS and r["ctr"] < LOW_CTR:
            out.append({"campaign": r["name"], "severity": "MEDIUM", "issue": "Low click-through rate",
                        "detail": f"CTR is {r['ctr']}% (below {LOW_CTR}%): the ad or audience is not landing."})
        if avg and r["cost_per_result"] and r["cost_per_result"] > EXPENSIVE * avg:
            out.append({"campaign": r["name"], "severity": "MEDIUM", "issue": "Expensive results",
                        "detail": f"Cost per result {r['cost_per_result']:,.2f} vs account average {avg:,.2f}."})
    return out


# ---------------------------------------------------------------------------------------
# AI review
# ---------------------------------------------------------------------------------------
ACTIONS = ("SCALE", "KEEP", "FIX", "PAUSE")
_str = {"type": "string"}
_strs = {"type": "array", "items": _str}
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": _str,
        "working": _strs,
        "not_working": _strs,
        "recommendations": {"type": "array", "items": {"type": "object", "properties": {
            "campaign": _str, "action": {"type": "string", "enum": list(ACTIONS)}, "reason": _str, "next_step": _str}}},
        "budget_advice": _str,
        "next_tests": _strs,
    },
    "required": ["summary", "working", "not_working", "recommendations", "budget_advice", "next_tests"],
}

SYSTEM = """You are the Sales, Lead Generation & Marketing lead of an Indian organization. You review the
organization's Meta (Facebook and Instagram) ad results and say plainly what to do next.
Rules:
- Use only the numbers given. Never invent results, benchmarks you were not given, or campaigns.
- A "result" is a lead or a started message conversation. Judge campaigns mainly on cost per result, then CTR.
- recommendations: one per campaign that spent money, action SCALE (clearly cheaper results, raise budget),
  KEEP, FIX (worth saving: change creative, audience or offer) or PAUSE (spending without results).
  next_step is one concrete change.
- budget_advice: where to move money, in the account currency.
- next_tests: up to 3 simple experiments for the coming period.
- Plain, direct English. Short sentences."""


def rule_recommendations(rows: Sequence[Mapping[str, Any]], flags: Sequence[Mapping[str, str]]) -> list[dict]:
    issues: dict[str, list[str]] = {}
    for f in flags:
        issues.setdefault(f["campaign"], []).append(f["issue"])
    out = []
    for r in rows:
        if r["spend"] <= 0:
            continue
        found = issues.get(r["name"], [])
        action = "PAUSE" if "Spending with no results" in found else "FIX" if found else "KEEP"
        out.append({"campaign": r["name"], "action": action,
                    "reason": "; ".join(found) or "No problems found by the rules.",
                    "next_step": {"PAUSE": "Pause it and move the budget to the campaign with the lowest cost per "
                                           "result.",
                                  "FIX": "Try a new creative and a narrower audience for the next week.",
                                  "KEEP": "Keep it running and review again next week."}[action]})
    return out


class AdsService:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.s = ctx.store

    @property
    def client(self) -> MetaAds | None:
        return self.ctx.channels.ads

    def status(self) -> dict[str, Any]:
        c = self.client
        return {"connected": c is not None, "account_id": c.account_id if c else None,
                "missing": [] if c else ["META_ADS_ACCESS_TOKEN", "META_AD_ACCOUNT_ID"]}

    def create(self, *, days: int, actor: str, run: bool = True) -> AdReview:
        if self.client is None:
            raise InvalidTransitionError("Meta Ads is not connected yet: the server needs META_ADS_ACCESS_TOKEN "
                                         "and META_AD_ACCOUNT_ID")
        if days not in PERIODS:
            raise ValidationFailedError("invalid period", [f"days: one of {', '.join(map(str, PERIODS))}"])
        now = self.ctx.now()
        until = self.ctx.today(now) - timedelta(days=1)           # yesterday: today's numbers are incomplete
        since = until - timedelta(days=days - 1)
        review = AdReview(new_id("adrev"), self.ctx.organization_id, StudyStatus.QUEUED, actor, now, now, days,
                          since, until, account_id=self.client.account_id)
        self.s.ad_reviews.add(review)
        self.ctx.record(EventType.AD_REVIEW_CREATED, object_type="ad_review", object_id=review.review_id,
                        actor=actor, payload={"days": days})
        return self.run(review.review_id) if run else review

    def run(self, review_id: str) -> AdReview:
        """Read the account and review it. Never leaves the review running: errors end it as FAILED."""
        try:
            return self._run(review_id)
        except MetaAdsError as exc:
            return self._finish(review_id, StudyStatus.FAILED, error=str(exc))
        except Exception:
            log.exception("ad review failed", extra={"review_id": review_id})
            return self._finish(review_id, StudyStatus.FAILED, error="The review stopped unexpectedly. Try again.")

    def _run(self, review_id: str) -> AdReview:
        review = self.s.ad_reviews.get(review_id)
        client = self.client
        if client is None:
            return self._finish(review_id, StudyStatus.FAILED, error="Meta Ads is not connected.")
        account = client.account()
        totals, rows = summarise(client.insights(review.since, review.until), client.campaigns())
        flags = flag(totals, rows)
        acct = {"name": account.get("name"), "currency": account.get("currency") or "INR",
                "status": account.get("account_status"), "timezone": account.get("timezone_name")}
        if not rows:
            result = {"summary": "No campaign spent money in this period, so there is nothing to review.",
                      "working": [], "not_working": [], "recommendations": [], "budget_advice": "", "next_tests": []}
            return self._finish(review_id, StudyStatus.DONE, account=acct, totals=totals, flags=flags, result=result,
                                by="rules")
        data = None
        handle = self.ctx.deep_model or self.ctx.model
        if handle is not None:
            prompt = (f"Ad account: {acct['name']} (currency {acct['currency']})\n"
                      f"Period: {review.since:%d %b %Y} to {review.until:%d %b %Y} ({review.days} days)\n"
                      f"Totals: {json.dumps(totals)}\nCampaigns: {json.dumps(rows)}\n"
                      f"Problems found by rules: {json.dumps(flags)}")
            data = ask_json(handle, SYSTEM, prompt, REVIEW_SCHEMA, self.ctx.model)
        result, by = (self._clean(data, rows), "gemini") if data else (
            {"summary": f"{len(flags)} problem(s) found by the rules. The AI review was not available.",
             "working": [], "not_working": [f"{f['campaign']}: {f['issue']}" for f in flags],
             "recommendations": rule_recommendations(rows, flags), "budget_advice": "", "next_tests": []}, "rules")
        return self._finish(review_id, StudyStatus.DONE, account=acct, totals=totals, campaigns=rows, flags=flags,
                            result=result, by=by)

    @staticmethod
    def _clean(data: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        names = {r["name"] for r in rows}
        recs = []
        for r in data.get("recommendations") or []:
            if isinstance(r, Mapping) and r.get("campaign") in names and r.get("action") in ACTIONS:
                recs.append({k: str(r.get(k) or "")[:600] for k in ("campaign", "action", "reason", "next_step")})
        lists = lambda v: [str(x)[:400] for x in v if x][:8] if isinstance(v, list) else []
        return {"summary": str(data.get("summary") or "")[:1200], "working": lists(data.get("working")),
                "not_working": lists(data.get("not_working")), "recommendations": recs,
                "budget_advice": str(data.get("budget_advice") or "")[:800],
                "next_tests": lists(data.get("next_tests"))[:3]}

    def _finish(self, review_id: str, status: StudyStatus, *, account: Mapping[str, Any] | None = None,
                totals: Mapping[str, Any] | None = None, campaigns: Sequence[Mapping[str, Any]] = (),
                flags: Sequence[Mapping[str, str]] = (), result: Mapping[str, Any] | None = None,
                by: str | None = None, error: str | None = None) -> AdReview:
        review = self.ctx.mutate(self.s.ad_reviews, review_id, lambda r: replace(
            r, status=status, account=dict(account or {}), totals=dict(totals or {}), campaigns=tuple(campaigns),
            flags=tuple(flags), result=dict(result or {}), by=by, error=error, updated_at=self.ctx.now()))
        self.ctx.record(EventType.AD_REVIEW_COMPLETED, object_type="ad_review", object_id=review_id,
                        agent=AGENT_CLIENT, payload={"status": status.value, "by": by,
                                                     "spend": (totals or {}).get("spend"), "flags": len(flags)},
                        new_state=status)
        return review


__all__ = ["AdsService", "MetaAds", "MetaAdsError", "PERIODS", "ads_from_env", "explain_error", "flag", "summarise"]
