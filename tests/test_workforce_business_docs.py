"""NDAs, quotations, invoices and MoUs."""

from __future__ import annotations

from decimal import Decimal

import pytest

from command_center.errors import InvalidTransitionError, ValidationFailedError
from command_center.workforce import business_docs as bd
from command_center.workforce import letters, money
from command_center.workforce.documents import update_profile

from .test_workforce import clock, make  # noqa: F401  (clock is a fixture)

GSTIN = "37ABCDE1234F1Z5"
ITEM = {"description": "Website <b>design</b>", "quantity": "1", "rate": "1,25,000", "code": "998314"}


@pytest.fixture
def ctx(clock):  # noqa: F811
    return make(clock).ctx


def refused(ctx, kind, body) -> str:
    with pytest.raises(ValidationFailedError) as e:
        bd.preview(ctx, kind, body)
    return f"{e.value} {vars(e.value)}"


def test_money_is_exact_and_written_the_indian_way():
    assert [money.inr(Decimal(x)) for x in ("0", "999", "1000", "123456.5", "12345678.905")] == \
        ["0.00", "999.00", "1,000.00", "1,23,456.50", "1,23,45,678.91"]
    assert money.in_words(Decimal("1250315.50")) == \
        "Rupees Twelve Lakh Fifty Thousand Three Hundred Fifteen and Fifty Paise Only"
    assert money.in_words(Decimal("20000000")) == "Rupees Two Crore Only"
    assert money.in_words(Decimal("0.05")) == "Rupees Zero and Five Paise Only"
    d = {"items": [{"quantity": "3", "rate": "33.33"}, {"quantity": "0.5", "rate": "0.01"}], "gst_percent": "18"}
    t = bd.totals(d)
    assert (t["subtotal"], t["total"]) == (Decimal("100.00"), Decimal("118.00"))
    assert [x[0] for x in t["tax"]] == ["CGST 9%", "SGST 9%"]
    assert bd.totals({**d, "gst_type": "IGST"})["tax"] == [("IGST 18%", Decimal("18.00"))]


def test_quotation_prints_escaped_items_and_total(ctx):
    doc = bd.issue(ctx, bd.QUOTE, {"party_name": "GVS & Co", "items": [ITEM], "terms": "50% advance"}, "boss")
    html = bd.render(ctx, doc)
    assert doc.number.endswith(f"/QT/{ctx.today().year}/001") and doc.employee_id is None
    for text in ("GVS &amp; Co", "Website &lt;b&gt;design", "₹ 1,25,000.00", "One Lakh Twenty Five Thousand",
                 "50% advance", "Accepted by the client"):
        assert text in html
    assert "Subtotal" not in html and "GST" not in html


def test_invoice_charges_gst_only_with_a_company_gstin(ctx):
    body = {"party_name": "GVS", "party_address": "Guntur", "items": [ITEM], "gst_percent": "18"}
    assert "until the company GSTIN is set" in refused(ctx, bd.INVOICE, body)
    plain = bd.render(ctx, bd.issue(ctx, bd.INVOICE, {**body, "gst_percent": "0"}, "boss"))
    assert "Tax Invoice" not in plain and "Reverse charge" not in plain
    update_profile(ctx, {"gst": GSTIN}, "boss")
    assert "HSN/SAC" in refused(ctx, bd.INVOICE, {**body, "items": [{**ITEM, "code": ""}]})
    assert "place of supply" in refused(ctx, bd.INVOICE, {**body, "gst_type": "IGST"})
    assert "15 characters" in refused(ctx, bd.INVOICE, {**body, "party_gstin": "123"})
    html = bd.render(ctx, bd.issue(ctx, bd.INVOICE, {**body, "party_gstin": GSTIN.lower()}, "boss"))
    for text in ("Tax Invoice", "CGST 9%", "11,250.00", "1,47,500.00", "998314", GSTIN, "Reverse charge"):
        assert text in html


def test_invoice_numbers_follow_the_financial_year(ctx):
    body = {"party_name": "GVS", "party_address": "Guntur", "items": [ITEM]}
    numbers = [bd.issue(ctx, bd.INVOICE, {**body, "issued_on": d}, "boss").number
               for d in ("2026-03-31", "2026-04-01", "2026-05-01")]
    assert [n.split("/", 1)[1] for n in numbers] == ["IN/25-26/001", "IN/26-27/001", "IN/26-27/002"]
    assert "in the future" in refused(ctx, bd.INVOICE, {**body, "issued_on": "2099-01-01"})


@pytest.mark.parametrize("items", [None, [], ["x"], [{}], [{**ITEM, "quantity": "-1"}], [{**ITEM, "rate": "NaN"}],
                                   [{**ITEM, "rate": "1.234"}], [{**ITEM, "rate": "0"}], [{**ITEM, "quantity": "1e9"}],
                                   [ITEM] * 51, [{**ITEM, "code": "12"}]])
