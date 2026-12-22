"""Printable documents on the company letterhead (logo, name, address, registration, signatory).

The Command Center opens the returned HTML in a new window and the browser prints it or saves it as a
PDF. The letterhead repeats on every page. Everything is escaped; the only embedded resource is the logo as a data URI, so the page works
offline and prints exactly as shown.
"""

from __future__ import annotations

import base64
import re
import uuid
from dataclasses import replace
from datetime import date
from html import escape
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..audit import EventType
from ..errors import ValidationFailedError
from ..resources import resource
from .base import Context
from .models import ClientIntake, OrgProfile, ProductStudy

LOGO_MAX = 300_000
_LOGO = re.compile(r"^data:image/(png|jpeg|jpg|svg\+xml|webp);base64,[A-Za-z0-9+/=]+$")
DARK = "#212a33"                             # the dark shade of the letterhead
_CIN = re.compile(r"^[LU]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}$")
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
    # nothing saved yet: the company details from workforce.yaml
    details = dict(ctx.settings.letterhead)
    logo = details.pop("logo_file", None)
    if logo:
        data = resource("letterhead", Path(logo).name).read_bytes()
        details["logo_data_uri"] = "data:image/png;base64," + base64.b64encode(data).decode()
    return replace(OrgProfile(_profile_id(ctx), ctx.organization_id, ctx.now(),
                              legal_name=ctx.settings.organization_name), **details)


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
        raise ValidationFailedError("invalid colour", ["brand_color: like #212a33"])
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


# The company letterhead, redrawn from the official one. Coordinates: A4 as 720 x 1018 units.
def _top_art(dark: str) -> str:
    return f"""<svg class="art-top" viewBox="0 0 720 241" aria-hidden="true">
<polygon points="82,0 400,0 627,173" fill="#efe627"/><polygon points="235,0 400,0 575,135" fill="#c9c015"/>
<polygon points="310,0 400,0 562,125" fill="#9ca00e"/><polygon points="389,0 720,0 720,240" fill="{dark}"/></svg>"""


def _bottom_art(dark: str) -> str:
    return f"""<svg class="art-bottom" viewBox="0 0 720 79" aria-hidden="true">
<polygon points="385,46 421,34 548,79 440,79" fill="#efe627"/><polygon points="268,36 312,21 475,79 350,79" fill="#c9c015"/>
<polygon points="90,27 165,0 388,79 200,79" fill="#9ca00e"/><polygon points="0,14 35,0 224,79 0,79" fill="{dark}"/></svg>"""


_ICONS = {
    "website": '<g fill="none" stroke="#222" stroke-width="1.3"><circle cx="12" cy="12" r="11"/>'
               '<ellipse cx="12" cy="12" rx="5" ry="11"/><path d="M1 12h22M12 1v22M3 6h18M3 18h18"/></g>',
    "phone": '<circle cx="12" cy="12" r="12" fill="#222"/><path fill="#fff" d="M8.2 5.6l1.9 3.1-1.3 1.6c.9 1.9 2.2 '
             '3.2 4.9 4.9l1.6-1.3 3.1 1.9c-.2 1.7-1.4 2.8-3 2.7C10.4 18 6 13.6 5.5 8.6c-.1-1.6 1-2.8 2.7-3z"/>',
    "email": '<rect x="0" y="3" width="24" height="18" fill="#222"/>'
             '<path d="M1 4l11 9 11-9M1 20l8-9M23 20l-8-9" fill="none" stroke="#fff" stroke-width="1.3"/>',
}


