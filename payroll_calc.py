#!/usr/bin/env python3
"""Payroll calculation — pure functions, no Flask, no I/O.

Rules (from the KB Link / Hanseong payroll sheets, verified 2026-11-05):
- A week runs Monday to Sunday.
- Only hours over 40 in a single week count as overtime, at 1.5x.
  No daily overtime.
- Only hours whose DATE falls inside the requested period count for
  that period. Weeks may straddle the period boundary; the part outside
  the period is excluded from that period's overtime math.
- Staffing Rate = what the worker is paid per hour.
  Billing Rate = what the client is charged per hour.
- Rate lookup is by (employee name + company) exact match. If no rate
  row exists for that pair, pay and billing stay blank (never $0) and
  the row is flagged "no rate".
- OT threshold (40) and multiplier (1.5) live in settings, passed in
  here as arguments — never hardcoded in more than one place.
"""

import re
import unicodedata
from datetime import date, timedelta

DEFAULT_OT_THRESHOLD = 40.0
DEFAULT_OT_MULTIPLIER = 1.5

# Hanseong crew groups (user assignment 2026-12-30). Invoice and
# timesheet order follows Group 1..4, Foreman before Helper inside
# each group; vacant slots simply have nobody. These defaults apply
# by name so live data needs no edit; a rate row's explicit "group"
# (1-4, or None for no group, set from the Group selector) always
# wins, so the assignment can be changed later.
HANSEONG_GROUP_DEFAULTS = {
    "juan vallejo": (1, "Foreman"),
    "jose miguel belisario": (1, "Helper"),
    "henyer yosnel hernandez rangel": (2, "Helper"),
    "luis m aguasvivas": (3, "Foreman"),
    "luis aguasvivas": (3, "Foreman"),
    "luis aguavivas": (3, "Foreman"),
    "luis diaz": (4, "Foreman"),
    "oswaldo gudino": (4, "Helper"),
}


