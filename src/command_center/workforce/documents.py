"""Printable documents on the company letterhead (logo, name, address, registration, signatory).

The Command Center opens the returned HTML in a new window and the browser prints it or saves it as a
PDF. Everything is escaped; the only embedded resource is the logo as a data URI, so the page works
offline and prints exactly as shown.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import replace
from datetime import datetime
from html import escape
from typing import Any, Iterable, Mapping

from ..audit import EventType
from ..errors import ValidationFailedError
from .base import Context
from .models import ClientIntake, OrgProfile, ProductStudy

LOGO_MAX = 300_000
_LOGO = re.compile(r"^data:image/(png|jpeg|jpg|svg\+xml|webp);base64,[A-Za-z0-9+/=]+$")
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
PROFILE_FIELDS = ("legal_name", "tagline", "address", "phone", "email", "website", "registration", "gst",
                  "signatory_name", "signatory_title", "logo_data_uri", "brand_color")


# ---------------------------------------------------------------------------------------
# letterhead profile
# ---------------------------------------------------------------------------------------
def _profile_id(ctx: Context) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"command-center/org-profile/{ctx.organization_id}"))


def get_profile(ctx: Context) -> OrgProfile:
    found = ctx.store.org_profile.find(_profile_id(ctx))
    if found is not None:
        return found
    return OrgProfile(_profile_id(ctx), ctx.organization_id, ctx.now(), legal_name=ctx.settings.organization_name)


def update_profile(ctx: Context, changes: Mapping[str, Any], actor: str) -> OrgProfile:
    bad = sorted(set(changes) - set(PROFILE_FIELDS))
    if bad:
        raise ValidationFailedError("unknown letterhead fields", [f"{b}: not editable" for b in bad])
    fields = {k: str(v or "").strip()[:2000] for k, v in changes.items() if k != "logo_data_uri"}
    if "logo_data_uri" in changes:
        logo = str(changes["logo_data_uri"] or "").strip()
        if logo and (len(logo) > LOGO_MAX or not _LOGO.match(logo)):
            raise ValidationFailedError("invalid logo", ["logo: PNG, JPG, SVG or WebP image under about 220 KB"])
        fields["logo_data_uri"] = logo
    if fields.get("brand_color") and not _COLOR.match(fields["brand_color"]):
        raise ValidationFailedError("invalid colour", ["brand_color: like #1f3a8a"])
    current = get_profile(ctx)
    new = replace(current, **fields, updated_at=ctx.now())
    if ctx.store.org_profile.find(current.profile_id) is None:
        ctx.store.org_profile.add(new)
        stored = new
    else:
        stored = ctx.mutate(ctx.store.org_profile, current.profile_id, lambda p: replace(p, **fields,
                                                                                        updated_at=ctx.now()))
    ctx.record(EventType.CONFIGURATION_CHANGED, object_type="org_profile", object_id=stored.profile_id, actor=actor,
               payload={"changed": sorted(fields)})
    return stored


# ---------------------------------------------------------------------------------------
# rendering helpers
# ---------------------------------------------------------------------------------------
def _e(v: Any) -> str:
    return escape(str(v if v is not None else ""))


def _list(items: Iterable[Any]) -> str:
    rows = [f"<li>{_e(i)}</li>" for i in items if i]
    return f"<ul>{''.join(rows)}</ul>" if rows else "<p class='muted'>None.</p>"


def _table(headers: list[str], rows: list[list[Any]], widths: list[str] | None = None) -> str:
    if not rows:
        return "<p class='muted'>None.</p>"
    cols = "".join(f"<col style='width:{w}'>" for w in widths) if widths else ""
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><colgroup>{cols}</colgroup><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _page(p: OrgProfile, title: str, ref: str, issued: datetime, body: str, footer_note: str) -> str:
    color = p.brand_color if _COLOR.match(p.brand_color or "") else "#1f3a8a"
    logo = f"<img class='logo' src='{p.logo_data_uri}' alt=''>" if _LOGO.match(p.logo_data_uri or "") else ""
    contact = " | ".join(_e(x) for x in (p.phone, p.email, p.website) if x)
    regs = " | ".join(x for x in ((f"Reg. No: {_e(p.registration)}" if p.registration else ""),
                                  (f"GSTIN: {_e(p.gst)}" if p.gst else "")) if x)
    sign = ""
    if p.signatory_name:
        sign = (f"<div class='sign'><div class='line'></div><b>{_e(p.signatory_name)}</b><br>"
                f"{_e(p.signatory_title)}<br>{_e(p.legal_name)}</div>")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{_e(title)} - {_e(ref)}</title>
<style>
  @page {{ size: A4; margin: 16mm 14mm 18mm; }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: "Segoe UI", Arial, sans-serif; color: #1a1a1a; font-size: 11pt; line-height: 1.45; margin: 0; }}
  .wrap {{ max-width: 780px; margin: 0 auto; padding: 18px; }}
  header {{ display: flex; align-items: center; gap: 16px; border-bottom: 3px solid {color}; padding-bottom: 10px; }}
  .logo {{ max-height: 64px; max-width: 160px; }}
  .org h1 {{ margin: 0; font-size: 18pt; color: {color}; }}
  .org .tag {{ font-size: 9.5pt; color: #555; }}
  .org .addr {{ font-size: 9pt; color: #444; }}
  .meta {{ display: flex; justify-content: space-between; font-size: 9.5pt; color: #444; margin: 12px 0 4px; }}
  h2.title {{ text-align: center; font-size: 14pt; letter-spacing: .5px; margin: 10px 0 14px; color: {color}; }}
  h3 {{ font-size: 11.5pt; color: {color}; border-bottom: 1px solid #ddd; padding-bottom: 3px; margin: 18px 0 8px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 9.8pt; table-layout: fixed; }}
  th, td {{ border: 1px solid #ccc; padding: 5px 6px; vertical-align: top; text-align: left; word-wrap: break-word; }}
  th {{ background: #f2f4f8; }}
  .score {{ display: flex; gap: 14px; align-items: center; border: 1px solid #ddd; border-radius: 6px; padding: 10px 14px; }}
  .big {{ font-size: 26pt; font-weight: 700; }}
  .pill {{ display: inline-block; padding: 2px 10px; border-radius: 12px; color: #fff; font-weight: 600; font-size: 9.5pt; }}
  .LOW {{ background: #2e7d32; }} .MEDIUM {{ background: #ef8f00; }} .HIGH {{ background: #d84315; }}
  .CRITICAL {{ background: #b71c1c; }} .GOOD {{ background: #2e7d32; }}
  .muted {{ color: #777; }}
  .sign {{ margin-top: 40px; width: 240px; font-size: 10pt; }}
  .sign .line {{ border-top: 1px solid #333; margin-bottom: 4px; }}
  footer {{ margin-top: 26px; border-top: 1px solid #ddd; padding-top: 6px; font-size: 8.5pt; color: #666; }}
  .noprint {{ text-align: right; margin-bottom: 8px; }}
  @media print {{ .noprint {{ display: none; }} .wrap {{ padding: 0; }} h3 {{ break-after: avoid; }}
                 tr {{ break-inside: avoid; }} }}
</style></head>
<body><div class="wrap">
<div class="noprint"><button onclick="window.print()">Print / Save as PDF</button></div>
<header>{logo}<div class="org"><h1>{_e(p.legal_name or "Organization")}</h1>
<div class="tag">{_e(p.tagline)}</div><div class="addr">{_e(p.address)}</div>
<div class="addr">{contact}</div><div class="addr">{regs}</div></div></header>
<div class="meta"><span>Ref: {_e(ref)}</span><span>Date: {issued:%d %B %Y}</span></div>
<h2 class="title">{_e(title)}</h2>
{body}
{sign}
<footer>{_e(footer_note)}</footer>
</div></body></html>"""


