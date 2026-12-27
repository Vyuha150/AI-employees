"""Gemini-backed understanding: what happened on a call, and what an employee's report says.

Each function asks the model for JSON matching a small schema and validates the answer. If no model
is configured, or the model fails or answers out of contract, simple keyword rules take over and the
result says so (`by="rules"`), so a missing API key never stops the agents.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..model_providers import ModelProvider, ModelProviderError, ModelSession
from .models import CallOutcome, InterestReason

log = logging.getLogger("command_center.workforce.ai")


@dataclass(frozen=True)
class ModelHandle:
    provider: ModelProvider
    model: str
    max_tokens: int = 2000
    effort: str | None = "low"


@dataclass(frozen=True)
class CallVerdict:
    outcome: CallOutcome
    interest_reason: InterestReason | None
    summary: str
    callback_time: str | None
    by: str


@dataclass(frozen=True)
class ParsedReport:
    is_report: bool
    done: tuple[str, ...]
    planned: tuple[str, ...]
    blockers: tuple[str, ...]
    summary: str
    by: str


RETRY_DELAYS = (2.0, 6.0)
CALL_TIMEOUT = 150.0            # seconds per request; a hung request is retried, then the fallback model


SHORT_TIMEOUT = 30.0            # one call, reply or report: a few lines of text, so a slow answer is a stuck one


def _quota_spent(exc: ModelProviderError) -> bool:
    """429 because the plan's quota is used up (retrying soon will not help), not a short burst."""
    return "429" in str(exc) and "quota" in str(exc).lower()


def _ask_json(handle: ModelHandle | None, system: str, prompt: str, schema: Mapping[str, Any],
              fallback: ModelHandle | None = None, timeout: float | None = None) -> dict | None:
    """One JSON answer in the given schema, or None (callers then fall back to rules).

    The schema is enforced by the provider where it can (Gemini structured output) and is also spelled
    out in the instructions. Busy or rate-limited models are retried twice; a model that rejects the
    schema is asked again with the schema in the prompt only. If the model stays unavailable, the
    fallback model (usually the fast one) is tried."""
    if handle is None:
        return None
    strict = True
    attempt = 0
    while True:
        session = ModelSession(getattr(handle.provider, "name", "model"), handle.model, handle.max_tokens,
                               handle.effort, f"{system}\n\nAnswer with one JSON object that matches this JSON "
                               f"Schema exactly (same field names):\n{json.dumps(schema)}", strict_schema=strict,
                               timeout_seconds=timeout or CALL_TIMEOUT)
        try:
            turn = handle.provider.generate_structured(session, prompt, schema)
            break
        except ModelProviderError as exc:
            if strict and not exc.retryable and "400" in str(exc):
                strict = False                      # schema not accepted by this model: prompt-only
                continue
            if exc.retryable and not _quota_spent(exc) and attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
                attempt += 1
                continue
            if fallback is not None and fallback.model != handle.model:
                log.warning("model unavailable; trying the fallback model", extra={"error": str(exc)})
                return _ask_json(fallback, system, prompt, schema)
            log.warning("model call failed; using rules", extra={"error": str(exc)})
            return None
    data = parse_json_text((turn.text or "").strip())
    if data is None:
        log.warning("model returned non-JSON; using rules")
    return data


ask_json = _ask_json