def _norm_name(name):
    s = unicodedata.normalize("NFKD", str(name or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s.strip().lower())


def parse_group(value):
    """Group selector value -> 1..4, else None (no group)."""
    try:
        g = int(value)
    except (TypeError, ValueError):
        return None
    return g if 1 <= g <= 4 else None


def employee_group(name, company, rate=None):
    """Hanseong group (1-4) for an employee, else None.

    An explicit "group" key on the rate row wins (None = the user
    took them out of every group); without one, the default crew
    assignment above applies by name. Other companies: no groups.
    """
    if (company or "").strip() != "Hanseong":
        return None
    if rate is not None and "group" in rate:
        return parse_group(rate.get("group"))
    default = HANSEONG_GROUP_DEFAULTS.get(_norm_name(name))
    return default[0] if default else None


def group_role_rank(name, position=None):
    """Foreman (0) before Helper (1) inside a group; anything else
    after both (2). Position text wins, then the default role."""
    pos = (position or "").strip().lower()
    if pos in ("foreman", "f", "supervisor", "manager"):
        return 0
    if pos in ("helper", "h"):
        return 1
    default = HANSEONG_GROUP_DEFAULTS.get(_norm_name(name))
    if default:
        return 0 if default[1] == "Foreman" else 1
    return 2


def payroll_row_sort_key(row, company=None):
    """Group order for Hanseong rows, alphabetical otherwise.

    Grouped employees come first (Group 1..4, Foreman then Helper);
    Hanseong employees in no group follow, alphabetical."""
    comp = company or row.get("company") or row.get("company_name") or ""
    name = (row.get("employee") or "").lower()
    if comp.strip() != "Hanseong":
        return (0, 0, 0, name)
    group = row.get("group") if "group" in row else employee_group(
        row.get("employee"), comp)
    if group is None:
        return (1, 0, 0, name)
    rank = row.get("group_role")
    if rank is None:
        rank = group_role_rank(row.get("employee"),
                               row.get("position"))
    return (0, group, rank, name)


def sort_payroll_rows(rows, company=None):
    rows.sort(key=lambda r: payroll_row_sort_key(r, company))
    return rows


def week_monday(d):
    """Monday of the Mon-Sun week containing date d."""
    return d - timedelta(days=d.weekday())


def _to_date(value):
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _money(value):
    return round(float(value) + 0.0, 2)


def _rate_short(value):
    """Compact rate for mixed-rate labels: $35, $35.50 (no trailing
    .00) so '$35→$50/$54N' fits its column without overlapping."""
    v = float(value)
    return f"${v:,.0f}" if v == int(v) else f"${v:,.2f}"


def _mixed_label(segments, key):
    """'$35→$50' when the rate changed mid-period, else '' so the
    page falls back to the normal $35.00 money format."""
    vals = [_rate_short(seg[key]) for seg in segments
            if seg[key] is not None
            and (seg["reg_hours"] + seg["ot_hours"]) > 0]
    return "→".join(vals) if len(set(vals)) > 1 else ""


def _is_night_shift(shift):
    """True for a night shift: the text says 'night', or the shift
    spans midnight (starts PM, ends AM, e.g. '7PM-7AM'). Night-shift
    workers are billed at the rate row's night billing rate when one
    is set; otherwise they fall back to the day billing rate."""
    s = (shift or "").strip().lower()
    if not s:
        return False
    if "night" in s:
        return True
    parts = s.split("-")
    if len(parts) == 2:
        start, end = parts[0].strip(), parts[1].strip()
        if "pm" in start and "am" in end:
            return True
    return False

NIGHT_PREMIUM = 4.0


def _clock_minutes(value):
    """'19:02' / '7:02 PM' / '7PM' / '19' -> minutes after midnight,
    else None."""
    s = str(value or "").strip().upper()
    if not s:
        return None
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?$", s)
    if not m:
        return None
    h = int(m.group(1)); mi = int(m.group(2) or 0); ap = m.group(3)
    if ap == "PM" and h != 12:
        h += 12
    if ap == "AM" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None
    return h * 60 + mi


def _entry_is_night(entry, rate):
    """Night (7PM-7AM) determination for ONE entry/day: an explicit
    shift_override ('day'/'night', set by the Hanseong Day/Night
    toggle in the Days list) wins; else the actual clock-in time
    when present (>=19:00 or <07:00 = night); else fall back to
    the rate row's shift text."""
    override = str((entry or {}).get("shift_override") or "").strip().lower()
    if override in ("day", "night"):
        return override == "night"
    mins = _clock_minutes((entry or {}).get("clock_in"))
    if mins is not None:
        return mins >= 19 * 60 or mins < 7 * 60
    return _is_night_shift((rate or {}).get("shift"))


def _night_billing(rate, billing, company=None):
    """Night billing rate, or None when no night premium applies.
    billing_night when set; otherwise base + $4 for workers on a
    7AM-7PM / 7PM-7AM rotation (shift text says so). Hanseong is
    the exception (user rule 2026-12-24): EVERY Hanseong night day
    — Night Shift toggle or default night clock-in — bills at
    Night Billing, so a blank billing_night still gets base + $4
    for all Hanseong workers, rotation or not. Flat-rate companies
    (COA, FireWatcher: no billing_night, no rotation shift) keep
    the day rate at night, as before."""
    if billing is None:
        return None
    bn = (rate or {}).get("billing_night")
    if bn is not None:
        return float(bn)
    comp = (company or (rate or {}).get("company") or "").strip()
    if comp == "Hanseong":
        return float(billing) + NIGHT_PREMIUM
    shift = ((rate or {}).get("shift") or "").strip().lower()
    if "night" in shift or "7pm" in shift.replace(" ", "") \
            or "7am" in shift.replace(" ", ""):
        return float(billing) + NIGHT_PREMIUM
    return None


def _effective_from(rate):
    """Effective-from date of a rate row; empty/invalid = earliest."""
    v = (rate or {}).get("effective_from")
    if not v:
        return date.min
    try:
        return _to_date(v)
    except (ValueError, TypeError):
        return date.min


def rate_history(rates):
    """{(name, company): [rate rows sorted by effective_from]}.
    Multiple rows per employee = rate changes over time; a row with
    no effective_from applies from the beginning."""
    hist = {}
    for r in rates or []:
        name = (r.get("name") or "").strip()
        comp = (r.get("company") or "").strip()
        if name and comp:
            hist.setdefault((name, comp), []).append(r)
    for rows in hist.values():
        rows.sort(key=_effective_from)
    return hist


def rate_for_date(history_rows, d):
    """Rate row in effect on date d: latest effective_from <= d.
    None when every row starts after d (no rate yet that day)."""
    chosen = None
    for r in history_rows or []:
        if _effective_from(r) <= d:
            chosen = r
        else:
            break
    return chosen


def _hours(value):
    if value is None or value == "":
        return 0.0
    return round(float(value), 2)


def resolve_aliases(entries, aliases, company=None):
    """Return copies of entries with alias names replaced by their
    canonical (rate-row) name. Aliases are {alias, company, canonical}.
    Raw entry values are never changed in place — only the copies used
    for computation are resolved. An alias never guesses: it only
    applies when the exact (alias + company) pair was stored."""
    mapping = {}
    for a in aliases or []:
        alias = (a.get("alias") or "").strip()
        comp = (a.get("company") or "").strip()
        canonical = (a.get("canonical") or "").strip()
        if alias and comp and canonical:
            mapping[(alias, comp)] = canonical
    out = []
    for e in entries or []:
        e = dict(e)
        comp = (e.get("company") or "").strip()
        if company is not None and comp != company:
            out.append(e)
            continue
        key = ((e.get("employee") or "").strip(), comp)
        if key in mapping:
            e["employee"] = mapping[key]
        out.append(e)
    return out


def find_unmatched(entries, rates, aliases, company):
    """Entry names (raw, as entered) for this company that have neither
    an exact (name + company) rate row nor a stored alias. Sorted.
    These are never dropped and never auto-matched — the UI asks the
    user to map each one to a rate row (or add a rate)."""
    rate_names = {(r.get("name") or "").strip()
                  for r in rates or []
                  if (r.get("company") or "").strip() == company}
    alias_names = {(a.get("alias") or "").strip()
                   for a in aliases or []
                   if (a.get("company") or "").strip() == company}
    unmatched = set()
    for e in entries or []:
        if (e.get("company") or "").strip() != company:
            continue
        name = (e.get("employee") or "").strip()
        if not name:
            continue
        if name in rate_names or name in alias_names:
            continue
        unmatched.add(name)
    return sorted(unmatched)


def variance_report(rows, variances, company,
                    ot_multiplier=DEFAULT_OT_MULTIPLIER):
    """Flagged pay-rate variances for the computed rows.

    variances: [{company, employee (canonical name), sheet_staffing,
    note, optional sheet_billing}]. For each employee with hours in
    the period, compares the gross pay computed at the PrismXe Info
    staffing rate against the gross the sheet would pay at
    sheet_staffing. When sheet_billing is present, the billing gross
    is compared the same way. Returns
    [{employee, staffing, sheet_staffing, reg_hours, ot_hours,
    computed_gross, sheet_gross, gap, note,
    (billing, sheet_billing, computed_billing_gross,
    sheet_billing_gross, billing_gap when sheet_billing given)}] —
    gap is sheet minus computed, so a positive gap means the sheet
    pays more.
    """
    by_emp = {r["employee"]: r for r in rows}
    out = []
    for v in variances or []:
        if (v.get("company") or "").strip() != company:
            continue
        r = by_emp.get((v.get("employee") or "").strip())
        if r is None or r.get("no_rate") or r.get("staffing") is None:
            continue
        sheet_rate = float(v.get("sheet_staffing"))
        sheet_gross = _money(r["reg_hours"] * sheet_rate
                             + r["ot_hours"] * sheet_rate * ot_multiplier)
        row = {
            "employee": r["employee"],
            "staffing": r["staffing"],
            "sheet_staffing": sheet_rate,
            "reg_hours": r["reg_hours"],
            "ot_hours": r["ot_hours"],
            "computed_gross": r["gross_pay"],
            "sheet_gross": sheet_gross,
            "gap": _money(sheet_gross - r["gross_pay"]),
            "note": v.get("note") or "",
        }
        if v.get("sheet_billing") is not None:
            sheet_bill = float(v["sheet_billing"])
            sheet_billing_gross = _money(
                r["reg_hours"] * sheet_bill
                + r["ot_hours"] * sheet_bill * ot_multiplier)
            row.update({
                "billing": r["billing"],
                "sheet_billing": sheet_bill,
                "computed_billing_gross": r["billing_gross"],
                "sheet_billing_gross": sheet_billing_gross,
                "billing_gap": _money(sheet_billing_gross
                                      - r["billing_gross"]),
            })
        out.append(row)
    return out


def compute_payroll(entries, rates, company, start, end,
                    ot_threshold=DEFAULT_OT_THRESHOLD,
                    ot_multiplier=DEFAULT_OT_MULTIPLIER,
                    aliases=None):
    """Compute one company's payroll for an inclusive date period.

    entries: iterable of dicts with keys company, employee, date
        (YYYY-MM-DD), payroll_hours (float). Extra keys are ignored.
    rates: iterable of dicts with keys name, company, staffing, billing.
        staffing/billing may be None (blank in the source sheet).
        Night billing is per DAY worked: an entry whose clock-in is
        7PM-7AM (>=19:00 or <07:00) bills at billing_night when set,
        else base billing + $4 for 7AM-7PM/7PM-7AM rotation workers
        — and for every Hanseong night day, rotation or not.
        Entries without a clock-in fall back to the rate row's shift
        text. Staffing pay never changes with shift. Rows carry
        billing (day rate), billing_night (effective night rate or
        None), reg/ot day/night hour splits and days_detail so
        invoice lines and recap totals are exact for mixed weeks.
    company: company display name, e.g. "KB Link" or "Hanseong".
    start, end: date objects (inclusive) or YYYY-MM-DD strings.

    Returns a dict:
      rows:   per-employee dicts sorted by name:
              employee, reg_hours, ot_hours, total_hours,
              staffing, billing (None when no rate row),
              gross_pay, billing_gross (None when no rate row),
              no_rate (bool), days {YYYY-MM-DD: hours}
      totals: total_reg_hours, total_ot_hours, total_hours,
              total_gross_pay, total_billing_gross (sums over rated rows),
              no_rate_count
      days:   list of YYYY-MM-DD strings in the period, in order
    """
    start = _to_date(start)
    end = _to_date(end)
    if start > end:
        start, end = end, start

    # Resolve stored aliases first: "Francisco" (as entered in the time
    # source) computes under "Francisco Ernesto Martinez Bastidas".
    entries = resolve_aliases(entries, aliases, company)

    hist = rate_history(rates)

    days = []
    d = start
    while d <= end:
        days.append(d.isoformat())
        d += timedelta(days=1)
    day_set = set(days)

    # Per-employee, per-week hours. per_day_all covers ALL dates in the
    # database — the OT cap is evaluated on the whole Mon-Sun week, so
    # a week that starts before the period still counts its earlier
    # days toward the 40h threshold (e.g. viewing 10/16–10/31, the
    # Oct 12–15 hours still fill the cap for the Oct 12–18 week).
    # per_day / weekly cover only in-period dates, which is what is
    # actually paid.
    weekly = {}   # employee -> {monday_iso: hours} (in-period only)
    per_day = {}  # employee -> {date_iso: hours} (in-period only)
    per_day_all = {}  # employee -> {date_iso: hours} (all dates)
    entries_all = {}  # employee -> {date_iso: [(clock_mins, hours, night)]}
    employees = []
    for e in entries or []:
        if (e.get("company") or "").strip() != company:
            continue
        name = (e.get("employee") or "").strip()
        if not name:
            continue
        try:
            d = _to_date(e.get("date"))
        except (ValueError, TypeError):
            continue
        h = _hours(e.get("payroll_hours"))
        diso = d.isoformat()
        if name not in per_day_all:
            per_day_all[name] = {}
            entries_all[name] = {}
        per_day_all[name][diso] = per_day_all[name].get(diso, 0.0) + h
        rate_row = rate_for_date(hist.get((name, company)), d)
        entries_all[name].setdefault(diso, []).append(
            (_clock_minutes(e.get("clock_in")), h,
             _entry_is_night(e, rate_row), rate_row))
        if diso not in day_set:
            continue
        if name not in weekly:
            weekly[name] = {}
            per_day[name] = {}
            employees.append(name)
        monday = week_monday(d).isoformat()
        weekly[name][monday] = weekly[name].get(monday, 0.0) + h
        per_day[name][diso] = per_day[name].get(diso, 0.0) + h

    rows = []
    for name in sorted(employees):
        # Per-day OT split on the FULL week (including days outside the
        # period) so the 40h cap reflects the whole Mon-Sun week. Only
        # in-period days are paid; out-of-period days just fill the cap.
        # OT lands on the later days of the week, so the per-day reg/OT
        # adds up exactly to the totals.
        days_ot = {}
        days_detail = {}
        reg = 0.0
        ot = 0.0
        split = {"reg_day": 0.0, "reg_night": 0.0,
                 "ot_day": 0.0, "ot_night": 0.0}
        segments = {}  # rate id/effective -> segment dict
        seg_order = []
        for monday_iso in weekly[name]:
            monday = date.fromisoformat(monday_iso)
            running = 0.0
            for i in range(7):
                d = monday + timedelta(days=i)
                diso = d.isoformat()
                day_entries = sorted(
                    entries_all[name].get(diso, []),
                    key=lambda t: (t[0] is None, t[0] or 0))
                if not day_entries:
                    continue
                detail = {"reg_day": 0.0, "reg_night": 0.0,
                          "ot_day": 0.0, "ot_night": 0.0}
                day_ot = 0.0
                day_rate = None
                for _mins, h, is_night, rate_row in day_entries:
                    if h <= 0:
                        continue
                    # Round the regular part first so reg + OT equals
                    # the entry's hours exactly (no rounding drift).
                    reg_part = round(
                        max(0.0, min(h, ot_threshold - running)), 2)
                    ot_part = round(h - reg_part, 2)
                    running += h
                    if diso in day_set:
                        detail["reg_night" if is_night
                               else "reg_day"] += reg_part
                        detail["ot_night" if is_night
                               else "ot_day"] += ot_part
                        day_ot += ot_part
                        reg += reg_part
                        ot += ot_part
                        day_rate = rate_row
                        seg_key = (id(rate_row) if rate_row else None)
                        seg = segments.get(seg_key)
                        if seg is None:
                            seg = {"rate": rate_row,
                                   "effective_from": (
                                       (rate_row or {}).get(
                                           "effective_from") or ""),
                                   "reg_day": 0.0, "reg_night": 0.0,
                                   "ot_day": 0.0, "ot_night": 0.0}
                            segments[seg_key] = seg
                            seg_order.append(seg)
                        seg["reg_night" if is_night
                            else "reg_day"] += reg_part
                        seg["ot_night" if is_night
                            else "ot_day"] += ot_part
                if diso in day_set and day_entries:
                    days_ot[diso] = round(day_ot, 2)
                    days_detail[diso] = {
                        k: round(v, 2) for k, v in detail.items()}
                    days_detail[diso]["rate"] = day_rate
                    for k in split:
                        split[k] += detail[k]
        reg = round(reg, 2)
        ot = round(ot, 2)
        split = {k: round(v, 2) for k, v in split.items()}
        # Rate segments: one per rate row in effect during the
        # period (raise / position change mid-period splits here).
        rate_segments = []
        for seg in seg_order:
            rate = seg["rate"]
            st = rate.get("staffing") if rate else None
            bi = rate.get("billing") if rate else None
            st = float(st) if st is not None else None
            bi = float(bi) if bi is not None else None
            bn = _night_billing(rate, bi, company)
            seg_out = {
                "effective_from": seg["effective_from"],
                "staffing": st, "billing": bi, "billing_night": bn,
                "position": ((rate.get("position") or "").strip()
                             if rate else ""),
                "group": employee_group(name, company, rate),
                "shift": ((rate.get("shift") or "").strip()
                          if rate else ""),
                "reg_day_hours": round(seg["reg_day"], 2),
                "reg_night_hours": round(seg["reg_night"], 2),
                "ot_day_hours": round(seg["ot_day"], 2),
                "ot_night_hours": round(seg["ot_night"], 2),
            }
            seg_out["reg_hours"] = round(
                seg_out["reg_day_hours"] + seg_out["reg_night_hours"], 2)
            seg_out["ot_hours"] = round(
                seg_out["ot_day_hours"] + seg_out["ot_night_hours"], 2)
            if st is None or bi is None:
                seg_out["gross_pay"] = None
                seg_out["billing_gross"] = None
            else:
                night_rate = bn if bn is not None else bi
                seg_out["gross_pay"] = _money(
                    seg_out["reg_hours"] * st
                    + seg_out["ot_hours"] * st * ot_multiplier)
                seg_out["billing_gross"] = _money(
                    seg_out["reg_day_hours"] * bi
                    + seg_out["reg_night_hours"] * night_rate
                    + (seg_out["ot_day_hours"] * bi
                       + seg_out["ot_night_hours"] * night_rate)
                    * ot_multiplier)
            rate_segments.append(seg_out)
        if not rate_segments:
            rate_segments = [{"effective_from": "", "staffing": None,
                              "billing": None, "billing_night": None,
                              "position": "", "shift": "",
                              "group": employee_group(name, company),
                              "reg_day_hours": 0.0, "reg_night_hours": 0.0,
                              "ot_day_hours": 0.0, "ot_night_hours": 0.0,
                              "reg_hours": 0.0, "ot_hours": 0.0,
                              "gross_pay": None, "billing_gross": None}]
        latest = rate_segments[-1]
        staffing = latest["staffing"]
        billing = latest["billing"]
        billing_night = latest["billing_night"]
        shift = latest["shift"]
        positions = []
        for seg in rate_segments:
            if seg["position"] and seg["position"] not in positions:
                positions.append(seg["position"])
        position = " \u2192 ".join(positions)
        no_rate = any(seg["gross_pay"] is None
                      and (seg["reg_hours"] + seg["ot_hours"]) > 0
                      for seg in rate_segments)
        # Per-day money at that day's rate (profit / unpaid exactness).
        for detail in days_detail.values():
            rate = detail.pop("rate", None)
            st = rate.get("staffing") if rate else None
            bi = rate.get("billing") if rate else None
            st = float(st) if st is not None else None
            bi = float(bi) if bi is not None else None
            detail["staffing_rate"] = st
            detail["billing_rate"] = bi
            bn = _night_billing(rate, bi, company)
            detail["billing_night_rate"] = bn
            detail["position"] = ((rate.get("position") or "").strip()
                                  if rate else "")
            if st is None or bi is None:
                detail["gross_pay"] = None
                detail["billing"] = None
            else:
                night_rate = bn if bn is not None else bi
                d_reg = detail["reg_day"] + detail["reg_night"]
                d_ot = detail["ot_day"] + detail["ot_night"]
                detail["gross_pay"] = _money(
                    d_reg * st + d_ot * st * ot_multiplier)
                detail["billing"] = _money(
                    detail["reg_day"] * bi
                    + detail["reg_night"] * night_rate
                    + (detail["ot_day"] * bi
                       + detail["ot_night"] * night_rate)
                    * ot_multiplier)
        gross = None if no_rate else _money(sum(
            seg["gross_pay"] for seg in rate_segments))
        bill = None if no_rate else _money(sum(
            seg["billing_gross"] for seg in rate_segments))
        rows.append({
            "employee": name, "reg_hours": reg, "ot_hours": ot,
            "total_hours": round(reg + ot, 2),
            "staffing": staffing, "billing": billing,
            "billing_night": billing_night,
            "staffing_label": _mixed_label(rate_segments, "staffing"),
            "billing_label": _mixed_label(rate_segments, "billing"),
            "rate_segments": rate_segments,
            "reg_day_hours": split["reg_day"],
            "reg_night_hours": split["reg_night"],
            "ot_day_hours": split["ot_day"],
            "ot_night_hours": split["ot_night"],
            "days_detail": days_detail,
            "shift": shift, "position": position,
            "group": latest.get("group"),
            "group_role": group_role_rank(name, position),
            "gross_pay": gross, "billing_gross": bill,
            "no_rate": no_rate,
            "days": {day: round(per_day[name].get(day, 0.0), 2)
                     for day in days},
            "days_ot": {day: round(days_ot.get(day, 0.0), 2)
                        for day in days},
        })
    sort_payroll_rows(rows, company)
    totals = {
        "total_reg_hours": round(sum(r["reg_hours"] for r in rows), 2),
        "total_ot_hours": round(sum(r["ot_hours"] for r in rows), 2),
        "total_hours": round(sum(r["total_hours"] for r in rows), 2),
        "total_gross_pay": _money(sum(
            r["gross_pay"] for r in rows if r["gross_pay"] is not None)),
        "total_billing_gross": _money(sum(
            r["billing_gross"] for r in rows
            if r["billing_gross"] is not None)),
        "no_rate_count": sum(1 for r in rows if r["no_rate"]),
    }
    weekdays = {day: date.fromisoformat(day).strftime("%a")
                for day in days}
    return {"rows": rows, "totals": totals, "days": days,
            "weekdays": weekdays}


def compute_jobsite_pnl(entries, rates, jobsite_id,
                        ot_threshold=DEFAULT_OT_THRESHOLD,
                        ot_multiplier=DEFAULT_OT_MULTIPLIER,
                        aliases=None, jobsite_ids=None):
    """Profit & loss for ONE jobsite, from the time entries tagged
    with that jobsite id.

    Overtime is weekly per employee (hours over 40 in a Mon-Sun week
    at 1.5x), so it belongs to the week as a whole. When a worker
    splits a week across jobsites, the OT hours are the ones that
    push the week over 40 — i.e. the LATER days in the week. So each
    entry is split into a regular and an overtime portion by walking
    the week's entries in date order and counting the first 40 hours
    as regular. That makes the per-jobsite revenue and labor cost
    add up exactly to the company payroll for the same entries.

    jobsite_ids: optional set of ids to include (a parent jobsite
    plus its sub-jobsites). Defaults to {jobsite_id}. The weekly OT
    walk still runs over the worker's whole week, so a parent's
    rollup and its sub-jobsites' numbers add up exactly.

    entries: iterable of dicts with keys company, employee, date
        (YYYY-MM-DD), payroll_hours, jobsite_id. Extra keys ignored.
    rates: iterable of dicts with keys name, company, staffing, billing.
    Returns {reg_hours, ot_hours, total_hours, revenue, labor_cost,
             no_rate (sorted employee names with hours but no rate),
             lines: [{employee, date, hours, reg_hours, ot_hours,
                      revenue, labor_cost, no_rate, jobsite_id}] —
             one per tagged entry, in date order}. Money rounded to
             2 decimals.
    """
    entries = resolve_aliases(entries, aliases)
    hist = rate_history(rates)
    ids = set(jobsite_ids) if jobsite_ids is not None else {jobsite_id}

    # Group ALL entries (any jobsite) by (employee, week) so the
    # weekly 40h threshold is applied to the worker's whole week,
    # not just the hours on this jobsite.
    by_week = {}   # (employee, monday_iso) -> [entry, ...]
    for e in entries or []:
        name = (e.get("employee") or "").strip()
        if not name:
            continue
        try:
            d = _to_date(e.get("date"))
        except (ValueError, TypeError):
            continue
        h = _hours(e.get("payroll_hours"))
        monday = week_monday(d).isoformat()
        by_week.setdefault((name, monday), []).append((d, e, h))

    reg_total = 0.0
    ot_total = 0.0
    revenue = 0.0
    labor = 0.0
    no_rate = set()
    lines = []
    for (name, _monday), items in sorted(by_week.items()):
        # Chronological order within the week; the id breaks ties so
        # the split is deterministic.
        items.sort(key=lambda t: (t[0], str(t[1].get("id") or "")))
        used = 0.0
        comp = None
        for d, e, h in items:
            # Split this entry's hours: the part that keeps the week
            # at or under 40 is regular, the rest is overtime.
            reg_h = max(0.0, min(h, ot_threshold - used))
            ot_h = max(0.0, h - reg_h)
            used += h
            if (e.get("jobsite_id") or "") not in ids:
                continue
            if comp is None:
                comp = (e.get("company") or "").strip()
            rate = rate_for_date(hist.get((name, comp)), d)
            staffing = rate.get("staffing") if rate else None
            billing = rate.get("billing") if rate else None
            staffing = float(staffing) if staffing is not None else None
            billing = float(billing) if billing is not None else None
            if billing is not None and _entry_is_night(e, rate):
                bn = _night_billing(
                    rate, billing,
                    (e.get("company") or comp or "").strip())
                if bn is not None:
                    billing = bn
            if staffing is None or billing is None:
                no_rate.add(name)
                lines.append({
                    "employee": name, "date": d.isoformat(),
                    "hours": round(h, 2), "reg_hours": round(reg_h, 2),
                    "ot_hours": round(ot_h, 2),
                    "revenue": None, "labor_cost": None, "no_rate": True,
                    "jobsite_id": e.get("jobsite_id"),
                })
                continue
            rev = reg_h * billing + ot_h * billing * ot_multiplier
            lab = reg_h * staffing + ot_h * staffing * ot_multiplier
            reg_total += reg_h
            ot_total += ot_h
            revenue += rev
            labor += lab
            lines.append({
                "employee": name, "date": d.isoformat(),
                "hours": round(h, 2), "reg_hours": round(reg_h, 2),
                "ot_hours": round(ot_h, 2),
                "revenue": _money(rev), "labor_cost": _money(lab),
                "no_rate": False,
                "jobsite_id": e.get("jobsite_id"),
            })
    lines.sort(key=lambda x: (x["date"], x["employee"].lower()))
    return {
        "reg_hours": round(reg_total, 2),
        "ot_hours": round(ot_total, 2),
        "total_hours": round(reg_total + ot_total, 2),
        "revenue": _money(revenue),
        "labor_cost": _money(labor),
        "no_rate": sorted(no_rate),
        "lines": lines,
    }


def invoice_number(prefix, today=None, suffix=""):
    """Invoice number: company prefix + today's date MMDDYYYY + the
    company's Prefix End code (suffix), exactly like the sheets
    (prefix from the Company mapping). An empty suffix leaves the
    number unchanged."""
    today = today or date.today()
    return f"{prefix}{today.strftime('%m%d%Y')}{suffix or ''}"


def invoice_lines(rows, expenses=None, ot_multiplier=DEFAULT_OT_MULTIPLIER):
    """Build invoice lines from computed payroll rows.

    Per employee: a Regular line then an Overtime line at the billing
    rate (OT unit = billing rate x 1.5), qty = hours. Every active rate
    segment shows an Overtime line, even at 0.00 hours (plain day OT
    rate), so each employee block lines up; a segment with real night
    OT keeps only its Overtime (Night) line. Employees without a rate
    row cannot be priced and are reported in `excluded` instead of
    being billed $0.

    expenses: iterable of dicts with description + amount.
    Returns {lines, excluded, labour_total, expense_total,
             sub_total, total} — all money rounded to 2 decimals.
    """
    lines = []
    excluded = []
    for r in rows:
        if r.get("no_rate") or r.get("billing") is None:
            # Combined invoices tag the company, so the same name in
            # two companies stays unambiguous; single-company rows
            # carry no company and the name stays bare.
            excluded.append(r["employee"]
                            + (f" ({r['company']})"
                               if r.get("company") else ""))
            continue
        # Rate segments (raise mid-period = separate lines per rate,
        # labelled with position). Single segment = as before.
        segments = r.get("rate_segments") or [{
            "billing": r["billing"], "billing_night": r.get("billing_night"),
            "position": r.get("position") or "",
            "reg_day_hours": r.get("reg_day_hours", r["reg_hours"]),
            "reg_night_hours": r.get("reg_night_hours", 0.0),
            "ot_day_hours": r.get("ot_day_hours", r["ot_hours"]),
            "ot_night_hours": r.get("ot_night_hours", 0.0),
            "reg_hours": r["reg_hours"], "ot_hours": r["ot_hours"]}]
        multi = len([seg for seg in segments
                     if (seg.get("reg_hours") or 0)
                     + (seg.get("ot_hours") or 0) > 0]) > 1
        for seg in segments:
            if seg.get("billing") is None:
                continue
            billing = float(seg["billing"])
            bn = seg.get("billing_night")
            night_rate = float(bn) if bn is not None else billing
            rd = seg.get("reg_day_hours", seg.get("reg_hours", 0.0))
            rn = seg.get("reg_night_hours", 0.0)
            od = seg.get("ot_day_hours", seg.get("ot_hours", 0.0))
            on = seg.get("ot_night_hours", 0.0)
            if night_rate == billing:
                rd, rn = (seg.get("reg_hours", rd + rn)), 0.0
                od, on = (seg.get("ot_hours", od + on)), 0.0
            suffix = ""
            if multi and seg.get("position"):
                suffix = f" \u00b7 {seg['position']}"
            elif multi and seg.get("effective_from"):
                suffix = f" \u00b7 from {seg['effective_from']}"
            parts = [
                ("Regular" + suffix, rd, billing),
                ("Regular (Night)" + suffix, rn, night_rate),
                ("Overtime" + suffix, od, billing * ot_multiplier),
                ("Overtime (Night)" + suffix, on,
                 night_rate * ot_multiplier),
            ]
            has_night = (rn or 0) > 0 or (on or 0) > 0
            seg_active = (rd or 0) + (rn or 0) + (od or 0) \
                + (on or 0) > 0
            seg_has_ot = (od or 0) > 0 or (on or 0) > 0
            for label, qty, unit in parts:
                qty = qty or 0.0
                # No overtime at all in this segment: still show the
                # plain (OT) 0.00 line at the day OT rate, even for
                # night-only or multi-segment employees.
                zero_ot = label.startswith("Overtime") \
                    and "Night" not in label and not qty \
                    and seg_active and not seg_has_ot
                if "Night" in label and not qty:
                    continue
                if label.startswith(("Regular", "Overtime")) \
                        and "Night" not in label and not qty \
                        and has_night and night_rate != billing \
                        and not zero_ot:
                    continue
                if multi and not qty and not zero_ot:
                    continue
                lines.append({
                    "employee": r["employee"],
                    "company": r.get("company") or "",
                    # "group" key present (even None) is the
                    # resolved assignment; only hand-built rows
                    # without it fall back to the name defaults.
                    "group": (r.get("group") if "group" in r
                              else employee_group(
                                  r["employee"],
                                  r.get("company") or "")),
                    "type": label,
                    "qty": qty, "unit": _money(unit),
                    "total": _money(qty * unit),
                })
    labour_total = _money(sum(line["total"] for line in lines))
    expense_rows = []
    for ex in expenses or []:
        expense_rows.append({
            "id": ex.get("id"),
            "description": (ex.get("description") or "").strip(),
            "amount": _money(ex.get("amount") or 0),
        })
    expense_total = _money(sum(ex["amount"] for ex in expense_rows))
    return {
        "lines": lines,
        "excluded": excluded,
        "expenses": expense_rows,
        "labour_total": labour_total,
        "expense_total": expense_total,
        "sub_total": _money(labour_total + expense_total),
        "total": _money(labour_total + expense_total),
    }