# ---------------------------------------------------------------------------------------
# documents
# ---------------------------------------------------------------------------------------
REC_TEXT = {"PROCEED": "Proceed", "PROCEED_WITH_CONDITIONS": "Proceed with conditions",
            "DO_NOT_PROCEED": "Do not proceed"}


def intake_document(ctx: Context, intake: ClientIntake) -> str:
    if not intake.analysis:
        raise ValidationFailedError("this client has not been reviewed yet", ["run the review first"])
    a, p = intake.analysis, get_profile(ctx)
    ref = f"LR-{intake.created_at:%Y%m%d}-{intake.intake_id[:6].upper()}"
    lvl = str(a.get("risk_level") or "MEDIUM")
    client = " / ".join(_e(x) for x in (intake.client_name, intake.company) if x)
    contact = " | ".join(_e(x) for x in (intake.phone, intake.email) if x)
    source = {"TEXT": "Written requirements", "UPLOAD": "Recorded call / transcript",
              "AI_CALL": "Requirement call by our AI assistant"}.get(intake.source.value, intake.source.value)
    factors = [[_e(f.get("factor")), _e(str(f.get("category", "")).replace("_", " ").title()),
                f"<b>{_e(f.get('score'))}</b>/10", _e(f"{f.get('likelihood', '')} / {f.get('impact', '')}".title()),
                _e(f.get("why"))] for f in a.get("risk_factors") or []]
    issues = [[_e(i.get("issue")), _e(i.get("area")), f"<span class='pill {_e(i.get('severity'))}'>"
               f"{_e(i.get('severity'))}</span>", _e(i.get("explanation"))]
              for i in a.get("legal_issues") or [] if isinstance(i, Mapping)]
    reqs = [[_e(r.get("item")), _e(r.get("details"))] for r in a.get("requirements") or [] if isinstance(r, Mapping)]
    improv = [[_e(i.get("suggestion")), _e(i.get("reduces"))] for i in a.get("improvements") or []
              if isinstance(i, Mapping)]
    rec = REC_TEXT.get(str(a.get("recommendation")), str(a.get("recommendation") or ""))
    body = f"""
<table><tbody>
<tr><th style="width:24%">Client</th><td>{client}</td></tr>
<tr><th>Contact</th><td>{contact or "-"}</td></tr>
<tr><th>Received as</th><td>{_e(source)} on {intake.created_at:%d %b %Y}</td></tr>
</tbody></table>
<h3>1. Summary</h3><p>{_e(a.get("client_summary"))}</p>
<div class="score"><div class="big">{_e(a.get("overall_risk_score"))}<span style="font-size:12pt">/100</span></div>
<div>Overall risk: <span class="pill {_e(lvl)}">{_e(lvl)}</span><br>
Recommendation: <b>{_e(rec)}</b></div></div>
<h3>2. Client requirements</h3>{_table(["Requirement", "Details"], reqs, ["32%", "68%"])}
<h3>3. Legal and compliance issues</h3>{_table(["Issue", "Area", "Severity", "Explanation"], issues,
                                               ["24%", "18%", "12%", "46%"])}
<h3>4. Risk factors</h3>{_table(["Factor", "Category", "Score", "Likelihood / impact", "Why"], factors,
                                ["22%", "14%", "9%", "15%", "40%"])}
<p class="muted">Overall score = 60% of the highest factor score + 40% of the average, on a 0-100 scale.
Low &lt; 30, Medium &lt; 55, High &lt; 75, Critical 75+.</p>
<h3>5. Suggested improvements</h3>{_table(["What to do", "Reduces"], improv, ["62%", "38%"])}
<h3>6. Conditions before accepting</h3>{_list(a.get("conditions") or [])}
<h3>7. Questions to ask the client</h3>{_list(a.get("questions_for_client") or [])}
"""
    return _page(p, "Client Requirement & Legal Risk Review", ref, ctx.local(), body,
                 "AI-assisted risk review prepared for internal decision-making. It is not legal advice; consult a "
                 "qualified advocate before signing any agreement.")