def parse_json_text(text: str) -> dict | None:
    """The JSON object in a free-text answer (models sometimes wrap it in prose or code fences)."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def research_json(handle: ModelHandle | None, system: str, prompt: str, schema: Mapping[str, Any],
                  fallback: ModelHandle | None = None) -> tuple[dict | None, list[dict], str]:
    """Ask for JSON, with Google Search when the provider supports it. Returns (data, sources, by)."""
    if handle is None:
        return None, [], "none"
    research = getattr(handle.provider, "research", None)
    required = [k for k in schema.get("required", []) if isinstance(k, str)]
    for attempt in range(len(RETRY_DELAYS) + 1) if research is not None else ():
        try:
            text, sources = research(handle.model, system, prompt + "\n\nAnswer with one JSON object matching this "
                                     "JSON Schema exactly (same field names), and nothing else:\n"
                                     f"{json.dumps(schema)}", max_tokens=handle.max_tokens)
        except ModelProviderError as exc:
            if exc.retryable and not _quota_spent(exc) and attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
                continue
            log.warning("web research failed; retrying without web search", extra={"error": str(exc)})
            break
        data = parse_json_text(text)
        if data is not None and all(k in data for k in required):
            return data, sources, "gemini + web search"
        log.warning("research answer did not match the schema; retrying without web search")
        break
    data = _ask_json(handle, system, prompt, schema, fallback)
    return data, [], "gemini" if data is not None else "none"


# ---------------------------------------------------------------------------------------
# calls
# ---------------------------------------------------------------------------------------
CALL_SCHEMA = {
    "type": "object",
    "properties": {
        "outcome": {"type": "string", "enum": ["INTERESTED", "NOT_INTERESTED", "UNCLEAR", "WRONG_NUMBER", "DO_NOT_CALL"]},
        "interest_reason": {"type": ["string", "null"], "enum": ["PRICE", "DEMO", "CALL_BACK", "WANTS_DETAILS", "OTHER", None]},
        "summary": {"type": "string"},
        "callback_time": {"type": ["string", "null"]},
    },
    "required": ["outcome", "interest_reason", "summary", "callback_time"],
}

CALL_SYSTEM = """You review transcripts of short sales calls made by an AI assistant and label the outcome.
Rules:
- INTERESTED: the client asked about price or fees, asked for a demo or meeting, asked to be called back later,
  or asked for details to be sent. Set interest_reason to PRICE, DEMO, CALL_BACK or WANTS_DETAILS
  (OTHER for any other clear interest).
- NOT_INTERESTED: the client clearly declined.
- WRONG_NUMBER: the person is not the intended client or organisation.
- DO_NOT_CALL: the client asked never to be contacted again.
- UNCLEAR: the call ended without a clear answer (dropped, very short, only greetings).
- summary: one or two plain sentences a human telecaller can act on. Never invent details. Say "the client" or
  "they", never "he" or "she": a name does not tell you.
- callback_time: the time the client asked to be called back, in their words, else null.
- The call may be in Telugu, Hindi or another language. Always write summary and callback_time in English,
  and mention in the summary which language the client spoke if it was not English.
