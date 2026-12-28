"""Go-live check: does every outside account really work? `ai-command-center golive`

Signs in to each configured service with the keys on this server and says in plain words what is wrong.
It never places a call, sends an email, reads a message or changes anything, and never prints a secret.

  OK       set up and working
  TO DO    not set up yet
  PROBLEM  set up, but the service refused it
"""

from __future__ import annotations

import imaplib
import smtplib
import ssl
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .ads import MetaAdsError
from .channels import ImapInbox, PlivoTelephony, SmtpMailer, channels_from_env, email_account, email_enabled, live_model
from .settings import WorkforceSettings, load_settings

OK, TODO, PROBLEM = "OK", "TO DO", "PROBLEM"
LOW_CREDIT = 5.0
META_ACCOUNT = {2: "disabled", 3: "unsettled (payment due)", 7: "in risk review", 8: "pending settlement",
                9: "in a grace period", 100: "pending closure", 101: "closed"}


@dataclass(frozen=True)
class Item:
    name: str
    status: str
    detail: str


def _missing(env: Mapping[str, str], *names: str) -> list[str]:
    return [n for n in names if not (env.get(n) or "").strip()]


def _get(http: Any, url: str, **kw: Any) -> Any:
    return http.get(url, timeout=20.0, **kw)


def check_people(s: WorkforceSettings) -> list[Item]:
    out = []
    for role, person, why in (("Director", s.director, "gets the daily summary"),
                              ("Telecaller", s.telecaller, "gets the interested clients")):
        if not person.configured:
            out.append(Item(role, TODO, f"add a name and an email in workforce.yaml ({why})"))
        elif not person.email:
            out.append(Item(role, TODO, f"add an email in workforce.yaml: WhatsApp is off, so email is how this "
                                        f"person {why}"))
        else:
            out.append(Item(role, OK, "name and email are set"))
    if not s.outreach.pitch.strip() or s.outreach.pitch.strip().startswith("PLACEHOLDER"):
        out.append(Item("Call pitch", TODO, "write the approved pitch in workforce.yaml (outreach: pitch)"))
    else:
        out.append(Item("Call pitch", OK, f"{len(s.outreach.pitch.split())} words"))
    return out


def check_gemini(env: Mapping[str, str], http: Any) -> Item:
    if _missing(env, "GEMINI_API_KEY"):
        return Item("Gemini (AI)", TODO, "set GEMINI_API_KEY")
    model = live_model(env)
    r = _get(http, f"https://generativelanguage.googleapis.com/v1beta/{model}",
             headers={"x-goog-api-key": env["GEMINI_API_KEY"]})
    if r.status_code == 404:
        return Item("Gemini (AI)", PROBLEM, f"the key works, but the voice model {model} is not available to it")
    if r.status_code >= 300:
        return Item("Gemini (AI)", PROBLEM, f"the key was refused (error {r.status_code})")
    return Item("Gemini (AI)", OK, f"the key works and {model} is available")


def check_public_address(base: str | None, http: Any) -> Item:
    name = "Call address"
    if not base:
        return Item(name, TODO, "set CC_PUBLIC_BASE_URL to the https address of the website")
    if not base.startswith("https://"):
        return Item(name, PROBLEM, "CC_PUBLIC_BASE_URL must start with https://")
    r = http.post(f"{base}/voice/plivo/answer", timeout=20.0)       # unsigned on purpose: must be refused
    if r.status_code == 403:
        return Item(name, OK, f"{base} reaches the phone bot and refuses unsigned calls")
    return Item(name, PROBLEM, f"{base}/voice/plivo/answer answered {r.status_code}, expected 403: check the nginx "
                               "route and that the voice extra is installed")


def check_plivo(env: Mapping[str, str], tel: Any, http: Any) -> list[Item]:
    missing = _missing(env, "PLIVO_AUTH_ID", "PLIVO_AUTH_TOKEN", "PLIVO_FROM_NUMBER")
    if missing:
        return [Item("Plivo (calls)", TODO, "set " + ", ".join(missing) + "; calls stay in practice mode until then")]
    assert isinstance(tel, PlivoTelephony)
    base, auth = f"https://api.plivo.com/v1/Account/{tel.auth_id}", (tel.auth_id, tel.auth_token)
    r = _get(http, f"{base}/", auth=auth)
    if r.status_code in (401, 403, 404):
        return [Item("Plivo (calls)", PROBLEM, "Plivo refused the Auth ID or Auth Token: copy them again from the "
                                               "Plivo console")]
    if r.status_code >= 300:
        return [Item("Plivo (calls)", PROBLEM, f"Plivo answered with error {r.status_code}")]
    out = []
    try:
        credit = float(r.json().get("cash_credits"))
    except (TypeError, ValueError):
        out.append(Item("Plivo (calls)", OK, "signed in (the balance was not given)"))
    else:
        low = credit < LOW_CREDIT
        out.append(Item("Plivo (calls)", PROBLEM if low else OK,
                        f"signed in, balance {credit:.2f}" + (": recharge before calling" if low else "")))
    number = tel.from_number.lstrip("+")
    r = _get(http, f"{base}/Number/{number}/", auth=auth)
    if r.status_code == 404:
        out.append(Item("Plivo number", PROBLEM, "PLIVO_FROM_NUMBER is not a number on this Plivo account"))
    elif r.status_code >= 300:
        out.append(Item("Plivo number", PROBLEM, f"Plivo answered with error {r.status_code}"))
    elif r.json().get("voice_enabled") is False:
        out.append(Item("Plivo number", PROBLEM, "this number cannot make voice calls"))
    else:
        out.append(Item("Plivo number", OK, "the number is on the account"))
    return out