def product_document(ctx: Context, study: ProductStudy) -> str:
    if not study.result:
        raise ValidationFailedError("this study has no result yet", ["run the study first"])
    r, p = study.result, get_profile(ctx)
    ref = f"PR-{study.created_at:%Y%m%d}-{study.study_id[:6].upper()}"
    via = r.get("viability") or {}
    research = r.get("research") or {}
    fb = r.get("feedback") or {}
    comp = [[_e(c.get("name")), _e(c.get("offering")), _e(c.get("price")), _e(c.get("how_we_compare"))]
            for c in research.get("competitors") or [] if isinstance(c, Mapping)]
    brk = [[_e(b.get("criterion")), f"<b>{_e(b.get('score'))}</b>/10", _e(b.get("reason"))]
           for b in via.get("breakdown") or []]
    enh = [[_e(x.get("area")), _e(x.get("gap")), _e(x.get("suggestion")), _e(x.get("priority"))]
           for x in r.get("enhancements") or [] if isinstance(x, Mapping)]
    adds = [[_e(x.get("name")), _e(x.get("description")), _e(x.get("value")), _e(x.get("effort"))]
            for x in r.get("add_ons") or [] if isinstance(x, Mapping)]
    kpis = [[_e(k.get("name")), _e(k.get("target")), _e(k.get("measure")), _e(k.get("why"))]
            for k in r.get("kpis") or [] if isinstance(k, Mapping)]
    sources = "".join(f"<li>{_e(s.get('title'))} - {_e(s.get('url'))}</li>" for s in study.sources)
    body = f"""
<table><tbody>
<tr><th style="width:24%">Product</th><td>{_e(study.product_name)}</td></tr>
<tr><th>Stage</th><td>{_e(study.stage or "-")}</td></tr>
<tr><th>Target users</th><td>{_e(study.target_users or "-")}</td></tr>
<tr><th>Pricing</th><td>{_e(study.pricing or "-")}</td></tr>
</tbody></table>
<div class="score" style="margin-top:12px"><div class="big">{_e(via.get("score"))}<span style="font-size:12pt">/100</span></div>
<div>Viability: <b>{_e(via.get("rating"))}</b><br>{_e(via.get("verdict"))}</div></div>
<h3>1. Market research</h3><p>{_e(research.get("summary"))}</p><p>{_e(research.get("market"))}</p>
<p><b>Target customers:</b> {_e(research.get("target_customers"))}</p>
<p><b>Trends:</b></p>{_list(research.get("trends") or [])}
<p><b>Competitors:</b></p>{_table(["Name", "Offering", "Price", "How we compare"], comp, ["18%", "30%", "14%", "38%"])}
<h3>2. Viability score breakdown</h3>{_table(["Criterion", "Score", "Reason"], brk, ["22%", "10%", "68%"])}
<h3>3. Where to improve</h3>{_table(["Area", "Gap", "Suggestion", "Priority"], enh, ["18%", "28%", "42%", "12%"])}
<h3>4. Feedback</h3><p><b>Strengths</b></p>{_list(fb.get("strengths") or [])}
<p><b>Weaknesses</b></p>{_list(fb.get("weaknesses") or [])}<p><b>Risks</b></p>{_list(fb.get("risks") or [])}
<h3>5. Add-ons to implement</h3>{_table(["Add-on", "Description", "Value", "Effort"], adds, ["20%", "40%", "28%", "12%"])}
<h3>6. KPIs</h3>{_table(["KPI", "Target", "How to measure", "Why"], kpis, ["20%", "18%", "30%", "32%"])}
<h3>7. Success criteria</h3>{_list(r.get("success_criteria") or [])}
{f"<h3>Sources</h3><ul style='font-size:9pt'>{sources}</ul>" if sources else ""}
"""
    return _page(p, "Product Viability Report", ref, ctx.local(), body,
                 "AI-assisted market research. Verify key figures before making investment decisions.")


