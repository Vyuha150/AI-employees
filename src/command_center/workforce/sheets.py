"""Reading uploaded spreadsheets (.xlsx or .csv) into clean rows.

Headers are matched loosely ("Phone", "Mobile No.", "Contact number" all mean phone), so the
director's existing Excel files work without reformatting. Rows that cannot be used are reported
back with the reason, never silently dropped.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Mapping

MAX_ROWS = 5000

# canonical field -> header words that mean it (compared after lower-casing and removing punctuation)
CONTACT_HEADERS = {
    "name": ("name", "client name", "contact name", "customer name", "full name", "person", "contact person"),
    "phone": ("phone", "phone number", "phone no", "mobile", "mobile number", "mobile no", "contact number",
              "contact no", "number", "whatsapp", "whatsapp number", "cell"),
    "company": ("company", "organization", "organisation", "college", "institution", "institute", "school",
                "business", "firm", "company name", "college name", "organisation name", "organization name"),
    "email": ("email", "email id", "e mail", "mail", "email address"),
}
EMPLOYEE_HEADERS = {
    "name": ("name", "employee name", "full name", "member name", "staff name"),
    "team": ("team", "department", "dept", "group", "vertical", "board", "club"),
    "phone": CONTACT_HEADERS["phone"],
    "email": CONTACT_HEADERS["email"],
    "is_team_lead": ("team lead", "is team lead", "lead", "is lead"),
    "role": ("role", "designation", "position", "role designation", "job role"),
    "start_date": ("start date", "joining date", "date of joining", "internship start date", "from"),
    "end_date": ("end date", "internship end date", "till", "to", "completion date"),
}


@dataclass
class SheetResult:
    rows: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)       # {"row": n, "reason": "..."}
    columns: dict[str, str] = field(default_factory=dict)            # canonical field -> original header


def _norm(h: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(h or "").lower()).strip()


def normalize_phone(raw: Any, default_country: str = "91") -> str | None:
    """Return E.164 (+919876543210) or None. Accepts 9876543210, 09876543210, 919876543210,
    +91 98765-43210 and numbers that Excel turned into floats (9876543210.0)."""
    if raw is None:
        return None
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    s = str(raw).strip()
    if not s:
        return None
    plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)
    if plus:
        return f"+{digits}" if 10 <= len(digits) <= 15 else None
    if digits.startswith("00"):
        digits = digits[2:]
        return f"+{digits}" if 10 <= len(digits) <= 15 else None
    if len(digits) == 13 and digits.startswith("0" + default_country):   # 091 98765 43210
        digits = digits[1:]
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10:
        if default_country == "91" and digits[0] not in "6789":
            return None                       # not an Indian mobile; landlines need the STD code with +91
        return f"+{default_country}{digits}"
    if len(digits) == 12 and digits.startswith(default_country):
        return f"+{digits}"
    return None


def first_phone(raw: Any) -> tuple[str | None, str | None]:
    """A phone cell may hold two numbers ("98480 11111 / 98480 22222"): the first valid one, then the other."""
    whole = normalize_phone(raw)
    if whole or raw is None:
        return whole, None
    found = [p for p in map(normalize_phone, re.split(r"[/,;&|\n]|\bor\b", str(raw))) if p]
    return (found[0] if found else None), next((p for p in found if p != found[0]), None)


def normalize_email(raw: Any) -> str | None:
    s = str(raw or "").strip().lower()
    return s if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s) else None


def _read_table(filename: str, data: bytes) -> list[list[Any]]:
    name = filename.lower()
    if name.endswith(".csv"):
        text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", errors="replace")
        head = "\n".join(text.splitlines()[:10])
        sep = max(",;\t", key=head.count)               # Excel saves with ; or tabs on some computers
        return [row for row in csv.reader(io.StringIO(text), delimiter=sep)]
    if name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception:                                # damaged, password-protected or not really .xlsx
            raise ValueError("the file could not be opened: remove any password, save it again as .xlsx and "
                             "upload that") from None
        ws = wb.worksheets[0]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
        return rows
    raise ValueError("unsupported file type: upload .xlsx or .csv (old .xls files: save as .xlsx first)")


def _map_headers(header: list[Any], wanted: Mapping[str, tuple[str, ...]]) -> dict[str, int]:
    found: dict[str, int] = {}
    normed = [_norm(h) for h in header]
    for canonical, names in wanted.items():
        for i, h in enumerate(normed):            # exact header match first
            if h in names and i not in found.values():
                found[canonical] = i
                break
        else:
            for i, h in enumerate(normed):        # then "contains", e.g. "client mobile number"
                if h and any(n in h for n in names if len(n) > 3) and i not in found.values():
                    found[canonical] = i
                    break
    return found


def _header_row(table: list[list[Any]], wanted: Mapping[str, tuple[str, ...]]) -> int:
    """Title rows above the real header are common in office spreadsheets: pick the first row
    (within the first 10) that names a phone or name column."""
    for i, row in enumerate(table[:10]):
        m = _map_headers(row, wanted)
        if "phone" in m or ("name" in m and len(m) >= 2):
            return i
    raise ValueError("could not find a header row with a Name or Phone column in the first 10 rows")


def read_contacts(filename: str, data: bytes) -> SheetResult:
    table = [r for r in _read_table(filename, data)]
    if not table:
        raise ValueError("the file is empty")
    h = _header_row(table, CONTACT_HEADERS)
    header = table[h]
    cols = _map_headers(header, CONTACT_HEADERS)
    if "phone" not in cols:
        raise ValueError("no phone column found (expected a header like 'Phone', 'Mobile' or 'Contact number')")
    res = SheetResult(columns={k: str(header[i]) for k, i in cols.items()})
    seen: set[str] = set()
    used = set(cols.values())
    for n, row in enumerate(table[h + 1:], start=h + 2):
        if not any(c not in (None, "") for c in row):
            continue
        if len(res.rows) >= MAX_ROWS:
            res.skipped.append({"row": n, "reason": f"over the {MAX_ROWS}-row limit"})
            continue
        get = lambda k: row[cols[k]] if k in cols and cols[k] < len(row) else None
        phone, other = first_phone(get("phone"))
        if phone is None:
            res.skipped.append({"row": n, "reason": f"invalid phone number {get('phone')!r}"})
            continue
        if "(example" in str(get("name") or "").lower():
            res.skipped.append({"row": n, "reason": "example row"})
            continue
        if phone in seen:
            res.skipped.append({"row": n, "reason": f"duplicate phone number {phone}"})
            continue
        seen.add(phone)
        extra = {str(header[i]).strip(): _plain(v) for i, v in enumerate(row)
                 if i not in used and i < len(header) and header[i] not in (None, "") and v not in (None, "")}
        if other:
            extra["Other phone"] = other
        res.rows.append({"row_number": n, "name": str(get("name") or "").strip() or "Sir/Madam",
                         "phone": phone, "company": _str_or_none(get("company")),
                         "email": normalize_email(get("email")), "extra": extra})
    return res


def read_employees(filename: str, data: bytes, known_teams: tuple[str, ...] = ()) -> SheetResult:
    table = _read_table(filename, data)
    if not table:
        raise ValueError("the file is empty")
    h = _header_row(table, EMPLOYEE_HEADERS)
    header = table[h]
    cols = _map_headers(header, EMPLOYEE_HEADERS)
    if "name" not in cols:
        raise ValueError("no name column found")
    res = SheetResult(columns={k: str(header[i]) for k, i in cols.items()})
    seen: dict[str, int] = {}
    for n, row in enumerate(table[h + 1:], start=h + 2):
        if not any(c not in (None, "") for c in row):
            continue
        get = lambda k: row[cols[k]] if k in cols and cols[k] < len(row) else None
        name = str(get("name") or "").strip()
        if not name:
            res.skipped.append({"row": n, "reason": "missing name"})
            continue
        if "(example" in name.lower():
            res.skipped.append({"row": n, "reason": "example row"})
            continue
        phone, email = normalize_phone(get("phone")), normalize_email(get("email"))
        if not phone and not email:
            res.skipped.append({"row": n, "reason": "needs a valid phone number or email"})
            continue
        # People are matched by email or phone, so a repeat would overwrite the person above.
        same = next(((what, seen[v]) for what, v in (("email", email), ("phone number", phone)) if v in seen), None)
        start, end = parse_date(get("start_date")), parse_date(get("end_date"))
        bad = next((what for what, raw, d in (("start", get("start_date"), start), ("end", get("end_date"), end))
                    if raw not in (None, "") and str(raw).strip() and d is None), None)
        problem = (f"{name}: same {same[0]} as row {same[1]}" if same
                   else f"{name}: {bad} date not understood, use DD-MM-YYYY" if bad
                   else f"{name}: the end date is before the start date" if start and end and end < start else None)
        if problem:
            res.skipped.append({"row": n, "reason": problem})
            continue
        seen.update({v: n for v in (email, phone) if v})
        lead_raw = _norm(get("is_team_lead"))
        res.rows.append({"name": name, "team": match_team(str(get("team") or ""), known_teams),
                         "phone": phone, "email": email,
                         "is_team_lead": lead_raw in ("yes", "y", "true", "1", "lead", "team lead", "head")
                         or "lead" in lead_raw or "head" in lead_raw,
                         "role": _str_or_none(get("role")), "start_date": start, "end_date": end})
    return res


def parse_date(v: Any) -> date | None:
    """Excel dates, ISO dates and the Indian day-first forms (05-12-2026, 5/12/2026, 5 Dec 2026)."""
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    text = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def match_team(raw: str, known: tuple[str, ...]) -> str:
    """Map free text to a configured team name ('sales team' -> 'Sales'); unknown text is kept."""
    n = _norm(raw)
    for t in known:
        if _norm(t) == n:
            return t
    for t in known:                      # whole words only: "digital marketing" is not the IT team
        a, b = f" {_norm(t)} ", f" {n} "
        if n and _norm(t) and (a in b or b in a):
            return t
    return raw.strip() or "Unassigned"


def _plain(v: Any) -> Any:
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, (int, float, str, bool)):
        return v
    return str(v)


def _str_or_none(v: Any) -> str | None:
    s = str(v).strip() if v is not None else ""
    return s or None
