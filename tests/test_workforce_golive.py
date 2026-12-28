"""The go-live check: plain answers, nothing sent, no secret printed."""

from __future__ import annotations

import smtplib

import httpx
import pytest

from command_center.workforce import golive
from command_center.workforce.channels import SmtpMailer, channels_from_env

ENV = {"EMAIL_ENABLED": "true", "GEMINI_API_KEY": "gem-secret", "CC_PUBLIC_BASE_URL": "https://cc.example.org", "PLIVO_AUTH_ID": "MA1",
       "PLIVO_AUTH_TOKEN": "pl-secret", "PLIVO_FROM_NUMBER": "+918000000000"}


def client(**over):
    answers = {"generativelanguage": (200, {}), "/voice/plivo/answer": (403, {}),
               "/Number/": (200, {"voice_enabled": True}), "/Account/MA1/": (200, {"cash_credits": "250.5"}), **over}
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        for part, (status, body) in answers.items():
            if part in str(request.url):
                return httpx.Response(status, json=body)
        return httpx.Response(500)
    c = httpx.Client(transport=httpx.MockTransport(handler))
    c.seen = seen
    return c


def by_name(items):
    return {i.name: i for i in items}


def test_nothing_set_up_is_to_do_not_a_problem():
    items = by_name(golive.run_checks({}, http=client()))
    assert {n for n, i in items.items() if i.status == golive.OK} == {"WhatsApp"}
    assert not [i for i in items.values() if i.status == golive.PROBLEM]
    assert "PLIVO_AUTH_ID" in items["Plivo (calls)"].detail
    assert golive.exit_code(list(items.values())) == 1


def test_working_keys_place_no_call_and_print_no_secret():
    http = client()
    items = golive.run_checks(ENV, http=http)
    got = by_name(items)
    for name in ("Gemini (AI)", "Call address", "Plivo (calls)", "Plivo number"):
        assert got[name].status == golive.OK, got[name]
    assert [p for m, p in http.seen if m == "POST"] == ["/voice/plivo/answer"]
    assert not any("/Call/" in p for _, p in http.seen)
    assert "secret" not in golive.render(items)


@pytest.mark.parametrize("over, name, words", [
    ({"/Account/MA1/": (401, {})}, "Plivo (calls)", "refused the Auth ID"),
    ({"/Account/MA1/": (200, {"cash_credits": "1.2"}), "/Number/": (200, {})}, "Plivo (calls)", "recharge"),
    ({"/Number/": (404, {})}, "Plivo number", "not a number on this Plivo account"),
    ({"generativelanguage": (400, {})}, "Gemini (AI)", "refused"),
    ({"/voice/plivo/answer": (502, {})}, "Call address", "answered 502"),
])
def test_refused_keys_say_what_is_wrong(over, name, words):
    order = {k: over[k] for k in ("/Number/",) if k in over}
    items = golive.run_checks(ENV, http=client(**{**over, **order}))
    item = by_name(items)[name]
    assert item.status == golive.PROBLEM and words in item.detail
    assert golive.exit_code(items) == 2


def test_wrong_email_password(monkeypatch):
    def refuse(self):
        raise smtplib.SMTPAuthenticationError(535, b"no")
    monkeypatch.setattr(SmtpMailer, "connect", refuse)
    env = {"SMTP_HOST": "h", "SMTP_USER": "u", "SMTP_PASS": "mail-secret"}
    items = golive.run_checks(env, http=client())
    assert "refused the username or password" in by_name(items)["Email (sending)"].detail
    assert "mail-secret" not in golive.render(items)


def test_port_465_is_always_encrypted_from_the_start():
    for env, secure in (({"SMTP_PORT": "465"}, True), ({"SMTP_PORT": "587"}, False),
                        ({"SMTP_PORT": "2465", "SMTP_SECURE": "true"}, True)):
        assert channels_from_env({"EMAIL_ENABLED": "true", "SMTP_HOST": "h", **env}).mailer.secure is secure


def test_email_stays_off_until_it_is_switched_on():
    account = {"SMTP_HOST": "h", "SMTP_USER": "u", "SMTP_PASS": "p", "IMAP_HOST": "h", "IMAP_USER": "u", "IMAP_PASS": "p"}
    for flag in ({}, {"EMAIL_ENABLED": "false"}, {"EMAIL_ENABLED": ""}):
        ch = channels_from_env({**account, **flag})
        assert ch.mailer.simulated and ch.inbox is None and ch.status()["email"] == "switched off"
        assert ch.mailer.send("a@x.org", "s", "b").simulated
    ch = channels_from_env({**account, "EMAIL_ENABLED": "true"})
    assert not ch.mailer.simulated and ch.inbox is not None and ch.status()["email"] == "live"