__all__ = ["PROFILE_FIELDS", "get_profile", "intake_document", "product_document", "update_profile"]


# ---------------------------------------------------------------------------------------
# intern progress summary (for the director): printable page and Excel sheet
# ---------------------------------------------------------------------------------------
SUMMARY_HEADERS = ["Intern", "Team", "Role", "Score", "Status", "Tasks on time", "Done late", "Overdue",
                   "Reports on time", "Late reports", "Missing reports", "Plans done %", "Blockers",
                   "Overdue tasks", "Latest AI review"]


def _pct(v: Any) -> str:
    return "-" if v is None else f"{v}%"


def intern_summary_rows(overview: Mapping[str, Any]) -> list[list[Any]]:
    """One row per intern, weakest first, so the people needing attention are at the top."""
    rows = []
    for item in sorted(overview["rows"], key=lambda r: (r["metrics"]["label"] == "No data yet", r["metrics"]["score"])):
        e, m, last = item["employee"], item["metrics"], item.get("latest_review")
        t, rp, ft = m["tasks"], m["reports"], m["follow_through"]
        no_data = m["label"] == "No data yet"
        rows.append([e.name, e.team, e.role or "", None if no_data else m["score"], m["label"],
                     f"{t['done_on_time']}/{t['due']}" if t["due"] else "-", t["done_late"], t["overdue"],
                     f"{rp['on_time']}/{rp['expected']}" if rp["expected"] else "-", rp["late"], rp["missing"],
                     _pct(ft["rate"]), m["blockers"]["count"], "; ".join(t["overdue_titles"]),
                     last.summary if last else ""])
    return rows