def test_bad_items_are_refused(ctx, items):
    refused(ctx, bd.QUOTE, {"party_name": "GVS", "items": items})


def test_nda_one_way_and_mutual(ctx):
    body = {"party_name": "Asha Reddy", "party_address": "Vijayawada", "purpose": "Work on our apps",
            "duration": "2 years"}
    one = bd.render(ctx, bd.issue(ctx, bd.NDA, body, "boss"))
    assert "“Receiving Party”" in one and "Either party may share" not in one and "courts at" not in one
    both = bd.preview(ctx, bd.NDA, {**body, "mutual": True, "jurisdiction": "Vijayawada"})
    assert "Either party may share" in both and "courts at Vijayawada" in both and "DRAFT" in both
    assert "how long it lasts is required" in refused(ctx, bd.NDA, {**body, "duration": " "})
    assert "terms is required" in refused(ctx, bd.NDA, {**body, "terms": ""})


def test_mou_and_the_shared_register(ctx):
    body = {"party_name": "Sri College", "party_address": "Guntur", "purpose": "Student internships",
            "our_part": "Train students\nGive certificates", "their_part": "Select students",
            "start_date": "2027-01-01", "end_date": "2028-01-01"}
    assert "before the start date" in refused(ctx, bd.MOU, {**body, "end_date": "2026-01-01"})
    doc = bd.issue(ctx, bd.MOU, body, "boss")
    html = bd.render(ctx, doc)
    assert "What Sri College will do" in html and "<li>Give certificates</li>" in html and "Costs" not in html
    bd.issue(ctx, bd.QUOTE, {"party_name": "GVS", "items": [ITEM]}, "boss")
    rows = bd.listing(ctx)["items"]
    assert {r["document"].kind: r["total"] for r in rows} == {bd.MOU: None, bd.QUOTE: "125000.00"}
    with pytest.raises(InvalidTransitionError, match="cancelled"):
        bd.render(ctx, letters.cancel(ctx, doc.document_id, "boss"))


# ------------------------------------------------------------------ receipts, completion letters, minutes
def test_receipt_shows_the_amount_and_refuses_what_did_not_happen(ctx):
    today = ctx.today().isoformat()
    body = {"party_name": "GVS & Co", "amount": "1,25,000", "subject": "Website", "pay_mode": "UPI", "paid_on": today,
            "payment_ref": "T123", "reference": "VIF/IN/26-27/001", "terms": "ignored"}
    doc = bd.issue(ctx, bd.RECEIPT, body, "boss")
    html = bd.render(ctx, doc)
    assert doc.number.endswith("/RC/%s/001" % today[:4]) and "terms" not in doc.details
    for text in ("GVS &amp; Co", "₹ 1,25,000.00", "One Lakh Twenty Five Thousand", "T123", "VIF/IN/26-27/001"):
        assert text in html
    assert bd.listing(ctx)["items"][0]["total"] == "125000.00"
    assert "zero" in refused(ctx, bd.RECEIPT, {**body, "amount": "0"})
    assert "in the future" in refused(ctx, bd.RECEIPT, {**body, "paid_on": "2099-01-01"})
    for key in ("party_name", "amount", "subject", "pay_mode", "paid_on"):
        assert "is required" in refused(ctx, bd.RECEIPT, {**body, key: ""})


def test_completion_letter_lists_the_work_and_has_a_client_signature(ctx):
    today = ctx.today().isoformat()
    body = {"party_name": "GVS", "subject": "School <app>", "our_part": "Student app\nTraining", "end_date": today}
    html = bd.preview(ctx, bd.COMPLETION, body)
    for text in ("School &lt;app&gt;", "<li>Student app</li><li>Training</li>", "Work received"):
        assert text in html
    assert "After completion" not in html
    assert "After completion" in bd.preview(ctx, bd.COMPLETION, {**body, "terms": "3 months support"})
    assert "in the future" in refused(ctx, bd.COMPLETION, {**body, "end_date": "2099-01-01"})
    assert "before the start date" in refused(ctx, bd.COMPLETION, {**body, "start_date": "2099-01-01"})


def test_minutes_split_action_points_into_columns(ctx):
    today = ctx.today().isoformat()
    body = {"subject": "Weekly review", "meeting_date": today, "attendees": "Asha\nBen", "points": "Site is live",
            "actions": "Send <list> | Asha | Friday\nBook a room", "next_meeting": "2099-01-01"}
    html = bd.preview(ctx, bd.MINUTES, body)
    for text in ("Asha, Ben", "<td>Send &lt;list&gt;</td><td>Asha</td><td>Friday</td>",
                 "<td>Book a room</td><td></td><td></td>", "1 January 2099"):
        assert text in html
    assert "Decisions" not in html and "Agenda" not in html
    assert "Action points" not in bd.preview(ctx, bd.MINUTES, {**body, "actions": " \n "})
    assert "before this meeting" in refused(ctx, bd.MINUTES, {**body, "next_meeting": "2020-01-01"})
