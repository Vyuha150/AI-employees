"""Product & Business Analyst: researches one of our products and reports how viable it is.

For each study the agent:
  1. researches the market, competitors and trends (Gemini with Google Search when available);
  2. gives the product a viability score (0-100) with a scored breakdown per criterion;
  3. lists the areas where the product should be improved;
  4. gives feedback (strengths, weaknesses, risks);
  5. suggests add-ons that would make it better;
  6. sets KPIs and success criteria.

The score is recomputed from the criterion scores, so the headline number always matches the breakdown.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Mapping

from ..audit import EventType
from ..common import new_id
from ..errors import ValidationFailedError
from .ai import research_json
from .base import AGENT_PRODUCT, Context
from .models import ProductStudy, StudyStatus

log = logging.getLogger("command_center.workforce.products")

CRITERIA = ("Market demand", "Competition", "Differentiation", "Pricing fit", "Feasibility", "Scalability")
_LEVELS = ("HIGH", "MEDIUM", "LOW")

_str = {"type": "string"}
_strs = {"type": "array", "items": _str}
STUDY_SCHEMA = {
    "type": "object",
    "properties": {
        "research": {"type": "object", "properties": {
            "summary": _str, "market": _str, "target_customers": _str, "trends": _strs,
            "competitors": {"type": "array", "items": {"type": "object", "properties": {
                "name": _str, "offering": _str, "price": _str, "how_we_compare": _str}}}}},
        "viability": {"type": "object", "properties": {
            "verdict": _str,
            "breakdown": {"type": "array", "items": {"type": "object", "properties": {
                "criterion": {"type": "string", "enum": list(CRITERIA)}, "score": {"type": "integer"},
                "reason": _str}}}}},
        "enhancements": {"type": "array", "items": {"type": "object", "properties": {
            "area": _str, "gap": _str, "suggestion": _str, "priority": {"type": "string", "enum": list(_LEVELS)}}}},
        "feedback": {"type": "object", "properties": {"strengths": _strs, "weaknesses": _strs, "risks": _strs}},
        "add_ons": {"type": "array", "items": {"type": "object", "properties": {
            "name": _str, "description": _str, "value": _str, "effort": {"type": "string", "enum": list(_LEVELS)}}}},
        "kpis": {"type": "array", "items": {"type": "object", "properties": {
            "name": _str, "target": _str, "measure": _str, "why": _str}}},
        "success_criteria": _strs,
    },
    "required": ["research", "viability", "enhancements", "feedback", "add_ons", "kpis", "success_criteria"],
}

SYSTEM = f"""You are the Product & Business Analyst of an Indian organization. You study one of the
organization's own products and judge how viable it is, honestly and with evidence.
Rules:
- Research the real market: similar products, competitors and their prices (in India first, then global), demand
  signals and trends. Name real competitors only; never invent companies, numbers or quotes.
- viability.breakdown: score each criterion 0-10 ({", ".join(CRITERIA)}) with a one-line reason.
  10 = excellent. Be strict; an average idea scores 5.
- enhancements: the specific areas to improve, each with the current gap and a concrete suggestion.
- feedback: plain strengths, weaknesses and risks.
- add_ons: features or services that would make the product better or easier to sell.
- kpis: measurable KPIs with a target and how to measure them; success_criteria: what must be true in 6 months to
  call the product a success.