def intern_summary_document(ctx: Context, overview: Mapping[str, Any]) -> str:
    p = get_profile(ctx)
    period = overview["period"]
    rows = intern_summary_rows(overview)
    scored = [r[3] for r in rows if r[3] is not None]
    attention = [r for r in rows if r[3] is not None and r[3] < 75]
    table_rows = [[_e(r[0]) + f"<br><span style='color:#666;font-size:8pt'>{_e(r[1])}</span>",
                   f"<b>{'-' if r[3] is None else r[3]}</b><br>{_e(r[4])}", _e(r[5]), _e(r[7]),
                   _e(r[8]) + (f"<br>{r[10]} missing" if r[10] else ""), _e(r[11]), _e(r[12])] for r in rows]
    focus = [f"<b>{_e(r[0])}</b> ({_e(r[4])}, {r[3]}/100)" + (f": overdue {_e(r[13])}" if r[13] else "")
             for r in attention]
    body = f"""
<p>Period: <b>{_e(period["start"])}</b> to <b>{_e(period["end"])}</b> ({period["days"]} days).
Interns: <b>{len(rows)}</b>. Average score: <b>{round(sum(scored) / len(scored)) if scored else "-"}</b>.
Need attention: <b>{len(attention)}</b>.</p>
<p style="font-size:9pt;color:#555">Score out of 100: tasks finished by their due date (40%), daily reports sent on
time (35%) and planned work done in the following days (25%). On track 75+, Needs attention 50-74, At risk below 50.</p>
<h3>1. Who needs attention</h3>{_list(focus) if focus else "<p>Everyone is on track.</p>"}
<h3>2. All interns</h3>
{_table(["Intern", "Score", "Tasks on time", "Overdue", "Reports on time", "Plans done", "Blockers"], table_rows,
        ["24%", "14%", "12%", "9%", "17%", "12%", "12%"])}
"""
    ref = f"IP-{ctx.local():%Y%m%d}"
    return _page(p, "Intern Progress Summary", ref, ctx.local(), body,
                 "Generated from assigned tasks and daily reports in the dashboard.")


def intern_summary_xlsx(overview: Mapping[str, Any]) -> bytes:
    import io

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Intern progress"
    period = overview["period"]
    ws.append([f"Intern progress {period['start']} to {period['end']}"])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append(SUMMARY_HEADERS)
    for cell in ws[2]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F3A8A")
    fills = {"On track": "D9F2E3", "Needs attention": "FFF2CC", "At risk": "F8D7DA"}
    for row in intern_summary_rows(overview):
        ws.append(row)
        if row[4] in fills:
            ws.cell(ws.max_row, 5).fill = PatternFill("solid", fgColor=fills[row[4]])
    for col, width in zip("ABCDEFGHIJKLMNO", (24, 14, 20, 8, 16, 13, 10, 9, 15, 12, 15, 13, 10, 40, 60)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "B3"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