Answer with JSON only."""


def transcript_text(turns: Sequence[Mapping[str, str]]) -> str:
    return "\n".join(f"{'AI' if t.get('role') == 'assistant' else 'Client'}: {t.get('text', '').strip()}"
                     for t in turns if t.get("text"))


_PRICE = re.compile(r"\b(price|pricing|cost|costs|fee|fees|charges?|how much|rate|quotation|quote|budget)\b", re.I)
_DEMO = re.compile(r"\b(demo|demonstration|meeting|presentation|show me|visit|come and)\b", re.I)
_CALLBACK = re.compile(r"\b(call (me )?(back|later|tomorrow)|busy now|in a meeting|later today|after \d|next week)\b", re.I)
_DETAILS = re.compile(r"\b(send (me |us )?(the )?(details|brochure|information|info)|share (the )?(details|brochure)|whatsapp (me )?(the )?details|mail (me )?(the )?details)\b", re.I)
_WHEN = re.compile(r"\b(?:(?:tomorrow|today|tonight|next week|this week|(?:on )?(?:monday|tuesday|wednesday|thursday|"
                   r"friday|saturday|sunday))(?: (?:morning|afternoon|evening|night))?|(?:after|at|around|by) \d{1,2}"
                   r"(?:[:.]\d{2})? ?(?:am|pm|o'?clock)?|in the (?:morning|afternoon|evening)|(?:this|in an?) "
                   r"(?:evening|afternoon|hour))\b", re.I)
_NO = re.compile(r"\b(not interested|no thanks|no thank you|don'?t need|not required|not now|we already have)\b", re.I)
_DNC = re.compile(r"\b(don'?t call|do not call|stop calling|remove (my|this) number|never call)\b", re.I)
_WRONG = re.compile(r"\b(wrong number|no such|not (him|her|the person)|you have the wrong)\b", re.I)


def classify_call(handle: ModelHandle | None, turns: Sequence[Mapping[str, str]], pitch: str) -> CallVerdict:
    client_said = " ".join(t.get("text", "") for t in turns if t.get("role") != "assistant").strip()
    if not client_said:
        return CallVerdict(CallOutcome.UNCLEAR, None, "The client did not say anything on the call.", None, "rules")
    data = _ask_json(handle, CALL_SYSTEM, f"What we offered:\n{pitch}\n\nTranscript:\n{transcript_text(turns)}",
                     CALL_SCHEMA, timeout=SHORT_TIMEOUT)
    if data is not None:
        try:
            outcome = CallOutcome(str(data["outcome"]))
            if outcome in (CallOutcome.NO_ANSWER, CallOutcome.BUSY, CallOutcome.FAILED):
                raise ValueError("transport outcomes are not the model's to decide")
            reason = InterestReason(data["interest_reason"]) if data.get("interest_reason") else None
            if outcome is CallOutcome.INTERESTED and reason is None:
                reason = InterestReason.OTHER
            if outcome is not CallOutcome.INTERESTED:
                reason = None
            summary = str(data.get("summary") or "").strip()[:600] or "No summary."
            cb = str(data["callback_time"]).strip()[:120] if data.get("callback_time") else None
            return CallVerdict(outcome, reason, summary, cb, "gemini")
        except (KeyError, ValueError):
            log.warning("model answer out of contract; using rules")
    return _rules_call(client_said)


def _rules_call(text: str) -> CallVerdict:
    snippet = text[:200]
    if _DNC.search(text):
        return CallVerdict(CallOutcome.DO_NOT_CALL, None, f"Asked not to be called again. Client said: \"{snippet}\"", None, "rules")
    if _WRONG.search(text):
        return CallVerdict(CallOutcome.WRONG_NUMBER, None, f"Wrong number. Client said: \"{snippet}\"", None, "rules")
    if re.search(r"\bnot interested\b", text, re.I):        # "not interested, the price is too high" is a no
        return CallVerdict(CallOutcome.NOT_INTERESTED, None, f"Not interested. Client said: \"{snippet}\"", None, "rules")
    for rx, reason in ((_PRICE, InterestReason.PRICE), (_DEMO, InterestReason.DEMO), (_CALLBACK, InterestReason.CALL_BACK)):
        if rx.search(text):
            when = _WHEN.search(text) if _CALLBACK.search(text) or re.search(r"\bcall\b", text, re.I) else None
            return CallVerdict(CallOutcome.INTERESTED, reason, f"Interested ({reason.value.lower().replace('_', ' ')}). "
                               f"Client said: \"{snippet}\"", when.group(0) if when else None, "rules")
    if _DETAILS.search(text):
        return CallVerdict(CallOutcome.INTERESTED, InterestReason.WANTS_DETAILS,
                           f"Interested (wants details). Client said: \"{snippet}\"", None, "rules")
    if _NO.search(text):
        return CallVerdict(CallOutcome.NOT_INTERESTED, None, f"Not interested. Client said: \"{snippet}\"", None, "rules")
    if re.search(r"\b(yes|sure|interested|tell me more|okay send|send (me )?details)\b", text, re.I):
        return CallVerdict(CallOutcome.INTERESTED, InterestReason.OTHER, f"Showed interest. Client said: \"{snippet}\"",
                           None, "rules")
    return CallVerdict(CallOutcome.UNCLEAR, None, f"No clear answer. Client said: \"{snippet}\"", None, "rules")


# ---------------------------------------------------------------------------------------
# client WhatsApp replies
# ---------------------------------------------------------------------------------------
def classify_reply(handle: ModelHandle | None, text: str, pitch: str) -> CallVerdict:
    return classify_call(handle, [{"role": "client", "text": text}], pitch)


# ---------------------------------------------------------------------------------------
# daily reports
# ---------------------------------------------------------------------------------------
REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "is_report": {"type": "boolean"},
        "done": {"type": "array", "items": {"type": "string"}},
        "planned": {"type": "array", "items": {"type": "string"}},
        "blockers": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["is_report", "done", "planned", "blockers", "summary"],
}

REPORT_SYSTEM = """You read daily work reports that employees send by WhatsApp or email.
Extract short bullet items, in the employee's own meaning, without inventing anything:
- done: work completed today
- planned: what they plan to do next
- blockers: problems or help needed (empty if none)
- summary: one sentence for the director; use the name or "they", never "he" or "she"
- is_report: false if the message is not a work report at all (for example only "ok", "hi", or a question)
Answer with JSON only."""


def parse_report(handle: ModelHandle | None, text: str, employee_name: str, team: str) -> ParsedReport:
    text = text.strip()
    data = _ask_json(handle, REPORT_SYSTEM, f"Employee: {employee_name} (team: {team})\nMessage:\n{text}",
                     REPORT_SCHEMA, timeout=SHORT_TIMEOUT)
    if data is not None:
        try:
            clean = lambda k: tuple(str(x).strip()[:300] for x in (data.get(k) or []) if str(x).strip())[:20]
            return ParsedReport(bool(data["is_report"]), clean("done"), clean("planned"), clean("blockers"),
                                str(data.get("summary") or "").strip()[:400], "gemini")
        except (KeyError, TypeError):
            log.warning("model answer out of contract; using rules")
    return _rules_report(text)


def form_report(done: str, planned: str, blockers: str) -> ParsedReport:
    """The dashboard form: one item per line in three boxes."""
    lines = lambda text: tuple(x[:300] for raw in text.splitlines() if (x := raw.strip(" -*•\t")))[:20]
    d, p = lines(done), lines(planned)
    b = tuple(x for x in lines(blockers) if not _NOTHING.match(x))
    parts = [f"{head}: " + "; ".join(items) for head, items in (("Done", d), ("Next", p), ("Blocker", b)) if items]
    return ParsedReport(bool(d) and not all(_NOTHING.match(x) for x in d), d, p, b, "\n".join(parts), "form")


_KEYS = (r"done|completed|today|work done|tasks done|planned|plan|tomorrow|next|blockers?|issues?|problems?|"
         r"challenges?")
_SECTION = re.compile(rf"^\s*({_KEYS})\s*[:\-]\s*(.*)$", re.I)
_INLINE = re.compile(rf"(?<=\S)[\s.;,]*\b({_KEYS})\s*:", re.I)      # "...visits. Tomorrow: ..." on one line
_NUMBERED = re.compile(r"^\s*([123])[.)]\s*(.*)$")
_NOTHING = re.compile(r"^(none|no|nil|nothing|na|n/a|no blockers?|no issues?|-)\.?$", re.I)


def _bucket(key: str) -> str:
    key = key.lower()
    if key in ("planned", "plan", "tomorrow", "next"):
        return "planned"
    if key.startswith(("blocker", "issue", "problem", "challenge")):
        return "blockers"
    return "done"


def _rules_report(text: str) -> ParsedReport:
    words = re.findall(r"\w+", text)
    if len(words) < 4:
        return ParsedReport(False, (), (), (), "", "rules")
    text = _INLINE.sub(lambda m: "\n" + m.group(1) + ":", text)
    lines = [raw.strip(" -*•\t") for raw in text.splitlines()]
    lines = [x for x in lines if x]
    # replies to "1. done  2. plan  3. blockers" without headings
    numbered = not any(_SECTION.match(x) for x in lines) and \
        {m.group(1) for x in lines if (m := _NUMBERED.match(x))} >= {"1", "2"}
    buckets: dict[str, list[str]] = {"done": [], "planned": [], "blockers": []}
    current = "done"
    for line in lines:
        m = _SECTION.match(line)
        n = _NUMBERED.match(line) if numbered else None
        if m:
            current, line = _bucket(m.group(1)), m.group(2).strip()
        elif n:
            current, line = {"1": "done", "2": "planned", "3": "blockers"}[n.group(1)], n.group(2).strip()
        for item in re.split(r"\s*;\s*", line):
            item = item.strip(" .")
            if item and not (current == "blockers" and _NOTHING.match(item)):
                buckets[current].append(item[:300])
    parts = []
    if buckets["done"]:
        parts.append("Done: " + "; ".join(buckets["done"]))
    if buckets["planned"]:
        parts.append("Next: " + "; ".join(buckets["planned"]))
    if buckets["blockers"]:
        parts.append("Blocker: " + "; ".join(buckets["blockers"]))
    summary = (". ".join(parts) or text.strip())[:400]
    return ParsedReport(True, tuple(buckets["done"]), tuple(buckets["planned"]), tuple(buckets["blockers"]),
                        summary, "rules")
