"""Real connections to the outside world: phone calls (Plivo), WhatsApp (Meta Cloud API) and email.

Each channel is configured only from environment variables. When a channel is not configured it
runs in simulation: the message or call is recorded with status SIMULATED and nothing leaves the
system. Simulation is always visible (status, `simulated=True`), never presented as a real send.

Environment variables (names only; values are secrets):
  Plivo:     PLIVO_AUTH_ID, PLIVO_AUTH_TOKEN, PLIVO_FROM_NUMBER
  WhatsApp:  WHATSAPP_ACCESS_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_APP_SECRET, WHATSAPP_VERIFY_TOKEN,
             WHATSAPP_API_VERSION (optional, default v23.0)
  Email:     SMTP_HOST, SMTP_PORT, SMTP_SECURE, SMTP_USER, SMTP_PASS, SMTP_FROM (same names as the
             Command Center), IMAP_HOST, IMAP_PORT, IMAP_USER, IMAP_PASS (for reading report replies)
             EMAIL_ENABLED: nothing is sent or read unless this is "true", even with an account set
  Meta Ads:  META_ADS_ACCESS_TOKEN, META_AD_ACCOUNT_ID, META_API_VERSION (read only; see ads.py)
  Public:    CC_PUBLIC_BASE_URL (https address Plivo calls back on), CC_WEBHOOK_SECRET
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import hmac
import imaplib
import logging
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Mapping, Sequence

log = logging.getLogger("command_center.workforce.channels")


@dataclass(frozen=True)
class SendResult:
    ok: bool
    simulated: bool = False
    provider_id: str | None = None
    error: str | None = None


# ---------------------------------------------------------------------------------------
# signed callback links (Plivo answer / hangup URLs)
# ---------------------------------------------------------------------------------------
def sign(secret: str, value: str) -> str:
    return hmac.new(secret.encode(), value.encode(), hashlib.sha256).hexdigest()[:32]


def verify_signed(secret: str, value: str, token: str | None) -> bool:
    return bool(token) and hmac.compare_digest(sign(secret, value), str(token))


# ---------------------------------------------------------------------------------------
# telephony
# ---------------------------------------------------------------------------------------
class Telephony:
    name = "dry_run"
    simulated = True

    def place_call(self, *, to: str, call_id: str, answer_url: str, hangup_url: str, time_limit: int) -> SendResult:
        return SendResult(True, simulated=True, provider_id=f"sim-{call_id[:8]}")

    def hangup(self, provider_call_id: str) -> None:
        return None


@dataclass
class PlivoTelephony(Telephony):
    auth_id: str
    auth_token: str = field(repr=False)
    from_number: str
    client: Any = None                       # injected httpx.Client (tests)
    name = "plivo"
    simulated = False

    def _http(self) -> Any:
        if self.client is None:
            import httpx
            self.client = httpx.Client(timeout=20.0, auth=(self.auth_id, self.auth_token))
        return self.client

    def place_call(self, *, to: str, call_id: str, answer_url: str, hangup_url: str, time_limit: int) -> SendResult:
        url = f"https://api.plivo.com/v1/Account/{self.auth_id}/Call/"
        body = {"from": self.from_number.lstrip("+"), "to": to.lstrip("+"), "answer_url": answer_url,
                "answer_method": "POST", "hangup_url": hangup_url, "hangup_method": "POST",
                "ring_timeout": 30, "time_limit": time_limit, "machine_detection": "hangup"}
        try:
            r = self._http().post(url, json=body)
        except Exception as exc:                   # network error: the call was not placed
            return SendResult(False, error=f"plivo unreachable: {type(exc).__name__}")
        if r.status_code >= 300:
            return SendResult(False, error=f"plivo error {r.status_code}: {r.text[:300]}")
        data = r.json()
        uuid = data.get("request_uuid") or (data.get("call_uuid") or [None])
        return SendResult(True, provider_id=uuid if isinstance(uuid, str) else (uuid[0] if uuid else None))

    def hangup(self, provider_call_id: str) -> None:
        try:
            self._http().delete(f"https://api.plivo.com/v1/Account/{self.auth_id}/Call/{provider_call_id}/")
        except Exception:
            log.warning("plivo hangup failed", extra={"provider_call_id": provider_call_id})


# ---------------------------------------------------------------------------------------
# WhatsApp
# ---------------------------------------------------------------------------------------
class WhatsApp:
    name = "dry_run"
    simulated = True

    def send_template(self, to: str, template: str, language: str, params: Sequence[str]) -> SendResult:
        return SendResult(True, simulated=True)

    def send_text(self, to: str, text: str) -> SendResult:
        return SendResult(True, simulated=True)


@dataclass
class MetaWhatsApp(WhatsApp):
    access_token: str = field(repr=False)
    phone_number_id: str
    api_version: str = "v23.0"
    client: Any = None
    name = "meta"
    simulated = False

    def _post(self, payload: Mapping[str, Any]) -> SendResult:
        url = f"https://graph.facebook.com/{self.api_version}/{self.phone_number_id}/messages"
        try:
            if self.client is None:
                import httpx
                self.client = httpx.Client(timeout=20.0)
            r = self.client.post(url, json=payload, headers={"Authorization": f"Bearer {self.access_token}"})
        except Exception as exc:
            return SendResult(False, error=f"whatsapp unreachable: {type(exc).__name__}")
        if r.status_code >= 300:
            return SendResult(False, error=f"whatsapp error {r.status_code}: {r.text[:300]}")
        msgs = r.json().get("messages") or [{}]
        return SendResult(True, provider_id=msgs[0].get("id"))

    def send_template(self, to: str, template: str, language: str, params: Sequence[str]) -> SendResult:
        comp = [{"type": "body", "parameters": [{"type": "text", "text": str(p)[:1000]} for p in params]}] if params else []
        return self._post({"messaging_product": "whatsapp", "to": to.lstrip("+"), "type": "template",
                           "template": {"name": template, "language": {"code": language}, "components": comp}})

    def send_text(self, to: str, text: str) -> SendResult:
        """Free-form text: only delivered inside the 24-hour window after the person messaged us."""
        return self._post({"messaging_product": "whatsapp", "to": to.lstrip("+"), "type": "text",
                           "text": {"body": text[:4096]}})


def verify_meta_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:])


def parse_whatsapp_webhook(payload: Mapping[str, Any]) -> list[dict[str, str]]:
    """Inbound text messages from a Meta webhook body: [{"from": "+91...", "id": ..., "text": ...}]."""
    out = []
    for entry in payload.get("entry") or ():
        for change in entry.get("changes") or ():
            value = change.get("value") or {}
            for m in value.get("messages") or ():
                text = (m.get("text") or {}).get("body") or (m.get("button") or {}).get("text") \
                    or ((m.get("interactive") or {}).get("button_reply") or {}).get("title")
                if text:
                    out.append({"from": "+" + str(m.get("from", "")).lstrip("+"), "id": str(m.get("id") or ""),
                                "text": str(text)})
    return out


# ---------------------------------------------------------------------------------------
# email
# ---------------------------------------------------------------------------------------
class Mailer:
    name = "dry_run"
    simulated = True

    def send(self, to: str, subject: str, body: str) -> SendResult:
        return SendResult(True, simulated=True)


@dataclass
class SmtpMailer(Mailer):
    host: str
    port: int
    secure: bool
    user: str | None
    password: str | None = field(repr=False, default=None)
    sender: str | None = None
    name = "smtp"
    simulated = False

    def connect(self) -> smtplib.SMTP:
        """An encrypted, signed-in connection."""
        if self.secure:
            server: smtplib.SMTP = smtplib.SMTP_SSL(self.host, self.port, context=ssl.create_default_context(), timeout=20)
        else:
            server = smtplib.SMTP(self.host, self.port, timeout=20)
        try:
            if not self.secure:
                server.starttls(context=ssl.create_default_context())
            if self.user:
                server.login(self.user, self.password or "")
        except Exception:
            server.close()
            raise
        return server

    def send(self, to: str, subject: str, body: str) -> SendResult:
        msg = EmailMessage()
        msg["From"] = self.sender or self.user or "no-reply@localhost"
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        try:
            with self.connect() as server:
                server.send_message(msg)
        except Exception as exc:
            return SendResult(False, error=f"email failed: {type(exc).__name__}")
        return SendResult(True, provider_id=msg.get("Message-ID"))


@dataclass
class ImapInbox:
    """Reads unread replies (daily reports sent by email) and marks them read."""

    host: str
    port: int
    user: str
    password: str = field(repr=False)

    def fetch_unseen(self, limit: int = 50) -> list[dict[str, str]]:
        out = []
        with imaplib.IMAP4_SSL(self.host, self.port, ssl_context=ssl.create_default_context()) as box:
            box.login(self.user, self.password)
            box.select("INBOX")
            _, data = box.search(None, "UNSEEN")
            for num in (data[0].split() if data and data[0] else [])[:limit]:
                _, parts = box.fetch(num, "(RFC822)")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if raw is None:
                    continue
                msg = email.message_from_bytes(raw, policy=email.policy.default)
                body = msg.get_body(preferencelist=("plain", "html"))
                text = body.get_content() if body is not None else ""
                if body is not None and body.get_content_type() == "text/html":
                    text = html_to_text(text)
                sender = email.utils.parseaddr(str(msg.get("From", "")))[1].lower()
                out.append({"from": sender, "subject": str(msg.get("Subject", "")), "text": strip_quoted(text),
                            "id": str(msg.get("Message-ID", ""))})
                box.store(num, "+FLAGS", "\\Seen")
        return out


_TAG = re.compile(r"<(script|style)[^>]*>.*?</\1>|<[^>]+>", re.S | re.I)


def html_to_text(html: str) -> str:
    import html as _html
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", html)
    text = _html.unescape(_TAG.sub("", text))
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def strip_quoted(text: str) -> str:
    """Keep only the new part of an email reply: drop the quoted original ("On ... wrote:", "> " lines,
    Outlook's "From:/Sent:" block) and the signature."""
    lines = text.replace("\r\n", "\n").splitlines()
    keep: list[str] = []
    for i, line in enumerate(lines):
        s = line.strip()
        low = s.lower()
        nxt = lines[i + 1].strip().lower() if i + 1 < len(lines) else ""
        if (s.startswith(">") or s.startswith("-----Original Message-----") or s == "--"
                or (low.startswith("on ") and (low.endswith("wrote:") or nxt.endswith("wrote:")))
                or (low.startswith("from:") and any(l.strip().lower().startswith(("sent:", "date:"))
                                                    for l in lines[i + 1:i + 3]))
                or low.startswith("sent from my ")):
            break
        keep.append(line)
    return "\n".join(keep).strip()


# ---------------------------------------------------------------------------------------
# construction from the environment
# ---------------------------------------------------------------------------------------
@dataclass
class Channels:
    telephony: Telephony
    whatsapp: WhatsApp
    mailer: Mailer
    inbox: ImapInbox | None = None
    public_base_url: str | None = None
    webhook_secret: str = field(default="", repr=False)
    whatsapp_app_secret: str | None = field(default=None, repr=False)
    whatsapp_verify_token: str | None = field(default=None, repr=False)
    email_enabled: bool = True               # False: the EMAIL_ENABLED switch is off
    ads: Any = None                          # MetaAds client (ads.py) or None when not connected

    def status(self) -> dict[str, Any]:
        return {"calls": "live" if not self.telephony.simulated else "simulated",
                "whatsapp": "live" if not self.whatsapp.simulated else "simulated",
                "email": "switched off" if not self.email_enabled else
                         "live" if not self.mailer.simulated else "simulated",
                "email_inbox": "live" if self.inbox else "off",
                "meta_ads": "live" if self.ads is not None else "off",
                "public_base_url": bool(self.public_base_url)}


def live_model(env: Mapping[str, str]) -> str:
    """The speech model the phone bot uses."""
    return env.get("GEMINI_LIVE_MODEL") or "models/gemini-3.8-live"


def email_enabled(env: Mapping[str, str]) -> bool:
    """The one switch for all email from the AI Employees. Off unless it is turned on."""
    return str(env.get("EMAIL_ENABLED", "")).strip().lower() in ("1", "true", "yes", "on")


def email_account(env: Mapping[str, str]) -> tuple[Mailer, ImapInbox | None]:
    """The mail account set in the environment, whether or not email is switched on."""
    mail: Mailer = Mailer()
    if env.get("SMTP_HOST"):
        port = int(env.get("SMTP_PORT") or 587)          # 465 is encrypted from the start, whatever the flag says
        mail = SmtpMailer(env["SMTP_HOST"], port,
                          port == 465 or str(env.get("SMTP_SECURE", "")).lower() in ("1", "true", "yes"),
                          env.get("SMTP_USER") or None, env.get("SMTP_PASS") or None,
                          env.get("SMTP_FROM") or env.get("SMTP_USER") or None)
    inbox = None
    if env.get("IMAP_HOST") and env.get("IMAP_USER") and env.get("IMAP_PASS"):
        inbox = ImapInbox(env["IMAP_HOST"], int(env.get("IMAP_PORT") or 993), env["IMAP_USER"], env["IMAP_PASS"])
    return mail, inbox


def channels_from_env(env: Mapping[str, str]) -> Channels:
    import secrets as _secrets
    tel: Telephony = Telephony()
    if env.get("PLIVO_AUTH_ID") and env.get("PLIVO_AUTH_TOKEN") and env.get("PLIVO_FROM_NUMBER"):
        tel = PlivoTelephony(env["PLIVO_AUTH_ID"], env["PLIVO_AUTH_TOKEN"], env["PLIVO_FROM_NUMBER"])
    wa: WhatsApp = WhatsApp()
    if env.get("WHATSAPP_ACCESS_TOKEN") and env.get("WHATSAPP_PHONE_NUMBER_ID"):
        wa = MetaWhatsApp(env["WHATSAPP_ACCESS_TOKEN"], env["WHATSAPP_PHONE_NUMBER_ID"],
                          env.get("WHATSAPP_API_VERSION") or "v23.0")
    on = email_enabled(env)
    mail, inbox = email_account(env) if on else (Mailer(), None)
    from .ads import ads_from_env
    return Channels(tel, wa, mail, inbox, (env.get("CC_PUBLIC_BASE_URL") or "").rstrip("/") or None,
                    env.get("CC_WEBHOOK_SECRET") or _secrets.token_hex(32),
                    env.get("WHATSAPP_APP_SECRET") or None, env.get("WHATSAPP_VERIFY_TOKEN") or None,
                    email_enabled=on, ads=ads_from_env(env))