def check_smtp(env: Mapping[str, str], mailer: Any) -> Item:
    name = "Email (sending)"
    missing = _missing(env, "SMTP_HOST", "SMTP_USER", "SMTP_PASS")
    if missing:
        return Item(name, TODO, "set " + ", ".join(missing))
    assert isinstance(mailer, SmtpMailer)
    try:
        with mailer.connect():
            pass
    except smtplib.SMTPAuthenticationError:
        return Item(name, PROBLEM, "the mail server refused the username or password")
    except (OSError, smtplib.SMTPException) as exc:
        return Item(name, PROBLEM, f"could not connect to {mailer.host}:{mailer.port} ({type(exc).__name__}): check "
                                   "the host and port")
    return Item(name, OK, f"signed in to {mailer.host}")


def check_imap(env: Mapping[str, str], inbox: ImapInbox | None) -> Item:
    name = "Email (reading)"
    missing = _missing(env, "IMAP_HOST", "IMAP_USER", "IMAP_PASS")
    if missing or inbox is None:
        return Item(name, TODO, "set " + ", ".join(missing) + " so report replies are read")
    try:
        with imaplib.IMAP4_SSL(inbox.host, inbox.port, ssl_context=ssl.create_default_context(), timeout=20) as box:
            box.login(inbox.user, inbox.password)
    except imaplib.IMAP4.error:
        return Item(name, PROBLEM, "the mail server refused the username or password")
    except OSError as exc:
        return Item(name, PROBLEM, f"could not connect to {inbox.host}:{inbox.port} ({type(exc).__name__}): check "
                                   "the host and port")
    return Item(name, OK, f"signed in to {inbox.host}")


def check_meta(env: Mapping[str, str], ads: Any) -> Item:
    name = "Meta Ads"
    missing = _missing(env, "META_ADS_ACCESS_TOKEN", "META_AD_ACCOUNT_ID")
    if missing:
        return Item(name, TODO, "set " + ", ".join(missing))
    try:
        account = ads.account()
    except MetaAdsError as exc:
        return Item(name, PROBLEM, str(exc))
    state = META_ACCOUNT.get(account.get("account_status"))
    if state:
        return Item(name, PROBLEM, f"the token works, but the ad account is {state}")
    return Item(name, OK, f"reads {account.get('name') or 'the ad account'} ({account.get('currency') or '-'})")


def run_checks(env: Mapping[str, str], config_dir: str | None = None, http: Any = None) -> list[Item]:
    if http is None:
        import httpx
        http = httpx
    settings, ch = load_settings(config_dir, env), channels_from_env(env)
    mailer, inbox = email_account(env)                             # checked even while email is switched off

    def safe(name: str, fn: Callable[[], Item | list[Item]]) -> list[Item]:
        try:
            got = fn()
        except Exception as exc:                                   # one broken check never hides the others
            return [Item(name, PROBLEM, f"could not be checked ({type(exc).__name__})")]
        return got if isinstance(got, list) else [got]

    return [*safe("Settings", lambda: check_people(settings)),
            *safe("Gemini (AI)", lambda: check_gemini(env, http)),
            *safe("Call address", lambda: check_public_address(ch.public_base_url, http)),
            *safe("Plivo (calls)", lambda: check_plivo(env, ch.telephony, http)),
            *safe("Email (sending)", lambda: check_smtp(env, mailer)),
            *safe("Email (reading)", lambda: check_imap(env, inbox)),
            Item("Email switch", OK, "on") if email_enabled(env) else
            Item("Email switch", TODO, "email is switched off: set EMAIL_ENABLED=true to start sending"),
            *safe("Meta Ads", lambda: check_meta(env, ch.ads)),
            Item("WhatsApp", OK, "off, as decided") if ch.whatsapp.simulated else
            Item("WhatsApp", PROBLEM, "WhatsApp keys are set on the server, but it is meant to stay off")]


def render(items: list[Item]) -> str:
    width = max(len(i.name) for i in items)
    lines = [f"  [{i.status:7}] {i.name.ljust(width)}  {i.detail}" for i in items]
    todo, bad = sum(i.status == TODO for i in items), sum(i.status == PROBLEM for i in items)
    lines.append("")
    lines.append("Ready to go live." if not todo and not bad else f"Not ready: {todo} to do, {bad} with a problem.")
    return "\n".join(lines)


def exit_code(items: list[Item]) -> int:
    return 2 if any(i.status == PROBLEM for i in items) else 1 if any(i.status == TODO for i in items) else 0