def _page(p: OrgProfile, title: str, ref: str, issued: date, body: str, footer_note: str, *, sign: bool = True,
          draft: bool = False) -> str:
    """The letterhead repeats on every printed page: the artwork is fixed, and the head and foot of the
    outer table keep the text clear of it."""
    color = p.brand_color if _COLOR.match(p.brand_color or "") else DARK
    logo = f"<img class='logo' src='{p.logo_data_uri}' alt=''>" if _LOGO.match(p.logo_data_uri or "") else ""
    cin = "CIN" if _CIN.match(p.registration or "") else "Reg. No"
    lines = [_e(p.tagline), f"{cin} : {_e(p.registration)}" if p.registration else "",
             f"GSTIN : {_e(p.gst)}" if p.gst else "", _e(p.address)]
    under = "".join(f"<div>{x}</div>" for x in lines if x)
    rows = sum(1 + len(x) // 85 for x in lines if x)
    head_mm = 63 + 4 * max(0, rows - 3)                        # a long address pushes the text down
    contact = "".join(f"<span class='c-{k}'><svg viewBox='0 0 24 24' aria-hidden='true'>{_ICONS[k]}</svg>{_e(v)}</span>"
                      for k, v in (("website", p.website), ("phone", p.phone), ("email", p.email)) if v)
    signature = ""
    if sign and p.signatory_name:
        signature = (f"<div class='sign'><div class='line'></div><b>{_e(p.signatory_name)}</b><br>"
                f"{_e(p.signatory_title)}<br>{_e(p.legal_name)}</div>")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{_e(title)} - {_e(ref)}</title>
<style>
  @page {{ size: A4; margin: 0; }}
  * {{ box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  body {{ font-family: "Segoe UI", Arial, sans-serif; color: #1a1a1a; font-size: 10.5pt; line-height: 1.45; margin: 0;
          background: #e9ebee; }}
  .sheet {{ position: relative; width: 210mm; min-height: 297mm; margin: 16px auto; background: #fff; overflow: hidden; }}
  .lh-top {{ position: absolute; top: 0; left: 0; width: 210mm; height: 70.5mm; }}
  .lh-bottom {{ position: absolute; bottom: 0; left: 0; width: 210mm; height: 36mm; }}
  .art-top {{ position: absolute; top: 0; left: 0; width: 210mm; }}
  .art-bottom {{ position: absolute; bottom: 0; left: 0; width: 210mm; }}
  .logo {{ position: absolute; left: 7.3mm; top: 12mm; width: 33mm; height: 33mm; object-fit: contain; }}
  .org {{ position: absolute; left: 41mm; width: 130mm; top: 39.5mm; text-align: center; font-size: 8.5pt;
          font-weight: 600; line-height: 1.25; color: #111; }}
  .org h1 {{ margin: 0; font-size: 19pt; line-height: 1.15; font-weight: 600; color: #111; }}
  .contact {{ position: absolute; left: 11mm; right: 11mm; top: 2mm; display: flex; justify-content: space-between;
              font-size: 9.5pt; font-weight: 600; color: #222; }}
  .contact span {{ display: flex; align-items: center; gap: 3mm; }}
  .contact svg {{ width: 6.2mm; height: 6.2mm; }}
  .frame {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
  .frame > * > tr > td {{ padding: 0 14mm; }}
  .keep-top {{ height: {head_mm}mm; }} .keep-bottom {{ height: 39mm; }}
  .meta {{ display: flex; justify-content: space-between; font-size: 9.5pt; color: #444; margin: 0 0 4px; }}
  h2.title {{ text-align: center; font-size: 14pt; letter-spacing: .5px; margin: 8px 0 12px; color: {color}; }}
  h3 {{ font-size: 11.5pt; color: {color}; border-bottom: 1.5px solid #c9c015; padding-bottom: 3px; margin: 16px 0 8px; }}
  .doc table {{ width: 100%; border-collapse: collapse; font-size: 9.5pt; table-layout: fixed; }}
  .doc th, .doc td {{ border: 1px solid #ccc; padding: 5px 6px; vertical-align: top; text-align: left;
                      overflow-wrap: anywhere; }}
  .doc th {{ background: #f4f4e6; }}
  .doc li {{ overflow-wrap: anywhere; }}
  .score {{ display: flex; gap: 14px; align-items: center; border: 1px solid #ddd; border-radius: 6px; padding: 10px 14px; }}
  .big {{ font-size: 26pt; font-weight: 700; }}
  .pill {{ display: inline-block; padding: 2px 8px; border-radius: 12px; color: #fff; font-weight: 600; font-size: 8.5pt;
           white-space: nowrap; }}
  .LOW {{ background: #2e7d32; }} .MEDIUM {{ background: #b26a00; }} .HIGH {{ background: #d84315; }}
  .CRITICAL {{ background: #b71c1c; }} .GOOD {{ background: #2e7d32; }}
  .muted {{ color: #777; }}
  .sign {{ margin-top: 40px; width: 240px; font-size: 10pt; break-inside: avoid; }}
  .sign .line {{ border-top: 1px solid #333; margin-bottom: 4px; }}
  .note {{ margin-top: 22px; border-top: 1px solid #ddd; padding-top: 6px; font-size: 8.5pt; color: #666; }}
  .letter ol {{ margin: 4px 0; padding-left: 20px; }} .letter p {{ margin: 8px 0; }}
  .signs {{ display: flex; justify-content: space-between; break-inside: avoid; }}
  .doc .num {{ text-align: right; }} .doc .total td {{ background: #f4f4e6; font-weight: 700; font-size: 11pt; }}
  .parties {{ display: flex; justify-content: space-between; gap: 10mm; margin-bottom: 12px; }}
  .parties > div {{ overflow-wrap: anywhere; }} .facts {{ text-align: right; }} .closing {{ break-inside: avoid; }}
  .offer h3 {{ border: 0; padding: 0; margin: 14px 0 4px; color: #111; font-size: 10.5pt; }} .offer p {{ margin: 5px 0; }}
  .offer ul {{ margin: 4px 0; padding-left: 22px; }} .offer .accept {{ margin-top: 10mm; }}
  .offer .accept p {{ margin: 9px 0; }} .offer td {{ vertical-align: middle; }}
  .certificate {{ text-align: center; font-size: 13pt; line-height: 1.7; padding: 4mm 6mm 0; }}
  .certificate .who {{ font-size: 25pt; font-weight: 600; margin: 6px auto; padding: 0 10mm 4px; color: {color};
                       border-bottom: 2px solid #c9c015; width: fit-content; }}
  .certificate .sign {{ text-align: left; margin-top: 24mm; line-height: 1.45; }}
  .draft {{ position: absolute; top: 150mm; left: 0; width: 210mm; text-align: center; font-size: 80pt; font-weight: 700;
            color: rgba(200, 30, 30, .13); transform: rotate(-30deg); pointer-events: none; }}
  .noprint {{ text-align: center; padding-top: 14px; }}
  .noprint button {{ font: inherit; font-weight: 600; padding: 8px 18px; cursor: pointer; }}
  @media print {{
    body {{ background: #fff; }} .noprint {{ display: none; }}
    .sheet {{ margin: 0; min-height: 0; overflow: visible; }}
    .lh-top, .lh-bottom, .draft {{ position: fixed; }}
    h3 {{ break-after: avoid; }} .doc tr, .score {{ break-inside: avoid; }} .doc thead {{ display: table-header-group; }}
  }}
</style></head>
<body>
<div class="noprint"><button onclick="window.print()">Print / Save as PDF</button></div>
<div class="sheet">
<div class="lh-top">{_top_art(color)}{logo}
<div class="org"><h1>{_e(p.legal_name or "Organization")}</h1>{under}</div></div>
<div class="lh-bottom"><div class="contact">{contact}</div>{_bottom_art(color)}</div>
{'<div class="draft">DRAFT</div>' if draft else ""}
<table class="frame"><thead><tr><td><div class="keep-top"></div></td></tr></thead>
<tfoot><tr><td><div class="keep-bottom"></div></td></tr></tfoot>
<tbody><tr><td><div class="doc">
<div class="meta"><span>Ref: {_e(ref)}</span><span>Date: {issued:%d %B %Y}</span></div>
<h2 class="title">{_e(title)}</h2>
{body}
{signature}
{f'<div class="note">{_e(footer_note)}</div>' if footer_note else ''}
</div></td></tr></tbody></table>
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
{f"<h3>Sources</h3><ul style='font-size:9pt'>{sources}</ul>" if sources else "<p style='font-size:9pt'>Made without a live web search: check competitor names and prices before using them.</p>"}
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