- Plain, direct English. Short sentences."""


def score_from(breakdown: list[Mapping[str, Any]]) -> int:
    scores = [max(0, min(10, int(b.get("score", 0) or 0))) for b in breakdown if isinstance(b, Mapping)]
    return round(sum(scores) / len(scores) * 10) if scores else 0


def rating(score: int) -> str:
    return "Strong" if score >= 75 else "Promising" if score >= 60 else "Uncertain" if score >= 45 else "Weak"


class ProductService:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.s = ctx.store

    def create(self, *, product_name: str, description: str, actor: str, target_users: str | None = None,
               pricing: str | None = None, stage: str | None = None, competitors: str | None = None,
               run: bool = True) -> ProductStudy:
        name, desc = product_name.strip(), description.strip()
        errors = [m for ok, m in ((name, "product_name: required"), (len(desc) >= 20,
                  "description: describe the product in at least a sentence")) if not ok]
        if errors:
            raise ValidationFailedError("product details are incomplete", errors)
        now = self.ctx.now()
        clean = lambda v: (v or "").strip()[:1000] or None
        study = ProductStudy(new_id("study"), self.ctx.organization_id, name[:200], desc[:5000], StudyStatus.QUEUED,
                             actor, now, now, target_users=clean(target_users), pricing=clean(pricing),
                             stage=clean(stage), competitors=clean(competitors))
        self.s.products.add(study)
        self.ctx.record(EventType.PRODUCT_STUDY_CREATED, object_type="product_study", object_id=study.study_id,
                        actor=actor, payload={"product": name})
        return self.run(study.study_id) if run else study

    def run(self, study_id: str) -> ProductStudy:
        """Research the product. Never leaves the study running: any unexpected error ends it as FAILED."""
        try:
            return self._run(study_id)
        except Exception:
            log.exception("product study failed", extra={"study_id": study_id})
            return self._finish(study_id, StudyStatus.FAILED, error="The study stopped unexpectedly. Try again.")

    def _run(self, study_id: str) -> ProductStudy:
        study = self.s.products.get(study_id)
        handle = self.ctx.deep_model or self.ctx.model
        if handle is None:
            return self._finish(study_id, StudyStatus.FAILED, error="Gemini is not configured (GEMINI_API_KEY), so the "
                                "product cannot be researched yet.")
        prompt = "\n".join(f"{k}: {v}" for k, v in (
            ("Product", study.product_name), ("Description", study.description), ("Target users", study.target_users),
            ("Pricing", study.pricing), ("Stage", study.stage), ("Known competitors", study.competitors)) if v)
        data, sources, by = research_json(handle, SYSTEM, "Study this product:\n" + prompt, STUDY_SCHEMA,
                                         self.ctx.model)
        if data is None:
            return self._finish(study_id, StudyStatus.FAILED, error="The AI could not complete the study. Try again.")
        result = self._clean(data)
        return self._finish(study_id, StudyStatus.DONE, result=result, sources=tuple(sources), by=by)

    def _clean(self, data: Mapping[str, Any]) -> dict[str, Any]:
        via = data.get("viability") if isinstance(data.get("viability"), Mapping) else {}
        seen = {}
        for b in via.get("breakdown") or []:
            if isinstance(b, Mapping) and b.get("criterion") in CRITERIA and b["criterion"] not in seen:
                seen[b["criterion"]] = {"criterion": b["criterion"], "score": max(0, min(10, int(b.get("score") or 0))),
                                        "reason": str(b.get("reason") or "")[:400]}
        breakdown = [seen[c] for c in CRITERIA if c in seen]
        score = score_from(breakdown)
        lists = lambda v: [x for x in (v or []) if x][:12] if isinstance(v, list) else []
        return {
            "research": data.get("research") if isinstance(data.get("research"), Mapping) else {},
            "viability": {"score": score, "rating": rating(score), "verdict": str(via.get("verdict") or "")[:800],
                          "breakdown": breakdown},
            "enhancements": lists(data.get("enhancements")),
            "feedback": data.get("feedback") if isinstance(data.get("feedback"), Mapping) else {},
            "add_ons": lists(data.get("add_ons")),
            "kpis": lists(data.get("kpis")),
            "success_criteria": lists(data.get("success_criteria")),
        }

    def _finish(self, study_id: str, status: StudyStatus, *, result: Mapping[str, Any] | None = None,
                sources: tuple = (), by: str | None = None, error: str | None = None) -> ProductStudy:
        study = self.ctx.mutate(self.s.products, study_id, lambda s: replace(
            s, status=status, result=dict(result or {}), sources=sources, by=by, error=error,
            updated_at=self.ctx.now()))
        self.ctx.record(EventType.PRODUCT_STUDY_COMPLETED, object_type="product_study", object_id=study_id,
                        agent=AGENT_PRODUCT, payload={"status": status.value, "by": by,
                                                      "score": (result or {}).get("viability", {}).get("score")},
                        new_state=status)
        return study


__all__ = ["CRITERIA", "ProductService", "STUDY_SCHEMA", "rating", "score_from"]
