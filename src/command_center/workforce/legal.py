"""Legal, Compliance & Risk Officer: reviews a new client's requirements before we take the work on.

Input, one of:
  TEXT     - requirements typed or pasted (from a WhatsApp chat, email or meeting notes);
  UPLOAD   - a recorded call (audio is transcribed by Gemini) or a transcript file;
  AI_CALL  - our AI voice assistant calls the client and asks about their requirements; the transcript
             arrives when the call ends.

Output: the requirements, the legal issues they raise, scored risk factors, an overall risk score and
level, suggested improvements, questions to ask the client, and a printable review on the company
letterhead (see documents.py).

The overall score is computed from the factor scores (not taken from the model) so the headline always
matches the factors: 60% the worst factor, 40% the average.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Mapping

from ..audit import EventType
from ..common import new_id
from ..errors import ValidationFailedError
from .ai import ask_json
from .base import AGENT_LEGAL, Context
from .models import ClientIntake, IntakeSource, IntakeStatus

log = logging.getLogger("command_center.workforce.legal")

CATEGORIES = ("LEGAL", "COMPLIANCE", "DATA_PRIVACY", "FINANCIAL", "DELIVERY", "REPUTATIONAL")
SEVERITY = ("LOW", "MEDIUM", "HIGH")
RECOMMENDATIONS = ("PROCEED", "PROCEED_WITH_CONDITIONS", "DO_NOT_PROCEED")
AUDIO_TYPES = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".aac": "audio/aac",
               ".ogg": "audio/ogg", ".opus": "audio/ogg", ".amr": "audio/amr", ".webm": "audio/webm"}
TEXT_TYPES = (".txt", ".md", ".csv", ".vtt", ".srt")

_str = {"type": "string"}
_strs = {"type": "array", "items": _str}
INTAKE_SCHEMA = {
    "type": "object",
    "properties": {
        "client_summary": _str,
        "requirements": {"type": "array", "items": {"type": "object", "properties": {"item": _str, "details": _str}}},
        "legal_issues": {"type": "array", "items": {"type": "object", "properties": {
            "issue": _str, "area": _str, "explanation": _str, "severity": {"type": "string", "enum": list(SEVERITY)}}}},
        "risk_factors": {"type": "array", "items": {"type": "object", "properties": {
            "factor": _str, "category": {"type": "string", "enum": list(CATEGORIES)}, "score": {"type": "integer"},
            "likelihood": {"type": "string", "enum": list(SEVERITY)}, "impact": {"type": "string", "enum": list(SEVERITY)},
            "why": _str}}},
        "improvements": {"type": "array", "items": {"type": "object", "properties": {"suggestion": _str, "reduces": _str}}},
        "questions_for_client": _strs,
        "recommendation": {"type": "string", "enum": list(RECOMMENDATIONS)},
        "conditions": _strs,
    },
    "required": ["client_summary", "requirements", "legal_issues", "risk_factors", "improvements",
                 "questions_for_client", "recommendation", "conditions"],
}

SYSTEM = """You are the Legal, Compliance & Risk Officer of an Indian organization. A new client wants to work with us.
Read what the client asked for and review it before we accept the work.
Rules:
- requirements: every distinct thing the client wants, in plain words.
- legal_issues: legal or compliance questions the requirements raise under Indian law and common practice (for example
  contract terms, IT Act 2000, Digital Personal Data Protection Act 2023, consumer protection, intellectual property,
  advertising and TRAI rules, GST and invoicing, labour, licences, child safety for work with minors). Name the area;
  do not invent section numbers.
- risk_factors: score each 0-10 (10 = severe) with likelihood, impact and the underlying reason. Cover delivery,
  financial (payment terms, scope creep), data privacy, reputational and legal risk where relevant.
- improvements: what we should change, add to the contract or clarify to reduce each main risk.
- questions_for_client: what we still need to ask.
- recommendation: PROCEED, PROCEED_WITH_CONDITIONS (list the conditions) or DO_NOT_PROCEED.
- Base everything on what the client said. If something is unclear, say so instead of assuming.
- This is a risk review to help management, not legal advice."""


def overall_score(factors: list[Mapping[str, Any]]) -> int:
    scores = [max(0, min(10, int(f.get("score") or 0))) for f in factors]
    if not scores:
        return 0
    return round(min(100, 0.6 * max(scores) * 10 + 0.4 * (sum(scores) / len(scores)) * 10))


def level(score: int) -> str:
    return "LOW" if score < 30 else "MEDIUM" if score < 55 else "HIGH" if score < 75 else "CRITICAL"


class LegalService:
    def __init__(self, ctx: Context, outreach: Any = None):
        self.ctx = ctx
        self.s = ctx.store
        self.outreach = outreach

    # ------------------------------------------------------------------ intake
    def create(self, *, client_name: str, source: str, actor: str, requirements_text: str = "",
               company: str | None = None, phone: str | None = None, email: str | None = None,
               file_name: str | None = None, file_data: bytes | None = None, analyse: bool = True) -> ClientIntake:
        try:
            src = IntakeSource(source.upper())
        except ValueError:
            raise ValidationFailedError("invalid source", ["source: TEXT, UPLOAD or AI_CALL"]) from None
        name = client_name.strip()
        errors = [] if name else ["client_name: required"]
        text = (requirements_text or "").strip()
        if src is IntakeSource.TEXT and len(text) < 15:
            errors.append("requirements_text: describe what the client needs")
        if src is IntakeSource.UPLOAD and not file_data:
            errors.append("file: upload a call recording or transcript")
        norm_phone = None
        if src is IntakeSource.AI_CALL:
            from .sheets import normalize_phone
            norm_phone = normalize_phone(phone or "")
            if not norm_phone:
                errors.append("phone: a valid phone number is needed for the AI call")
            elif self.outreach is not None and self.outreach._blocked(norm_phone):
                errors.append("phone: this number must not be called (they asked, or it was a wrong number)")
            elif self.s.intakes.list(lambda i: i.phone == norm_phone and i.status is IntakeStatus.AWAITING_CALL):
                errors.append("phone: a call to this number is already waiting")
        if errors:
            raise ValidationFailedError("client intake is incomplete", errors)
        if src is IntakeSource.UPLOAD:
            text = (text + "\n\n" if text else "") + self._read_upload(file_name or "upload", file_data or b"")
            if len(text.strip()) < 15:
                raise ValidationFailedError("client intake is incomplete", ["file: there is no text to review in this file"])
        now = self.ctx.now()
        clean = lambda v: (v or "").strip()[:200] or None
        intake = ClientIntake(new_id("intake"), self.ctx.organization_id, name[:200], src,
                              IntakeStatus.AWAITING_CALL if src is IntakeSource.AI_CALL else IntakeStatus.REVIEWING,
                              actor, now, now, company=clean(company),
                              phone=norm_phone or clean(phone), email=clean(email), requirements_text=text[:30000],
                              file_name=clean(file_name))
        self.s.intakes.add(intake)
        self.ctx.record(EventType.INTAKE_CREATED, object_type="intake", object_id=intake.intake_id, actor=actor,
                        payload={"source": src.value, "client": intake.client_name})
        if src is IntakeSource.AI_CALL:
            return self._queue_call(intake)
        return self.analyse(intake.intake_id) if analyse else intake

    def _read_upload(self, file_name: str, data: bytes) -> str:
        ext = ("." + file_name.rsplit(".", 1)[-1].lower()) if "." in file_name else ""
        if ext in TEXT_TYPES:
            return data.decode("utf-8", errors="replace").strip()
        if ext == ".docx":
            return _docx_text(data)
        if ext == ".pdf":
            return self._pdf_text(data)
        if ext in AUDIO_TYPES:
            handle = self.ctx.deep_model or self.ctx.model
            transcribe = getattr(getattr(handle, "provider", None), "transcribe", None)
            if transcribe is None:
                raise ValidationFailedError("audio cannot be transcribed yet",
                                            ["Gemini is not configured; upload a text transcript instead"])
            from ..model_providers import ModelProviderError
            try:
                text = transcribe(handle.model, data, AUDIO_TYPES[ext])
            except ModelProviderError as exc:
                raise ValidationFailedError("the recording could not be transcribed", [str(exc)]) from None
            if not text:
                raise ValidationFailedError("the recording could not be transcribed", ["no speech found"])
            return text
        raise ValidationFailedError("unsupported file type", [
            "file: audio (" + ", ".join(AUDIO_TYPES) + ") or text (" + ", ".join(TEXT_TYPES + (".docx", ".pdf")) + ")"])

    def _pdf_text(self, data: bytes) -> str:
        """Text of a PDF: read directly when it has a text layer, otherwise (a scan) read by Gemini."""
        text = _pdf_text_layer(data)
        if len(text) >= MIN_PDF_TEXT:
            return text
        handle = self.ctx.deep_model or self.ctx.model
        read = getattr(getattr(handle, "provider", None), "read_document", None)
        if read is None:
            raise ValidationFailedError("this PDF has no readable text",
                                        ["it looks like a scan; Gemini is needed to read it, or upload a Word file"])
        from ..model_providers import ModelProviderError
        try:
            text = read(handle.model, data, "application/pdf")
        except ModelProviderError as exc:
            raise ValidationFailedError("the PDF could not be read", [str(exc)]) from None
        if not text:
            raise ValidationFailedError("the PDF could not be read", ["no text found"])
        return text

    # ------------------------------------------------------------------ AI intake call
    def _queue_call(self, intake: ClientIntake) -> ClientIntake:
        if self.outreach is None:
            raise ValidationFailedError("calling is not available", ["outreach service missing"])
        contact = self.outreach.add_intake_contact(intake)
        return self.ctx.mutate(self.s.intakes, intake.intake_id, lambda i: replace(
            i, contact_id=contact.contact_id, updated_at=self.ctx.now()))

    def call_completed(self, intake_id: str, transcript_text: str) -> ClientIntake:
        """The intake call ended: keep what the client said and review it."""
        intake = self.ctx.mutate(self.s.intakes, intake_id, lambda i: replace(
            i, requirements_text=((i.requirements_text + "\n\n") if i.requirements_text else "") + transcript_text,
            status=IntakeStatus.REVIEWING, updated_at=self.ctx.now()))
        if len(transcript_text.strip()) < 15:
            return self._done(intake_id, IntakeStatus.FAILED,
                              error="The call ended before the client described their requirements.")
        return self.analyse(intake.intake_id)

    def call_failed(self, intake_id: str, reason: str) -> None:
        """No more calls will be made: say so instead of waiting for ever."""
        if self.s.intakes.get(intake_id).status is IntakeStatus.AWAITING_CALL:
            self._done(intake_id, IntakeStatus.FAILED, error=reason)

    # ------------------------------------------------------------------ analysis
    def analyse(self, intake_id: str) -> ClientIntake:
        """Review the requirements. Never leaves the intake reviewing: any unexpected error ends it as FAILED."""
        try:
            return self._analyse(intake_id)
        except Exception:
            log.exception("client review failed", extra={"intake_id": intake_id})
            return self._done(intake_id, IntakeStatus.FAILED, error="The review stopped unexpectedly. Try again.")

    def _analyse(self, intake_id: str) -> ClientIntake:
        intake = self.s.intakes.get(intake_id)
        handle = self.ctx.deep_model or self.ctx.model
        if handle is None:
            return self._done(intake_id, IntakeStatus.FAILED, error="Gemini is not configured (GEMINI_API_KEY), so the "
                              "requirements cannot be reviewed yet.")
        who = intake.client_name + (f" ({intake.company})" if intake.company else "")
        data = ask_json(handle, SYSTEM, f"Client: {who}\nHow we received this: {intake.source.value}\n\n"
                                        f"What the client said / asked for:\n{intake.requirements_text}", INTAKE_SCHEMA,
                        self.ctx.model)
        if data is None:
            return self._done(intake_id, IntakeStatus.FAILED, error="The AI could not complete the review. Try again.")
        analysis = self._clean(data)
        return self._done(intake_id, IntakeStatus.ANALYSED, analysis=analysis, score=analysis["overall_risk_score"],
                          risk=analysis["risk_level"], by="gemini")

    def _clean(self, data: Mapping[str, Any]) -> dict[str, Any]:
        def items(key: str, limit: int = 15) -> list:
            v = data.get(key)
            return [x for x in v if x][:limit] if isinstance(v, list) else []
        factors = []
        for f in items("risk_factors", 20):
            if isinstance(f, Mapping):
                factors.append({"factor": str(f.get("factor") or "")[:200],
                                "category": f.get("category") if f.get("category") in CATEGORIES else "LEGAL",
                                "score": max(0, min(10, int(f.get("score") or 0))),
                                "likelihood": f.get("likelihood") if f.get("likelihood") in SEVERITY else "MEDIUM",
                                "impact": f.get("impact") if f.get("impact") in SEVERITY else "MEDIUM",
                                "why": str(f.get("why") or "")[:500]})
        factors.sort(key=lambda f: f["score"], reverse=True)
        score = overall_score(factors)
        rec = data.get("recommendation") if data.get("recommendation") in RECOMMENDATIONS else "PROCEED_WITH_CONDITIONS"
        return {"client_summary": str(data.get("client_summary") or "")[:1500],
                "requirements": items("requirements", 25), "legal_issues": items("legal_issues"),
                "risk_factors": factors, "overall_risk_score": score, "risk_level": level(score),
                "improvements": items("improvements"), "questions_for_client": items("questions_for_client"),
                "recommendation": rec, "conditions": items("conditions")}

    def _done(self, intake_id: str, status: IntakeStatus, *, analysis: Mapping[str, Any] | None = None,
              score: int | None = None, risk: str | None = None, by: str | None = None,
              error: str | None = None) -> ClientIntake:
        intake = self.ctx.mutate(self.s.intakes, intake_id, lambda i: replace(
            i, status=status, analysis=dict(analysis or i.analysis), risk_score=score if score is not None else i.risk_score,
            risk_level=risk or i.risk_level, by=by or i.by, error=error, updated_at=self.ctx.now()))
        self.ctx.record(EventType.INTAKE_ANALYSED, object_type="intake", object_id=intake_id, agent=AGENT_LEGAL,
                        payload={"status": status.value, "risk_score": score, "risk_level": risk}, new_state=status)
        if risk in ("HIGH", "CRITICAL"):
            self.ctx.alert(severity="WATCH" if risk == "HIGH" else "CRITICAL", category="client_risk",
                           title=f"{risk.title()} risk: new client {intake.client_name}",
                           description=f"Risk score {score}/100. Review before accepting the work.", agent=AGENT_LEGAL,
                           related_type="intake", related_id=intake_id, dedupe_key=f"intake:{intake_id}")
        return intake


MIN_PDF_TEXT = 40  # fewer characters than this means the PDF is a scan with no text layer


def _pdf_text_layer(data: bytes) -> str:
    import io
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:  # pragma: no cover - pypdf ships with the workforce extra
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ValidationFailedError("the PDF is password-protected", ["file: remove the password and upload again"])
        return "\n\n".join((page.extract_text() or "").strip() for page in reader.pages).strip()
    except ValidationFailedError:
        raise
    except (PdfReadError, ValueError, OSError):
        raise ValidationFailedError("the PDF could not be read", ["file: not a valid PDF"]) from None


def _docx_text(data: bytes) -> str:
    import io
    import re
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml").decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, KeyError):
        raise ValidationFailedError("the .docx file could not be read", ["file: not a Word document"]) from None
    xml = re.sub(r"</w:p>", "\n", xml)
    return re.sub(r"<[^>]+>", "", xml).strip()


__all__ = ["AUDIO_TYPES", "CATEGORIES", "INTAKE_SCHEMA", "LegalService", "level", "overall_score"]
