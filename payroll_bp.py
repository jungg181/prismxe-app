#!/usr/bin/env python3
"""Payroll — payroll calculation for any company (replaces sheet formulas).

- GET  /payroll/                        company cards + period picker
- POST /payroll/companies              add a company
- POST /payroll/companies/<slug>/delete  remove an empty company
- GET/POST /payroll/companies/<slug>/edit  edit company info (rename
  migrates entries/rates/aliases/variances/expenses to the new name)
- GET  /payroll/<company>              per-employee payroll for a period
- GET  /payroll/<company>/export.csv   CSV export of the payroll table
- GET  /payroll/<company>/export.xlsx  XLSX export (Payroll + Invoice)
- GET  /payroll/<company>/invoice      invoice view (number = prefix + today)
- GET  /payroll/<company>/invoice/pdf  invoice PDF (Hanseong sheet format)
- GET  /payroll/<company>/invoice/xlsx invoice Excel (editable, formulas)
- GET  /payroll/<company>/hours/pdf    Hours per Day PDF (Letter landscape)
- GET  /payroll/<company>/hours/xlsx   Hours per Day Excel (editable, PDF layout)
- POST /payroll/<company>/invoice/expense            add an expense line
- POST /payroll/<company>/invoice/expense/<id>/delete
- GET  /payroll/rates                   list / edit rates (name + company)
- GET  /payroll/<company>/rates        list / edit rates for one company
- POST /payroll/rates                   add / update / delete a rate
- GET  /payroll/<company>/entries      list + add / edit / delete entries
- POST /payroll/<company>/entries      add / update / delete an entry
- POST /payroll/<company>/import       CSV upload of time entries
- POST /payroll/<company>/aliases      map an as-entered name to a rate
  row (stored; applied automatically on later imports/payrolls)
- GET  /payroll/<company>/import-app   pick a source (CM / Hanseong
  Patrol / COA / Patrol COA) + period, preview derived hours
- POST /payroll/<company>/import-app/confirm  import the previewed
  matched rows (duplicates skipped, unmatched never imported silently)

Computation lives in payroll_calc.py (pure functions). Rates are looked
up by (employee name + company) exact match; a missing rate leaves pay
and billing blank and flags the row — never $0. Sheets stay untouched.
"""
import calendar
import csv
import io
import json
import os
import re
import secrets
import urllib.request
import uuid
import zipfile
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from flask import (Blueprint, Response, flash, jsonify, redirect,
                   render_template, request, send_file, session, url_for)

import master_auth

from payroll_calc import (DEFAULT_OT_MULTIPLIER, DEFAULT_OT_THRESHOLD,
                          _entry_is_night,
                          compute_jobsite_pnl, compute_payroll,
                          employee_group, find_unmatched, group_role_rank,
                          invoice_lines, invoice_number, parse_group,
                          payroll_row_sort_key, resolve_aliases,
                          sort_payroll_rows, variance_report)
from payroll_import_app import (HOURS_RULE_TEXT, SOURCES, build_preview,
                                import_rows, reverse_sync_patrol_punches)

bp = Blueprint("payroll", __name__, url_prefix="/payroll",
               template_folder="templates/payroll")


# ------------------------------------------------------- password gate
# Payroll login is ID + password, managed in the Master console
# (/master/): the Admin account (ID "Admin", password set in Master,
# stored hashed in data_master.json passwords.payroll) sees every
# company; payroll users added in Master see ONLY their assigned
# companies. Until an Admin password or a payroll user exists,
# payroll stays open exactly as before — nobody gets locked out by
# this deploy. A Master account session with the Payroll permission
# also passes (all companies).
# Exempt, always: the login/logout pages, the token-based job-names
# sync API, the worker review token links, and the backup downloads
# when called directly on the server (no X-Forwarded-For = the local
# backup cron curling 127.0.0.1; proxied browser traffic has XFF).
_PAYROLL_GATE_EXEMPT = ('/payroll/login', '/payroll/logout',
                        '/payroll/api/job-names')
_PAYROLL_BACKUP_PATHS = ('/payroll/backup.json', '/payroll/backup.csv',
                         '/payroll/backup.zip')
# Endpoints a company-scoped payroll user may never use (whole-
# payroll data or company management): Admin / Master only.
_PAYROLL_ADMIN_ONLY = {
    'payroll.backup_json', 'payroll.backup_csv', 'payroll.backup_zip',
    'payroll.restore_preview', 'payroll.restore_confirm',
    'payroll.add_company', 'payroll.delete_company',
    'payroll.edit_company', 'payroll.toggle_company_active',
    'payroll.jobsites', 'payroll.delete_jobsite',
    'payroll.edit_jobsite', 'payroll.jobsite_detail',
    'payroll.add_jobsite_cost', 'payroll.delete_jobsite_cost',
    'payroll.payroll_corrections', 'payroll.payroll_correction_apply',
}


def _payroll_unlocked():
    if session.get('payroll_authed') is True:
        # Re-check the account on every request: a session created
        # before deactivation (or for a now-pending/removed ID)
        # must not keep Payroll open.
        who = session.get('payroll_user') or ''
        if master_auth.payroll_user_state(who) == 'active':
            # Refresh Billing permission each request so a session
            # opened before it was granted picks it up.
            session['master_no_billing'] = not (
                master_auth.payroll_user_can_billing(who))
            return True
        for k in ('payroll_authed', 'payroll_user',
                  'payroll_companies', 'master_no_billing'):
            session.pop(k, None)
        return False
    if session.get('master_authed') is True:
        role = session.get('master_role') or 'master'
        return role == 'master' or 'payroll' in (
            session.get('master_perms') or [])
    return False


def _payroll_scope():
    """None = every company (Admin, Master session, or gate open).
    Otherwise the set of company slugs this payroll user may see."""
    if not master_auth.payroll_gate_active():
        return None
    if session.get('payroll_authed') is True:
        companies = session.get('payroll_companies')
        if companies == 'all' or companies is None:
            return None
        return {(c or '').lower() for c in companies}
    return None  # Master session (permission checked by the gate)


def _payroll_is_admin():
    return _payroll_scope() is None


def _visible_companies(companies):
    scope = _payroll_scope()
    if scope is None:
        return list(companies)
    return [c for c in companies
            if (c.get('slug') or '').lower() in scope]


def _company_name_allowed(name):
    scope = _payroll_scope()
    if scope is None:
        return True
    return any((c.get('slug') or '').lower() in scope
               and c.get('name') == name
               for c in DB.get('companies', []))


def _forbidden():
    """Scoped (Accounting) users must not even learn that other
    companies exist: answer exactly like a missing page."""
    if request.headers.get('X-Requested-With') in ('XMLHttpRequest',
                                                   'fetch'):
        return jsonify({'ok': False, 'error': 'Not found.'}), 404
    return ('Not found.', 404)


@bp.before_request
def _payroll_password_gate():
    if not master_auth.payroll_gate_active():
        return None
    path = request.path
    if path in _PAYROLL_GATE_EXEMPT or path.startswith('/payroll/review/'):
        return None
    if path in _PAYROLL_BACKUP_PATHS and not request.headers.get(
            'X-Forwarded-For'):
        return None
    if not _payroll_unlocked():
        if session.get('master_authed') is True:
            # Signed in to Master but without the Payroll permission.
            return ('This account does not have access to Payroll. '
                    'Ask the master admin.', 403)
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or (
                'application/json' in (request.headers.get('Accept') or '')
                and 'text/html' not in (request.headers.get('Accept') or '')):
            return jsonify({'ok': False, 'error': 'Payroll is locked.'}), 401
        nxt = request.full_path if request.method == 'GET' else path
        return redirect(url_for('.payroll_login', next=nxt))
    scope = _payroll_scope()
    if scope is None:
        return None
    # Company-scoped payroll user: only their companies, anywhere.
    if (request.endpoint or '') in _PAYROLL_ADMIN_ONLY:
        return _forbidden()
    args = request.view_args or {}
    slug = args.get('company') or args.get('slug')
    if slug and slug.lower() not in scope:
        return _forbidden()
    if request.method == 'POST':
        for field in ('to_company', 'row_company', 'page_company'):
            v = (request.form.get(field) or '').strip().lower()
            if v and v not in scope:
                return _forbidden()
        v = (request.args.get('page_company') or '').strip().lower()
        if v and v not in scope:
            return _forbidden()
        # Rates "add" posts a company NAME; commissions post
        # referred as "<slug>||<name>".
        comp = (request.form.get('company') or '').strip()
        if comp and not _company_name_allowed(comp):
            return _forbidden()
        ref = (request.form.get('referred') or '').strip()
        if ref and ref.partition('||')[0].strip().lower() not in scope:
            return _forbidden()
    return None


@bp.context_processor
def _payroll_gate_flag():
    return {'payroll_gate_active': master_auth.payroll_gate_active(),
            'payroll_is_admin': _payroll_is_admin(),
            'payroll_user': session.get('payroll_user') or ''}


def _safe_payroll_next(nxt):
    nxt = (nxt or '').strip()
    if nxt.startswith('/payroll/') and not nxt.startswith('//'):
        return nxt
    return url_for('.index')


@bp.route('/login', methods=['GET', 'POST'])
def payroll_login():
    if _payroll_unlocked():
        # Already signed in (often a Master/Admin session in this
        # browser): say WHO, with Continue / sign-out choices,
        # instead of silently opening Payroll — that looked like a
        # pending signup had been let in without Confirm.
        who = session.get('payroll_user') or (
            session.get('master_who') or 'Master')
        return render_template(
            'payroll/login.html', error='', already=who,
            next=request.args.get('next') or '')
    if not master_auth.payroll_gate_active():
        return redirect(_safe_payroll_next(request.args.get('next')))
    error = ''
    if request.method == 'POST':
        acct = master_auth.verify_payroll_login(
            request.form.get('username') or '',
            request.form.get('password') or '')
        if acct and acct.get('pending'):
            error = ('Your account is waiting for admin confirmation. '
                     'You cannot sign in until the admin confirms '
                     'your account.')
            acct = None
        if acct:
            session['payroll_authed'] = True
            session['payroll_user'] = acct['username']
            session['payroll_companies'] = (
                'all' if acct['companies'] is None
                else acct['companies'])
            session['master_no_billing'] = not acct.get('can_billing')
            return redirect(_safe_payroll_next(
                request.form.get('next') or request.args.get('next')))
        elif not error:
            error = 'Wrong ID or password.'
    return render_template('payroll/login.html', error=error,
                           next=request.args.get('next') or '')


@bp.route('/logout')
def payroll_logout():
    for k in ('payroll_authed', 'payroll_user', 'payroll_companies',
              'master_no_billing'):
        session.pop(k, None)
    if request.args.get('full'):
        # "Sign out and sign in as someone else": drop the Master
        # session too, or Payroll would reopen immediately.
        for k in ('master_authed', 'master_who', 'master_role',
                  'master_perms', 'master_billing'):
            session.pop(k, None)
    if master_auth.payroll_gate_active() and not _payroll_unlocked():
        return redirect(url_for('.payroll_login'))
    return redirect(url_for('.index'))


@bp.after_request
def _no_cache_html(response):
    """Payroll HTML is never cached: the pages carry inline JS, so
    a stale cached page after a deploy keeps running old code
    (e.g. Paid fetch failing in the browser while the server is
    fine). Downloads (PDF/XLSX/CSV) and JSON are untouched."""
    if (response.content_type or "").startswith("text/html"):
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0")
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "data_payroll.json")
# On-demand Timecard Sync flag: the Timecard Sync button on a company
# page only drops this file — the Flask app cannot read the tracker,
# so the 1-minute cron sees the flag, syncs the tracker Job Names
# and removes it.
FLAG_PATH = os.path.join(BASE_DIR, ".job_names_sync_requested")
# "Backup now" also drops this flag — the app has no Google auth, so
# XE's 1-minute cron sees it, pulls the backup ZIP from the server and
# uploads JSON+CSV to the user's Google Drive folder (PrismXE Data /
# PrismXE_Backups/YYYY/MM), then removes the flag.
BACKUP_FLAG_PATH = os.path.join(BASE_DIR, ".payroll_backup_requested")
COLLECTIONS = ["companies", "rates", "entries", "expenses", "settings",
               "aliases", "variances", "jobsites", "jobsite_costs",
               "invoices", "payroll_review_tokens", "payroll_corrections",
               "paid_markers", "job_names", "advances", "commissions"]

# Email goes through the same Apps Script sendEmail action the CM
# payroll emails used (sender info@prismxe.com) — the URL lives in
# CM_SHEETS_URL; there is no separate payroll Apps Script project.
PAYROLL_SHEETS_URL = os.environ.get("CM_SHEETS_URL", "")
# Optional Google Drive backup webhook (Apps Script web app URL).
# The app has no Google OAuth; when this env var is set, "Backup now"
# also POSTs the backup JSON+CSV there for filing into Drive. When it
# is not set, backup is download-only and the UI says so.
PAYROLL_BACKUP_URL = os.environ.get("PAYROLL_BACKUP_URL", "")
BASE_URL = os.environ.get("BASE_URL", "https://app.prismxe.com")


def sheets_post(payload, timeout=30):
    """Best-effort POST to the Apps Script webhook. Never raises."""
    if not PAYROLL_SHEETS_URL:
        return None
    try:
        req = urllib.request.Request(
            PAYROLL_SHEETS_URL, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"payroll sheets_post failed: {e}", flush=True)
        return None

# Bank details shown on invoices — from the KB Link / Hanseong invoice
# templates (PrismXe Info Bank tab / invoice sheets, read 2026-11-05).
BANK = {
    "bank": "JPMorgan Chase Banks, N.A.",
    "branch": "California Branch - 741611",
    "routing": "122100024",
    "account": "717953189",
    "account_name": "Prism Multiple Entertainment LLC",
}
APPROVED_BY = "Irin Yoon"

# Fixed invoice header details (from the Hanseong invoice sheet template).
INVOICE_COMPANY_NAME = "Prism Multiple Entertainment LLC"
INVOICE_SITE_ADDRESS = "255 N. 56th Place. Mesa AZ 85205"
INVOICE_CONTACT_NAME = "Jungseok Kang"
INVOICE_CONTACT_PHONE = "+1 213 905 1359"
INVOICE_CONTACT_EMAIL = "info@prismxe.com"
INVOICE_TEL_NUM = "213-905-1359"
INVOICE_BANK_TELEPHONE = "+1 562 928 2278"


def _company_bank(co):
    """Bank details for a company: the company's own bank fields when
    set, otherwise the default BANK. The deposit account can differ
    per company, so each company can override it on its Edit page."""
    return {
        "bank": (co.get("bank_name") or "").strip() or BANK["bank"],
        "branch": (co.get("bank_branch") or "").strip() or BANK["branch"],
        "routing": (co.get("bank_routing") or "").strip() or BANK["routing"],
        "account": (co.get("bank_account") or "").strip() or BANK["account"],
        "account_name": (co.get("bank_account_name") or "").strip()
                        or BANK["account_name"],
        "telephone": (co.get("bank_telephone") or "").strip()
                     or INVOICE_BANK_TELEPHONE,
        "zelle": (co.get("bank_zelle") or "").strip(),
    }


def _pdf_margin(value, default, lo, hi):
    """A per-company PDF margin (mm) from the company record: a number
    within [lo, hi], otherwise the default. The user sets it on the
    Edit Company page; it controls how much whitespace the invoice
    PDF has at the top / bottom."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v < lo or v > hi:
        return default
    return v


def _clamp_float(value, default, lo, hi):
    """Parse a user-supplied number, clamped into [lo, hi];
    missing/invalid gives the default. Used for the per-download
    invoice PDF spacing options."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _invoice_row_floor(body_pt):
    """Minimum readable invoice item-row height (mm) for a body font
    size (pt). 8pt text in a 2.8mm row overlaps the rows above and
    below; the floor keeps ~0.58mm per point (8pt -> 4.64mm) and
    never goes below 4.2mm even for small fonts."""
    return max(4.2, body_pt * 0.58)


# Document-facing company names. Internal company name/slug stay as
# stored ("Hanseong" / "hanseong"); only printed documents (invoice
# TO COMPANY, timesheet/Hours headers) use the legal name.
DOC_COMPANY_NAMES = {"hanseong": "Hanseong Arizona LLC"}


def _doc_company_name(co_or_name):
    """Legal name for printed documents for a company dict or name."""
    if isinstance(co_or_name, dict):
        slug = (co_or_name.get("slug") or "").strip().lower()
        name = (co_or_name.get("name") or "").strip()
    else:
        slug = ""
        name = (co_or_name or "").strip()
    return (DOC_COMPANY_NAMES.get(slug)
            or DOC_COMPANY_NAMES.get(name.lower()) or name)


def _doc_vendor_name(co):
    """Bill-to name printed on invoices. Hanseong documents always
    read "Hanseong Arizona LLC" even though the stored vendor is
    "Hanseong USA"; other companies keep their stored vendor."""
    legal = DOC_COMPANY_NAMES.get(
        (co.get("slug") or "").strip().lower()) or DOC_COMPANY_NAMES.get(
        (co.get("name") or "").strip().lower())
    if legal:
        return legal
    return (co.get("vendor") or "").strip()



def _invoice_sections(inv):
    """Group invoice lines into consecutive per-company sections,
    each with its labour subtotal, preserving line order. A
    single-company invoice yields one section."""
    sections = []
    for line in inv["lines"]:
        name = line.get("company") or ""
        if not sections or sections[-1]["company"] != name:
            sections.append({"company": name, "lines": [],
                             "subtotal": 0.0})
        sections[-1]["lines"].append(line)
        sections[-1]["subtotal"] = round(
            sections[-1]["subtotal"] + (line.get("total") or 0), 2)
    return sections


def _line_group(line, default_company=""):
    """Hanseong crew group (1-4) for an invoice line, else None.
    Lines saved before groups existed carry no "group" key and
    fall back to the default assignment by name."""
    if "group" in line:
        return parse_group(line.get("group"))
    return employee_group(line.get("employee"),
                          line.get("company") or default_company)


def _group_heading_count(lines, default_company=""):
    """Group heading rows the invoice PDF will draw (fit math)."""
    count = 0
    cur_company = None
    cur_group = "unset"
    seen = set()
    for line in lines or []:
        comp = line.get("company") or default_company
        if comp != cur_company:
            cur_company = comp
            cur_group = "unset"
        key = (comp, line.get("employee"))
        if key in seen:
            continue
        seen.add(key)
        group = _line_group(line, default_company)
        if group != cur_group:
            if group is not None or cur_group not in ("unset", None):
                count += 1
            cur_group = group
    return count


def _invoice_summary(inv, default_company=""):
    """Per-company Regular/Overtime/Total hours + labour amount for
    the summary table at the bottom of an invoice (combined or
    single). Regular (Night) counts as Regular, Overtime (Night) as
    Overtime. Order follows the invoice sections. Expenses are not
    hours, so they are reported separately for reconciliation."""
    rows = []
    by_name = {}
    for line in inv.get("lines") or []:
        name = line.get("company") or default_company or ""
        row = by_name.get(name)
        if row is None:
            row = {"company": name, "regular_hours": 0.0,
                   "overtime_hours": 0.0, "total_hours": 0.0,
                   "amount": 0.0}
            by_name[name] = row
            rows.append(row)
        qty = float(line.get("qty") or 0)
        if (line.get("type") or "").startswith("Overtime"):
            row["overtime_hours"] += qty
        else:
            row["regular_hours"] += qty
        row["total_hours"] += qty
        row["amount"] += float(line.get("total") or 0)
    for row in rows:
        for k in ("regular_hours", "overtime_hours", "total_hours",
                  "amount"):
            row[k] = round(row[k], 2)
    grand = {
        "regular_hours": round(sum(r["regular_hours"] for r in rows), 2),
        "overtime_hours": round(sum(r["overtime_hours"] for r in rows), 2),
        "total_hours": round(sum(r["total_hours"] for r in rows), 2),
        "amount": round(sum(r["amount"] for r in rows), 2),
        "expense_total": round(float(inv.get("expense_total") or 0), 2),
        "total": round(float(inv.get("total")
                             if inv.get("total") is not None
                             else sum(r["amount"] for r in rows)), 2),
    }
    return {"rows": rows, "grand": grand,
            "combined": len(rows) > 1}


PHOENIX = ZoneInfo("America/Phoenix")


def load_db():
    if not os.path.exists(DB_PATH):
        db = {c: [] for c in COLLECTIONS}
        db["settings"] = {"ot_threshold": DEFAULT_OT_THRESHOLD,
                          "ot_multiplier": DEFAULT_OT_MULTIPLIER}
        with open(DB_PATH, "w") as f:
            json.dump(db, f, ensure_ascii=False, indent=2)
        return db
    with open(DB_PATH) as f:
        db = json.load(f)
    for c in COLLECTIONS:
        db.setdefault(c, [] if c != "settings" else {})
    return db


def save_db():
    with open(DB_PATH, "w") as f:
        json.dump(DB, f, ensure_ascii=False, indent=2)


DB = load_db()


# ---------------------------------------------------------------- helpers
def find_company(slug):
    slug = (slug or "").strip().lower()
    for c in DB.get("companies", []):
        if (c.get("slug") or "").lower() == slug:
            return c
    return None


def _payroll_company_value(raw):
    """Validate a Payroll Company picker value: an existing company
    NAME (the routing setting stored on a rate row), or None for
    default routing. Anything else is refused (stored as None), so
    a typed/garbage value can never route hours to a company that
    does not exist."""
    name = (raw or "").strip()
    if not name:
        return None
    for c in DB.get("companies", []):
        if (c.get("name") or "") == name:
            return name
    return None


def _settings():
    s = DB.get("settings") or {}
    return {
        "ot_threshold": float(s.get("ot_threshold", DEFAULT_OT_THRESHOLD)),
        "ot_multiplier": float(s.get("ot_multiplier", DEFAULT_OT_MULTIPLIER)),
    }


def _parse_date(value, default):
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return default


def _period_args():
    """(start, end) dates from ?from&to; default = current Mon-Sun week."""
    today = datetime.now(PHOENIX).date()
    monday = today - timedelta(days=today.weekday())
    start = _parse_date(request.args.get("from"), monday)
    end = _parse_date(request.args.get("to"), monday + timedelta(days=6))
    if start > end:
        start, end = end, start
    return start, end


def _period_supplied():
    """(start, end) only when ?from&to are both present and valid
    dates, else None. The invoice page must not invent a period: an
    invoice with no period would be numbered with today's date and,
    once downloaded, saved as a stray frozen snapshot."""
    try:
        start = date.fromisoformat(str(request.args.get("from"))[:10])
        end = date.fromisoformat(str(request.args.get("to"))[:10])
    except (ValueError, TypeError):
        return None
    if start > end:
        start, end = end, start
    return start, end


def _referred_hours(referred_company, referred_employee, start, end):
    """Payroll hours one referred employee worked in a period
    (alias-resolved, in their own company). Counted whether or
    not they have a rate -- commission is on hours worked."""
    total = 0.0
    for e in resolve_aliases(
            [x for x in DB.get("entries", [])
             if x.get("company") == referred_company],
            DB.get("aliases", []), referred_company):
        if ((e.get("employee") or "") == referred_employee
                and start.isoformat() <= (e.get("date") or "")
                <= end.isoformat()):
            try:
                total += float(e.get("payroll_hours") or 0)
            except (TypeError, ValueError):
                pass
    return round(total, 2)


def _commission_detail(company_name, employee, start, end):
    """Referral commission links for one recipient in one company,
    with the period hours/amount each link earns: referred
    employee's worked hours x the link rate (default $1/hr)."""
    out = []
    for c in DB.get("commissions", []):
        if (c.get("company") != company_name
                or (c.get("employee") or "") != employee):
            continue
        try:
            rate = float(c.get("rate"))
        except (TypeError, ValueError):
            rate = 1.0
        hours = _referred_hours(c.get("referred_company") or "",
                                c.get("referred_employee") or "",
                                start, end)
        out.append({
            "id": c.get("id"),
            "referred_employee": c.get("referred_employee") or "",
            "referred_company": c.get("referred_company") or "",
            "rate": rate, "hours": hours,
            "amount": round(hours * rate, 2)})
    out.sort(key=lambda d: d["referred_employee"].lower())
    return out


def _attach_commissions(co, result, start, end):
    """Add referral commission into each recipient row's Gross
    Pay (and the period total). Billing and hours never change.
    A recipient with no worked hours in the period still gets a
    row when commission is owed. A no-rate recipient keeps blank
    pay (commission shown in the panel/stub, not added to a
    blank Gross)."""
    recipients = {}
    for c in DB.get("commissions", []):
        if c.get("company") == co["name"] and c.get("employee"):
            recipients.setdefault(c["employee"], None)
    if not recipients:
        for r in result["rows"]:
            r.setdefault("commissions", [])
            r.setdefault("commission_total", 0.0)
        return result
    by_name = {r["employee"]: r for r in result["rows"]}
    for employee in recipients:
        detail = _commission_detail(co["name"], employee, start, end)
        total = round(sum(d["amount"] for d in detail), 2)
        row = by_name.get(employee)
        if row is None:
            if total <= 0:
                continue
            days = result.get("days") or []
            row = {
                "employee": employee, "reg_hours": 0.0,
                "ot_hours": 0.0, "total_hours": 0.0,
                "staffing": None, "billing": None,
                "billing_night": None, "staffing_label": "",
                "billing_label": "",
                "rate_segments": [{
                    "effective_from": "", "staffing": None,
                    "billing": None, "billing_night": None,
                    "position": "", "shift": "",
                    "reg_day_hours": 0.0, "reg_night_hours": 0.0,
                    "ot_day_hours": 0.0, "ot_night_hours": 0.0,
                    "reg_hours": 0.0, "ot_hours": 0.0,
                    "gross_pay": None, "billing_gross": None}],
                "reg_day_hours": 0.0, "reg_night_hours": 0.0,
                "ot_day_hours": 0.0, "ot_night_hours": 0.0,
                "days_detail": {}, "shift": "", "position": "",
                "group": employee_group(employee, co["name"]),
                "group_role": group_role_rank(employee),
                "gross_pay": 0.0, "billing_gross": None,
                "no_rate": False, "commission_only": True,
                "days": {d: 0.0 for d in days},
                "days_ot": {d: 0.0 for d in days}}
            result["rows"].append(row)
            by_name[employee] = row
        row["commissions"] = detail
        row["commission_total"] = total
        if row.get("gross_pay") is not None and total:
            row["gross_pay"] = round(row["gross_pay"] + total, 2)
            result["totals"]["total_gross_pay"] = round(
                (result["totals"].get("total_gross_pay") or 0)
                + total, 2)
    for r in result["rows"]:
        r.setdefault("commissions", [])
        r.setdefault("commission_total", 0.0)
    sort_payroll_rows(result["rows"], co["name"])
    return result


def _payroll_for(company, start, end):
    s = _settings()
    result = compute_payroll(DB.get("entries", []), DB.get("rates", []),
                             company["name"], start, end,
                             ot_threshold=s["ot_threshold"],
                             ot_multiplier=s["ot_multiplier"],
                             aliases=DB.get("aliases", []))
    return _attach_commissions(company, result, start, end)


def _unpaid_summary(result, paid_dates):
    """Unpaid hours and Gross Pay per employee and in total.

    The payroll page shows what is still owed: the period totals
    minus the days marked paid. Per-day hours and gross use the same
    reg/OT split as compute_payroll (OT on the later days of the
    week), so the parts add up exactly to the period totals.
    Returns a dict:
      gross:      employee -> unpaid Gross Pay (float) or None when
                  the employee has no rate row (pay stays blank).
      gross_total: total unpaid Gross Pay.
      reg / ot / hours: employee -> unpaid regular / OT / total hours.
      total_reg / total_ot / total_hours: totals over employees.
    """
    ot_mult = _settings()["ot_multiplier"]
    gross = {}
    reg = {}
    ot = {}
    hours = {}
    gross_total = 0.0
    total_reg = 0.0
    total_ot = 0.0
    for r in result["rows"]:
        emp = r["employee"]
        paid_reg = 0.0
        paid_ot = 0.0
        for d in paid_dates.get(emp, {}):
            h = r["days"].get(d, 0.0) or 0.0
            o = r["days_ot"].get(d, 0.0) or 0.0
            paid_reg += h - o
            paid_ot += o
        ureg = round(r["reg_hours"] - paid_reg, 2)
        uot = round(r["ot_hours"] - paid_ot, 2)
        reg[emp] = ureg
        ot[emp] = uot
        hours[emp] = round(ureg + uot, 2)
        total_reg += ureg
        total_ot += uot
        if r["gross_pay"] is None:
            gross[emp] = None
            continue
        detail = r.get("days_detail") or {}
        if detail and all(detail.get(d, {}).get("gross_pay") is not None
                          for d in r["days"] if r["days"].get(d)):
            # A 0h day before the rate took effect has gross_pay
            # None in detail; it adds no money (2026-12-24 500 on
            # PrismXE Nov 1-Dec 15: int + None in this sum).
            ug = round(sum((detail[d].get("gross_pay") or 0)
                           for d in r["days"]
                           if d not in paid_dates.get(emp, {})
                           and d in detail), 2)
        elif r["staffing"] is None:
            gross[emp] = None
            continue
        else:
            ug = round(ureg * r["staffing"]
                       + uot * r["staffing"] * ot_mult, 2)
        # Referral commission sits inside Gross Pay; the unpaid
        # part shrinks with the paid share of worked days, so
        # marking every day Paid leaves Remaining $0. A
        # commission-only row (no worked days) stays fully owed.
        commission = r.get("commission_total") or 0.0
        if commission:
            worked = [d for d, h in (r.get("days") or {}).items()
                      if (h or 0) > 0]
            if worked:
                paid_worked = len(
                    [d for d in worked
                     if d in paid_dates.get(emp, {})])
                frac = 1.0 - paid_worked / len(worked)
            else:
                frac = 1.0
            ug = round(ug + commission * frac, 2)
        gross[emp] = ug
        gross_total += ug
    return {
        "gross": gross, "gross_total": round(gross_total, 2),
        "reg": reg, "ot": ot, "hours": hours,
        "total_reg": round(total_reg, 2),
        "total_ot": round(total_ot, 2),
        "total_hours": round(total_reg + total_ot, 2),
    }


def _paid_remaining(total_gross, unpaid_days_gross, prepaid):
    """(Paid, Remaining, excess_prepaid) for one row.

    Paid = paid-marked days' Gross + prepaid, capped at period
    Gross (user 2026-12-22: pressing Paid pays the Remaining
    amount, so prepaid must not double-count past Gross).
    Remaining = Gross - Paid, never negative. Prepaid beyond
    the unpaid-days Gross is excess, flagged in Issues."""
    paid_days = total_gross - unpaid_days_gross
    paid = min(total_gross, paid_days + prepaid)
    excess = max(0.0, prepaid - unpaid_days_gross)
    return round(paid, 2), round(total_gross - paid, 2), round(excess, 2)


def _paid_unpaid_summary(rows):
    """Paid vs unpaid employee split for the company page summary
    line. One count per row (a person in two combined companies
    counts once per company row, matching the table).

    Paid employee = every worked day in the period is marked paid.
    Unpaid employee = at least one worked day is still unpaid;
    partially paid (some days paid, some not) counts as unpaid and
    is also reported separately. Rows with no worked days are
    neither. Money combines Paid + Prepaid (user 2026-12-22):
    paid_gross = Gross Pay of the paid-marked days + prepaid
    advances, capped per row at period Gross Pay (no double
    count); unpaid_gross = Remaining = Gross - Paid (>= 0).
    paid_days_gross keeps the paid-marked-days part on its own
    (Undo All confirm). The two combined figures add up to the
    period Gross Pay. No-rate rows count as employees but add
    no money (pay stays blank, as elsewhere).
    """
    paid_employees = 0
    unpaid_employees = 0
    partial_employees = 0
    paid_gross = 0.0
    unpaid_gross = 0.0
    paid_days_gross = 0.0
    prepaid_total = 0.0
    total_paid_days = 0
    total_worked_days = 0
    for r in rows:
        info = r.get("paid_info") or {}
        paid_days = info.get("paid") or 0
        worked_days = info.get("worked") or 0
        total_paid_days += paid_days
        total_worked_days += worked_days
        if worked_days > 0:
            if paid_days >= worked_days:
                paid_employees += 1
            else:
                unpaid_employees += 1
                if paid_days > 0:
                    partial_employees += 1
        total_gross = r.get("gross_pay")
        owed = r.get("u_gross")
        if total_gross is not None and owed is not None:
            prepaid = r.get("advance_total") or 0.0
            paid_days_gross += total_gross - owed
            prepaid_total += prepaid
            _paid, _rem, _excess = _paid_remaining(
                total_gross, owed, prepaid)
            paid_gross += _paid
            unpaid_gross += _rem
    return {
        "paid_employees": paid_employees,
        "unpaid_employees": unpaid_employees,
        "partial_employees": partial_employees,
        "paid_gross": round(paid_gross, 2),
        "unpaid_gross": round(unpaid_gross, 2),
        "paid_days_gross": round(paid_days_gross, 2),
        "prepaid_total": round(prepaid_total, 2),
        "total_gross": round(paid_gross + unpaid_gross, 2),
        "paid_days": total_paid_days,
        "worked_days": total_worked_days,
        "unpaid_days": total_worked_days - total_paid_days,
    }


def _profit_rows(company_name, employee, start, end):
    """Per-day exact profit for one worker in one company and period
    — the payroll side of the Payroll-Link.

    One row per date with hours in the period: {date, site, hours,
    pay, billing, profit, no_rate}. Pay/billing come from
    compute_payroll's own per-day reg/OT split (OT on the later days
    of the week at 1.5x), so the parts add up exactly to the
    period's gross pay / billing gross — rates are never re-derived
    here. Profit is billing minus pay. A worker with no usable rate
    row shows hours with blank money (never $0), like the rest of
    payroll. The site is the day's Payroll-Link when one is entered
    on that day's entry, otherwise the jobsite recorded for the
    entry, so a worker on site A one day and site B the next shows
    each day under its own site — never a fixed employee-to-site
    assignment. Totals: {hours, pay, billing, profit} (money None
    when the worker has no rate in this company).
    """
    ot_mult = _settings()["ot_multiplier"]
    name = (employee or "").strip()
    names = {name}
    for a in DB.get("aliases", []):
        if (a.get("company") or "").strip() != company_name:
            continue
        if (a.get("canonical") or "").strip() == name:
            names.add((a.get("alias") or "").strip())
        if (a.get("alias") or "").strip() == name:
            names.add((a.get("canonical") or "").strip())
    names.discard("")
    # Site per day, from this worker's entries (aliases included).
    site_by_date = {}
    for e in DB.get("entries", []):
        if (e.get("company") or "").strip() != company_name:
            continue
        if (e.get("employee") or "").strip() not in names:
            continue
        d = (e.get("date") or "")[:10]
        if not (start.isoformat() <= d <= end.isoformat()):
            continue
        if d in site_by_date:
            continue
        site = (e.get("payroll_link") or "").strip()
        if not site:
            site = (e.get("site") or "").strip()
        if not site:
            job = find_jobsite(e.get("jobsite_id") or "")
            site = (job.get("code") or "").strip() if job else ""
        if site:
            site_by_date[d] = site
    company = next((c for c in DB.get("companies", [])
                    if (c.get("name") or "") == company_name), None)
    if company is None:
        return [], {"hours": 0.0, "pay": None, "billing": None,
                    "profit": None}
    result = _payroll_for(company, start, end)
    row = next((r for r in result["rows"]
                if r["employee"] == name), None)
    if row is None:
        return [], {"hours": 0.0, "pay": None, "billing": None,
                    "profit": None}
    no_rate = bool(row.get("no_rate")) or row.get("staffing") is None \
        or row.get("billing") is None
    staffing = row.get("staffing")
    billing = row.get("billing")
    rows = []
    tot_hours = 0.0
    tot_pay = 0.0
    tot_bill = 0.0
    for day in result["days"]:
        h = row["days"].get(day, 0.0) or 0.0
        if not h:
            continue
        o = row["days_ot"].get(day, 0.0) or 0.0
        reg = round(h - o, 2)
        tot_hours += h
        if no_rate:
            rows.append({"date": day, "site": site_by_date.get(day, ""),
                         "hours": round(h, 2), "pay": None,
                         "billing": None, "profit": None,
                         "no_rate": True})
            continue
        detail = (row.get("days_detail") or {}).get(day) or {}
        pay = detail.get("gross_pay")
        if pay is None:
            pay = reg * staffing + o * staffing * ot_mult
        if detail.get("billing") is not None:
            bill = detail["billing"]
        else:
            bill = reg * billing + o * billing * ot_mult
        tot_pay += pay
        tot_bill += bill
        rows.append({"date": day, "site": site_by_date.get(day, ""),
                     "hours": round(h, 2), "pay": pay, "billing": bill,
                     "profit": bill - pay, "no_rate": False})
    rows.sort(key=lambda r: r["date"])
    if no_rate:
        totals = {"hours": round(tot_hours, 2), "pay": None,
                  "billing": None, "profit": None}
    else:
        totals = {"hours": round(tot_hours, 2),
                  "pay": round(tot_pay, 2), "billing": round(tot_bill, 2),
                  "profit": round(tot_bill - tot_pay, 2)}
    return rows, totals


def _payroll_link_options(company_name):
    """Picker values for the Days-list Payroll-Link input: Job Names
    synced from the Construction Project Tracker (DB["job_names"],
    via POST /payroll/api/job-names), distinct Job Names already
    stored on entries in this company, plus this company's payroll
    jobsite codes. Free text still works — a brand new Job Name can
    be typed in directly."""
    seen = {}
    for v in DB.get("job_names", []):
        v = (v or "").strip()
        if v and v.lower() not in seen:
            seen[v.lower()] = v
    for e in DB.get("entries", []):
        if (e.get("company") or "").strip() != company_name:
            continue
        v = (e.get("payroll_link") or "").strip()
        if v and v.lower() not in seen:
            seen[v.lower()] = v
    for j in DB.get("jobsites", []):
        if (j.get("company") or "").strip() != company_name:
            continue
        v = (j.get("code") or "").strip()
        if v and v.lower() not in seen:
            seen[v.lower()] = v
    return [seen[k] for k in sorted(seen)]


def _variances_for(company, result):
    return variance_report(result["rows"], DB.get("variances", []),
                           company["name"],
                           ot_multiplier=_settings()["ot_multiplier"])


def find_jobsite(job_id):
    job_id = (job_id or "").strip()
    for j in DB.get("jobsites", []):
        if (j.get("id") or "") == job_id:
            return j
    return None


def _jobsite_children(job):
    """Sub-jobsites (locations) directly under this jobsite, by code."""
    return sorted((j for j in DB.get("jobsites", [])
                   if (j.get("parent_id") or "") == job["id"]),
                  key=lambda x: (x.get("code") or "").lower())


def _jobsite_parent(job):
    """The parent jobsite of a sub-jobsite, or None for top-level."""
    pid = (job.get("parent_id") or "").strip()
    return find_jobsite(pid) if pid else None


def _jobsite_depth(job):
    """How deep a jobsite sits: 0 = top-level (a Jobsite ID like
    LGES), 1 = a company split under it (LGES → Hanseong), 2 = a
    Sub Site under a company (LGES → Hanseong → Building A). Three
    levels total — a Sub Site (depth 2) cannot have children."""
    depth, cur = 0, job
    seen = set()
    while True:
        parent = _jobsite_parent(cur)
        if parent is None or parent["id"] in seen:
            return depth
        seen.add(parent["id"])
        depth += 1
        cur = parent


def _jobsite_descendants(job):
    """Every jobsite under this one, at any depth (company splits
    and their Sub Sites), sorted by code."""
    out, stack = [], list(_jobsite_children(job))
    while stack:
        cur = stack.pop(0)
        out.append(cur)
        stack.extend(_jobsite_children(cur))
    return sorted(out, key=lambda x: (x.get("code") or "").lower())


def _jobsite_eligible_parents(exclude=None):
    """Jobsites a new (or moved) jobsite may sit under: top-level
    Jobsite IDs (depth 0) and company splits (depth 1). A Sub Site
    (depth 2) can never be a parent. `exclude` is a jobsite (and its
    descendants) that must not appear — a jobsite cannot sit under
    itself or under one of its own children."""
    banned = set()
    if exclude is not None:
        banned.add(exclude["id"])
        banned |= {d["id"] for d in _jobsite_descendants(exclude)}
    return sorted((j for j in DB.get("jobsites", [])
                   if _jobsite_depth(j) < 2 and j.get("id") not in banned),
                  key=lambda x: (_jobsite_depth(x),
                                 (x.get("code") or "").lower()))


def _resolve_jobsite_pick(job, sub, sub2=None):
    """Resolve a jobsite + company + sub-site pick from the entry
    forms into the single jobsite id the entry is tagged with. The
    entry is tagged to the deepest pick that actually belongs to
    the chain above it: the Sub Site when it sits under the picked
    company, the company when it sits under the picked jobsite,
    otherwise the jobsite itself. Returns the job dict to tag to,
    or None when nothing was picked.
    """
    if job is None:
        return None
    if (sub2 is not None and sub is not None
            and (sub2.get("parent_id") or "") == sub["id"]
            and (sub.get("parent_id") or "") == job["id"]):
        return sub2
    if sub is not None and (sub.get("parent_id") or "") == job["id"]:
        return sub
    return job


def _jobsite_summary(job):
    """P&L for one jobsite: labor revenue + labor cost from the tagged
    time entries (weekly OT allocated to the days that push the week
    over 40), other purchase costs from jobsite_costs, and the
    resulting profit + margin. Returns a dict with the pnl, the
    other-cost rows, and the totals.

    A parent jobsite rolls up its own direct entries and costs plus
    every jobsite under it at any depth (company splits and their
    Sub Sites), so the parent total stays intact while the split by
    company and Sub Site is visible in `children`. A company split
    rolls up its own entries plus its Sub Sites; a Sub Site's own
    summary covers only its own entries/costs."""
    s = _settings()
    children = _jobsite_children(job)
    ids = {job["id"]} | {d["id"] for d in _jobsite_descendants(job)}
    pnl = compute_jobsite_pnl(
        DB.get("entries", []), DB.get("rates", []), job["id"],
        ot_threshold=s["ot_threshold"], ot_multiplier=s["ot_multiplier"],
        aliases=DB.get("aliases", []), jobsite_ids=ids)
    costs = sorted((c for c in DB.get("jobsite_costs", [])
                    if (c.get("jobsite_id") or "") in ids),
                   key=lambda c: (c.get("date") or "", c.get("id") or ""))
    other_total = round(sum(float(c.get("amount") or 0) for c in costs), 2)
    profit = round(pnl["revenue"] - pnl["labor_cost"] - other_total, 2)
    revenue = pnl["revenue"]
    margin = round(profit / revenue * 100, 1) if revenue else None
    return {"pnl": pnl, "costs": costs, "other_total": other_total,
            "profit": profit, "margin": margin,
            "children": [{"job": c, "summary": _jobsite_summary(c)}
                         for c in children],
            "parent": _jobsite_parent(job)}


def _alias_map(company):
    """{raw name: canonical name} for this company."""
    return {(a.get("alias") or "").strip(): (a.get("canonical") or "").strip()
            for a in DB.get("aliases", [])
            if (a.get("company") or "").strip() == company["name"]}


def _money(value):
    # Negative amounts (discounts / deductions) read as -$2,500.00.
    if value < 0:
        return f"-${abs(value):,.2f}"
    return f"${value:,.2f}"


def _fmt_period(start, end):
    """Readable pay-period label, e.g. "Oct 14 – Nov 15, 2026".

    Same month: "Oct 14 – 15, 2026". Same year, different months:
    "Oct 14 – Nov 15, 2026". Spanning years: "Dec 28, 2026 – Jan 3,
    2027". start/end are datetime.date.
    """
    if start.year == end.year:
        if start.month == end.month:
            return (f"{start.strftime('%b')} {start.day} – {end.day}, "
                    f"{start.year}")
        return (f"{start.strftime('%b %d')} – {end.strftime('%b %d')}, "
                f"{start.year}")
    return (f"{start.strftime('%b %d, %Y')} – "
            f"{end.strftime('%b %d, %Y')}")


def _fmt_hours(value):
    if value is None:
        return "—"
    return f"{value:.2f}".rstrip("0").rstrip(".")


# ------------------------------------------------------- per-employee calendar
# Part 1 (2026-11-13): the CM payroll calendar retired into /payroll/.
# The calendar below reads ONLY data_payroll.json entries, so it can
# never diverge from the payroll company page again. Clock times in
# entries are display strings ("7:02 AM"); these helpers parse and
# format them without touching the stored values.
def _parse_time12(value):
    """'7:02 AM' / '07:02' / '7:02' -> minutes after midnight, else None."""
    s = (value or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})\s*([AaPp][Mm])?$", s)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "").upper()
    if ap == "PM" and h != 12:
        h += 12
    if ap == "AM" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None
    return h * 60 + mi


def _fmt_time12(minutes):
    """Minutes after midnight -> '6:51 PM'."""
    minutes = int(minutes) % (24 * 60)
    h, mi = divmod(minutes, 60)
    ap = "AM" if h < 12 else "PM"
    return f"{h % 12 or 12}:{mi:02d} {ap}"


def _to24(value):
    """A display clock time -> 'HH:MM' (24h) for <input type=time>."""
    mins = _parse_time12(value)
    return f"{mins // 60:02d}:{mins % 60:02d}" if mins is not None else ""


def _span_hours(in_m, out_m):
    """Payroll hours for a clock-in/out pair (minutes after midnight).

    Same rule as the CM timecards this replaces: 1h meal break
    auto-deducted for shifts >= 5h (an out time at/before the in time
    spans midnight). This is what makes a corrected 7:02 AM–6:51 PM
    day 10.82h, matching the pending CM correction exactly."""
    span = out_m - in_m
    if span <= 0:
        span += 24 * 60
    h = span / 60.0
    if h >= 5:
        h -= 1.0
    return round(max(h, 0.0), 2)


def _t12(hhmm):
    """'HH:MM' (24h) -> '7:00 AM'; '' -> '—'."""
    if not hhmm:
        return "—"
    try:
        return datetime.strptime(hhmm, "%H:%M").strftime("%-I:%M %p")
    except ValueError:
        return hhmm


def _payroll_calendar_data(company_name, employee, start_iso, end_iso):
    """One worker's calendar data for a date range, from payroll
    entries only. Mirrors what the retired CM calendar showed:
    per-day hours, first clock-in – last clock-out, open shifts."""
    cal_days = {}
    bounds = {}
    open_days = set()
    for e in DB.get("entries", []):
        if e.get("company") != company_name:
            continue
        if (e.get("employee") or "") != employee:
            continue
        d = e.get("date") or ""
        if not (start_iso <= d <= end_iso):
            continue
        cal_days[d] = cal_days.get(d, 0.0) + float(e.get("payroll_hours") or 0)
        ci = _parse_time12(e.get("clock_in") or "")
        co = _parse_time12(e.get("clock_out") or "")
        b = bounds.setdefault(d, [None, None])
        if ci is not None:
            b[0] = ci if b[0] is None else min(b[0], ci)
        if co is not None:
            b[1] = co if b[1] is None else max(b[1], co)
        if ci is not None and co is None:
            open_days.add(d)
    day_io = {d: f"{_fmt_time12(b[0])} – {_fmt_time12(b[1])}"
              for d, b in bounds.items()
              if b[0] is not None and b[1] is not None}
    open_in = {d: _fmt_time12(bounds[d][0]) for d in open_days
               if bounds.get(d, [None, None])[0] is not None}
    in24 = {d: f"{b[0] // 60:02d}:{b[0] % 60:02d}"
            for d, b in bounds.items() if b[0] is not None}
    out24 = {d: f"{b[1] // 60:02d}:{b[1] % 60:02d}"
             for d, b in bounds.items() if b[1] is not None}
    cal = {d: _fmt_hours(h) for d, h in cal_days.items()}
    total_hours = _fmt_hours(sum(cal_days.values()))
    days_worked = len([d for d in set(list(cal_days) + list(open_days))
                       if cal_days.get(d, 0) > 0 or d in open_days])
    return {"cal": cal, "day_io": day_io, "open_in": open_in,
            "open_days": open_days, "total_hours": total_hours,
            "days_worked": days_worked, "in24": in24, "out24": out24}


def _payroll_review_days(company_name, employee, start_iso, end_iso):
    """Per-day rows for the worker review page (from payroll entries)."""
    data = _payroll_calendar_data(company_name, employee, start_iso, end_iso)
    days = []
    for iso in sorted(set(list(data["cal"]) + list(data["open_days"]))):
        days.append({"date": iso,
                     "md": f"{int(iso[5:7])}/{int(iso[8:10])}",
                     "io": data["day_io"].get(iso, ""),
                     "hours": data["cal"].get(iso, ""),
                     "in24": data["in24"].get(iso, ""),
                     "out24": data["out24"].get(iso, ""),
                     "open": iso in data["open_days"]})
    return days, data


def _payroll_email_body(name, start, end, data):
    """Plain-text payroll summary for one worker + range."""
    def _md(iso):
        d = date.fromisoformat(iso)
        return f"{d.month}/{d.day}"

    period = (f"{start.strftime('%b')} {start.day}, {start.year} – "
              f"{end.strftime('%b')} {end.day}, {end.year}")
    lines = [f"Hi {name},", "",
             f"Here is your payroll summary for {period}:", ""]
    for iso in sorted(set(list(data["cal"]) + list(data["open_days"]))):
        if data["cal"].get(iso):
            if data["day_io"].get(iso):
                line = f"{_md(iso)}: {data['day_io'][iso]}, {data['cal'][iso]}h"
            else:
                line = f"{_md(iso)}: {data['cal'][iso]}h"
            if iso in data["open_days"]:
                if data["open_in"].get(iso):
                    line += f" (On shift since {data['open_in'][iso]})"
                else:
                    line += " (On shift)"
        else:
            line = f"{_md(iso)}: {data['open_in'].get(iso, '')} – On shift"
        lines.append(line)
    lines += ["", f"Total hours: {data['total_hours']}h",
              f"Days worked: {data['days_worked']}"]
    return "\n".join(lines)


def _payroll_calendar_html(start, end, data):
    """Calendar-grid HTML table mirroring the screen (for the email)."""
    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    first_monday = start - timedelta(days=start.weekday())
    last_sunday = end + timedelta(days=6 - end.weekday())
    parts = ['<table cellpadding="6" cellspacing="0" '
             'style="border-collapse:collapse;font-family:sans-serif">']
    parts.append("<tr>" + "".join(
        f'<th style="border:1px solid #ccc;padding:6px;background:#eee">{d}</th>'
        for d in day_names) + "</tr>")
    cur = first_monday
    while cur <= last_sunday:
        cells = []
        for i in range(7):
            d = cur + timedelta(days=i)
            iso = d.isoformat()
            if not (start.isoformat() <= iso <= end.isoformat()):
                cells.append('<td style="border:1px solid #ccc;padding:6px"></td>')
                continue
            inner = f"<b>{d.month}/{d.day}</b>"
            if data["day_io"].get(iso):
                inner += f'<br>{data["day_io"][iso]}'
            elif data["open_in"].get(iso):
                inner += f'<br>{data["open_in"][iso]} – On shift'
            if data["cal"].get(iso):
                inner += f'<br><b>{data["cal"][iso]}h</b>'
            if iso in data["open_days"] and data["cal"].get(iso):
                inner += "<br>On shift"
                if data["open_in"].get(iso):
                    inner += f' · {data["open_in"][iso]}'
            cells.append('<td style="border:1px solid #ccc;padding:6px;'
                         f'vertical-align:top">{inner}</td>')
        parts.append("<tr>" + "".join(cells) + "</tr>")
        cur += timedelta(days=7)
    parts.append("</table>")
    parts.append(f'<p>Total hours: {data["total_hours"]}h<br>'
                 f'Days worked: {data["days_worked"]}</p>')
    return "".join(parts)


def _period_expenses(company, start, end):
    out = []
    for ex in DB.get("expenses", []):
        if ex.get("company") != company["name"]:
            continue
        if ex.get("from") == start.isoformat() and ex.get("to") == end.isoformat():
            out.append(ex)
    return out


def _entry_key(e):
    """Identity of an entry for exact-duplicate detection on re-import.
    Raw values are kept verbatim — including a clock-out date that
    disagrees with the entry date (e.g. Jose's 10/27 row) — so the key
    uses them exactly as stored."""
    return (
        (e.get("company") or "").strip(),
        (e.get("employee") or "").strip(),
        (e.get("date") or "").strip(),
        float(e.get("payroll_hours") or 0),
        (e.get("clock_in") or "").strip(),
        (e.get("clock_out") or "").strip(),
        (e.get("clock_out_date") or "").strip(),
        e.get("gross_hours"),
        (e.get("site") or "").strip(),
        (e.get("notes") or "").strip(),
    )


_DATE_FORMATS = ("%Y-%m-%d", "%d-%b-%y", "%d-%b-%Y", "%m/%d/%Y",
                 "%m/%d/%y", "%Y/%m/%d", "%d %b %Y")


def _parse_entry_date(value):
    value = (value or "").strip()
    if not value:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def _clock_minutes(value):
    """Minutes after midnight for a clock time in any form the entry
    forms accept: '9', '18', '9:00', '18:30', '7:00 AM', '3:30 PM',
    or an ISO datetime. None when unparseable."""
    s = (value or "").strip()
    if not s:
        return None
    if "T" in s:
        s = s.split("T", 1)[1]
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?\s*([AaPp][Mm])?$",
                 s)
    if not m:
        return None
    h = int(m.group(1))
    mi = int(m.group(2) or 0)
    ap = (m.group(4) or "").upper()
    if ap == "PM" and h != 12:
        h += 12
    if ap == "AM" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None
    return h * 60 + mi


_BARE_HOUR_RE = re.compile(r"^(\d{1,2})\s*([AaPp][Mm])?$")


def _norm_clock(value):
    """Store/display clock times as H:MM. A bare hour ("7", "19",
    "7 PM") gains ":00" ("7:00", "19:00", "7:00 PM"); every other
    value ("7:02", "6:30 AM", ISO, blank, unparseable) is returned
    unchanged. Hours math already reads bare hours, so this is a
    format-only change (open work 8a, 2026-12-10)."""
    s = (value or "").strip()
    m = _BARE_HOUR_RE.match(s)
    if not m or int(m.group(1)) > 23:
        return value if value is not None else ""
    ap = (m.group(2) or "").upper()
    return "%d:00%s" % (int(m.group(1)), (" " + ap) if ap else "")


@bp.app_template_filter("hmm")
def _hmm_filter(value):
    """Jinja: {{ e.clock_in|hmm }} shows a legacy bare hour as H:MM."""
    return _norm_clock(value)


def _hours_only_clock_out(clock_in, hours, day):
    """Clock-out for an hours-only edit: clock-in + hours. Returns
    (clock_out "H:MM", clock_out_date or None), or (None, None) when
    the clock-in is blank/unparseable. Overnight spans (clock-out at
    or before clock-in) record the next day, the same convention the
    entry forms use."""
    _in_m = _clock_minutes(clock_in)
    if _in_m is None or hours is None:
        return None, None
    try:
        total = _in_m + int(round(float(hours) * 60))
    except (TypeError, ValueError):
        return None, None
    out_m = total % (24 * 60)
    out_date = None
    if total >= 24 * 60 or out_m <= _in_m:
        try:
            out_date = (date.fromisoformat(day)
                        + timedelta(days=total // (24 * 60) or 1)
                        ).isoformat()
        except ValueError:
            out_date = None
    return "%d:%02d" % (out_m // 60, out_m % 60), out_date


def _effective_out_date(day, clock_in, clock_out, stored):
    """Clock-out date to SHOW for an entry: the stored date when
    set, else the next day for an overnight span (out at/before
    in), else the clock-in date itself. Blank when there is no
    clock-out time at all."""
    if not (clock_out or "").strip():
        return ""
    stored = (stored or "").strip()
    if stored:
        return stored
    _in_m = _clock_minutes(clock_in)
    _out_m = _clock_minutes(clock_out)
    if _in_m is not None and _out_m is not None and _out_m <= _in_m:
        try:
            return (date.fromisoformat(day)
                    + timedelta(days=1)).isoformat()
        except (ValueError, TypeError):
            return day or ""
    return day or ""


def _span_hours(day, clock_in, clock_out, out_date, meal_break):
    """Hours for a clock-in date/time to clock-out date/time span,
    minus 1h for a meal break. None when either time is missing
    or unparseable, or the span is not positive."""
    _in_m = _clock_minutes(clock_in)
    _out_m = _clock_minutes(clock_out)
    if _in_m is None or _out_m is None:
        return None
    try:
        _days = (date.fromisoformat(out_date or day)
                 - date.fromisoformat(day)).days
    except (ValueError, TypeError):
        return None
    _mins = _days * 1440 + _out_m - _in_m
    if _mins <= 0:
        return None
    _h = _mins / 60.0 - (1.0 if meal_break else 0.0)
    return max(0.0, round(_h, 2))


WEIRD_DAY_HOURS = 14.0


def _weird_day_hours(entry):
    """Weird-hours flag for one entry: the larger of its payroll
    hours and its clock-in→clock-out span, when that exceeds 14h
    (missed clock-out / unsplit days), else None. Span counts even
    when payroll_hours is smaller (old capped rows), so the flag
    shows before any re-sync. User 2026-12-24: flag weird hours
    blinking instead of capping them at 12h."""
    try:
        hours = float(entry.get("payroll_hours") or 0)
    except (TypeError, ValueError):
        hours = 0.0
    span = _span_hours(entry.get("date") or "",
                       entry.get("clock_in") or "",
                       entry.get("clock_out") or "",
                       _effective_out_date(
                           entry.get("date") or "",
                           entry.get("clock_in") or "",
                           entry.get("clock_out") or "",
                           entry.get("clock_out_date")),
                       False)
    worst = max(hours, span or 0.0)
    return round(worst, 2) if worst > WEIRD_DAY_HOURS else None


def _prep_entry_edit(existing, day, clock_in, clock_out, hours,
                     submitted_out_date=None):
    """Prepare an edit of an existing entry's times/hours.

    Returns (clock_in, clock_out, clock_out_date, old) where old is
    a snapshot of the existing entry's times/hours (None when the
    entry is new). The clock-out date is re-derived from the times
    only when the times changed; when nothing changed the stored
    value is kept, never silently "fixed".

    submitted_out_date is the Clock-Out Date field from the Days
    list (None when the caller has no such field). An explicit
    date the user changed wins over the derived one, so a
    multi-day span can be recorded; a date left as shown does
    not block the times/hours rules below.

    Hours-only rule (user, 2026-11-25): when the clock times are
    unchanged but the hours changed, move clock-out to clock-in +
    hours so the entry stays consistent — and so the Patrol punches
    it corrects land on the same span.
    """
    clock_in = _norm_clock(clock_in)
    clock_out = _norm_clock(clock_out)
    old = None
    if existing is not None:
        old = {
            "clock_in": _norm_clock(existing.get("clock_in") or ""),
            "clock_out": _norm_clock(existing.get("clock_out") or ""),
            "clock_out_date": existing.get("clock_out_date"),
            "payroll_hours": float(existing.get("payroll_hours") or 0),
        }
    # Explicit Clock-Out Date from the Days list.
    _sub = None
    if submitted_out_date is not None:
        _sub = (submitted_out_date or "").strip()
        try:
            if _sub and date.fromisoformat(_sub) < date.fromisoformat(day):
                _sub = ""  # before clock-in: not a real out date
        except (ValueError, TypeError):
            _sub = ""
        if not clock_out:
            _sub = ""
    _old_eff = ""
    if old is not None:
        _old_eff = _effective_out_date(
            day, old["clock_in"], old["clock_out"],
            old["clock_out_date"])
    if _sub and _sub != _old_eff and clock_out:
        # The user picked this date: keep it (same-day is stored
        # as None, the existing convention).
        return clock_in, clock_out, (None if _sub == day else _sub), old
    if (_sub and _sub == _old_eff and _sub != day and old is not None
            and not (hours is not None
                     and float(hours) != old["payroll_hours"]
                     and clock_in == old["clock_in"]
                     and clock_out == old["clock_out"])):
        # Date left as shown (e.g. derived next day): persist it
        # explicitly. Skipped for an hours-only edit, which moves
        # clock-out (and its date) below.
        return clock_in, clock_out, _sub, old
    if old is None:
        # New entry: derive the clock-out date from the times.
        _in_m = _clock_minutes(clock_in)
        _out_m = _clock_minutes(clock_out)
        out_date = None
        if (_in_m is not None and _out_m is not None
                and _out_m <= _in_m):
            try:
                out_date = (date.fromisoformat(day)
                            + timedelta(days=1)).isoformat()
            except ValueError:
                out_date = None
        return clock_in, clock_out, out_date, old
    times_changed = ((clock_in or "") != old["clock_in"]
                     or (clock_out or "") != old["clock_out"])
    hours_changed = (hours is not None
                     and float(hours) != old["payroll_hours"])
    if times_changed:
        _in_m = _clock_minutes(clock_in)
        _out_m = _clock_minutes(clock_out)
        out_date = None
        if (_in_m is not None and _out_m is not None
                and _out_m <= _in_m):
            try:
                out_date = (date.fromisoformat(day)
                            + timedelta(days=1)).isoformat()
            except ValueError:
                out_date = None
        return clock_in, clock_out, out_date, old
    if hours_changed:
        moved_out, moved_date = _hours_only_clock_out(
            clock_in, hours, day)
        if moved_out is not None:
            return clock_in, moved_out, moved_date, old
    return clock_in, clock_out, old["clock_out_date"], old


def _patrol_store(source):
    """(db, save_fn) for a patrol source. Kept behind a function so
    tests can point it at fixture data instead of the live modules."""
    if (source or "").strip() == "patrol_coa":
        from patrol_bp import patrol_coa_db as db
        from patrol_bp import save_patrol_coa_db as save_fn
    else:
        from patrol_bp import DB as db
        from patrol_bp import save_patrol_db as save_fn
    return db, save_fn


def _apply_patrol_reverse_sync(entry):
    """Best-effort: rewrite the Patrol punches for a corrected
    payroll entry so the Patrol Board shows the same times. The
    payroll save already happened; a Patrol failure must never undo
    it. Returns True when punches were rewritten."""
    source = (entry.get("source") or "").strip()
    if source not in ("patrol", "patrol_coa"):
        return False
    try:
        patrol_db, save_fn = _patrol_store(source)
        changed, detail = reverse_sync_patrol_punches(patrol_db, entry)
        if changed:
            save_fn()
            print(f"payroll: reverse-synced Patrol punches for "
                  f"{entry.get('employee')} {entry.get('date')}: "
                  f"{detail}", flush=True)
        return changed
    except Exception as exc:  # noqa: BLE001 - payroll must not fail
        print(f"payroll: Patrol reverse-sync skipped for "
              f"{entry.get('employee')} {entry.get('date')}: {exc}",
              flush=True)
        return False


def _canon_name(name, company):
    """Canonical name for matching: resolve the company's alias
    (case-insensitively), then fold case — the same rule import_rows
    uses, so a Patrol name matches its payroll entry either way."""
    amap = {}
    for a in DB.get("aliases", []) or []:
        if ((a.get("company") or "").strip()
                == (company or "").strip()):
            amap[((a.get("alias") or "").strip()).casefold()] = \
                (a.get("canonical") or "").strip()
    n = (name or "").strip()
    return amap.get(n.casefold(), n).casefold()


def _apply_patrol_forward_sync(source, email, day_iso):
    """Best-effort mirror of the reverse-sync: a Patrol punch change
    (Records edit/add/delete, or the Payroll page inline edit) updates
    the matching /payroll/ entry immediately, so the two never drift
    apart. The entry is found by (source, date, canonical employee);
    its times/hours are re-derived from the punches with patrol_rows
    — the same 0.5h rounding the import uses, no daily cap — and its
    source_punches link is refreshed. No-op when the day has no
    closed pairs (open shift, or a 0.0h accidental-taps day — those
    never import) or no payroll entry exists yet (it imports at the
    next nightly sync with the corrected times). The payroll save
    already happened in the caller for the punch change; this never
    raises, and it never calls the reverse-sync back, so the two
    directions cannot ping-pong. Returns True when an entry changed.
    """
    source = (source or "").strip()
    if source not in ("patrol", "patrol_coa"):
        return False
    try:
        from datetime import date as _date
        from payroll_import_app import patrol_rows as _patrol_rows
        patrol_db, _save_fn = _patrol_store(source)
        day = _date.fromisoformat(day_iso)
        rows, _skipped = _patrol_rows(patrol_db, day, day)
        email_key = (email or "").strip().lower()
        row = next((r for r in rows
                    if (r.get("email") or "").strip().lower()
                    == email_key), None)
        if row is None:
            return False
        changed = False
        for entry in DB.get("entries", []) or []:
            if ((entry.get("source") or "").strip() != source
                    or (entry.get("date") or "").strip() != day_iso):
                continue
            company = (entry.get("company") or "").strip()
            if (_canon_name(entry.get("employee"), company)
                    != _canon_name(row.get("employee"), company)):
                continue
            entry["clock_in"] = _norm_clock(row.get("clock_in") or "")
            entry["clock_out"] = _norm_clock(row.get("clock_out") or "")
            entry["clock_out_date"] = row.get("clock_out_date")
            entry["payroll_hours"] = round(float(row.get("hours") or 0),
                                           2)
            _sp = {}
            if row.get("first_in_id"):
                _sp["first_in"] = row["first_in_id"]
            if row.get("last_out_id"):
                _sp["last_out"] = row["last_out_id"]
            if _sp:
                entry["source_punches"] = _sp
            changed = True
            print(f"payroll: forward-synced Patrol change for "
                  f"{entry.get('employee')} {day_iso}: "
                  f"{entry['clock_in']}-{entry['clock_out']} "
                  f"{entry['payroll_hours']}h", flush=True)
        if changed:
            save_db()
        return changed
    except Exception as exc:  # noqa: BLE001 - patrol must not fail
        print(f"payroll: Patrol forward-sync skipped for "
              f"{email} {day_iso}: {exc}", flush=True)
        return False


def _entry_from_values(co, employee, day, hours, clock_in, clock_out,
                       site, notes, jobsite_id="", meal_break=False):
    """Build a payroll entry dict from already-parsed values, the way
    the single Add form does (same fields, same defaults). Used by
    both the single add/update path and the bulk-add path so the two
    never drift apart. meal_break records whether a 1h meal break
    was deducted from the hours (the form's Meal checkbox). A night
    shift (clock-out at/before clock-in) is one row on the clock-in
    date, and clock_out_date records the next day so the overnight
    span is explicit in the data."""
    clock_in = _norm_clock(clock_in)
    clock_out = _norm_clock(clock_out)
    _in_m = _clock_minutes(clock_in)
    _out_m = _clock_minutes(clock_out)
    _out_date = None
    if _in_m is not None and _out_m is not None and _out_m <= _in_m:
        try:
            _out_date = (date.fromisoformat(day)
                         + timedelta(days=1)).isoformat()
        except ValueError:
            _out_date = None
    return {
        "company": co["name"], "employee": employee, "date": day,
        "payroll_hours": round(hours, 2),
        "clock_in": clock_in, "clock_out": clock_out,
        "clock_out_date": _out_date, "gross_hours": None,
        "site": site, "notes": notes,
        "jobsite_id": jobsite_id or None,
        "meal_break": bool(meal_break),
    }


def _insert_entries(co, candidates):
    """Insert many entries at once (Bulk Add / Monthly Add / Daily Add).
    candidates: (employee, day, hours, clock_in, clock_out, site,
    notes, meal_break) tuples, already parsed. Rows missing employee,
    day or hours are skipped; exact duplicates (same _entry_key the
    CSV import uses) are skipped too, so a double-submit adds
    nothing twice. Returns (added, skipped)."""
    existing = {_entry_key(e) for e in DB.get("entries", [])}
    added = skipped = 0
    for employee, day, hours, clock_in, clock_out, site, notes, meal_break in candidates:
        if not employee or not day or hours is None:
            skipped += 1
            continue
        entry = _entry_from_values(
            co, employee, day, hours, clock_in, clock_out, site, notes,
            meal_break=meal_break)
        if _entry_key(entry) in existing:
            skipped += 1
            continue
        entry["id"] = uuid.uuid4().hex[:12]
        existing.add(_entry_key(entry))
        DB["entries"].append(entry)
        added += 1
    return added, skipped


def _flash_bulk_result(added, skipped):
    if added and skipped:
        flash(f"Added {added} entries ({skipped} skipped).")
    elif added:
        flash(f"Added {added} entries.")
    elif skipped:
        flash(f"No entries added ({skipped} skipped).")
    else:
        flash("No entries to add.")


def _norm_header(name):
    return (name or "").strip().lower().replace(" ", "").replace("_", "").replace("-", "")


# ------------------------------------------------------------------- home
def _week_segments(start, end):
    """Split [start, end] at Mon-Sun week boundaries.
    Returns [(seg_start, seg_end, week_monday), ...]."""
    segs = []
    d = start
    while d <= end:
        monday = d - timedelta(days=d.weekday())
        seg_end = min(end, monday + timedelta(days=6))
        segs.append((d, seg_end, monday))
        d = seg_end + timedelta(days=1)
    return segs


def _company_period_stats(co, start, end):
    """Total hours + settled/unpaid badge for one company in a period.
    Settled = every worked employee-day in the period has a paid
    marker. Alias-aware so short-name entries match canonical names."""
    entries = resolve_aliases(
        [e for e in DB.get("entries", []) if e.get("company") == co["name"]],
        DB.get("aliases", []), co["name"])
    total = 0.0
    worked = set()
    for e in entries:
        d = e.get("date") or ""
        if start.isoformat() <= d <= end.isoformat():
            hrs = float(e.get("payroll_hours") or 0)
            total += hrs
            if hrs > 0:
                worked.add((e.get("employee") or "", d))
    paid = {(m.get("employee") or "", m.get("date"))
            for m in DB.get("paid_markers", [])
            if m.get("company") == co["name"]}
    unpaid_days = len(worked - paid)
    return {
        "total_hours": round(total, 2),
        "worked_days": len(worked),
        "unpaid_days": unpaid_days,
        "settled": bool(worked) and unpaid_days == 0,
    }


@bp.get("/")
def index():
    today = datetime.now(PHOENIX).date()
    monday = today - timedelta(days=today.weekday())
    start, end = _period_args()
    # Company status filter: Active (default) / Inactive / ALL.
    # Companies without an "active" flag count as active.
    status = (request.args.get("status") or "active").strip().lower()
    if status not in ("active", "inactive", "all"):
        status = "active"
    _all = _visible_companies(DB.get("companies", []))
    if status == "active":
        companies = [c for c in _all if c.get("active", True)]
    elif status == "inactive":
        companies = [c for c in _all if not c.get("active", True)]
    else:
        companies = list(_all)
    cards = []
    for c in companies:
        card = dict(c)
        card["stats"] = _company_period_stats(c, start, end)
        cards.append(card)
    segments = _week_segments(start, end)
    # Yellow banner when the period does not align to whole Mon-Sun
    # weeks (starts mid-week, ends mid-week, or spans a boundary
    # unevenly) so the OT split is visible before settling.
    aligned = (start.weekday() == 0 and end.weekday() == 6)
    _last_day = calendar.monthrange(today.year, today.month)[1]
    presets = {
        "this_week": (monday, monday + timedelta(days=6)),
        "last_week": (monday - timedelta(days=7), monday - timedelta(days=1)),
        "last_2_weeks": (monday - timedelta(days=14),
                         monday - timedelta(days=1)),
        "first_half": (today.replace(day=1), today.replace(day=15)),
        "second_half": (today.replace(day=16),
                        today.replace(day=_last_day)),
    }
    settings = DB.get("settings") or {}
    return render_template(
        "payroll/index.html",
        companies=cards,
        status=status,
        default_from=start.isoformat(),
        default_to=end.isoformat(),
        presets={k: (a.isoformat(), b.isoformat())
                 for k, (a, b) in presets.items()},
        week_segments=[(a.isoformat(), b.isoformat(), m.isoformat())
                       for a, b, m in segments],
        period_aligned=aligned,
        last_backup_at=settings.get("last_backup_at") or "",
        drive_backup_configured=bool(PAYROLL_BACKUP_URL),
    )


# ------------------------------------------------------------- backup
def _backup_payload():
    """Full payroll data for restore: every collection, untouched."""
    return {
        "_backup": {
            "app": "prismxe-payroll",
            "version": 1,
            "created_at": datetime.now(PHOENIX).isoformat(timespec="seconds"),
        },
        "data": {k: v for k, v in DB.items()},
    }


def _backup_csv(start, end):
    """Human-readable period summary: one row per company/employee."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Company", "Employee", "Period From", "Period To",
                "Total Hours", "Regular Hours", "Overtime Hours",
                "Gross Pay", "Billing"])
    for co in DB.get("companies", []):
        result = _payroll_for(co, start, end)
        for r in result["rows"]:
            if not r.get("total_hours"):
                continue
            w.writerow([co["name"], r["employee"], start.isoformat(),
                        end.isoformat(), r["total_hours"],
                        r["reg_hours"], r["ot_hours"],
                        "" if r.get("gross_pay") is None else r["gross_pay"],
                        "" if r.get("billing_gross") is None else r["billing_gross"]])
    return out.getvalue()


def _record_backup():
    ts = datetime.now(PHOENIX).isoformat(timespec="seconds")
    DB.setdefault("settings", {})["last_backup_at"] = ts
    save_db()
    return ts


def _request_drive_backup(start, end):
    """Queue a Google Drive upload: XE's cron picks up this flag,
    pulls the backup and files it into Drive. Never raises — the
    download still works if the flag write fails."""
    try:
        with open(BACKUP_FLAG_PATH, "w") as f:
            f.write(json.dumps({
                "requested_at": datetime.now(PHOENIX).isoformat(
                    timespec="seconds"),
                "from": start.isoformat(), "to": end.isoformat(),
            }))
    except Exception as e:  # noqa: BLE001
        print(f"payroll drive backup flag failed: {e}", flush=True)


@bp.get("/backup.json")
def backup_json():
    ts = datetime.now(PHOENIX).strftime("%Y-%m-%d_%H%M")
    _record_backup()
    return Response(
        json.dumps(_backup_payload(), ensure_ascii=False, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition":
                 f'attachment; filename="backup_{ts}.json"'})


@bp.get("/backup.csv")
def backup_csv():
    start, end = _period_args()
    _record_backup()
    return Response(
        _backup_csv(start, end), mimetype="text/csv",
        headers={"Content-Disposition":
                 f'attachment; filename="payroll_{start.isoformat()}.csv"'})


@bp.get("/backup.zip")
def backup_zip():
    """Backup now: JSON (restore) + CSV (summary) in one download,
    plus a flag queuing the Google Drive upload (XE cron). Also POSTs
    to the Drive Apps Script webhook when configured."""
    start, end = _period_args()
    now = datetime.now(PHOENIX)
    ts = now.strftime("%Y-%m-%d_%H%M")
    payload = _backup_payload()
    csv_text = _backup_csv(start, end)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"PrismXE_Backups/{now.year}/{now.month:02d}/"
                   f"backup_{ts}.json",
                   json.dumps(payload, ensure_ascii=False, indent=2))
        z.writestr(f"PrismXE_Backups/{now.year}/{now.month:02d}/"
                   f"payroll_{start.isoformat()}.csv", csv_text)
    _record_backup()
    _request_drive_backup(start, end)
    if PAYROLL_BACKUP_URL:
        try:
            req = urllib.request.Request(
                PAYROLL_BACKUP_URL,
                data=json.dumps({
                    "action": "payroll_backup",
                    "folder": f"PrismXE_Backups/{now.year}/{now.month:02d}",
                    "json_name": f"backup_{ts}.json",
                    "json": payload,
                    "csv_name": f"payroll_{start.isoformat()}.csv",
                    "csv": csv_text,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
        except Exception as e:  # noqa: BLE001 - download still works
            print(f"payroll drive backup failed: {e}", flush=True)
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True,
                     download_name=f"prismxe_payroll_backup_{ts}.zip")


# ------------------------------------------------------------- restore
_RESTORE_COLLECTIONS = ["companies", "rates", "entries", "expenses",
                        "aliases", "variances", "jobsites",
                        "jobsite_costs", "invoices",
                        "payroll_review_tokens", "payroll_corrections",
                        "paid_markers", "advances", "commissions"]


def _restore_data(raw):
    """Validate an uploaded backup; return its data dict or raise."""
    if not isinstance(raw, dict):
        raise ValueError("Backup file is not a JSON object.")
    data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
    if not isinstance(data, dict) or not any(
            isinstance(data.get(c), list) for c in _RESTORE_COLLECTIONS):
        raise ValueError("No payroll collections found in this file.")
    for c in _RESTORE_COLLECTIONS:
        if c in data and not isinstance(data[c], list):
            raise ValueError(f"Collection {c} is not a list.")
        for row in data.get(c, []):
            if not isinstance(row, dict):
                raise ValueError(f"Collection {c} has a non-object row.")
    return data


def _restore_preview(data):
    dates = sorted(e.get("date") for e in data.get("entries", [])
                   if e.get("date"))
    return {
        "companies": len(data.get("companies", [])),
        "rates": len(data.get("rates", [])),
        "entries": len(data.get("entries", [])),
        "paid_markers": len(data.get("paid_markers", [])),
        "period_from": dates[0] if dates else "",
        "period_to": dates[-1] if dates else "",
    }


def _row_key(coll, row):
    if coll == "companies":
        return ("slug", (row.get("slug") or "").lower()) \
            if row.get("slug") else None
    if row.get("id"):
        return ("id", row["id"])
    if coll == "paid_markers":
        return ("paid", row.get("company"), row.get("employee"),
                row.get("date"))
    if coll == "aliases":
        return ("alias", row.get("company"), row.get("alias"))
    return None


def _restore_merge(data):
    """Upsert merge: existing rows updated by key, new rows added,
    NOTHING deleted. Returns {collection: (added, updated)}."""
    summary = {}
    for coll in _RESTORE_COLLECTIONS:
        rows = data.get(coll)
        if not rows:
            continue
        existing = DB.setdefault(coll, [])
        index = {}
        for row in existing:
            k = _row_key(coll, row)
            if k:
                index[k] = row
        added = updated = 0
        for row in rows:
            k = _row_key(coll, row)
            if k and k in index:
                index[k].update(row)
                updated += 1
            else:
                new_row = dict(row)
                existing.append(new_row)
                if k:
                    index[k] = new_row
                added += 1
        summary[coll] = (added, updated)
    if isinstance(data.get("settings"), dict):
        DB.setdefault("settings", {}).update(data["settings"])
    if isinstance(data.get("job_names"), list):
        names = DB.setdefault("job_names", [])
        for n in data["job_names"]:
            if n not in names:
                names.append(n)
    if isinstance(data.get("employee_status"), dict):
        DB.setdefault("employee_status", {}).update(
            data["employee_status"])
    save_db()
    return summary


@bp.post("/restore/preview")
def restore_preview():
    f = request.files.get("backup_file")
    if f is None or not f.filename:
        return jsonify({"ok": False, "error": "Choose a backup JSON file."}), 400
    try:
        raw = json.loads(f.read().decode("utf-8"))
        data = _restore_data(raw)
    except (ValueError, UnicodeDecodeError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    token = secrets.token_hex(16)
    path = os.path.join(BASE_DIR, f".restore_pending_{token}.json")
    with open(path, "w") as fh:
        json.dump(data, fh, ensure_ascii=False)
    return jsonify({"ok": True, "token": token,
                    "preview": _restore_preview(data)})


@bp.post("/restore/confirm")
def restore_confirm():
    token = (request.form.get("token") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        flash("Restore session expired. Upload the backup again.")
        return redirect(url_for(".index"))
    path = os.path.join(BASE_DIR, f".restore_pending_{token}.json")
    if not os.path.exists(path):
        flash("Restore session expired. Upload the backup again.")
        return redirect(url_for(".index"))
    try:
        with open(path) as fh:
            data = _restore_data(json.load(fh))
    except (ValueError, OSError) as e:
        flash(f"Restore failed: {e}")
        return redirect(url_for(".index"))
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    summary = _restore_merge(data)
    parts = [f"{c}: +{a} new, {u} updated"
             for c, (a, u) in summary.items() if a or u]
    flash("Restore merged (nothing deleted). " +
          ("; ".join(parts) if parts else "No changes."))
    return redirect(url_for(".index"))


@bp.post("/companies/<slug>/toggle-active")
def toggle_company_active(slug):
    """Flip a company's Active/Inactive status. Inactive companies
    are hidden from the default Active view (and from the payroll
    buttons) but keep all their entries, rates and history — they
    come back with one tap."""
    co = find_company(slug)
    if co is None:
        flash("Unknown company.")
        return redirect(url_for(".index"))
    co["active"] = not co.get("active", True)
    save_db()
    if _is_fetch():
        return _fetch_ok(
            f"Company {co['name']} is now "
            f"{'Active' if co['active'] else 'Inactive'}.",
            active=bool(co["active"]))
    flash(f"Company {co['name']} is now "
          f"{'Active' if co['active'] else 'Inactive'}.")
    _args = {"status": request.args.get("status") or "active"}
    if request.args.get("from"):
        _args["from"] = request.args.get("from")
    if request.args.get("to"):
        _args["to"] = request.args.get("to")
    return redirect(url_for(".index", **_args))


# ---------------------------------------------------------------- companies
def _slugify(name):
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower())
    return slug.strip("-")


@bp.post("/companies")
def add_company():
    """Add a company from the index page. It appears on the index,
    on the Rates page, and gets its own payroll / invoice / import
    pages immediately — every other route looks companies up by slug.
    """
    name = (request.form.get("name") or "").strip()
    prefix = (request.form.get("prefix") or "").strip().upper()
    prefix_end = (request.form.get("prefix_end") or "").strip().upper()
    vendor = (request.form.get("vendor") or "").strip() or name
    phone = (request.form.get("phone") or "").strip()
    ship_to = (request.form.get("ship_to") or "").strip()
    category = (request.form.get("category") or "").strip()
    bank_name = (request.form.get("bank_name") or "").strip()
    bank_branch = (request.form.get("bank_branch") or "").strip()
    bank_routing = (request.form.get("bank_routing") or "").strip()
    bank_account = (request.form.get("bank_account") or "").strip()
    bank_account_name = (request.form.get("bank_account_name") or "").strip()
    bank_telephone = (request.form.get("bank_telephone") or "").strip()
    bank_zelle = (request.form.get("bank_zelle") or "").strip()
    pdf_top_margin = (request.form.get("pdf_top_margin") or "").strip()
    pdf_bottom_margin = (request.form.get("pdf_bottom_margin") or "").strip()
    def _add_fail(msg):
        # Back to the index with the Add Company form open, so the
        # user can fix the error instead of finding it collapsed.
        flash(msg)
        return redirect(url_for(".index", show_add=1))
    if not name:
        return _add_fail("Company name is required.")
    slug = _slugify(name)
    if not slug:
        return _add_fail("Company name must contain letters or numbers.")
    if find_company(slug) is not None:
        return _add_fail(f"A company named {name} already exists.")
    if not prefix or not prefix.isalnum() or len(prefix) > 6:
        return _add_fail("Invoice prefix is required: letters and numbers "
                         "only, up to 6 characters.")
    if any((c.get("prefix") or "").upper() == prefix
           for c in DB.get("companies", [])):
        return _add_fail(f"Invoice prefix {prefix} is already used by "
                         "another company.")
    if prefix_end and (not prefix_end.isalnum() or len(prefix_end) > 6):
        return _add_fail("Prefix End is optional: letters and numbers only, "
                         "up to 6 characters.")
    DB.setdefault("companies", []).append({
        "name": name, "slug": slug, "prefix": prefix, "vendor": vendor,
        "phone": phone, "ship_to": ship_to, "category": category,
        "prefix_end": prefix_end, "active": True,
        "bank_name": bank_name, "bank_branch": bank_branch,
        "bank_routing": bank_routing, "bank_account": bank_account,
        "bank_account_name": bank_account_name,
        "bank_telephone": bank_telephone, "bank_zelle": bank_zelle,
        "pdf_top_margin": pdf_top_margin,
        "pdf_bottom_margin": pdf_bottom_margin,
    })
    save_db()
    flash(f"Company {name} added. Add its rates under Rates, then import "
          "time entries.")
    return redirect(url_for(".index"))


@bp.post("/companies/<slug>/delete")
def delete_company(slug):
    """Remove a company — only when it has no entries, rates, aliases,
    variances or expenses, so payroll history can never be deleted
    by accident."""
    co = find_company(slug)
    if co is None:
        flash("Unknown company.")
        return redirect(url_for(".index"))
    name = co["name"]
    in_use = (
        any(e.get("company") == name for e in DB.get("entries", []))
        or any(r.get("company") == name for r in DB.get("rates", []))
        or any(a.get("company") == name for a in DB.get("aliases", []))
        or any(v.get("company") == name for v in DB.get("variances", []))
        or any(x.get("company") == name for x in DB.get("expenses", []))
    )
    if in_use:
        if _is_fetch():
            return jsonify({"ok": False, "message":
                            f"Cannot remove {name}: it still has entries, "
                            "rates or mappings. Remove those first."}), 400
        flash(f"Cannot remove {name}: it still has entries, rates or "
              "mappings. Remove those first.")
        return redirect(url_for(".index"))
    DB["companies"] = [c for c in DB.get("companies", []) if c is not co]
    save_db()
    if _is_fetch():
        return _fetch_ok(f"Company {name} removed.")
    flash(f"Company {name} removed.")
    return redirect(url_for(".index"))


@bp.route("/companies/<slug>/edit", methods=["GET", "POST"])
def edit_company(slug):
    """Edit a company's info. Renaming also migrates every
    entry/rate/alias/variance/expense stored under the old company
    name to the new name (all of them key off the NAME, not the
    slug), and recomputes the slug — so payroll history follows
    the rename instead of being orphaned."""
    co = find_company(slug)
    if co is None:
        flash("Unknown company.")
        return redirect(url_for(".index"))
    if request.method == "GET":
        return render_template("payroll/edit_company.html", company=co)
    old_name = co["name"]
    name = (request.form.get("name") or "").strip()
    prefix = (request.form.get("prefix") or "").strip().upper()
    prefix_end = (request.form.get("prefix_end") or "").strip().upper()
    vendor = (request.form.get("vendor") or "").strip() or name
    phone = (request.form.get("phone") or "").strip()
    ship_to = (request.form.get("ship_to") or "").strip()
    category = (request.form.get("category") or "").strip()
    bank_name = (request.form.get("bank_name") or "").strip()
    bank_branch = (request.form.get("bank_branch") or "").strip()
    bank_routing = (request.form.get("bank_routing") or "").strip()
    bank_account = (request.form.get("bank_account") or "").strip()
    bank_account_name = (request.form.get("bank_account_name") or "").strip()
    bank_telephone = (request.form.get("bank_telephone") or "").strip()
    bank_zelle = (request.form.get("bank_zelle") or "").strip()
    pdf_top_margin = (request.form.get("pdf_top_margin") or "").strip()
    pdf_bottom_margin = (request.form.get("pdf_bottom_margin") or "").strip()
    if not name:
        flash("Company name is required.")
        return render_template("payroll/edit_company.html", company=co)
    new_slug = _slugify(name)
    if not new_slug:
        flash("Company name must contain letters or numbers.")
        return render_template("payroll/edit_company.html", company=co)
    other = [c for c in DB.get("companies", []) if c is not co]
    if any((c.get("slug") or "").lower() == new_slug for c in other):
        flash(f"A company named {name} already exists.")
        return render_template("payroll/edit_company.html", company=co)
    if not prefix or not prefix.isalnum() or len(prefix) > 6:
        flash("Invoice prefix is required: letters and numbers only, "
              "up to 6 characters.")
        return render_template("payroll/edit_company.html", company=co)
    if any((c.get("prefix") or "").upper() == prefix for c in other):
        flash(f"Invoice prefix {prefix} is already used by another company.")
        return render_template("payroll/edit_company.html", company=co)
    if prefix_end and (not prefix_end.isalnum() or len(prefix_end) > 6):
        flash("Prefix End is optional: letters and numbers only, "
              "up to 6 characters.")
        return render_template("payroll/edit_company.html", company=co)
    renamed = name != old_name
    co["name"] = name
    co["slug"] = new_slug
    co["prefix"] = prefix
    co["prefix_end"] = prefix_end
    if "active" in request.form:
        co["active"] = (request.form.get("active") == "1")
    co["vendor"] = vendor
    co["phone"] = phone
    co["ship_to"] = ship_to
    co["category"] = category
    co["bank_name"] = bank_name
    co["bank_branch"] = bank_branch
    co["bank_routing"] = bank_routing
    co["bank_account"] = bank_account
    co["bank_account_name"] = bank_account_name
    co["bank_telephone"] = bank_telephone
    co["bank_zelle"] = bank_zelle
    co["pdf_top_margin"] = pdf_top_margin
    co["pdf_bottom_margin"] = pdf_bottom_margin
    if renamed:
        for coll in ("entries", "rates", "aliases", "variances",
                     "expenses", "commissions", "advances",
                     "paid_markers"):
            for row in DB.get(coll, []):
                if row.get("company") == old_name:
                    row["company"] = name
                if coll == "commissions" and \
                        row.get("referred_company") == old_name:
                    row["referred_company"] = name
    save_db()
    flash(f"Company {name} updated."
          + (" Entries, rates and mappings moved to the new name."
             if renamed else ""))
    return redirect(url_for(".index"))


# ---------------------------------------------------------------- payroll

def _advance_period(a):
    """(period_from, period_to) dates an advance pays for, or None
    for legacy records recorded before periods existed (or with a
    broken/reversed period, which fall back to the paid date)."""
    pf = _parse_date(a.get("period_from"), None)
    pt = _parse_date(a.get("period_to"), None)
    if pf is None or pt is None or pf > pt:
        return None
    return pf, pt


def _advances_for(company_name, employee, start, end):
    """Advance (prepaid) records for one employee in a period,
    oldest first. An advance with a pay period (period_from /
    period_to) counts ONLY in a viewed period overlapping that
    pay period — viewing any other period excludes it completely
    from the panel, Paid/Remaining and the pay stub (user
    2026-12-23: "그래야 다른 날짜가 이면 안나오게"). Legacy
    records without a period keep the old rule: deducted in the
    period their paid date falls in."""
    out = []
    for a in DB.get("advances", []):
        if (a.get("company") != company_name
                or (a.get("employee") or "") != employee):
            continue
        period = _advance_period(a)
        if period is not None:
            if period[0] > end or period[1] < start:
                continue
        elif not (start.isoformat() <= (a.get("date") or "")
                  <= end.isoformat()):
            continue
        rec = dict(a)
        rec["period_label"] = (_fmt_period(*period) if period
                               else "")
        out.append(rec)
    out.sort(key=lambda a: (a.get("date") or "", a.get("id") or ""))
    return out


def _attach_advances(co, result, start, end):
    """Tag each payroll row with its period advances, their total
    and NET PAY = Gross Pay - advances (None when no rate)."""
    for r in result["rows"]:
        advs = _advances_for(co["name"], r["employee"], start, end)
        total = round(sum(float(a.get("amount") or 0) for a in advs), 2)
        r["advances"] = advs
        r["advance_total"] = total
        r["net_pay"] = (None if r.get("gross_pay") is None
                        else round(r["gross_pay"] - total, 2))
    return result


def _issues_for(included, rows, start, end):
    """Data problems/conflicts in the selected period for the
    included companies (primary + Combine-with), shown as a
    warning card on the company page (user 2026-12-22, replacing
    the removed Rate Variance card: show problems the same way).
    Checks: hours with no rate, a day over 16h, excess prepaid
    (more than the unpaid-days Gross), duplicate entries,
    clock-out at/before clock-in with no overnight date, and
    future-dated entries. Missing clock times are NOT flagged
    (manual/sheet entries legitimately have none)."""
    issues = []
    def add(employee, company, day, problem, detail):
        issues.append({"employee": employee, "company": company,
                       "date": day or "—", "problem": problem,
                       "detail": detail})
    for r in rows:
        if r.get("no_rate") and (r.get("total_hours") or 0) > 0:
            add(r["employee"], r.get("company_name") or "", "",
                "No rate",
                f"{_fmt_hours(r['total_hours'])}h in period, "
                "pay/billing blank — add a rate under Rates")
        excess = r.get("excess_prepaid")
        if excess is not None and excess > 0.005:
            add(r["employee"], r.get("company_name") or "", "",
                "Excess prepaid",
                f"Prepaid {_money(r.get('advance_total') or 0)} is "
                f"{_money(excess)} more than the unpaid Gross Pay "
                "left to pay")
    today = datetime.now(ZoneInfo("America/Phoenix")).date().isoformat()
    for co in included:
        entries = resolve_aliases(
            [e for e in DB.get("entries", [])
             if e.get("company") == co["name"]],
            DB.get("aliases", []), co["name"])
        by_day = {}
        for e in entries:
            d = e.get("date") or ""
            if not (start.isoformat() <= d <= end.isoformat()):
                continue
            emp = e.get("employee") or ""
            by_day.setdefault((emp, d), []).append(e)
            if d > today:
                add(emp, co["name"], d, "Future date",
                    f"{_fmt_hours(e.get('payroll_hours') or 0)}h dated "
                    f"after today ({today})")
            ci = _parse_time12(_norm_clock(e.get("clock_in") or ""))
            cout = _parse_time12(_norm_clock(e.get("clock_out") or ""))
            out_date = (e.get("clock_out_date") or "").strip()
            if (ci is not None and cout is not None and cout <= ci
                    and not (out_date and out_date > d)):
                add(emp, co["name"], d, "Clock-out not after clock-in",
                    f"in {_norm_clock(e.get('clock_in') or '')} / "
                    f"out {_norm_clock(e.get('clock_out') or '')} "
                    "with no next-day clock-out date")
        for (emp, d), es in by_day.items():
            day_hours = sum(float(e.get("payroll_hours") or 0)
                            for e in es)
            weird = max([day_hours]
                        + [(_weird_day_hours(e) or 0) for e in es])
            if weird > WEIRD_DAY_HOURS:
                add(emp, co["name"], d, "Day over 14h",
                    f"{_fmt_hours(weird)}h on one day"
                    + (f" across {len(es)} entries" if len(es) > 1
                       else " in one entry")
                    + " — missed clock-out or unsplit days?")
            if len(es) > 1:
                add(emp, co["name"], d, "Duplicate entries",
                    f"{len(es)} entries same day, "
                    f"{_fmt_hours(day_hours)}h total — "
                    "check for a double import")
    issues.sort(key=lambda i: (i["employee"].lower(), i["date"],
                               i["problem"]))
    return issues


def _company_page_data(co, start, end):
    """Everything the company payroll page needs for ONE company:
    result rows (each tagged with its company + unpaid figures +
    paid summary + day list + position), totals, unpaid summary."""
    result = _payroll_for(co, start, end)
    paid_dates = {}
    for m in DB.get("paid_markers", []):
        if (m.get("company") == co["name"]
                and m.get("date")
                and start.isoformat() <= m.get("date") <= end.isoformat()):
            emp = m.get("employee") or ""
            paid_at = m.get("paid_on") or m.get("paid_at") or ""
            paid_dates.setdefault(emp, {})[m.get("date")] = (
                paid_at[5:10] if len(paid_at) >= 10 else paid_at)
    from datetime import timedelta as _td, date as _date
    all_dates = []
    _d = start
    while _d <= end:
        all_dates.append(_d.isoformat())
        _d += _td(days=1)
    _entries = resolve_aliases(
        [e for e in DB.get("entries", []) if e.get("company") == co["name"]],
        DB.get("aliases", []), co["name"])
    _by_emp_date = {}
    for e in _entries:
        d = e.get("date") or ""
        if not (start.isoformat() <= d <= end.isoformat()):
            continue
        _by_emp_date.setdefault((e.get("employee") or "", d), []).append(e)
    unpaid = _unpaid_summary(result, paid_dates)
    _attach_advances(co, result, start, end)
    positions = {}
    rate_shifts = {}
    for r in DB.get("rates", []):
        if r.get("company") == co["name"]:
            name_ = r.get("name") or ""
            cur = positions.get(name_)
            if cur is None or (r.get("effective_from") or "") >= cur[0]:
                positions[name_] = ((r.get("effective_from") or ""),
                                    (r.get("position") or ""))
                rate_shifts[name_] = r.get("shift") or ""
    positions = {k: v[1] for k, v in positions.items()}
    for r in result["rows"]:
        emp = r["employee"]
        day_list = []
        for d in all_dates:
            try:
                _wd = _date.fromisoformat(d).strftime("%a")
            except ValueError:
                _wd = ""
            es = _by_emp_date.get((emp, d), [])
            if not es:
                day_list.append({"id": None, "date": d, "weekday": _wd,
                                 "payroll_hours": 0, "meal_break": False,
                                 "clock_in": "", "clock_out": "",
                                 "clock_out_date": "",
                                 "payroll_link": "", "shift": ""})
            else:
                for e in es:
                    day_list.append({
                        "id": e.get("id"),
                        "date": d, "weekday": _wd,
                        "payroll_hours": e.get("payroll_hours"),
                        "meal_break": bool(e.get("meal_break")),
                        "clock_in": _norm_clock(e.get("clock_in") or ""),
                        "clock_out": _norm_clock(e.get("clock_out") or ""),
                        "clock_out_date": _effective_out_date(
                            d, e.get("clock_in") or "",
                            e.get("clock_out") or "",
                            e.get("clock_out_date")),
                        "payroll_link": (e.get("payroll_link") or ""),
                        # Day/Night for the Hanseong toggle: the
                        # saved override, else the clock-in rule.
                        "shift": ("night" if _entry_is_night(
                            e, {"shift": rate_shifts.get(emp, "")})
                            else "day"),
                        "weird_hours": _weird_day_hours(e),
                    })
        r["company_name"] = co["name"]
        r["company_slug"] = co["slug"]
        r["day_list"] = day_list[::-1]
        _weird_map = {}
        for _dl in day_list:
            _wh = _dl.get("weird_hours")
            if _wh:
                _weird_map[_dl["date"]] = max(
                    _wh, _weird_map.get(_dl["date"], 0))
        r["weird_map"] = _weird_map
        r["weird_days"] = [{"date": _d, "hours": _weird_map[_d]}
                           for _d in sorted(_weird_map)]
        r["shift_map"] = {d["date"]: d["shift"] for d in day_list
                          if d.get("id") and d.get("shift")
                          and (d.get("payroll_hours") or 0) > 0}
        r["paid_map"] = paid_dates.get(emp, {})
        worked_dates = {d["date"] for d in day_list
                        if (d.get("payroll_hours") or 0) > 0}
        r["paid_info"] = {
            "paid": len(worked_dates & set(paid_dates.get(emp, {}))),
            "worked": len(worked_dates)}
        r["position_value"] = r.get("position") or positions.get(emp, "")
        r["u_reg"] = unpaid["reg"].get(emp, 0)
        r["u_ot"] = unpaid["ot"].get(emp, 0)
        r["u_hours"] = unpaid["hours"].get(emp, 0)
        r["u_gross"] = unpaid["gross"].get(emp)
        # Paid / Remaining split of the period Gross Pay, shown
        # together in the Gross Pay cell (total on top). Paid and
        # Prepaid are combined (user 2026-12-22): Paid = paid-
        # marked days + prepaid, capped at Gross so pressing Paid
        # (paying the Remaining) never double-counts prepaid;
        # Remaining = Gross - Paid >= 0, excess prepaid flagged
        # in Issues. u_gross stays the unpaid-days figure.
        _prepaid = r.get("advance_total") or 0.0
        if r.get("gross_pay") is None or r["u_gross"] is None:
            r["paid_gross"] = r["remaining_gross"] = None
            r["excess_prepaid"] = None
        else:
            (r["paid_gross"], r["remaining_gross"],
             r["excess_prepaid"]) = _paid_remaining(
                 r["gross_pay"], r["u_gross"], _prepaid)
    return {"result": result, "unpaid": unpaid, "paid_dates": paid_dates}


@bp.get("/<company>")
def company_payroll(company):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    # Optional companies to combine into this page (checkboxes,
    # ?combine=<slug> repeated) — same pattern as the invoice.
    # The primary company stays this page's company; rows keep
    # their own company so Position/Days/Paid act on the right one.
    combine_cos = _combine_companies(co)
    included = [co] + combine_cos
    pages = [_company_page_data(c, start, end) for c in included]
    rows = []
    for pg in pages:
        rows.extend(pg["result"]["rows"])
    _co_order = {c["name"]: i for i, c in enumerate(included)}
    rows.sort(key=lambda r: (
        _co_order.get(r["company_name"], len(included)),
        payroll_row_sort_key(r, r["company_name"])))
    totals = {"total_reg_hours": 0.0, "total_ot_hours": 0.0,
              "total_hours": 0.0, "total_gross_pay": 0.0,
              "total_billing_gross": 0.0, "no_rate_count": 0}
    for pg in pages:
        for k in totals:
            totals[k] += pg["result"]["totals"].get(k) or 0
    for k in totals:
        if k != "no_rate_count":
            totals[k] = round(totals[k], 2)
    result = {"rows": rows, "totals": totals,
              "days": pages[0]["result"]["days"],
              "weekdays": pages[0]["result"]["weekdays"]}
    unpaid_total = round(sum(pg["unpaid"]["gross_total"] for pg in pages), 2)
    unpaid_total_reg = round(sum(pg["unpaid"]["total_reg"] for pg in pages), 2)
    unpaid_total_ot = round(sum(pg["unpaid"]["total_ot"] for pg in pages), 2)
    unpaid_total_hours = round(
        sum(pg["unpaid"]["total_hours"] for pg in pages), 2)
    position_options = sorted(
        {(r.get("position") or "").strip() for r in DB.get("rates", [])
         if (r.get("position") or "").strip()}
        | {"F", "H", "Foreman", "Helper", "Supervisor"},
        key=lambda v: v.lower())
    return render_template(
        "payroll/company.html", company=co, start=start.isoformat(),
        end=end.isoformat(), period_label=_fmt_period(start, end),
        result=result, variances=_variances_for(co, pages[0]["result"]),
        combine_cos=combine_cos,
        combine_slugs=[c["slug"] for c in combine_cos],
        payroll_link_options=_payroll_link_options(co["name"]),
        unpaid_total=unpaid_total,
        unpaid_total_reg=unpaid_total_reg,
        unpaid_total_ot=unpaid_total_ot,
        unpaid_total_hours=unpaid_total_hours,
        paid_summary=_paid_unpaid_summary(rows),
        issues=_issues_for(included, rows, start, end),
        companies=_visible_companies(DB.get("companies", [])),
        position_options=position_options,
        paid_today=datetime.now(PHOENIX).date().isoformat(),
        money=_money, fmt_hours=_fmt_hours)


def _commission_options():
    """Every payroll employee pickable as a referred worker:
    rate-row names plus entry names, per company, with the
    company labelled (a referred worker can be in any company)."""
    seen = {}
    for c in _visible_companies(DB.get("companies", [])):
        names = set()
        for r in DB.get("rates", []):
            if r.get("company") == c["name"] and r.get("name"):
                names.add(r["name"])
        for e in DB.get("entries", []):
            if e.get("company") == c["name"] and e.get("employee"):
                names.add(e["employee"])
        for name in names:
            seen[(c["slug"], name)] = {
                "employee": name, "company": c["name"],
                "company_slug": c["slug"]}
    return sorted(seen.values(),
                  key=lambda o: (o["employee"].lower(), o["company"]))


@bp.post("/<company>/employee-position")
def update_employee_position(company):
    """Save ONE employee's Position from the company payroll table
    (inline input, autosave by fetch). The value lives on the rate
    row, so the employee edit form and Rates page show the same
    position. An employee with hours but no rate row yet gets a
    rate row with blank rates (pay stays blank, as before) so the
    position has somewhere to live."""
    co = find_company(company)
    if co is None:
        return jsonify({"ok": False, "error": "unknown company"}), 404
    employee = (request.form.get("employee") or "").strip()
    if not employee:
        return jsonify({"ok": False, "error": "no employee"}), 400
    position = (request.form.get("position") or "").strip() or None
    rate = _latest_rate([r for r in DB.get("rates", [])
                         if r.get("company") == co["name"]
                         and (r.get("name") or "") == employee])
    if rate is None:
        rate = {"id": "rate-" + uuid.uuid4().hex[:8], "name": employee,
                "company": co["name"], "staffing": None,
                "billing": None, "billing_night": None,
                "employee_id": None, "shift": None, "position": None}
        DB["rates"].append(rate)
    rate["position"] = position
    save_db()
    return jsonify({"ok": True, "position": position or ""})



@bp.post("/<company>/employee-group")
def update_employee_group(company):
    """Save ONE Hanseong employee's crew Group (1-4 / none) from
    the company page selector (autosave by fetch). Stored on every
    rate row for that employee so the assignment is one value, not
    per rate-change; an employee with no rate row yet gets a blank
    one (pay stays blank) so the group has somewhere to live.
    Invoice/timesheet order follows it on the next load."""
    co = find_company(company)
    if co is None:
        return jsonify({"ok": False, "error": "unknown company"}), 404
    if co["name"] != "Hanseong":
        return jsonify({"ok": False,
                        "error": "groups are Hanseong only"}), 404
    employee = (request.form.get("employee") or "").strip()
    if not employee:
        return jsonify({"ok": False, "error": "no employee"}), 400
    group = parse_group(request.form.get("group"))
    rows = [r for r in DB.get("rates", [])
            if r.get("company") == co["name"]
            and (r.get("name") or "") == employee]
    if not rows:
        rows = [{"id": "rate-" + uuid.uuid4().hex[:8],
                 "name": employee, "company": co["name"],
                 "staffing": None, "billing": None,
                 "billing_night": None, "employee_id": None,
                 "shift": None, "position": None}]
        DB["rates"].append(rows[0])
    for r in rows:
        r["group"] = group
    save_db()
    return jsonify({"ok": True, "group": group})


def _is_fetch():
    return request.headers.get("X-Requested-With") == "fetch"


def _fetch_ok(message, **extra):
    """JSON reply for in-place (no-reload) form posts."""
    return jsonify({"ok": True, "message": message, **extra})

def _page_companies(co):
    """Companies shown on the payroll page the request came from:
    the page's primary company (?page_company=<slug>, set on the
    per-row Paid/Prepaid forms whose action company is the row's
    own company) plus its Combine-with picks. Falls back to the
    action company + its combine picks."""
    page = find_company(request.args.get("page_company") or "")
    primary = page or co
    return [primary] + _combine_companies(primary)


def _paid_redirect(co, start, end):
    """Back to the page the Paid click came from (page_company =
    primary when the row belongs to a combined company), same
    period + Combine-with picks. Used by the plain-form-post
    path, including the browser fetch-failure fallback."""
    primary = find_company(request.args.get("page_company") or "") or co
    return redirect(url_for(
        ".company_payroll", company=primary["slug"],
        combine=[c["slug"] for c in _combine_companies(primary)],
        **{"from": start.isoformat(), "to": end.isoformat()}))


def _paid_date_arg():
    """Chosen Paid date from the page picker (paid_date field):
    strict YYYY-MM-DD, anything else falls back to today
    (Phoenix) — the day the money was handed over."""
    raw = (request.form.get("paid_date") or "").strip()
    if len(raw) == 10:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    return datetime.now(PHOENIX).date()


@bp.post("/<company>/paid")
def toggle_paid(company):
    """Mark (or unmark) one DAY as paid for one employee.
    The marker is keyed by company + employee + a single date, so
    each day is paid independently. The Days list toggles by fetch
    (no page reload, JSON reply); a plain form post redirects back
    to the same period."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    employee = (request.form.get("employee") or "").strip()
    day = _parse_date(request.form.get("date"), None)
    if not employee or day is None:
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": False}), 400
        return _paid_redirect(co, start, end)
    markers = DB.setdefault("paid_markers", [])
    key = (co["name"], employee, day.isoformat())
    existing = [m for m in markers
                if (m.get("company"), m.get("employee"),
                    m.get("date")) == key]
    # Desired state (paid=1/0 from the button) makes the post
    # idempotent: a retried fetch after a dropped connection
    # (e.g. click during a deploy restart) can never flip the
    # day back. No paid field = legacy blind toggle.
    want = request.form.get("paid")
    if want is not None:
        paid = want.strip() in ("1", "true", "yes")
    else:
        paid = not existing
    paid_on = _paid_date_arg()
    if paid and not existing:
        markers.append({
            "id": "paid-" + uuid.uuid4().hex[:8],
            "company": co["name"],
            "employee": employee,
            "date": day.isoformat(),
            "paid_on": paid_on.isoformat(),
            "paid_at": datetime.now(PHOENIX).isoformat(timespec="seconds"),
        })
    elif not paid:
        for m in existing:
            markers.remove(m)
    save_db()
    # Paid / worked day counts for this employee in this period,
    # so the employee table's Paid cell can update without a reload.
    # Alias-aware: entries may be stored under a short name
    # ("Francisco") while the rate row uses the canonical name.
    worked_dates = set()
    for e in resolve_aliases(
            [x for x in DB.get("entries", [])
             if x.get("company") == co["name"]],
            DB.get("aliases", []), co["name"]):
        if ((e.get("employee") or "") == employee
                and (e.get("payroll_hours") or 0) > 0):
            d = e.get("date") or ""
            if start.isoformat() <= d <= end.isoformat():
                worked_dates.add(d)
    paid_dates = {m.get("date") for m in markers
                  if m.get("company") == co["name"]
                  and m.get("employee") == employee
                  and m.get("date") in worked_dates}
    # Unpaid hours and Gross Pay for this employee and the company,
    # so the hours and Gross Pay cells can update without a reload.
    _result = _payroll_for(co, start, end)
    _paid_dates = {}
    for m in markers:
        if (m.get("company") == co["name"] and m.get("date")
                and start.isoformat() <= m.get("date") <= end.isoformat()):
            _paid_dates.setdefault(m.get("employee") or "", {})[m.get("date")] = ""
    _u = _unpaid_summary(_result, _paid_dates)
    # Combined page: the stat/total cells show every checked
    # company, so the reply totals must too (page_company +
    # combine slugs ride on the paid form action).
    for _c in _page_companies(co):
        if _c["name"] == co["name"]:
            continue
        _pd = {}
        for m in markers:
            if (m.get("company") == _c["name"] and m.get("date")
                    and start.isoformat() <= m.get("date") <= end.isoformat()):
                _pd.setdefault(m.get("employee") or "", {})[m.get("date")] = ""
        _cu = _unpaid_summary(_payroll_for(_c, start, end), _pd)
        _u["gross_total"] = round(_u["gross_total"] + _cu["gross_total"], 2)
        _u["total_reg"] = round(_u["total_reg"] + _cu["total_reg"], 2)
        _u["total_ot"] = round(_u["total_ot"] + _cu["total_ot"], 2)
        _u["total_hours"] = round(_u["total_hours"] + _cu["total_hours"], 2)
    if request.headers.get("X-Requested-With") == "fetch":
        _emp_gross = next((r.get("gross_pay") for r in _result["rows"]
                           if r["employee"] == employee), None)
        _emp_prepaid = sum(float(a.get("amount") or 0)
                           for a in _advances_for(co["name"], employee,
                                                  start, end))
        _emp_paid = _emp_remaining = None
        if _emp_gross is not None and _u["gross"].get(employee) is not None:
            _emp_paid, _emp_remaining, _ = _paid_remaining(
                _emp_gross, _u["gross"][employee], _emp_prepaid)
        _summary_rows = []
        for _c in _page_companies(co):
            _summary_rows.extend(
                _company_page_data(_c, start, end)["result"]["rows"])
        return jsonify({
            "ok": True, "paid": paid,
            "paid_summary": _paid_unpaid_summary(_summary_rows),
            "paid_date": (paid_on.strftime("%m-%d") if paid else ""),
            "paid_count": len(paid_dates),
            "worked": len(worked_dates),
            "unpaid_gross": _u["gross"].get(employee),
            "employee_remaining_gross": _emp_remaining,
            "total_gross": next(
                (r.get("gross_pay") for r in _result["rows"]
                 if r["employee"] == employee), None),
            # Paid includes prepaid, capped at Gross.
            "employee_paid_gross": _emp_paid,
            "unpaid_total": _u["gross_total"],
            "unpaid_reg": _u["reg"].get(employee),
            "unpaid_ot": _u["ot"].get(employee),
            "unpaid_hours": _u["hours"].get(employee),
            "unpaid_total_reg": _u["total_reg"],
            "unpaid_total_ot": _u["total_ot"],
            "unpaid_total_hours": _u["total_hours"],
        })
    flash(f"{employee} on {day.isoformat()} marked "
          f"{'paid' if paid else 'unpaid'}.")
    return _paid_redirect(co, start, end)


@bp.post("/<company>/paid/all")
def bulk_paid(company):
    """Mark (or undo) EVERY worked day in the selected period as
    paid, in one click. Covers the primary company plus any
    Combine-with companies on the page. With an `employee` field
    (the per-employee Paid button) only that employee's days in
    that row's company change. Only days with payroll_hours > 0
    in the period are touched; existing markers are kept."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    action = (request.form.get("action") or "mark").strip()
    employee = (request.form.get("employee") or "").strip()
    if employee:
        # The row may belong to a combined company; the form posts
        # to the primary company (so the redirect stays on this
        # page) and names the row's company separately.
        row_co = find_company(request.form.get("row_company") or "")
        included = [row_co or co]
    else:
        included = [co] + _combine_companies(co)
    markers = DB.setdefault("paid_markers", [])
    existing = {(m.get("company"), m.get("employee"), m.get("date"))
                for m in markers}
    now = datetime.now(PHOENIX).isoformat(timespec="seconds")
    paid_on = _paid_date_arg().isoformat()
    changed = 0
    for c in included:
        worked = set()
        for e in resolve_aliases(
                [x for x in DB.get("entries", [])
                 if x.get("company") == c["name"]],
                DB.get("aliases", []), c["name"]):
            emp = e.get("employee") or ""
            d = e.get("date") or ""
            if (emp and (e.get("payroll_hours") or 0) > 0
                    and start.isoformat() <= d <= end.isoformat()
                    and (not employee or emp == employee)):
                worked.add((c["name"], emp, d))
        if action == "undo":
            keep = []
            for m in markers:
                key = (m.get("company"), m.get("employee"),
                       m.get("date"))
                if key in worked:
                    changed += 1
                else:
                    keep.append(m)
            markers[:] = keep
        else:
            for cname, emp, d in sorted(worked):
                if (cname, emp, d) not in existing:
                    markers.append({
                        "id": "paid-" + uuid.uuid4().hex[:8],
                        "company": cname, "employee": emp,
                        "date": d, "paid_on": paid_on,
                        "paid_at": now})
                    existing.add((cname, emp, d))
                    changed += 1
    save_db()
    if request.headers.get("X-Requested-With") == "fetch":
        # In-place update: no reload / scroll jump. Return every
        # row's new paid state plus period totals so the page can
        # repaint buttons, amounts and summary where they sit.
        _pages = [_company_page_data(c, start, end)
                  for c in [co] + _combine_companies(co)]
        _rows = []
        for _pg in _pages:
            _rows.extend(_pg["result"]["rows"])
        return jsonify({
            "ok": True, "changed": changed, "action": action,
            "paid_summary": _paid_unpaid_summary(_rows),
            "unpaid_total_reg": round(sum(
                pg["unpaid"]["total_reg"] for pg in _pages), 2),
            "unpaid_total_ot": round(sum(
                pg["unpaid"]["total_ot"] for pg in _pages), 2),
            "unpaid_total_hours": round(sum(
                pg["unpaid"]["total_hours"] for pg in _pages), 2),
            "employees": [{
                "employee": r["employee"],
                "company_slug": r["company_slug"],
                "paid_count": r["paid_info"]["paid"],
                "worked": r["paid_info"]["worked"],
                "paid_gross": r.get("paid_gross"),
                "remaining_gross": r.get("remaining_gross"),
                "unpaid_gross": r.get("u_gross"),
                "unpaid_reg": r.get("u_reg"),
                "unpaid_ot": r.get("u_ot"),
                "unpaid_hours": r.get("u_hours"),
                "paid_map": r.get("paid_map") or {},
            } for r in _rows],
        })
    who = employee or "everyone"
    flash(f"{changed} day(s) for {who} marked "
          f"{'unpaid' if action == 'undo' else 'paid'} "
          f"({start.isoformat()} to {end.isoformat()}).")
    return _paid_redirect(co, start, end)


@bp.post("/<company>/entries/<entry_id>/hours")
def update_entry_hours(company, entry_id):
    """Fix ONE day's hours AND clock times from the payroll page.
    payroll_hours, clock_in and clock_out are all changed together,
    and the day's Payroll-Link (Job Name) is saved with them; site
    and notes are left exactly as they were. Totals (incl.
    weekly OT) are recomputed from the entries on the next payroll
    view, so the fix flows through. Clock times are stored exactly
    as typed (e.g. 7:00 AM) — they are display/record values, the
    payroll math uses payroll_hours only."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    try:
        hours = float(request.form.get("payroll_hours") or 0)
    except (TypeError, ValueError):
        hours = 0
    hours = max(0.0, round(hours, 2))
    clock_in = (request.form.get("clock_in") or "").strip()
    clock_out = (request.form.get("clock_out") or "").strip()
    meal_break = (request.form.get("meal_break") == "1")
    payroll_link = (request.form.get("payroll_link") or "").strip()
    submitted_out_date = request.form.get("clock_out_date")
    for e in DB["entries"]:
        if e.get("id") == entry_id and e.get("company") == co["name"]:
            _old_eff = _effective_out_date(
                e.get("date"), e.get("clock_in") or "",
                e.get("clock_out") or "", e.get("clock_out_date"))
            clock_in, clock_out, _out_date, _old = _prep_entry_edit(
                e, e.get("date"), clock_in, clock_out, hours,
                submitted_out_date=submitted_out_date)
            if (submitted_out_date is not None
                    and (submitted_out_date or "").strip() != _old_eff):
                # Clock-Out Date was changed: hours follow the
                # full date+time span.
                _span = _span_hours(
                    e.get("date"), clock_in, clock_out,
                    _out_date or e.get("date"), meal_break)
                if _span is not None:
                    hours = _span
            e["payroll_hours"] = hours
            e["clock_in"] = clock_in
            e["clock_out"] = clock_out
            e["clock_out_date"] = _out_date
            e["meal_break"] = meal_break
            e["payroll_link"] = payroll_link
            save_db()
            _apply_patrol_reverse_sync(e)
            if request.headers.get("X-Requested-With") == "fetch":
                return jsonify({"ok": True})
            flash(f"Updated for {e.get('employee')} "
                  f"on {e.get('date')}: {hours}h"
                  + (f" ({clock_in} - {clock_out})"
                     if clock_in or clock_out else "")
                  + ".")
            break
    return redirect(url_for(".company_payroll", company=co["slug"],
                            **{"from": start.isoformat(),
                               "to": end.isoformat()}))


@bp.post("/<company>/entries/<entry_id>/shift")
def toggle_entry_shift(company, entry_id):
    """Hanseong only: set one day's Day/Night shift explicitly.
    Saved as entry shift_override ('day'/'night'); billing and the
    invoice follow it (night = billing_night / +$4 rotation rule,
    day = base billing). Staffing pay never changes. Other
    companies have no toggle (404, as if it did not exist)."""
    co = find_company(company)
    if co is None or co["slug"] != "hanseong":
        return "Not found", 404
    shift = (request.form.get("shift") or "").strip().lower()
    if shift not in ("day", "night"):
        return jsonify({"ok": False, "error": "bad shift"}), 400
    for e in DB["entries"]:
        if e.get("id") == entry_id and e.get("company") == co["name"]:
            e["shift_override"] = shift
            save_db()
            return jsonify({"ok": True, "shift": shift})
    return jsonify({"ok": False, "error": "not found"}), 404


@bp.post("/<company>/entries/add-day-hours")
def add_day_hours(company):
    """Create a day's hours from the payroll page, for a date the
    worker has no entry on (a 0h day in the Days list). Created when
    the hours are over 0, or when clock-in/out times are given, or
    when a Payroll-Link is given (a 0h day needs no entry at all
    unless times are recorded or a link is entered).
    Site and notes are left blank. If an entry for that day appeared
    meanwhile (e.g. a second auto-save after the first one created
    it), update it instead of skipping — the endpoint is idempotent."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    employee = (request.form.get("employee") or "").strip()
    day = _parse_entry_date(request.form.get("date"))
    try:
        hours = float(request.form.get("payroll_hours") or 0)
    except (TypeError, ValueError):
        hours = 0
    hours = max(0.0, round(hours, 2))
    clock_in = (request.form.get("clock_in") or "").strip()
    clock_out = (request.form.get("clock_out") or "").strip()
    meal_break = (request.form.get("meal_break") == "1")
    payroll_link = (request.form.get("payroll_link") or "").strip()
    if employee and day and (hours > 0 or clock_in or clock_out
                             or payroll_link):
        existing = next((e for e in DB["entries"]
                         if e.get("company") == co["name"]
                         and e.get("employee") == employee
                         and e.get("date") == day), None)
        # A night shift (out at/before in) is one row on the
        # clock-in date; clock_out_date records the next day. When
        # only the hours changed, clock-out moves to clock-in +
        # hours (see _prep_entry_edit).
        submitted_out_date = request.form.get("clock_out_date")
        _old_eff = ""
        if existing is not None:
            _old_eff = _effective_out_date(
                day, existing.get("clock_in") or "",
                existing.get("clock_out") or "",
                existing.get("clock_out_date"))
        clock_in, clock_out, _out_date, _old = _prep_entry_edit(
            existing, day, clock_in, clock_out, hours,
            submitted_out_date=submitted_out_date)
        if (submitted_out_date is not None
                and (submitted_out_date or "").strip() != _old_eff):
            _span = _span_hours(day, clock_in, clock_out,
                                _out_date or day, meal_break)
            if _span is not None:
                hours = _span
        if existing is not None:
            existing["payroll_hours"] = hours
            existing["clock_in"] = clock_in
            existing["clock_out"] = clock_out
            existing["clock_out_date"] = _out_date
            existing["meal_break"] = meal_break
            existing["payroll_link"] = payroll_link
            save_db()
            _apply_patrol_reverse_sync(existing)
            msg = (f"Updated for {employee} on {day}: {hours}h"
                   + (f" ({clock_in} - {clock_out})"
                      if clock_in or clock_out else "")
                   + ".")
        else:
            _new = {
                "id": uuid.uuid4().hex[:12], "company": co["name"],
                "employee": employee, "date": day,
                "payroll_hours": hours, "meal_break": meal_break,
                "clock_in": clock_in, "clock_out": clock_out,
                "clock_out_date": _out_date,
                "payroll_link": payroll_link,
                "gross_hours": None, "site": "", "notes": "",
            }
            DB["entries"].append(_new)
            save_db()
            _apply_patrol_reverse_sync(_new)
            msg = (f"Hours added for {employee} on {day}: {hours}h"
                   + (f" ({clock_in} - {clock_out})"
                      if clock_in or clock_out else "")
                   + ".")
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": True})
        flash(msg)
    elif request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": True})
    return redirect(url_for(".company_payroll", company=co["slug"],
                            **{"from": start.isoformat(),
                               "to": end.isoformat()}))


@bp.post("/<company>/add-employee")
def add_employee(company):
    """Add an employee to a company from its payroll page: creates a
    rate row (name + staffing/billing + optional shift, position,
    employee ID). The new employee has no time entries yet, so they
    do not appear in the main employee table until hours are added;
    they can be seen under Rates. Refuses a name that already has a
    rate row in this company, and an employee ID already used by
    another worker anywhere (same rules as the employee page)."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    back = redirect(url_for(".company_payroll", company=co["slug"],
                            **{"from": start.isoformat(),
                               "to": end.isoformat()}))
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Employee name is required.")
        return back
    try:
        staffing = float(request.form.get("staffing"))
    except (TypeError, ValueError):
        staffing = None
    try:
        billing = float(request.form.get("billing"))
    except (TypeError, ValueError):
        billing = None
    try:
        billing_night = float(request.form.get("billing_night"))
    except (TypeError, ValueError):
        billing_night = None
    if staffing is None or billing is None:
        flash("Staffing and Billing rates are required.")
        return back
    shift = (request.form.get("shift") or "").strip() or None
    position = (request.form.get("position") or "").strip() or None
    payroll_company = _payroll_company_value(
        request.form.get("payroll_company"))
    employee_id = (request.form.get("employee_id") or "").strip()
    # Refuse a name that already has a rate row in this company.
    if any(r.get("company") == co["name"]
           and (r.get("name") or "") == name
           for r in DB.get("rates", [])):
        flash(f"{name} already has a rate in {co['name']}.")
        return back
    # Refuse an employee ID already used by another worker anywhere
    # (the ID identifies one person across companies).
    if employee_id:
        dup = next((r for r in DB.get("rates", [])
                    if (r.get("employee_id") or "").strip() == employee_id
                    and (r.get("name") or "") != name), None)
        if dup is not None:
            flash(f"Employee ID {employee_id} is already used by "
                  f"{dup.get('name')} ({dup.get('company')}).")
            return back
    DB["rates"].append({
        "id": "rate-" + uuid.uuid4().hex[:8], "name": name,
        "company": co["name"], "staffing": staffing,
        "billing": billing, "billing_night": billing_night,
        "employee_id": employee_id or None,
        "shift": shift, "position": position,
        "payroll_company": payroll_company,
        "group": (parse_group(request.form.get("group"))
                  if "group" in request.form
                  else employee_group(name, co["name"])),
    })
    save_db()
    flash(f"Added {name} to {co['name']}. See them under Rates.")
    return back


@bp.get("/<company>/export.csv")
def export_csv(company):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    combine_cos = _combine_companies(co)
    results = [_payroll_for(c, start, end) for c in [co] + combine_cos]
    result = results[0]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow((["Company"] if combine_cos else [])
               + ["Employee", "Regular Hours", "Overtime Hours",
                  "Total Hours", "Staffing Rate", "Gross Pay",
                  "Billing Rate", "Billing Gross Pay"]
               + [f"Hours {d}" for d in result["days"]])
    for c, res in zip([co] + combine_cos, results):
        for r in res["rows"]:
            w.writerow(([c["name"]] if combine_cos else []) + [
                r["employee"], r["reg_hours"], r["ot_hours"],
                r["total_hours"],
                "" if r["staffing"] is None else r["staffing"],
                "" if r["gross_pay"] is None else f"{r['gross_pay']:.2f}",
                "" if r["billing"] is None else r["billing"],
                "" if r["billing_gross"] is None
                else f"{r['billing_gross']:.2f}",
            ] + [r["days"].get(d, 0) for d in result["days"]])
    t = {k: round(sum(res["totals"].get(k) or 0 for res in results), 2)
         for k in ("total_reg_hours", "total_ot_hours", "total_hours",
                   "total_gross_pay", "total_billing_gross")}
    w.writerow(([""] if combine_cos else [])
               + ["PAYROLL TOTAL", t["total_reg_hours"], t["total_ot_hours"],
                t["total_hours"], "", f"{t['total_gross_pay']:.2f}", "",
                f"{t['total_billing_gross']:.2f}"]
               + ["" for _ in result["days"]])
    fn = f"Payroll_{co['slug']}_{start.isoformat()}_to_{end.isoformat()}.csv"
    return send_file(io.BytesIO(buf.getvalue().encode("utf-8")),
                     mimetype="text/csv", as_attachment=True,
                     download_name=fn)


@bp.get("/<company>/export.xlsx")
def export_xlsx(company):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    start, end = _period_args()
    combine_cos = _combine_companies(co)
    results = [_payroll_for(c, start, end) for c in [co] + combine_cos]
    result = results[0]
    inv, _inc = _invoice_data(co, start, end, combine_cos)
    wb = Workbook()
    ws = wb.active
    ws.title = "Payroll"
    header_fill = PatternFill("solid", fgColor="1F3864")
    header_font = Font(bold=True, color="FFFFFF")
    headers = ((["Company"] if combine_cos else [])
               + ["Employee", "Regular Hours", "Overtime Hours",
                  "Total Hours", "Staffing Rate", "Gross Pay",
                  "Billing Rate", "Billing Gross Pay"] + result["days"])
    ws.append(headers)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
    for c, res in zip([co] + combine_cos, results):
        for r in res["rows"]:
            ws.append(([c["name"]] if combine_cos else []) + [
                r["employee"], r["reg_hours"], r["ot_hours"],
                r["total_hours"], r["staffing"], r["gross_pay"],
                r["billing"], r["billing_gross"],
            ] + [r["days"].get(d, 0) for d in result["days"]])
    t = {k: round(sum(res["totals"].get(k) or 0 for res in results), 2)
         for k in ("total_reg_hours", "total_ot_hours", "total_hours",
                   "total_gross_pay", "total_billing_gross")}
    total_row = (([None] if combine_cos else [])
                 + ["PAYROLL TOTAL", t["total_reg_hours"],
                    t["total_ot_hours"],
                    t["total_hours"], None, t["total_gross_pay"], None,
                    t["total_billing_gross"]]
                 + [None] * len(result["days"]))
    ws.append(total_row)
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "B2"

    def _fit_widths(sheet):
        # Size each column to its longest header/value (capped), so
        # names and "Overtime (Night) - Superintendent" types are
        # readable without widening every column by hand.
        from openpyxl.utils import get_column_letter
        for col in sheet.iter_cols():
            longest = 0
            for cell in col:
                if cell.value is not None:
                    longest = max(longest, len(str(cell.value)))
            letter = get_column_letter(col[0].column)
            sheet.column_dimensions[letter].width = \
                min(42, max(11, longest + 2))

    _fit_widths(ws)
    ws2 = wb.create_sheet("Invoice")
    ws2.append((["Company"] if combine_cos else [])
               + ["Employee", "Type", "Hours", "Unit Price", "Total"])
    for cell in ws2[1]:
        cell.fill = header_fill
        cell.font = header_font
    for line in inv["lines"]:
        ws2.append(([line.get("company") or ""] if combine_cos else [])
                   + [line["employee"], line["type"], line["qty"],
                      line["unit"], line["total"]])
    for ex in inv["expenses"]:
        ws2.append(([""] if combine_cos else [])
                   + [ex["description"], "Expense", "", "",
                      ex["amount"]])
    ws2.append(([""] if combine_cos else [])
               + ["Labour Total", "", "", "", inv["labour_total"]])
    ws2.append(([""] if combine_cos else [])
               + ["Expenses Total", "", "", "", inv["expense_total"]])
    ws2.append(([""] if combine_cos else [])
               + ["TOTAL", "", "", "", inv["total"]])
    for row in ws2.iter_rows(min_row=ws2.max_row - 2, max_row=ws2.max_row):
        for cell in row:
            cell.font = Font(bold=True)
    _fit_widths(ws2)

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    fn = f"Payroll_{co['slug']}_{start.isoformat()}_to_{end.isoformat()}.xlsx"
    return send_file(out,
                     mimetype="application/vnd.openxmlformats-officedocument"
                              ".spreadsheetml.sheet",
                     as_attachment=True, download_name=fn)


# ----------------------------------------------------------------- invoice
DUE_WEEKS_DEFAULT = 2
DUE_WEEKS_CHOICES = (1, 2, 3, 4)


def _due_weeks(value, default=DUE_WEEKS_DEFAULT):
    """Due-date offset in whole weeks (1-4); anything else = default."""
    try:
        weeks = int(str(value).strip())
    except (ValueError, TypeError, AttributeError):
        return default
    return weeks if weeks in DUE_WEEKS_CHOICES else default


def _due_date(issue, weeks=None, stored=None):
    """Invoice due date: a stored ISO date wins, else the invoice
    issue date + N weeks (default 2)."""
    stored_date = _parse_date(stored, None) if stored else None
    if stored_date is not None:
        return stored_date
    return issue + timedelta(weeks=_due_weeks(weeks))


def _issue_and_due(issue_date=None, weeks=None, stored_due=None):
    """(issue date, due date) for an invoice.

    The due date counts from the day the invoice is issued (today in
    Phoenix when generated), not from the period end. A stored due
    date always wins, so re-downloading a saved invoice keeps its
    original due date; when only the due date was stored (invoices
    saved before issue dates were kept), the issue date is backed
    out as due - N weeks so the pair stays consistent.
    """
    weeks = _due_weeks(weeks)
    issue = _parse_date(issue_date, None) if issue_date else None
    due = _parse_date(stored_due, None) if stored_due else None
    if due is not None:
        if issue is None:
            issue = due - timedelta(weeks=weeks)
        return issue, due
    if issue is None:
        issue = datetime.now(PHOENIX).date()
    return issue, issue + timedelta(weeks=weeks)


def _rec_issue_date(rec):
    """Issue date stored on a saved invoice; for snapshots saved
    before issue dates were kept, the day it was first saved."""
    if rec.get("issue_date"):
        return rec["issue_date"]
    if not rec.get("due_date"):
        return (rec.get("created") or "")[:10] or None
    return None


def _due_display(d):
    return d.strftime("%m/%d/%Y")


def _save_invoice(co, start, end, number, inv, fit_one_page=False,
                  due_weeks=DUE_WEEKS_DEFAULT, issue_date=None):
    """Save a frozen snapshot of a generated invoice so it can be viewed
    again later without recomputing from live payroll data (which may
    change). Upsert by (company name, number): re-downloading the same
    invoice number refreshes the snapshot instead of duplicating it.
    The fit_one_page flag is stored too, so a saved invoice's PDF
    regenerates with the same one-page layout it was downloaded with.
    Returns the saved record."""
    now_dt = datetime.now(PHOENIX)
    now = now_dt.isoformat(timespec="seconds")
    recs = DB.setdefault("invoices", [])
    rec = next((r for r in recs
                if r.get("company") == co["name"]
                and r.get("number") == number), None)
    if rec is None:
        rec = {"id": uuid.uuid4().hex[:12], "company": co["name"],
               "number": number, "created": now}
        recs.append(rec)
    # Issue date = the day the invoice is first generated; a
    # re-download of the same number keeps the original issue date
    # (and the due date counted from it).
    issue, due = _issue_and_due(
        rec.get("issue_date") or issue_date or now_dt.date(),
        due_weeks)
    rec.update({"start": start.isoformat(), "end": end.isoformat(),
                "updated": now, "total": inv["total"],
                "labour_total": inv["labour_total"],
                "expense_total": inv["expense_total"],
                "sub_total": inv["sub_total"],
                "lines": inv["lines"], "expenses": inv["expenses"],
                "excluded": inv["excluded"],
                "fit_one_page": bool(fit_one_page),
                "due_weeks": _due_weeks(due_weeks),
                "issue_date": issue.isoformat(),
                "due_date": due.isoformat()})
    save_db()
    return rec


def _company_invoices(co):
    """Saved invoices for one company, newest first (by created time,
    then invoice number)."""
    recs = [r for r in DB.get("invoices", [])
            if r.get("company") == co["name"]]
    recs.sort(key=lambda r: (r.get("created") or "",
                             r.get("number") or ""), reverse=True)
    return recs


def _combine_companies(co):
    """Companies picked to combine into co's invoice, from repeated
    ?combine=<slug> params and/or comma-separated values. Deduped,
    primary excluded, unknown slugs ignored."""
    out, seen = [], {co["slug"]}
    for raw in request.args.getlist("combine"):
        for slug in (raw or "").split(","):
            slug = slug.strip()
            if not slug or slug in seen:
                continue
            seen.add(slug)
            c = find_company(slug)
            if c is not None and c["name"] != co["name"] \
                    and _company_name_allowed(c["name"]):
                out.append(c)
    return out


def _invoice_data(co, start, end, combine_cos=None):
    """Build invoice_lines for one company, or for several companies
    combined (primary + combine_cos list; a single dict is accepted
    too). Each row is tagged with its company name, so the invoice
    can show which company each employee belongs to. Expenses from
    all included companies are included. Returns (inv, included)
    where included is the list of company dicts in the invoice,
    primary first."""
    if isinstance(combine_cos, dict):
        combine_cos = [combine_cos]
    ot_mult = _settings()["ot_multiplier"]
    rows = []
    expenses = []
    included = [co]
    for c in [co] + list(combine_cos or []):
        res = _payroll_for(c, start, end)
        for r in res["rows"]:
            r["company"] = c["name"]
            rows.append(r)
        expenses.extend(_period_expenses(c, start, end))
        if c is not co:
            included.append(c)
    inv = invoice_lines(rows, expenses, ot_multiplier=ot_mult)
    return inv, included


@bp.get("/<company>/invoice")
def invoice(company):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    period = _period_supplied()
    if period is None:
        # No period picked yet: show the picker, not an invoice
        # numbered with today's date for an undefined period.
        return render_template(
            "payroll/invoice.html", company=co, start="", end="",
            number="", inv=None, bank=_company_bank(co),
            approved_by=APPROVED_BY, money=_money,
            saved=_company_invoices(co)[:10], period_required=True,
            due_weeks=DUE_WEEKS_DEFAULT, due_date="", issue_date="",
            combine_cos=[], included=None, sections=[], summary=None,
            vendor_name=_doc_vendor_name(co),
            companies=_visible_companies(DB.get("companies", [])))
    start, end = period
    # Optional extra companies to combine into one invoice
    # (?combine=<slug>&combine=<slug>). The number stays the
    # primary company's.
    combine_cos = _combine_companies(co)
    inv, included = _invoice_data(co, start, end, combine_cos)
    number = invoice_number(co["prefix"], datetime.now(PHOENIX).date(),
                            co.get("prefix_end") or "")
    due_weeks = _due_weeks(request.args.get("due_weeks"))
    issue, due = _issue_and_due(weeks=due_weeks)
    return render_template(
        "payroll/invoice.html", company=co, start=start.isoformat(),
        end=end.isoformat(), number=number, inv=inv, bank=_company_bank(co),
        due_weeks=due_weeks, issue_date=issue.isoformat(),
        due_date=_due_display(due),
        approved_by=APPROVED_BY, money=_money,
        saved=_company_invoices(co)[:10], period_required=False,
        combine_cos=combine_cos, included=included,
        sections=_invoice_sections(inv), vendor_name=_doc_vendor_name(co),
        summary=_invoice_summary(inv, co["name"]),
        companies=_visible_companies(DB.get("companies", [])))


@bp.get("/<company>/invoices")
def invoices_list(company):
    """Saved invoices for one company, newest first — one row per
    invoice, with View and PDF actions."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    return render_template("payroll/invoices.html", company=co,
                           saved=_company_invoices(co), money=_money)


@bp.get("/<company>/invoices/<inv_id>")
def invoice_saved(company, inv_id):
    """View one saved invoice (frozen snapshot, read-only)."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    rec = next((r for r in DB.get("invoices", [])
                if r.get("id") == inv_id
                and r.get("company") == co["name"]), None)
    if rec is None:
        return "Unknown invoice", 404
    due_weeks = _due_weeks(rec.get("due_weeks"))
    issue, due = _issue_and_due(_rec_issue_date(rec), due_weeks,
                                rec.get("due_date"))
    return render_template(
        "payroll/invoice_saved.html", company=co, rec=rec,
        vendor_name=_doc_vendor_name(co),
        money=_money, due_weeks=due_weeks,
        issue_date=issue.isoformat(), due_date=_due_display(due),
        summary=_invoice_summary(rec, co["name"]))


@bp.get("/<company>/invoices/<inv_id>/pdf")
def invoice_saved_pdf(company, inv_id):
    """Download the PDF of a saved invoice, regenerated from its frozen
    snapshot (live payroll edits do not change it)."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    rec = next((r for r in DB.get("invoices", [])
                if r.get("id") == inv_id
                and r.get("company") == co["name"]), None)
    if rec is None:
        return "Unknown invoice", 404
    start = _parse_date(rec.get("start"), datetime.now(PHOENIX).date())
    end = _parse_date(rec.get("end"), start)
    inv = {"lines": rec.get("lines") or [],
           "expenses": rec.get("expenses") or [],
           "excluded": rec.get("excluded") or [],
           "labour_total": rec.get("labour_total") or 0,
           "expense_total": rec.get("expense_total") or 0,
           "sub_total": rec.get("sub_total") or 0,
           "total": rec.get("total") or 0}
    data = _invoice_pdf_bytes(co, start, end, rec["number"], inv,
                              _company_bank(co),
                              fit_one_page=bool(rec.get("fit_one_page")),
                              due_weeks=rec.get("due_weeks"),
                              due_date=rec.get("due_date"),
                              issue_date=_rec_issue_date(rec))
    filename = f"{co['name']}_{rec['number']}.pdf"
    return Response(data, mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="{filename}"'})


@bp.get("/<company>/invoices/<inv_id>/xlsx")
def invoice_saved_xlsx(company, inv_id):
    """Download the editable Excel version of a saved invoice,
    regenerated from its frozen snapshot (same lines as its PDF,
    with live formulas so amounts can be adjusted in Excel)."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    rec = next((r for r in DB.get("invoices", [])
                if r.get("id") == inv_id
                and r.get("company") == co["name"]), None)
    if rec is None:
        return "Unknown invoice", 404
    start = _parse_date(rec.get("start"), datetime.now(PHOENIX).date())
    end = _parse_date(rec.get("end"), start)
    inv = {"lines": rec.get("lines") or [],
           "expenses": rec.get("expenses") or [],
           "excluded": rec.get("excluded") or [],
           "labour_total": rec.get("labour_total") or 0,
           "expense_total": rec.get("expense_total") or 0,
           "sub_total": rec.get("sub_total") or 0,
           "total": rec.get("total") or 0}
    data = _invoice_xlsx_bytes(co, start, end, rec["number"], inv,
                               _company_bank(co),
                               due_weeks=rec.get("due_weeks"),
                               due_date=rec.get("due_date"),
                               issue_date=_rec_issue_date(rec))
    filename = f"{co['name']}_{rec['number']}.xlsx"
    return Response(
        data,
        mimetype="application/vnd.openxmlformats-officedocument"
                 ".spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f'attachment; filename="{filename}"'})


@bp.post("/<company>/invoices/<inv_id>/delete")
def delete_invoice(company, inv_id):
    """Delete one saved invoice (the frozen snapshot only). Live payroll
    data is untouched — the invoice can be regenerated by downloading
    its PDF again from the invoice page."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    before = len(DB.get("invoices", []))
    DB["invoices"] = [r for r in DB.get("invoices", [])
                      if not (r.get("id") == inv_id
                              and r.get("company") == co["name"])]
    if len(DB["invoices"]) < before:
        save_db()
        if _is_fetch():
            return _fetch_ok("Invoice deleted.")
        flash("Invoice deleted.")
    elif _is_fetch():
        return jsonify({"ok": False, "message": "Invoice not found."}), 404
    return redirect(url_for(".invoices_list", company=co["slug"]))


def _pdf_text(txt):
    """Make text safe for fpdf2 core fonts (latin-1 only).

    Position strings like "Helper \u2192 Foreman" (effective-dated rate
    change) and names with accents beyond latin-1 would otherwise raise
    FPDFUnicodeEncodingException and 500 the PDF download.
    """
    if txt is None:
        return ""
    s = str(txt)
    for a, b in (("\u2192", "->"), ("\u2014", "-"), ("\u2013", "-"),
                 ("\u00b7", "-"), ("\u2019", "'"), ("\u201c", '"'),
                 ("\u201d", '"')):
        s = s.replace(a, b)
    return s.encode("latin-1", "replace").decode("latin-1")


def _invoice_pdf_bytes(co, start, end, number, inv, bank,
                       fit_one_page=False, row_height=None,
                       letter_spacing=None, font_size=None,
                       due_weeks=None, due_date=None, issue_date=None):
    """Build the invoice PDF matching the Hanseong sheet format (Letter
    portrait, compact so a 20-worker invoice fits on one page): PRISM
    logo + blue Invoice title, contact block (email on the same line as
    the phone, to its right), dark-navy VENDOR / SHIP TO bars, P.O.
    table, items table (NO/DESCRIPTION/UNIT PRICE/UOM/QTY/TOTAL,
    Regular (RH) then Overtime (OT) per employee), Bank Account Details
    box + SUB TOTAL / FREIGHT / SHIPPING / HANDLING / TOTAL stack,
    Approved by with signature line. The (RH)/(OT) legend sits side by
    side on one line. The DPO reference footer is intentionally left
    out. The bottom section is ALWAYS pinned to the bottom of the page
    (its position is computed from the bottom margin upward), so a short
    invoice has the bank box + totals + approval at the very bottom and
    a long invoice never overlaps them; very long invoices flow to
    page 2. Top/bottom margins come from the company record
    (pdf_top_margin / pdf_bottom_margin, mm; defaults 5 / 5).
    fit_one_page: shrink the item rows just enough for the whole
    invoice to fit on one page, but never below the readable row
    floor (_invoice_row_floor, tied to the font size); if the rows
    cannot fit one page at that floor, the invoice flows to page 2
    instead of crushing the text."""
    from fpdf import FPDF

    NAVY = (10, 48, 65)
    BLUE = (51, 51, 153)
    LEFT = 17.8
    RIGHT = 197.8
    W = RIGHT - LEFT  # 180.0
    # Compact type: 8pt body, 4.5mm header rows, 3.6mm item rows, tight
    # section gaps — so a 20-worker invoice still fits on one page.
    # Per-download spacing options (invoice page PDF options):
    # row height (line spacing, mm), letter spacing (mm between
    # characters), body font size (pt). Blank/invalid = defaults;
    # values are clamped to sane ranges.
    BODY = _clamp_float(font_size, 8, 6, 11)
    # Readable floor, always enforced (fit or not, user value or
    # default): rows shorter than this make the text overlap.
    ROW_FLOOR = _invoice_row_floor(BODY)
    ROW = max(4.5, ROW_FLOOR)
    # Summary table reads bigger than the item rows (user request):
    # body + 2pt, with its own taller row so the text never overlaps.
    SUM_BODY = BODY + 2
    SUM_ROW = max(ROW, _invoice_row_floor(SUM_BODY))
    SUM_TITLE_H = 5.5
    DATA_ROW = _clamp_float(row_height, ROW_FLOOR, ROW_FLOOR, 8.0)
    LETTER_SPACING = _clamp_float(letter_spacing, 0, 0, 1.0)
    SECTION_GAP = 3.0  # blank gap before each extra company section
    PAGE_H = 279.4
    TOP = _pdf_margin(co.get("pdf_top_margin"), 5, 0, 20)
    BOTTOM_MARGIN = _pdf_margin(co.get("pdf_bottom_margin"), 5, 5, 30)
    if fit_one_page:
        # The items table runs from TOP+65 down to the bottom
        # section's top (yb2, computed the same way as below: the
        # 7-line bank box + approval block). Shrink the item rows
        # just enough to fit, but never below ROW_FLOOR: a long
        # combined invoice flows to page 2 at a readable height
        # instead of crushing every row onto one page.
        box_h = 4 + 3.4 * 7  # 7 bank lines, same as the bottom section
        yb2 = PAGE_H - BOTTOM_MARGIN - 7 - 6 - (box_h + 1)
        available = yb2 - (TOP + 65)
        distinct = {(ln.get("company") or "") for ln in inv["lines"]
                    if ln.get("company")}
        n_section = len(distinct) if len(distinct) > 1 else 0
        n_rows = (len(inv["lines"]) + len(inv["expenses"]) + n_section
                  + _group_heading_count(inv["lines"],
                                         co.get("name") or ""))
        excluded_h = 4 if inv.get("excluded") else 0
        gap_h = SECTION_GAP * max(0, n_section - 1)
        _summ = _invoice_summary(inv, co.get("name") or "")
        _n_summ = (len(_summ["rows"])
                   + (1 if _summ["combined"] else 0)
                   + (1 if _summ["grand"]["expense_total"] else 0))
        summary_h = 3 + SUM_TITLE_H + SUM_ROW * (1 + _n_summ)
        if n_rows > 0:
            fit_row = (available - ROW - excluded_h - gap_h
                       - summary_h) / n_rows
            DATA_ROW = max(ROW_FLOOR, min(DATA_ROW, fit_row))

    def money(v):
        # Negative amounts (discounts / deductions) read as -$2,500.00.
        if v < 0:
            return f"-${abs(v):,.2f}"
        return f"${v:,.2f}"

    def qty(v):
        return f"{v:.2f}"

    def md(d):
        return f"{d.month}/{d.day}"

    def mdy(d):
        return f"{d.month}/{d.day}/{d.year}"

    def fit_text(txt, avail, size=None, bold=False, min_size=6.5):
        """Shrink txt to fit avail mm, then ellipsis-truncate cleanly
        at min_size — a long name/position/expense must never spill
        into the next column or under the (RH)/(OT) tag. Returns
        (text, font_size); caller sets the font."""
        txt = _pdf_text(txt)
        size = BODY if size is None else size
        def width(t, sz):
            pdf.set_font("helvetica", "B" if bold else "", sz)
            return pdf.get_string_width(t) + LETTER_SPACING * len(t)
        while size > min_size and width(txt, size) > avail:
            size -= 0.5
        while txt and width(txt, size) > avail:
            txt = txt[:-4].rstrip() + "..." if len(txt) > 4 else ""
        return txt, size

    pdf = FPDF(orientation="P", unit="mm", format="Letter")
    pdf.set_auto_page_break(auto=True, margin=BOTTOM_MARGIN)
    pdf.set_margins(LEFT, TOP, 17.8)
    pdf.add_page()
    # Thin grid lines (0.1mm instead of the 0.2mm default).
    pdf.set_line_width(0.1)
    if LETTER_SPACING:
        pdf.set_char_spacing(LETTER_SPACING)

    # --- Top row: logo (left) + Invoice title (blue, right) ---
    logo_path = os.path.join(BASE_DIR, "static", "prism-logo.png")
    if os.path.exists(logo_path):
        pdf.image(logo_path, x=LEFT, y=TOP, w=46)
    pdf.set_xy(124, TOP + 0.5)
    pdf.set_font("helvetica", "B", 20)
    pdf.set_text_color(*BLUE)
    pdf.cell(60, 9, "Invoice", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)

    # --- Contact block (left) / NUMBER + CATEGORY + duration (right) ---
    # 4 mm line height. The email sits on the SAME line as the phone,
    # to its right — so the block is 4 lines, not 5.
    y0 = TOP + 13
    pdf.set_xy(LEFT, y0)
    pdf.set_font("helvetica", "B", BODY)
    pdf.cell(95, 4, INVOICE_COMPANY_NAME + ".", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("helvetica", "", BODY)
    pdf.cell(95, 4, INVOICE_SITE_ADDRESS, new_x="LMARGIN", new_y="NEXT")
    pdf.cell(95, 4, INVOICE_CONTACT_NAME, new_x="LMARGIN", new_y="NEXT")
    # Phone + email on one line: phone left, email right after it.
    phone_txt = f"Mobile: {INVOICE_CONTACT_PHONE}"
    pw = pdf.get_string_width(phone_txt)
    pdf.cell(pw, 4, phone_txt, new_x="RIGHT", new_y="TOP")
    pdf.cell(4, 4, "", new_x="RIGHT", new_y="TOP")
    pdf.set_text_color(*BLUE)
    pdf.set_font("helvetica", "U", BODY)
    pdf.cell(95 - pw - 4, 4, INVOICE_CONTACT_EMAIL,
            link=f"mailto:{INVOICE_CONTACT_EMAIL}",
            new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("helvetica", "", BODY)
    pdf.set_text_color(0, 0, 0)

    pdf.set_xy(115, y0)
    pdf.set_font("helvetica", "B", BODY)
    pdf.cell(83, 4, f"NUMBER : {number}", new_x="LMARGIN", new_y="NEXT")
    pdf.set_xy(115, y0 + 4)
    pdf.set_font("helvetica", "", BODY)
    cat = (co.get("category") or "").strip().replace(" / ", " ")
    pdf.cell(83, 4, _pdf_text(f"CATEGORY : {cat}"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_xy(115, y0 + 13)
    pdf.cell(83, 4, f"Payroll duration. ({md(start)}~{md(end)})",
            new_x="LMARGIN", new_y="NEXT")

    # --- VENDOR / SHIP TO dark bars (tight: right after the contact block) ---
    yb = TOP + 31
    pdf.set_fill_color(*NAVY)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("helvetica", "B", BODY)
    pdf.set_xy(LEFT, yb)
    pdf.cell(84, 6, " VENDOR", fill=True, new_x="RIGHT", new_y="TOP")
    pdf.set_xy(122, yb)
    pdf.cell(76, 6, " SHIP TO", fill=True, new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    # TO / COMPANY / ADDRESS (left) + ship-to value (right)
    pdf.set_xy(LEFT, yb + 6.5)
    pdf.set_font("helvetica", "B", BODY)
    pdf.cell(84, 4, "TO :", new_x="RIGHT", new_y="TOP")
    pdf.set_xy(122, yb + 6.5)
    _ship, _ship_sz = fit_text((co.get("ship_to") or "").strip(), 74)
    pdf.set_font("helvetica", "", _ship_sz)
    pdf.cell(76, 4, _ship, new_x="LMARGIN", new_y="NEXT")
    pdf.set_xy(LEFT, yb + 10.5)
    _vend, _vend_sz = fit_text(
        f"COMPANY : {_doc_vendor_name(co)}", 82, bold=True)
    pdf.set_font("helvetica", "B", _vend_sz)
    pdf.cell(84, 4, _vend, new_x="LMARGIN", new_y="NEXT")
    pdf.set_xy(LEFT, yb + 14.5)
    pdf.cell(84, 4, "ADDRESS :", new_x="LMARGIN", new_y="NEXT")

    # --- TEL NUM + RH/OT legend (side by side on ONE line) ---
    # TEL NUM is the vendor's phone: the company's own phone when set
    # (a lone "-" is a deliberate "no number yet" and shows as "-"),
    # otherwise the default number.
    tel_num = (co.get("phone") or "").strip() or INVOICE_TEL_NUM
    yt = TOP + 50
    pdf.set_xy(LEFT, yt)
    pdf.set_font("helvetica", "B", BODY)
    pdf.cell(60, 4, f"TEL NUM : {tel_num}",
            new_x="LMARGIN", new_y="NEXT")
    # (RH) and (OT) next to each other on the same line.
    pdf.set_xy(122, yt)
    pdf.set_font("helvetica", "", BODY)
    for legend in ("(RH) REGULAR HR.", "(OT) OVER TIME HR",
                   "(-N) NIGHT"):
        lw = pdf.get_string_width(legend)
        pdf.cell(lw, 4, legend, new_x="RIGHT", new_y="TOP")
        pdf.cell(3, 4, "", new_x="RIGHT", new_y="TOP")
    pdf.set_xy(LEFT, yt + 4)

    # --- P.O. table (tight: right after TEL NUM / legend) ---
    yp = TOP + 55
    po_cols = [("P.O. DATE", 45), ("REQUISITIONER", 45),
               ("DUE DATE", 30), ("F.O.B. POINT", 30),
               ("PROJECT NAME", 30)]
    pdf.set_xy(LEFT, yp)
    pdf.set_fill_color(*NAVY)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("helvetica", "B", BODY)
    for i, (label, cw) in enumerate(po_cols):
        last = i == len(po_cols) - 1
        pdf.cell(cw, ROW, _pdf_text(label), border=1, align="C", fill=True,
                new_x="LMARGIN" if last else "RIGHT",
                new_y="NEXT" if last else "TOP")
    pdf.set_text_color(0, 0, 0)
    pdf.set_font("helvetica", "", BODY)
    po_vals = [(f"{mdy(start)}~{mdy(end)}", 45, "C"),
               (INVOICE_CONTACT_NAME, 45, "C"),
               (_due_display(_issue_and_due(issue_date, due_weeks,
                                             due_date)[1]),
                30, "C"),
               ("", 30, "C"), ("", 30, "C")]
    pdf.set_x(LEFT)
    for i, (txt, cw, al) in enumerate(po_vals):
        last = i == len(po_vals) - 1
        pdf.cell(cw, ROW, _pdf_text(txt), border=1, align=al,
                new_x="LMARGIN" if last else "RIGHT",
                new_y="NEXT" if last else "TOP")

    # --- Items table (dark header; rows flow across pages if long) ---
    yi = TOP + 65
    cols = [("NO", 13.8, "C"), ("DESCRIPTION", 60.4, "C"),
            ("UNIT PRICE", 31.9, "C"), ("UOM", 14.8, "C"),
            ("QTY", 16.2, "C"), ("TOTAL", 42.9, "C")]
    pdf.set_xy(LEFT, yi)
    pdf.set_fill_color(*NAVY)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("helvetica", "B", BODY)
    for i, (label, cw, al) in enumerate(cols):
        last = i == len(cols) - 1
        pdf.cell(cw, ROW, _pdf_text(label), border=1, align=al, fill=True,
                new_x="LMARGIN" if last else "RIGHT",
                new_y="NEXT" if last else "TOP")
    pdf.set_text_color(0, 0, 0)
    pdf.set_font("helvetica", "", BODY)
    emp_no = 0
    seen_emp = set()
    cur_company = None
    cur_group = "unset"
    # Section rows only when the invoice actually spans two companies;
    # a single-company invoice carries its company on every line but
    # shows no section header.
    sections = _invoice_sections(inv)
    combined_pdf = len(sections) > 1
    section_i = -1
    for _li, line in enumerate(inv["lines"]):
        # Combined invoice: a blank gap + shaded section row (company
        # name and that company's subtotal) when the company changes,
        # so divisions never blur together. Single-company invoices
        # show no header and no gap.
        line_company = line.get("company") or ""
        if combined_pdf and line_company != cur_company:
            cur_company = line_company
            cur_group = "unset"
            section_i += 1
            if section_i > 0:
                pdf.set_x(LEFT)
                pdf.cell(W, SECTION_GAP, "", new_x="LMARGIN",
                         new_y="NEXT")
            pdf.set_font("helvetica", "B", BODY)
            pdf.set_fill_color(226, 232, 240)
            pdf.set_x(LEFT)
            pdf.cell(13.8, DATA_ROW, "", border=1, fill=True,
                    new_x="RIGHT", new_y="TOP")
            _sec, _sec_sz = fit_text(f" {line_company}", 58.4,
                                     bold=True)
            pdf.set_font("helvetica", "B", _sec_sz)
            pdf.cell(60.4, DATA_ROW, _sec, border=1,
                    fill=True, align="L", new_x="RIGHT", new_y="TOP")
            pdf.set_font("helvetica", "B", BODY)
            pdf.cell(31.9, DATA_ROW, "Subtotal", border=1, fill=True,
                    align="R", new_x="RIGHT", new_y="TOP")
            pdf.cell(14.8, DATA_ROW, "", border=1, fill=True,
                    new_x="RIGHT", new_y="TOP")
            pdf.cell(16.2, DATA_ROW, "", border=1, fill=True,
                    new_x="RIGHT", new_y="TOP")
            pdf.cell(42.9, DATA_ROW,
                     money(sections[section_i]["subtotal"]),
                     border=1, fill=True, align="R",
                     new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("helvetica", "", BODY)
        # Hanseong crew group heading (Group 1..4, then No Group for
        # anyone unassigned) when the group changes between
        # employees. Vacant slots have no employee, so no heading
        # for an empty group. Numbering A1.. runs through in order.
        _emp_key = (line_company, line["employee"])
        if _emp_key not in seen_emp:
            _group = _line_group(line, co.get("name") or "")
            if _group != cur_group:
                if _group is not None or cur_group not in ("unset", None):
                    pdf.set_font("helvetica", "B", BODY)
                    pdf.set_fill_color(241, 245, 249)
                    pdf.set_x(LEFT)
                    pdf.cell(13.8, DATA_ROW, "", border=1, fill=True,
                             new_x="RIGHT", new_y="TOP")
                    pdf.cell(60.4, DATA_ROW,
                             f" Group {_group}" if _group else " No Group",
                             border=1, fill=True, align="L",
                             new_x="RIGHT", new_y="TOP")
                    for _cw in (31.9, 14.8, 16.2, 42.9):
                        pdf.cell(_cw, DATA_ROW, "", border=1, fill=True,
                                 new_x="LMARGIN" if _cw == 42.9 else "RIGHT",
                                 new_y="NEXT" if _cw == 42.9 else "TOP")
                    pdf.set_font("helvetica", "", BODY)
                cur_group = _group
        # Type carries the rate segment: "Regular (Night) - Helper"
        # (position suffix after the middle dot). The tag must say
        # RH/OT (+ -N for night) and the description must show the
        # position, or a raise mid-period bills as identical OT rows.
        _raw_type = line.get("type") or ""
        if "\u00b7" in _raw_type:
            _base, _suffix = (part.strip()
                              for part in _raw_type.split("\u00b7", 1))
        else:
            _base, _suffix = _raw_type.strip(), ""
        _is_reg = _base.startswith("Regular")
        tag = ("(RH" if _is_reg else "(OT") + \
            ("-N)" if "(Night)" in _base else ")")
        desc = line["employee"] + (f" - {_suffix}" if _suffix else "")
        _key = (line_company, line["employee"])
        if _key not in seen_emp:
            seen_emp.add(_key)
            emp_no += 1
            no = f"A{emp_no}"
        else:
            no = ""
        _next = (inv["lines"][_li + 1]
                 if _li + 1 < len(inv["lines"]) else None)
        _same_next = bool(_next) and \
            (_next.get("company") or "", _next["employee"]) == _key
        # One worker's rows group together: top border on the first,
        # bottom on the last, no lines between them.
        bdr = ("LTR" if no else "LR") if _same_next else \
            ("LTBR" if no else "LBR")
        # NO
        pdf.set_x(LEFT)
        pdf.cell(13.8, DATA_ROW, no, border=bdr, align="C",
                new_x="RIGHT", new_y="TOP")
        # DESCRIPTION: name left, (RH)/(OT) right
        x_desc = pdf.get_x()
        y_row = pdf.get_y()
        # Description fits left of the tag cell (60.4 - 14 tag - pad):
        # shrink, then ellipsis-truncate — never under the tag.
        if _suffix:
            # Keep the position suffix whole (it is what distinguishes
            # the rate segments); truncate the name side instead.
            _avail = 60.4 - 14 - 1
            _desc, _desc_sz = fit_text(f" {desc}", _avail)
            if _desc.endswith("..."):
                _tail = f" - {_suffix}"
                _head = f" {line['employee']}"
                pdf.set_font("helvetica", "", _desc_sz)
                while _head and pdf.get_string_width(
                        _head + "..." + _tail) \
                        + LETTER_SPACING * len(_head + _tail) > _avail:
                    _head = _head[:-1].rstrip()
                _desc = _pdf_text(_head + "..." + _tail)
        else:
            _desc, _desc_sz = fit_text(f" {desc}", 60.4 - 14 - 1)
        pdf.set_font("helvetica", "", _desc_sz)
        pdf.cell(60.4, DATA_ROW, _desc, border=bdr, align="L",
                new_x="RIGHT", new_y="TOP")
        pdf.set_font("helvetica", "", BODY)
        # overlay the tag right-aligned inside the description column
        pdf.set_xy(x_desc + 60.4 - 14, y_row)
        pdf.cell(14, DATA_ROW, _pdf_text(tag), align="R", new_x="RIGHT", new_y="TOP")
        pdf.cell(31.9, DATA_ROW, money(line["unit"]), border=bdr, align="R",
                new_x="RIGHT", new_y="TOP")
        pdf.cell(14.8, DATA_ROW, "1", border=bdr, align="C",
                new_x="RIGHT", new_y="TOP")
        pdf.cell(16.2, DATA_ROW, qty(line["qty"]), border=bdr, align="R",
                new_x="RIGHT", new_y="TOP")
        pdf.cell(42.9, DATA_ROW, money(line["total"]), border=bdr, align="R",
                new_x="LMARGIN", new_y="NEXT")
    for ex in inv["expenses"]:
        pdf.set_x(LEFT)
        pdf.cell(13.8, DATA_ROW, "", border=1, new_x="RIGHT", new_y="TOP")
        _ex, _ex_sz = fit_text(f" {ex['description']}", 58.4)
        pdf.set_font("helvetica", "", _ex_sz)
        pdf.cell(60.4, DATA_ROW, _ex, border=1, align="L",
                new_x="RIGHT", new_y="TOP")
        pdf.set_font("helvetica", "", BODY)
        pdf.cell(31.9, DATA_ROW, money(ex["amount"]), border=1, align="R",
                new_x="RIGHT", new_y="TOP")
        pdf.cell(14.8, DATA_ROW, "1", border=1, align="C",
                new_x="RIGHT", new_y="TOP")
        pdf.cell(16.2, DATA_ROW, "1.00", border=1, align="R",
                new_x="RIGHT", new_y="TOP")
        pdf.cell(42.9, DATA_ROW, money(ex["amount"]), border=1, align="R",
                new_x="LMARGIN", new_y="NEXT")
    if inv["excluded"]:
        _exc, _exc_sz = fit_text(
            "Not billed: " + ", ".join(inv["excluded"]) + " - no rate.",
            W - 2, size=8)
        pdf.set_font("helvetica", "", _exc_sz)
        pdf.set_x(LEFT)
        pdf.cell(W, 4, _exc, new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("helvetica", "", BODY)

    # --- Summary table: per-company Regular / Overtime / Total
    # hours + amount, then the grand total (combined invoices).
    # Sits under the items; if it would run into the pinned bottom
    # section it moves to a fresh page with the bottom section. ---
    summary = _invoice_summary(inv, co.get("name") or "")
    if summary["rows"]:
        srows = list(summary["rows"])
        extra = []
        if summary["grand"]["expense_total"]:
            extra.append(("Expenses", None, None, None,
                          summary["grand"]["expense_total"]))
        if summary["combined"] or extra:
            g = summary["grand"]
            extra.append(("Grand Total", g["regular_hours"],
                          g["overtime_hours"], g["total_hours"],
                          g["total"]))
        sum_h = 3 + SUM_TITLE_H + SUM_ROW * (1 + len(srows) + len(extra))
        yb2_est = (PAGE_H - BOTTOM_MARGIN - 7 - 6
                   - ((4 + 3.4 * 7) + 1))
        if pdf.get_y() + sum_h > yb2_est:
            pdf.add_page()
        pdf.set_x(LEFT)
        pdf.cell(W, 3, "", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("helvetica", "B", SUM_BODY + 1)
        pdf.set_x(LEFT)
        pdf.cell(W, SUM_TITLE_H, "Summary", new_x="LMARGIN", new_y="NEXT")
        sum_cols = [("Company", 52, "L"), ("Regular Hours", 32, "R"),
                    ("Overtime Hours", 32, "R"),
                    ("Total Hours", 32, "R"), ("Billing Gross", 32, "R")]
        pdf.set_fill_color(*NAVY)
        pdf.set_text_color(255, 255, 255)
        pdf.set_x(LEFT)
        for i, (label, cw, al) in enumerate(sum_cols):
            last = i == len(sum_cols) - 1
            _lab, _lab_sz = fit_text(label, cw - 2, size=SUM_BODY,
                                     bold=True, min_size=8)
            pdf.set_font("helvetica", "B", _lab_sz)
            pdf.cell(cw, SUM_ROW, _lab, border=1, align="C", fill=True,
                     new_x="LMARGIN" if last else "RIGHT",
                     new_y="NEXT" if last else "TOP")
        pdf.set_text_color(0, 0, 0)

        def _sum_row(name, reg, ot, tot, amt, bold=False, fill=False):
            if fill:
                pdf.set_fill_color(226, 232, 240)
            _nm, _nm_sz = fit_text(f" {name}", 50, size=SUM_BODY,
                                   bold=bold, min_size=8)
            pdf.set_font("helvetica", "B" if bold else "", _nm_sz)
            pdf.set_x(LEFT)
            pdf.cell(52, SUM_ROW, _nm, border=1, fill=fill, align="L",
                     new_x="RIGHT", new_y="TOP")
            pdf.set_font("helvetica", "B" if bold else "", SUM_BODY)
            for val in (reg, ot, tot):
                pdf.cell(32, SUM_ROW, "" if val is None else qty(val),
                         border=1, fill=fill, align="R",
                         new_x="RIGHT", new_y="TOP")
            pdf.cell(32, SUM_ROW, money(amt), border=1, fill=fill,
                     align="R", new_x="LMARGIN", new_y="NEXT")

        for r in srows:
            _sum_row(r["company"], r["regular_hours"],
                     r["overtime_hours"], r["total_hours"],
                     r["amount"])
        for name, reg, ot, tot, amt in extra:
            _sum_row(name, reg, ot, tot, amt,
                     bold=(name == "Grand Total"),
                     fill=(name == "Grand Total"))
        pdf.set_font("helvetica", "", BODY)

    # --- Bottom section: ALWAYS pinned to the page bottom. ---
    # Its top (yb2) is computed from the bottom margin upward:
    # approval underline at PAGE_H - BOTTOM_MARGIN, approval text 7mm
    # above it, a 6mm gap, then the bank box. The table is filled down
    # to yb2, so a short invoice has the bottom at the very bottom and
    # a long invoice never overlaps it. If the table runs past yb2 on
    # this page, the bottom moves to a fresh page (also pinned).
    bank_lines = [
        ("Bank Name: ", bank["bank"]),
        ("Branch Name: ", bank["branch"]),
        ("Bank Telephone No.: ", bank.get("telephone") or ""),
        ("Account Name: ", bank["account_name"]),
        ("Routing #: ", bank["routing"]),
        ("Account #: ", bank["account"]),
        ("Zelle: ", bank.get("zelle") or ""),
    ]
    box_h = 4 + 3.4 * len(bank_lines)
    approval_underline_y = PAGE_H - BOTTOM_MARGIN
    ya = approval_underline_y - 7
    yb2 = ya - 6 - (box_h + 1)
    y_after = pdf.get_y()
    if y_after > yb2:
        # Table runs past where the bottom must start: fresh page.
        pdf.add_page()
        y_after = pdf.get_y()
    # (No border is drawn in the empty space between the table and
    # the bottom section: it stays blank white, so the bottom sits at
    # the very bottom of the page with no stray grid lines.)
    # Bank box (left)
    pdf.set_xy(LEFT + 2, yb2)
    pdf.set_font("helvetica", "BU", BODY)
    pdf.cell(76, 4, "Bank Account Details:", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("helvetica", "", 8)
    for label, val in bank_lines:
        pdf.set_x(LEFT + 2)
        pdf.set_font("helvetica", "B", 8)
        lw = pdf.get_string_width(label)
        pdf.cell(lw, 3.4, _pdf_text(label), new_x="RIGHT", new_y="TOP")
        pdf.set_font("helvetica", "", 8)
        pdf.cell(76 - lw, 3.4, _pdf_text(val), new_x="LMARGIN", new_y="NEXT")
    # box border around the bank block
    pdf.rect(LEFT, yb2, 80, box_h + 1, style="D")
    # Totals stack (right)
    pdf.set_xy(118, yb2)
    pdf.set_font("helvetica", "B", BODY)
    totals_rows = [
        ("SUB TOTAL", money(inv["sub_total"]), True),
        ("FREIGHT", "", False),
        ("SHIPPING", "", False),
        ("HANDLING", "", False),
        ("TOTAL", money(inv["total"]), True),
    ]
    for label, amt, bold in totals_rows:
        pdf.set_font("helvetica", "B" if bold else "", BODY)
        pdf.set_x(118)
        pdf.cell(37, ROW, label, border=1, align="R",
                new_x="RIGHT", new_y="TOP")
        pdf.cell(43, ROW, amt, border=1, align="R",
                new_x="LMARGIN", new_y="NEXT")

    # --- Approved by + signature line (pinned: underline at the
    # bottom margin) ---
    pdf.set_xy(LEFT, ya)
    pdf.set_font("helvetica", "B", BODY)
    appr = (f"Approved by Prism ME LLC. Chief Executive Officer "
            f"{APPROVED_BY}")
    tw = pdf.get_string_width(appr)
    cx = (LEFT + RIGHT - tw) / 2
    pdf.set_x(cx)
    pdf.cell(tw, 5, appr, new_x="LMARGIN", new_y="NEXT")
    pdf.line(cx, approval_underline_y, cx + tw, approval_underline_y)

    return bytes(pdf.output())

def _invoice_xlsx_bytes(co, start, end, number, inv, bank,
                        due_weeks=None, due_date=None, issue_date=None):
    """Build an editable Excel invoice mirroring the PDF.

    Every money/hour total is a live Excel formula, never a frozen
    value: each line TOTAL is =ROUND(UNIT PRICE*QTY,2), the Summary
    hours/Billing Gross are SUMIFS over the line rows (hidden helper
    columns G=Company, H=Regular/Overtime/Expense), and Labour /
    Expenses / Grand / SUB TOTAL / TOTAL all sum those cells. Editing
    a yellow UNIT PRICE or QTY cell (or the Due weeks / FREIGHT /
    SHIPPING / HANDLING cells) recalculates the whole invoice.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    NAVY = "0A3041"          # PDF header navy (10, 48, 65)
    BLUE = "333399"
    INPUT_FILL = PatternFill("solid", fgColor="FFF2CC")   # editable
    FORMULA_FILL = PatternFill("solid", fgColor="EAF1F8")  # auto-calc
    NAVY_FILL = PatternFill("solid", fgColor=NAVY)
    SECTION_FILL = PatternFill("solid", fgColor="E2E8F0")
    WHITE_BOLD = Font(bold=True, color="FFFFFF")
    BOLD = Font(bold=True)
    THIN = Side(style="thin", color="B0B7C3")
    BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    MONEY_FMT = '"$"#,##0.00'
    QTY_FMT = '#,##0.00'
    CENTER = Alignment(horizontal="center", vertical="center",
                       wrap_text=True)
    LEFT = Alignment(horizontal="left", vertical="center")
    RIGHT = Alignment(horizontal="right", vertical="center")

    wb = Workbook()
    # Recalculate on open so formulas show values immediately even
    # though openpyxl writes no cached results.
    wb.calculation.fullCalcOnLoad = True
    ws = wb.active
    ws.title = "Invoice"
    ws.sheet_properties.tabColor = NAVY
    widths = {"A": 10, "B": 50, "C": 16, "D": 10, "E": 14, "F": 18,
              "G": 22, "H": 14}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    # Helper columns drive the Summary SUMIFS; hidden, not printed.
    ws.column_dimensions["G"].hidden = True
    ws.column_dimensions["H"].hidden = True
    ws["G14"] = "Company"
    ws["H14"] = "Kind"

    def put(cell, value, font=None, fill=None, align=None, fmt=None,
            border=False):
        c = ws[cell]
        c.value = value
        if font:
            c.font = font
        if fill:
            c.fill = fill
        if align:
            c.alignment = align
        if fmt:
            c.number_format = fmt
        if border:
            c.border = BORDER
        return c

    def merge_put(rng, value, **kw):
        ws.merge_cells(rng)
        return put(rng.split(":")[0], value, **kw)

    def band(row, first, last, fill):
        for col in range(first, last + 1):
            c = ws.cell(row=row, column=col)
            c.fill = fill
            c.border = BORDER

    def md(d):
        return f"{d.month}/{d.day}"

    def mdy(d):
        return f"{d.month}/{d.day}/{d.year}"

    # --- Title / contact block (left) + NUMBER/CATEGORY (right) ---
    ws.row_dimensions[1].height = 30
    logo_path = os.path.join(BASE_DIR, "static", "prism-logo.png")
    if os.path.exists(logo_path):
        try:
            from openpyxl.drawing.image import Image as XLImage
            img = XLImage(logo_path)
            img.width, img.height = 170, 38
            ws.add_image(img, "A1")
        except Exception:  # noqa: BLE001 - logo is decoration only
            pass
    merge_put("D1:F1", "Invoice",
              font=Font(bold=True, size=20, color=BLUE), align=RIGHT)
    merge_put("A2:C2", INVOICE_COMPANY_NAME + ".", font=BOLD, align=LEFT)
    put("D2", "NUMBER :", font=BOLD, align=RIGHT)
    merge_put("E2:F2", number, font=BOLD, align=LEFT)
    merge_put("A3:C3", INVOICE_SITE_ADDRESS, align=LEFT)
    put("D3", "CATEGORY :", align=RIGHT)
    cat = (co.get("category") or "").strip().replace(" / ", " ")
    merge_put("E3:F3", cat, align=LEFT)
    merge_put("A4:C4", INVOICE_CONTACT_NAME, align=LEFT)
    put("D4", "Duration :", align=RIGHT)
    merge_put("E4:F4", f"({md(start)}~{md(end)})", align=LEFT)
    merge_put("A5:C5",
              f"Mobile: {INVOICE_CONTACT_PHONE}    "
              f"{INVOICE_CONTACT_EMAIL}", align=LEFT)
    # Due weeks is an editable input; the DUE DATE cell below is a
    # formula off the issue date, so changing 2 -> 3 moves the date
    # by a week.
    issue, due = _issue_and_due(issue_date, due_weeks, due_date)
    weeks_value = round((due - issue).days / 7, 2)
    if weeks_value == int(weeks_value):
        weeks_value = int(weeks_value)
    put("D5", "Due weeks :", align=RIGHT)
    put("E5", weeks_value, fill=INPUT_FILL, align=CENTER, border=True)
    put("F5", "Week(s)", align=LEFT)
    ws.row_dimensions[6].height = 6

    # --- VENDOR / SHIP TO ---
    merge_put("A7:C7", "VENDOR", font=WHITE_BOLD, fill=NAVY_FILL,
              align=LEFT)
    merge_put("D7:F7", "SHIP TO", font=WHITE_BOLD, fill=NAVY_FILL,
              align=LEFT)
    band(7, 1, 6, NAVY_FILL)
    merge_put("A8:C8", "TO :", font=BOLD, align=LEFT)
    merge_put("D8:F8", (co.get("ship_to") or "").strip(), align=LEFT)
    merge_put("A9:C9",
              f"COMPANY : {_doc_vendor_name(co)}",
              font=BOLD, align=LEFT)
    merge_put("A10:C10", "ADDRESS :", font=BOLD, align=LEFT)
    tel_num = (co.get("phone") or "").strip() or INVOICE_TEL_NUM
    merge_put("A11:C11", f"TEL NUM : {tel_num}", font=BOLD, align=LEFT)
    merge_put("D11:F11",
              "(RH) REGULAR HR.  (OT) OVER TIME HR  (-N) NIGHT",
              font=Font(size=9), align=LEFT)

    # --- P.O. table ---
    ws.row_dimensions[12].height = 28
    for rng, label in (("A12:B12", "P.O. DATE"),
                       ("C12:D12", "REQUISITIONER"),
                       ("E12:E12", "DUE DATE"),
                       ("F12:F12", "F.O.B. POINT / PROJECT NAME")):
        merge_put(rng, label, font=WHITE_BOLD, fill=NAVY_FILL,
                  align=CENTER)
    band(12, 1, 6, NAVY_FILL)
    merge_put("A13:B13", f"{mdy(start)}~{mdy(end)}", align=CENTER)
    merge_put("C13:D13", INVOICE_CONTACT_NAME, align=CENTER)
    put("E13", f"=DATE({issue.year},{issue.month},{issue.day})+$E$5*7",
        fill=FORMULA_FILL, align=CENTER, fmt="mm/dd/yyyy")
    put("F13", "", align=CENTER)
    band(13, 1, 6, PatternFill(fill_type=None))

    # --- Items table ---
    for col, label in enumerate(
            ("NO", "DESCRIPTION", "UNIT PRICE", "UOM", "QTY", "TOTAL"),
            start=1):
        c = ws.cell(row=14, column=col, value=label)
        c.font = WHITE_BOLD
        c.fill = NAVY_FILL
        c.alignment = CENTER
        c.border = BORDER

    sections = _invoice_sections(inv)
    combined = len(sections) > 1
    row = 15
    item_first = row
    section_rows = []       # (row, company) subtotal formulas filled later
    emp_no = 0
    seen_emp = set()
    cur_group = "unset"
    for section in sections:
        cur_group = "unset"
        if combined:
            put(f"B{row}", section["company"], font=BOLD, align=LEFT)
            put(f"C{row}", "Subtotal", font=BOLD, align=RIGHT)
            section_rows.append((row, section["company"]))
            band(row, 1, 6, SECTION_FILL)
            row += 1
        for line in section["lines"]:
            raw_type = line.get("type") or ""
            if "\u00b7" in raw_type:
                base, suffix = (p.strip()
                                for p in raw_type.split("\u00b7", 1))
            else:
                base, suffix = raw_type.strip(), ""
            is_reg = base.startswith("Regular")
            tag = ("(RH" if is_reg else "(OT") + \
                ("-N)" if "(Night)" in base else ")")
            desc = line["employee"] + (f" - {suffix}" if suffix else "")
            key = (line.get("company") or "", line["employee"])
            if key not in seen_emp:
                _group = _line_group(line, co.get("name") or "")
                if _group != cur_group:
                    if _group is not None or cur_group not in (
                            "unset", None):
                        put(f"B{row}",
                            f"Group {_group}" if _group else "No Group",
                            font=BOLD, align=LEFT)
                        band(row, 1, 6, PatternFill(
                            "solid", fgColor="F1F5F9"))
                        row += 1
                    cur_group = _group
                seen_emp.add(key)
                emp_no += 1
                no = f"A{emp_no}"
            else:
                no = ""
            put(f"A{row}", no, align=CENTER, border=True)
            put(f"B{row}", f"{desc}    {tag}", align=LEFT, border=True)
            put(f"C{row}", float(line.get("unit") or 0),
                fill=INPUT_FILL, align=RIGHT, fmt=MONEY_FMT, border=True)
            put(f"D{row}", 1, align=CENTER, border=True)
            put(f"E{row}", float(line.get("qty") or 0),
                fill=INPUT_FILL, align=RIGHT, fmt=QTY_FMT, border=True)
            put(f"F{row}", f"=ROUND(C{row}*E{row},2)",
                fill=FORMULA_FILL, align=RIGHT, fmt=MONEY_FMT,
                border=True)
            ws[f"G{row}"] = line.get("company") or co.get("name") or ""
            ws[f"H{row}"] = "Regular" if is_reg else "Overtime"
            row += 1
    for ex in inv.get("expenses") or []:
        put(f"A{row}", "", align=CENTER, border=True)
        put(f"B{row}", ex.get("description") or "", align=LEFT,
            border=True)
        put(f"C{row}", float(ex.get("amount") or 0), fill=INPUT_FILL,
            align=RIGHT, fmt=MONEY_FMT, border=True)
        put(f"D{row}", 1, align=CENTER, border=True)
        put(f"E{row}", 1, fill=INPUT_FILL, align=RIGHT, fmt=QTY_FMT,
            border=True)
        put(f"F{row}", f"=ROUND(C{row}*E{row},2)", fill=FORMULA_FILL,
            align=RIGHT, fmt=MONEY_FMT, border=True)
        ws[f"G{row}"] = ""
        ws[f"H{row}"] = "Expense"
        row += 1
    item_last = row - 1
    if item_last < item_first:
        # No lines at all: keep one blank row so the SUMIFS ranges
        # below stay valid and simply total 0.
        item_last = item_first
        row = item_first + 1
    g_rng = f"$G${item_first}:$G${item_last}"
    h_rng = f"$H${item_first}:$H${item_last}"
    e_rng = f"$E${item_first}:$E${item_last}"
    f_rng = f"$F${item_first}:$F${item_last}"
    for srow, scompany in section_rows:
        put(f"F{srow}", f'=SUMIF({g_rng},B{srow},{f_rng})', font=BOLD,
            fill=SECTION_FILL, align=RIGHT, fmt=MONEY_FMT, border=True)
    if inv.get("excluded"):
        merge_put(f"A{row}:F{row}",
                  "Not billed: " + ", ".join(inv["excluded"])
                  + " - no rate.",
                  font=Font(italic=True, size=9, color="64748B"),
                  align=LEFT)
        row += 1

    # --- Labour / Expenses totals (formulas over the line rows) ---
    labour_row = row
    merge_put(f"A{row}:E{row}", "Labour Total", font=BOLD, align=RIGHT)
    put(f"F{row}",
        f'=SUMIF({h_rng},"Regular",{f_rng})'
        f'+SUMIF({h_rng},"Overtime",{f_rng})',
        font=BOLD, fill=FORMULA_FILL, align=RIGHT, fmt=MONEY_FMT,
        border=True)
    band(row, 1, 5, PatternFill(fill_type=None))
    row += 1
    expense_row = row
    merge_put(f"A{row}:E{row}", "Expenses Total", align=RIGHT)
    put(f"F{row}", f'=SUMIF({h_rng},"Expense",{f_rng})',
        fill=FORMULA_FILL, align=RIGHT, fmt=MONEY_FMT, border=True)
    band(row, 1, 5, PatternFill(fill_type=None))
    row += 2

    # --- Summary: per-company hours + Billing Gross, all SUMIFS ---
    merge_put(f"A{row}:F{row}", "Summary",
              font=Font(bold=True, size=13), align=LEFT)
    row += 1
    sum_head = row
    merge_put(f"A{row}:B{row}", "Company", font=WHITE_BOLD,
              fill=NAVY_FILL, align=CENTER)
    for col, label in ((3, "Regular Hours"), (4, "Overtime Hours"),
                       (5, "Total Hours"), (6, "Billing Gross")):
        c = ws.cell(row=row, column=col, value=label)
        c.font = WHITE_BOLD
        c.fill = NAVY_FILL
        c.alignment = CENTER
        c.border = BORDER
    band(row, 1, 6, NAVY_FILL)
    row += 1
    summary = _invoice_summary(inv, co.get("name") or "")
    sum_rows = summary["rows"] or [{"company": co.get("name") or ""}]
    sum_first = row
    for s in sum_rows:
        merge_put(f"A{row}:B{row}", s["company"], align=LEFT)
        put(f"C{row}",
            f'=SUMIFS({e_rng},{g_rng},$A{row},{h_rng},"Regular")',
            fill=FORMULA_FILL, align=RIGHT, fmt=QTY_FMT, border=True)
        put(f"D{row}",
            f'=SUMIFS({e_rng},{g_rng},$A{row},{h_rng},"Overtime")',
            fill=FORMULA_FILL, align=RIGHT, fmt=QTY_FMT, border=True)
        put(f"E{row}", f"=C{row}+D{row}", fill=FORMULA_FILL,
            align=RIGHT, fmt=QTY_FMT, border=True)
        put(f"F{row}", f'=SUMIF({g_rng},$A{row},{f_rng})',
            fill=FORMULA_FILL, align=RIGHT, fmt=MONEY_FMT, border=True)
        band(row, 1, 2, PatternFill(fill_type=None))
        row += 1
    if inv.get("expenses"):
        merge_put(f"A{row}:B{row}", "Expenses", align=LEFT)
        for col in "CDE":
            put(f"{col}{row}", None, border=True)
        put(f"F{row}", f"=F{expense_row}", fill=FORMULA_FILL,
            align=RIGHT, fmt=MONEY_FMT, border=True)
        band(row, 1, 2, PatternFill(fill_type=None))
        row += 1
    sum_last = row - 1
    merge_put(f"A{row}:B{row}", "Grand Total", font=BOLD, align=LEFT)
    for col in "CDE":
        put(f"{col}{row}", f"=SUM({col}{sum_first}:{col}{sum_last})",
            font=BOLD, fill=SECTION_FILL, align=RIGHT, fmt=QTY_FMT,
            border=True)
    put(f"F{row}", f"=SUM(F{sum_first}:F{sum_last})", font=BOLD,
        fill=SECTION_FILL, align=RIGHT, fmt=MONEY_FMT, border=True)
    band(row, 1, 2, SECTION_FILL)
    grand_row = row
    row += 2

    # --- Bank details (left) + SUB TOTAL..TOTAL stack (right) ---
    bank_lines = [
        ("Bank Name: ", bank["bank"]),
        ("Branch Name: ", bank["branch"]),
        ("Bank Telephone No.: ", bank.get("telephone") or ""),
        ("Account Name: ", bank["account_name"]),
        ("Routing #: ", bank["routing"]),
        ("Account #: ", bank["account"]),
        ("Zelle: ", bank.get("zelle") or ""),
    ]
    merge_put(f"A{row}:C{row}", "Bank Account Details:",
              font=Font(bold=True, underline="single"), align=LEFT)
    totals_top = row
    row += 1
    for label, val in bank_lines:
        merge_put(f"A{row}:C{row}", f"{label}{val}",
                  font=Font(size=9), align=LEFT)
        row += 1
    # Totals stack beside the bank box; FREIGHT/SHIPPING/HANDLING are
    # yellow inputs (blank = 0) and TOTAL sums them with SUB TOTAL.
    stack = [("SUB TOTAL", f"=F{grand_row}", False, True),
             ("FREIGHT", None, True, False),
             ("SHIPPING", None, True, False),
             ("HANDLING", None, True, False)]
    trow = totals_top
    sub_row = trow
    for label, formula, is_input, bold in stack:
        merge_put(f"D{trow}:E{trow}", label,
                  font=BOLD if bold else None, align=RIGHT)
        put(f"F{trow}", formula,
            font=BOLD if bold else None,
            fill=INPUT_FILL if is_input else FORMULA_FILL,
            align=RIGHT, fmt=MONEY_FMT, border=True)
        band(trow, 4, 5, PatternFill(fill_type=None))
        trow += 1
    merge_put(f"D{trow}:E{trow}", "TOTAL", font=BOLD, align=RIGHT)
    put(f"F{trow}", f"=F{sub_row}+SUM(F{sub_row + 1}:F{trow - 1})",
        font=BOLD, fill=FORMULA_FILL, align=RIGHT, fmt=MONEY_FMT,
        border=True)
    band(trow, 4, 5, PatternFill(fill_type=None))
    row = max(row, trow + 1) + 1
    merge_put(f"A{row}:F{row}",
              f"Approved by Prism ME LLC. Chief Executive Officer "
              f"{APPROVED_BY}", align=CENTER)
    last_row = row

    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_LETTER
    ws.page_setup.fitToWidth = 1
    # Short invoices fit one page like the PDF; long ones flow.
    ws.page_setup.fitToHeight = 1 if last_row <= 48 else 0
    ws.page_margins.left = ws.page_margins.right = 0.35
    ws.page_margins.top = ws.page_margins.bottom = 0.45
    ws.print_area = f"A1:F{last_row}"
    ws.print_title_rows = "14:14"

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _hours_pdf_bytes(co, start, end, result):
    """Build the Payroll Recap PDF for one company + period from a
    compute_payroll result (rows carry days / days_ot; result carries
    days + weekdays). One week per page."""
    from fpdf import FPDF
    from datetime import date as _date, timedelta

    LEFT = 10.0
    RIGHT = 269.4
    PAGE_H = 215.9
    TOP = 10.0
    BOTTOM = 10.0
    ROW_H = 8.0
    TITLE_H = 8.0
    # Column widths (mm). Day columns fill the remaining width.
    NAME_W = 34.0  # truncated long name fits at 8pt
    SHIFT_W = 22.0  # '8PM-4AM (Night)' fits at 7pt (19.1mm)
    POS_W = 30.0  # 'Superintendent -> Supervisor' shrinks to 6pt
    WTOTAL_W = 17.0
    REG_W = 16.0
    OT_W = 16.0
    INVREG_W = 16.0
    INVOT_W = 16.0
    INVTOT_W = 19.0
    FIXED_W = (NAME_W + SHIFT_W + POS_W + WTOTAL_W + REG_W + OT_W
               + INVREG_W + INVOT_W + INVTOT_W)
    DAY_W = (RIGHT - LEFT - FIXED_W) / 7.0
    HIGHLIGHT = (214, 234, 248)
    RED = (220, 0, 0)
    NAVY = (10, 48, 65)
    MUTED = (100, 116, 139)

    def hrs1(v):
        """Hours with at least one decimal ('8.0', '11.5', '10.75')."""
        if v is None or v == 0:
            return ""
        s = f"{v:.2f}".rstrip("0")
        if s.endswith("."):
            s += "0"
        return s

    def hrs2(v):
        """Hours with two decimals ('40.00', '7.50')."""
        if v is None:
            return ""
        return f"{v:.2f}"

    def money(v):
        """Money with $ and commas ('$2,818.75')."""
        if v is None:
            return ""
        return f"${v:,.2f}"

    def mdy_short(d):
        """MM/DD for the first date of the pay-period label."""
        return d.strftime("%m/%d")

    def mdy_short_y(d):
        """MM/DD/YY for the second date of the pay-period label."""
        return d.strftime("%m/%d/%y")

    days = result["days"]
    weekdays = result["weekdays"]
    rows = sorted(result["rows"],
                  key=lambda r: payroll_row_sort_key(r, co["name"]))

    pdf = FPDF(orientation="L", unit="mm", format="Letter")
    pdf.set_auto_page_break(auto=False)
    pdf.set_margins(LEFT, TOP, 10.0)
    pdf.set_line_width(0.1)

    # Column x positions (fixed layout; day columns use DAY_W).
    # Order: NAME, SHIFT, POSITION, MON..SUN, WEEK TOTAL, REG, OT,
    # INV REG, INV OT, INV TOTAL.
    def col_x(i):
        """(x, width) for column i of the recap table."""
        x = LEFT
        widths = [NAME_W, SHIFT_W, POS_W]
        widths += [DAY_W] * 7
        widths += [WTOTAL_W, REG_W, OT_W, INVREG_W, INVOT_W, INVTOT_W]
        for j in range(i):
            x += widths[j]
        return x, widths[i]

    def put_text(x, y, w, txt, align="R", size=8, bold=False,
                 color=(0, 0, 0)):
        """Draw txt on one line, baseline at y, horizontally placed
        inside [x, x+w] by align."""
        txt = _pdf_text(txt)
        if not txt:
            return
        pdf.set_text_color(*color)
        # Never overlap neighbour columns: shrink font, then
        # truncate with ellipsis if still too wide.
        while size > 5:
            pdf.set_font("helvetica", "B" if bold else "", size)
            if pdf.get_string_width(txt) <= w - 1.5:
                break
            size -= 0.5
        pdf.set_font("helvetica", "B" if bold else "", size)
        while txt and pdf.get_string_width(txt) > w - 1.5:
            txt = txt[:-4].rstrip() + "..." if len(txt) > 4 else ""
        tw = pdf.get_string_width(txt)
        if align == "R":
            tx = x + w - 1.0 - tw
        elif align == "C":
            tx = x + (w - tw) / 2.0
        else:
            tx = x + 1.0
        pdf.text(tx, y, txt)

    def cell(x, y, w, txt, align="R", size=8, bold=False,
             color=(0, 0, 0), fill=None):
        """A bordered ROW_H cell with a single vertically-centered line."""
        if fill is not None:
            pdf.set_fill_color(*fill)
            pdf.rect(x, y, w, ROW_H, style="F")
        pdf.rect(x, y, w, ROW_H)
        put_text(x, y + 5.3, w, txt, align=align, size=size, bold=bold,
                 color=color)

    def _is_night(shift):
        """True for a night shift: the text says 'night', or the shift
        spans midnight (starts PM, ends AM, e.g. '7PM-7AM')."""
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

    def _parse_day(s):
        return _date.fromisoformat(s)

    def _week_label(n):
        return f"WEEK {n} (HOURS)"

    def draw_week_page(week_days, week_no):
        """One week's Payroll Recap page. week_days are the dates of
        this week within the period."""
        first = _parse_day(week_days[0])
        last = _parse_day(week_days[-1])
        pay_period = f"{mdy_short(first)}-{mdy_short_y(last)}"
        pdf.add_page()
        y = TOP
        # Prismxe logo, centered at the top.
        logo_path = os.path.join(BASE_DIR, "static", "prism-logo.png")
        if os.path.exists(logo_path):
            logo_w = 40.0
            logo_h = logo_w * 130.0 / 484.0
            pdf.image(logo_path, x=LEFT + (RIGHT - LEFT - logo_w) / 2.0,
                      y=y, w=logo_w)
            y += logo_h + 2.0
        # Title row: 'Payroll Recap' left, 'PAY PERIOD: ...' right.
        pdf.set_xy(LEFT, y)
        pdf.set_font("helvetica", "B", 14)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(0, TITLE_H, "Payroll Recap", new_x="LMARGIN",
                new_y="NEXT")
        put_text(LEFT, y + 5.5, RIGHT - LEFT,
                 f"PAY PERIOD: {pay_period}", align="R", size=11,
                 bold=True)
        y += TITLE_H + 2.0
        # Group header row (row 1) + column header row (row 2).
        # The three INVOICE columns are tall cells spanning both rows.
        hdr1_y = y
        hdr2_y = y + ROW_H
        # EMPLOYEE NAME spans NAME+SHIFT+POSITION.
        x0, _ = col_x(0)
        x1, _ = col_x(3)
        pdf.rect(x0, hdr1_y, x1 - x0, ROW_H)
        put_text(x0, hdr1_y + 5.3, x1 - x0, "EMPLOYEE NAME",
                 align="C", size=8, bold=True)
        # WEEK N (HOURS) spans the day columns + WEEK TOTAL.
        x0, _ = col_x(3)
        x1, _ = col_x(11)
        pdf.rect(x0, hdr1_y, x1 - x0, ROW_H)
        put_text(x0, hdr1_y + 5.3, x1 - x0, _week_label(week_no),
                 align="C", size=8, bold=True)
        # TOTAL HOURS spans REG. TIME + OVER TIME.
        x0, _ = col_x(11)
        x1, _ = col_x(13)
        pdf.rect(x0, hdr1_y, x1 - x0, ROW_H)
        put_text(x0, hdr1_y + 5.3, x1 - x0, "TOTAL HOURS",
                 align="C", size=8, bold=True)
        # INVOICE columns: tall cells spanning both header rows.
        inv_labels = ["INVOICE RATE (REG)", "INVOICE RATE (OT)",
                      "INVOICE TOTAL"]
        for k, label in enumerate(inv_labels):
            x, w = col_x(13 + k)
            fill = HIGHLIGHT if k == 2 else None
            if fill is not None:
                pdf.set_fill_color(*fill)
                pdf.rect(x, hdr1_y, w, 2 * ROW_H, style="F")
            pdf.rect(x, hdr1_y, w, 2 * ROW_H)
            # Center the (possibly two-line) label in the tall cell,
            # shrinking the font so no line crosses the cell border
            # ("RATE (REG)" at 8pt is wider than its 16mm column).
            pdf.set_text_color(0, 0, 0)
            words = label.split()
            size = 8
            while size > 5:
                pdf.set_font("helvetica", "B", size)
                if pdf.get_string_width(label) <= w - 2:
                    lines = [label]
                    break
                line1 = ""
                for wd in words:
                    trial = (line1 + " " + wd).strip()
                    if pdf.get_string_width(trial) <= w - 2:
                        line1 = trial
                    else:
                        break
                line2 = label[len(line1):].strip()
                lines = [line1, line2] if line2 else [line1]
                if all(pdf.get_string_width(ln) <= w - 2
                       for ln in lines):
                    break
                size -= 0.5
            pdf.set_font("helvetica", "B", size)
            if len(lines) == 1:
                tw = pdf.get_string_width(lines[0])
                pdf.text(x + (w - tw) / 2.0, hdr1_y + ROW_H + 1.5,
                         lines[0])
            else:
                for li, ln in enumerate(lines):
                    tw = pdf.get_string_width(ln)
                    pdf.text(x + (w - tw) / 2.0,
                             hdr1_y + ROW_H - 0.5 + li * 5.0, ln)
        # Column header row (row 2): NAME / SHIFT / POSITION / days /
        # WEEK TOTAL / REG. TIME / OVER TIME.
        col_labels = ["NAME", "SHIFT", "POSITION"]
        for j, lab in enumerate(col_labels):
            x, w = col_x(j)
            cell(x, hdr2_y, w, lab, align="C", size=8, bold=True)
        for j, d in enumerate(week_days):
            x, w = col_x(3 + j)
            pdf.rect(x, hdr2_y, w, ROW_H)
            put_text(x, hdr2_y + 3.3, w, weekdays.get(d, ""),
                     align="C", size=7, color=MUTED)
            put_text(x, hdr2_y + 7.3, w, str(_parse_day(d).day),
                     align="C", size=8, bold=True, color=RED)
        for j, lab in enumerate(["WEEK TOTAL", "REG. TIME",
                                 "OVER TIME"]):
            x, w = col_x(10 + j)
            cell(x, hdr2_y, w, lab, align="C", size=7, bold=True)
        y = hdr2_y + ROW_H
        # Data rows + column totals.
        day_tot = {d: 0.0 for d in week_days}
        wtotal_sum = 0.0
        reg_sum = 0.0
        ot_sum = 0.0
        inv_sum = 0.0
        for r in rows:
            w_tot = 0.0
            w_ot = 0.0
            for d in week_days:
                t = r["days"].get(d) or 0.0
                o = r["days_ot"].get(d) or 0.0
                day_tot[d] += t
                w_tot += t
                w_ot += o
            w_reg = round(w_tot - w_ot, 2)
            wtotal_sum += w_tot
            reg_sum += w_reg
            ot_sum += w_ot
            br = r.get("billing")
            if br is not None:
                br = float(br)
            bn = r.get("billing_night")
            bn = float(bn) if bn is not None else None
            if br is None:
                inv_reg = inv_ot = inv_tot = None
            else:
                # Exact per-day billing (night days at night rate).
                detail = r.get("days_detail") or {}
                wk = [detail[d] for d in week_days if d in detail]
                night_h = sum(x["reg_night"] + x["ot_night"]
                              for x in wk)
                day_h = sum(x["reg_day"] + x["ot_day"] for x in wk)
                if wk and all("billing" in x for x in wk):
                    inv_tot = round(sum((x.get("billing") or 0)
                                        for x in wk), 2)
                else:
                    inv_tot = round(w_reg * br + w_ot * br * 1.5, 2)
                # Distinct rates actually billed this week (rate
                # change mid-week shows both, e.g. "35/50").
                wk_rates = []
                for x in wk:
                    for key, hrs in (("billing_rate",
                                      x["reg_day"] + x["ot_day"]),
                                     ("billing_night_rate",
                                      x["reg_night"] + x["ot_night"])):
                        v = x.get(key)
                        if v is None and key == "billing_night_rate":
                            v = x.get("billing_rate")
                        if hrs and v is not None \
                                and float(v) not in wk_rates:
                            wk_rates.append(float(v))
                if len(wk_rates) > 1:
                    inv_reg = "/".join(f"{v:.0f}" for v in wk_rates)
                    inv_ot = "/".join(f"{v * 1.5:.0f}"
                                       for v in wk_rates)
                elif bn is not None and bn != br and night_h and day_h:
                    inv_reg = f"{br:.0f}/{bn:.0f}"
                    inv_ot = f"{br * 1.5:.0f}/{bn * 1.5:.0f}"
                elif bn is not None and bn != br and night_h:
                    inv_reg = bn
                    inv_ot = round(bn * 1.5, 2)
                else:
                    inv_reg = br
                    inv_ot = round(br * 1.5, 2)
                inv_sum += inv_tot
            # NAME
            x, w = col_x(0)
            label = (r["employee"] if len(r["employee"]) <= 21
                     else r["employee"][:20] + "...")
            cell(x, y, w, label, align="L", size=8)
            # SHIFT / POSITION from the employee's rate row. A night
            # shift cell is light blue, like the recap sheet. 7pt so a long
            # shift ("8PM-4AM (Night)") fits the column.
            shift = r.get("shift") or ""
            position = r.get("position") or ""
            x, w = col_x(1)
            cell(x, y, w, shift, align="C", size=7,
                 fill=HIGHLIGHT if _is_night(shift) else None)
            x, w = col_x(2)
            cell(x, y, w, position, align="C", size=7)
            # Day cells: total hours ('-' when not worked).
            for j, d in enumerate(week_days):
                x, w = col_x(3 + j)
                t = r["days"].get(d) or 0.0
                cell(x, y, w, hrs1(t) if t else "-", align="C",
                     size=8)
            # WEEK TOTAL / REG. TIME / OVER TIME. Blank when the
            # employee did not work this week.
            x, w = col_x(10)
            cell(x, y, w, hrs1(w_tot) if w_tot else "", align="R",
                 size=8, bold=True)
            x, w = col_x(11)
            cell(x, y, w, hrs2(w_reg) if w_tot else "", align="R",
                 size=8)
            x, w = col_x(12)
            cell(x, y, w, hrs2(w_ot) if w_tot else "", align="R",
                 size=8)
            # INVOICE RATE (REG) / (OT) / TOTAL (TOTAL column light blue).
            # The rates show even with no hours; the total is blank.
            x, w = col_x(13)
            cell(x, y, w,
                 inv_reg if isinstance(inv_reg, str)
                 else money(inv_reg) if inv_reg is not None else "",
                 align="R", size=8)
            x, w = col_x(14)
            cell(x, y, w,
                 inv_ot if isinstance(inv_ot, str)
                 else money(inv_ot) if inv_ot is not None else "",
                 align="R", size=8)
            x, w = col_x(15)
            cell(x, y, w,
                 money(inv_tot) if (inv_tot is not None and w_tot)
                 else "", align="R", size=8, bold=True, fill=HIGHLIGHT)
            y += ROW_H
        # COLUMN TOTAL row (light blue).
        x, w = col_x(0)
        cell(x, y, w, "COLUMN TOTAL", align="L", size=8, bold=True,
             fill=HIGHLIGHT)
        for j in (1, 2):
            x, w = col_x(j)
            cell(x, y, w, "", align="C", size=8, fill=HIGHLIGHT)
        for j, d in enumerate(week_days):
            x, w = col_x(3 + j)
            cell(x, y, w, hrs1(day_tot[d]), align="C", size=8,
                 bold=True, fill=HIGHLIGHT)
        x, w = col_x(10)
        cell(x, y, w, hrs1(wtotal_sum), align="R", size=8, bold=True,
             fill=HIGHLIGHT)
        x, w = col_x(11)
        cell(x, y, w, hrs2(reg_sum), align="R", size=8, bold=True,
             fill=HIGHLIGHT)
        x, w = col_x(12)
        cell(x, y, w, hrs2(ot_sum), align="R", size=8, bold=True,
             fill=HIGHLIGHT)
        for j in (13, 14):
            x, w = col_x(j)
            cell(x, y, w, "", align="R", size=8, fill=HIGHLIGHT)
        x, w = col_x(15)
        cell(x, y, w, money(inv_sum), align="R", size=8, bold=True,
             fill=HIGHLIGHT)
        return y + ROW_H

    # Group the period's days into Mon-Sun weeks.
    weeks = []
    cur = []
    cur_monday = None
    for d in days:
        dd = _parse_day(d)
        monday = dd - timedelta(days=dd.weekday())
        if cur_monday is None or monday != cur_monday:
            if cur:
                weeks.append(cur)
            cur = [d]
            cur_monday = monday
        else:
            cur.append(d)
    if cur:
        weeks.append(cur)
    if not weeks:
        weeks = [[]]

    for i, w in enumerate(weeks, start=1):
        draw_week_page(w, i)

    return bytes(pdf.output())


def _hours_xlsx_bytes(co, start, end, company_results):
    """Editable Excel version of the Payroll Recap (Hours per Day)
    PDF: same layout, one sheet per Mon-Sun week — NAME / SHIFT /
    POSITION, day columns, WEEK TOTAL, REG. TIME, OVER TIME,
    INVOICE RATE (REG/OT) and INVOICE TOTAL, COLUMN TOTAL row.
    company_results is [(company, compute_payroll result), ...];
    with more than one company a COMPANY column is added so rows
    stay distinguishable. Hours/rates are numeric values; WEEK
    TOTAL, INVOICE TOTAL and COLUMN TOTAL are formulas so edits
    recalculate. No sheet protection."""
    from datetime import date as _date, timedelta

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    combined = len(company_results) > 1
    # Merge rows across companies, tagged, sorted like the page.
    rows = []
    for c, res in company_results:
        for r in res["rows"]:
            rows.append((c["name"], r))
    _co_order = {c["name"]: i for i, (c, _r) in enumerate(company_results)}
    rows.sort(key=lambda t: (_co_order.get(t[0], len(_co_order)),
                             payroll_row_sort_key(t[1], t[0])))
    days = company_results[0][1]["days"]
    weekdays = company_results[0][1]["weekdays"]

    # Group the period's days into Mon-Sun weeks (same as the PDF).
    weeks, cur, cur_monday = [], [], None
    for d in days:
        dd = _date.fromisoformat(d)
        monday = dd - timedelta(days=dd.weekday())
        if cur_monday is None or monday != cur_monday:
            if cur:
                weeks.append(cur)
            cur, cur_monday = [d], monday
        else:
            cur.append(d)
    if cur:
        weeks.append(cur)
    if not weeks:
        weeks = [[]]

    # Match the PDF exactly: Helvetica->Arial, 8pt body, 7pt
    # shift/position, black thin borders, light-blue HIGHLIGHT
    # (214,234,248), muted weekday (100,116,139), red day number.
    HIGHLIGHT = PatternFill("solid", fgColor="D6EAF8")
    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    bold = Font(name="Arial", size=8, bold=True)
    normal = Font(name="Arial", size=8)
    small = Font(name="Arial", size=7)
    muted = Font(name="Arial", size=8, color="000000")
    center = Alignment(horizontal="center", vertical="center",
                       wrap_text=True)
    right = Alignment(horizontal="right", vertical="center")
    left = Alignment(horizontal="left", vertical="center")
    HRS_FMT = '0.00'
    MONEY_FMT = '"$"#,##0.00'

    wb = Workbook()
    for wi, week_days in enumerate(weeks, start=1):
        ws = wb.active if wi == 1 else wb.create_sheet()
        ws.title = f"Week {wi}"
        ndays = len(week_days)
        # Column layout (1-based): NAME [COMPANY] SHIFT POSITION
        # days... WEEK TOTAL REG OT INV REG INV OT INV TOTAL
        c_name = 1
        c_company = 2 if combined else None
        c_shift = 3 if combined else 2
        c_pos = c_shift + 1
        c_day0 = c_pos + 1
        c_wtotal = c_day0 + ndays
        c_reg = c_wtotal + 1
        c_ot = c_reg + 1
        c_invreg = c_ot + 1
        c_invot = c_invreg + 1
        c_invtot = c_invot + 1
        ncols = c_invtot
        # PDF column widths (mm): NAME 34 SHIFT 22 POS 30 day ~10.5
        # WTOTAL 17 REG/OT 16 INVREG/INVOT 16 INVTOT 19.
        widths = {c_name: 29, c_shift: 12, c_pos: 20,
                  c_wtotal: 10.5, c_reg: 10, c_ot: 10,
                  c_invreg: 10, c_invot: 10, c_invtot: 12}
        if combined:
            widths[c_company] = 14
        for col in range(1, ncols + 1):
            ws.column_dimensions[get_column_letter(col)].width = \
                widths.get(col, 8)

        # Title rows.
        first = _date.fromisoformat(week_days[0]) if week_days else start
        last = _date.fromisoformat(week_days[-1]) if week_days else end
        pay_period = (f"{first.strftime('%m/%d')}-"
                      f"{last.strftime('%m/%d/%y')}")
        company_label = " + ".join(_doc_company_name(c)
                                     for c, _ in company_results)
        # PDF header: logo centered at top (40mm wide), then
        # 'Payroll Recap' 14pt bold left + PAY PERIOD 11pt bold right
        # on the same row. Company label kept in sheet title area
        # only when combined (PDF is single-company).
        ws.row_dimensions[1].height = 34
        logo_path = os.path.join(BASE_DIR, "static", "prism-logo.png")
        if os.path.exists(logo_path):
            from openpyxl.drawing.image import Image as XLImage
            img = XLImage(logo_path)
            anchor_col = get_column_letter(max(1, ncols // 2 - 1))
            img.anchor = f"{anchor_col}1"
            img.width = 151   # 40mm at 96dpi, same as PDF
            img.height = 41   # 40 * 130/484 mm
            ws.add_image(img)
        ws.row_dimensions[2].height = 23
        half = max(1, ncols // 2)
        ws.merge_cells(start_row=2, start_column=1, end_row=2,
                       end_column=half)
        title = "Payroll Recap" + (f" — {company_label}"
                                   if combined else "")
        t = ws.cell(row=2, column=1, value=title)
        t.font = Font(name="Arial", size=14, bold=True)
        t.alignment = Alignment(horizontal="left", vertical="center")
        ws.merge_cells(start_row=2, start_column=half + 1, end_row=2,
                       end_column=ncols)
        t = ws.cell(row=2, column=half + 1,
                    value=f"PAY PERIOD: {pay_period}")
        t.font = Font(name="Arial", size=11, bold=True)
        t.alignment = Alignment(horizontal="right", vertical="center")

        # Group header row (row 3) + column header row (row 4),
        # mirroring the PDF's two header rows.
        hdr1, hdr2 = 3, 4
        ws.row_dimensions[hdr1].height = 22.7
        ws.row_dimensions[hdr2].height = 22.7

        def group(c1, c2, label):
            if c2 > c1:
                ws.merge_cells(start_row=hdr1, start_column=c1,
                               end_row=hdr1, end_column=c2)
            cell = ws.cell(row=hdr1, column=c1, value=label)
            cell.font = bold
            cell.alignment = center
            for c in range(c1, c2 + 1):
                ws.cell(row=hdr1, column=c).border = border

        group(c_name, c_pos, "EMPLOYEE NAME")
        if ndays:
            group(c_day0, c_wtotal, f"WEEK {wi} (HOURS)")
        group(c_reg, c_ot, "TOTAL HOURS")
        for col, label in ((c_invreg, "INVOICE RATE (REG)"),
                           (c_invot, "INVOICE RATE (OT)"),
                           (c_invtot, "INVOICE TOTAL")):
            ws.merge_cells(start_row=hdr1, start_column=col,
                           end_row=hdr2, end_column=col)
            cell = ws.cell(row=hdr1, column=col, value=label)
            cell.font = bold
            cell.alignment = center
            for rr in (hdr1, hdr2):
                c = ws.cell(row=rr, column=col)
                c.border = border
                if col == c_invtot:
                    c.fill = HIGHLIGHT

        labels = {c_name: "NAME", c_shift: "SHIFT", c_pos: "POSITION",
                  c_wtotal: "WEEK TOTAL", c_reg: "REG. TIME",
                  c_ot: "OVER TIME"}
        if combined:
            labels[c_company] = "COMPANY"
        for col, label in labels.items():
            cell = ws.cell(row=hdr2, column=col, value=label)
            cell.font = bold
            cell.alignment = center
            cell.border = border
        for j, d in enumerate(week_days):
            from openpyxl.cell.rich_text import (CellRichText,
                                                 TextBlock)
            from openpyxl.cell.text import InlineFont
            cell = ws.cell(row=hdr2, column=c_day0 + j)
            cell.value = CellRichText(
                TextBlock(InlineFont(sz=7, color="64748B",
                                     rFont="Arial"),
                          weekdays.get(d, "") + "\n"),
                TextBlock(InlineFont(sz=8, b=True, color="DC0000",
                                     rFont="Arial"),
                          str(_date.fromisoformat(d).day)))
            cell.alignment = center
            cell.border = border

        # Data rows.
        r0 = hdr2 + 1
        for i, (company_name, r) in enumerate(rows):
            rr = r0 + i
            ws.row_dimensions[rr].height = 22.7
            w_tot = sum(r["days"].get(d) or 0.0 for d in week_days)
            w_ot = sum(r["days_ot"].get(d) or 0.0 for d in week_days)
            w_reg = round(w_tot - w_ot, 2)
            br = r.get("billing")
            br = float(br) if br is not None else None

            def put(col, value, font=normal, align=right, fmt=None,
                    fill=None):
                cell = ws.cell(row=rr, column=col, value=value)
                cell.font = font
                cell.alignment = align
                cell.border = border
                if fmt:
                    cell.number_format = fmt
                if fill is not None:
                    cell.fill = fill
                return cell

            put(c_name, r["employee"], align=left)
            if combined:
                put(c_company, company_name, font=small, align=left)
            shift = r.get("shift") or ""
            night = ("night" in shift.lower()
                     or ("pm" in shift.lower().split("-")[0]
                         and "am" in shift.lower().split("-")[-1]
                         and "-" in shift))
            put(c_shift, shift, font=small, align=center,
                fill=HIGHLIGHT if night else None)
            put(c_pos, r.get("position") or "", font=small,
                align=center)
            for j, d in enumerate(week_days):
                t = r["days"].get(d) or 0.0
                if t:
                    put(c_day0 + j, t, align=center, fmt='0.##')
                else:
                    put(c_day0 + j, "-", font=muted, align=center)
            if ndays:
                d1 = get_column_letter(c_day0)
                d2 = get_column_letter(c_day0 + ndays - 1)
                put(c_wtotal, f"=SUM({d1}{rr}:{d2}{rr})", font=bold,
                    fmt=HRS_FMT)
            else:
                put(c_wtotal, 0, font=bold, fmt=HRS_FMT)
            put(c_reg, w_reg if w_tot else None, fmt=HRS_FMT)
            put(c_ot, round(w_ot, 2) if w_tot else None, fmt=HRS_FMT)
            bn = r.get("billing_night")
            bn = float(bn) if bn is not None else None
            detail = r.get("days_detail") or {}
            wk = [detail[d] for d in week_days if d in detail]
            rd = sum(x["reg_day"] for x in wk)
            rn = sum(x["reg_night"] for x in wk)
            od = sum(x["ot_day"] for x in wk)
            on = sum(x["ot_night"] for x in wk)
            mixed = (bn is not None and br is not None and bn != br
                     and (rn + on) > 0 and (rd + od) > 0)
            night_only = (bn is not None and br is not None
                          and bn != br and (rn + on) > 0
                          and (rd + od) == 0)
            eff = bn if night_only else br
            put(c_invreg, eff, fmt=MONEY_FMT)
            put(c_invot, round(eff * 1.5, 2) if eff is not None
                else None, fmt=MONEY_FMT)
            wk_billing = [x.get("billing") for x in wk]
            rates_vary = len({(x.get("billing_rate"),
                               x.get("billing_night_rate"))
                              for x in wk}) > 1
            if br is not None and w_tot and rates_vary and wk \
                    and all(v is not None for v in wk_billing):
                # Rate change in this week: exact total from per-day
                # billing; rate columns show latest, comment lists all.
                from openpyxl.comments import Comment
                seen = []
                for x in wk:
                    for v in (x.get("billing_rate"),
                              x.get("billing_night_rate")):
                        if v is not None and float(v) not in seen:
                            seen.append(float(v))
                ws.cell(row=rr, column=c_invreg).comment = Comment(
                    "Rates this week: "
                    + " / ".join(f"${v:.2f}" for v in seen)
                    + " (rate change; total is exact per day)",
                    "PRISM")
                put(c_invtot, round(sum(wk_billing), 2),
                    font=bold, fmt=MONEY_FMT, fill=HIGHLIGHT)
            elif br is not None and w_tot and mixed:
                # Exact day/night formula (editable constants);
                # rate columns show the day rate, night rate noted.
                from openpyxl.comments import Comment
                ws.cell(row=rr, column=c_invreg).comment = Comment(
                    f"Day ${br:.2f} / Night ${bn:.2f} "
                    f"(night reg {rn:g}h, night OT {on:g}h)",
                    "PRISM")
                put(c_invtot,
                    f"={rd:g}*{br:g}+{rn:g}*{bn:g}"
                    f"+({od:g}*{br:g}+{on:g}*{bn:g})*1.5",
                    font=bold, fmt=MONEY_FMT, fill=HIGHLIGHT)
            elif br is not None and w_tot:
                reg_l = get_column_letter(c_reg)
                ot_l = get_column_letter(c_ot)
                ir_l = get_column_letter(c_invreg)
                io_l = get_column_letter(c_invot)
                put(c_invtot,
                    f"={reg_l}{rr}*{ir_l}{rr}+{ot_l}{rr}*{io_l}{rr}",
                    font=bold, fmt=MONEY_FMT, fill=HIGHLIGHT)
            else:
                put(c_invtot, None, font=bold, fmt=MONEY_FMT,
                    fill=HIGHLIGHT)

        # COLUMN TOTAL row (light blue, formulas).
        tr = r0 + len(rows)
        ws.row_dimensions[tr].height = 22.7
        last_data = tr - 1

        def total_cell(col, fmt=None):
            cell = ws.cell(row=tr, column=col)
            cell.font = bold
            cell.alignment = right
            cell.border = border
            cell.fill = HIGHLIGHT
            if fmt:
                cell.number_format = fmt
            if rows:
                letter = get_column_letter(col)
                cell.value = f"=SUM({letter}{r0}:{letter}{last_data})"
            return cell

        cell = ws.cell(row=tr, column=c_name, value="COLUMN TOTAL")
        cell.font = bold
        cell.alignment = left
        cell.border = border
        cell.fill = HIGHLIGHT
        for col in range(c_name + 1, c_day0):
            c = ws.cell(row=tr, column=col)
            c.border = border
            c.fill = HIGHLIGHT
        for j in range(ndays):
            c = total_cell(c_day0 + j, fmt='0.##')
            c.alignment = center
        total_cell(c_wtotal, fmt=HRS_FMT)
        total_cell(c_reg, fmt=HRS_FMT)
        total_cell(c_ot, fmt=HRS_FMT)
        for col in (c_invreg, c_invot):
            c = ws.cell(row=tr, column=col)
            c.border = border
            c.fill = HIGHLIGHT
        total_cell(c_invtot, fmt=MONEY_FMT)

        ws.freeze_panes = ws.cell(row=r0, column=c_day0).coordinate
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_LETTER
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.print_title_rows = f"1:{hdr2}"
        ws.page_margins.left = ws.page_margins.right = 0.39
        ws.page_margins.top = ws.page_margins.bottom = 0.39
        ws.sheet_properties.pageSetUpPr.fitToPage = True

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _timesheets_pdf_bytes(co, start, end, result):
    """Build the per-employee timesheet PDF for one company + period
    from a compute_payroll result (rows carry days / days_ot /
    total_hours / reg_hours / ot_hours)."""
    from datetime import timedelta

    from fpdf import FPDF

    LEFT = 12.0
    RIGHT = 203.9
    PAGE_H = 279.4
    TOP = 12.0
    BOTTOM = 12.0
    ORANGE = (180, 83, 9)      # dark amber — readable on white
    MUTED = (100, 116, 139)
    NAVY = (10, 48, 65)
    HDR_FILL = (230, 235, 240)
    OUT_FILL = (243, 244, 246)
    COLS = 7
    CELL_W = (RIGHT - LEFT) / COLS

    def hrs(v):
        if v is None or v == 0:
            return ""
        return f"{v:.2f}".rstrip("0").rstrip(".")

    def mdy(d):
        return f"{d.strftime('%b')} {d.day}, {d.year}"

    rows = sorted(result["rows"],
                  key=lambda r: payroll_row_sort_key(r, co["name"]))

    class _PDF(FPDF):
        pass

    pdf = _PDF(orientation="P", unit="mm", format="Letter")
    pdf.set_auto_page_break(auto=False)
    pdf.set_margins(LEFT, TOP, 12.0)
    pdf.set_line_width(0.1)

    # Weeks (Mon-Sun) overlapping the period.
    first_mon = start - timedelta(days=start.weekday())
    last_sun = end + timedelta(days=(6 - end.weekday()))
    weeks = []
    d = first_mon
    while d <= last_sun:
        weeks.append(d)
        d += timedelta(days=7)
    CELL_H = 22.0
    WD = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

    def put_text(x, y, w, txt, align="R", size=8, bold=False,
                 color=(0, 0, 0)):
        """Draw txt on one line, baseline at y, horizontally placed
        inside [x, x+w] by align, via pdf.text() with a computed x."""
        txt = _pdf_text(txt)
        if not txt:
            return
        pdf.set_text_color(*color)
        # Never overlap neighbour columns: shrink font, then
        # truncate with ellipsis if still too wide.
        while size > 5:
            pdf.set_font("helvetica", "B" if bold else "", size)
            if pdf.get_string_width(txt) <= w - 1.5:
                break
            size -= 0.5
        pdf.set_font("helvetica", "B" if bold else "", size)
        while txt and pdf.get_string_width(txt) > w - 1.5:
            txt = txt[:-4].rstrip() + "..." if len(txt) > 4 else ""
        tw = pdf.get_string_width(txt)
        if align == "R":
            tx = x + w - 1.5 - tw
        elif align == "C":
            tx = x + (w - tw) / 2.0
        else:
            tx = x + 1.5
        pdf.text(tx, y, txt)

    def draw_employee_page(r):
        """One page: calendar of this employee's hours + summary +
        signature block."""
        pdf.add_page()
        y = TOP
        # Title + employee name + period.
        pdf.set_xy(LEFT, y)
        pdf.set_font("helvetica", "B", 14)
        pdf.set_text_color(*NAVY)
        pdf.cell(0, 7, _pdf_text(
                    f"{_doc_company_name(co)} - Employee Timesheet"),
                new_x="LMARGIN", new_y="NEXT")
        y += 8
        pdf.set_xy(LEFT, y)
        pdf.set_font("helvetica", "B", 16)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(0, 8, _pdf_text(r["employee"]), new_x="LMARGIN", new_y="NEXT")
        y += 9
        pdf.set_xy(LEFT, y)
        pdf.set_font("helvetica", "", 16)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(0, 8, f"{mdy(start)} - {mdy(end)}",
                new_x="LMARGIN", new_y="NEXT")
        y += 10
        # Weekday header row.
        for i, wd in enumerate(WD):
            x = LEFT + i * CELL_W
            pdf.set_fill_color(*HDR_FILL)
            pdf.rect(x, y, CELL_W, 7.0, style="F")
            pdf.rect(x, y, CELL_W, 7.0)
            put_text(x, y + 5.0, CELL_W, wd, align="C", size=8,
                     bold=True)
        y += 7.0
        # Calendar cells.
        for mon in weeks:
            for i in range(COLS):
                day = mon + timedelta(days=i)
                x = LEFT + i * CELL_W
                in_period = start <= day <= end
                if not in_period:
                    pdf.set_fill_color(*OUT_FILL)
                    pdf.rect(x, y, CELL_W, CELL_H, style="F")
                    pdf.rect(x, y, CELL_W, CELL_H)
                    continue
                pdf.rect(x, y, CELL_W, CELL_H)
                # Date number, top-left, bigger (12pt) with a divider
                # line under it so the date reads separately from the
                # hours below.
                put_text(x, y + 6.5, CELL_W, str(day.day), align="L",
                         size=12, bold=True, color=(0, 0, 0))
                pdf.set_draw_color(180, 180, 180)
                pdf.set_line_width(0.1)
                pdf.line(x + 1, y + 8.5, x + CELL_W - 1, y + 8.5)
                pdf.set_draw_color(0, 0, 0)
                t = r["days"].get(day.isoformat(), 0.0) or 0.0
                o = r["days_ot"].get(day.isoformat(), 0.0) or 0.0
                if t:
                    reg = round(t - o, 2)
                    # Regular hours, large and centered in the space
                    # below the date divider.
                    reg_y = y + CELL_H - 8.0
                    put_text(x, reg_y, CELL_W,
                             hrs(reg), align="C", size=13, bold=True)
                    # Overtime, same size as Regular (13pt), bottom-
                    # right in orange.
                    if o:
                        put_text(x, y + CELL_H - 3.0, CELL_W, hrs(o),
                                 align="R", size=13, bold=True,
                                 color=ORANGE)
            y += CELL_H
        # Summary: Regular / Overtime / Total / Gross Pay.
        y += 6
        pdf.set_xy(LEFT, y)
        pdf.set_font("helvetica", "B", 10)
        pdf.set_text_color(0, 0, 0)
        # gross_pay is None when the worker has no staffing rate; use
        # a plain hyphen (not an em dash) because fpdf2 Helvetica is
        # latin-1 only and the em dash crashes it.
        gross = r.get("gross_pay")
        gross_txt = "-" if gross is None else f"${gross:,.2f}"
        summary = (f"Regular (R/T): {hrs(r['reg_hours'])}h    "
                   f"Overtime (O/T): {hrs(r['ot_hours'])}h    "
                   f"Total: {hrs(r['total_hours'])}h    "
                   f"Gross Pay: {gross_txt}")
        pdf.cell(0, 6, summary, new_x="LMARGIN", new_y="NEXT")
        y += 10
        # Signature block, pinned to the page bottom: the Date line is
        # always at DATE_LINE_Y, so the block sits at the same place
        # on every page no matter how many calendar weeks there are.
        # Rule -> gap 7 -> statements (en 6mm/line, es 5mm/line) ->
        # gap 2 -> signature line (at +6) -> date line (at +16).
        DATE_LINE_Y = 262.0
        stmt_en = ("I confirm that the hours shown above are correct and I "
                   "agree to the contents of this document.")
        stmt_es = ("Confirmo que las horas indicadas arriba son correctas "
                   "y estoy de acuerdo con el contenido de este documento.")
        pdf.set_font("helvetica", "", 11)
        en_lines = max(1, -(-pdf.get_string_width(stmt_en)
                            // (RIGHT - LEFT)))
        pdf.set_font("helvetica", "", 9)
        es_lines = max(1, -(-pdf.get_string_width(stmt_es)
                            // (RIGHT - LEFT)))
        block_h = 25 + en_lines * 6 + es_lines * 5
        y = max(DATE_LINE_Y - block_h, y + 8)
        pdf.set_draw_color(0, 0, 0)
        pdf.line(LEFT, y, RIGHT, y)
        y += 7
        pdf.set_xy(LEFT, y)
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("helvetica", "", 11)
        pdf.multi_cell(0, 6, stmt_en, new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("helvetica", "", 9)
        pdf.multi_cell(0, 5, stmt_es, new_x="LMARGIN", new_y="NEXT")
        y = pdf.get_y() + 2
        # Signature line.
        pdf.set_font("helvetica", "", 9)
        pdf.set_text_color(0, 0, 0)
        pdf.set_xy(LEFT, y)
        pdf.cell(38, 6, "Employee Signature:")
        pdf.line(LEFT + 40, y + 6, LEFT + 130, y + 6)
        # Date line.
        pdf.set_xy(LEFT, y + 10)
        pdf.cell(38, 6, "Date:")
        pdf.line(LEFT + 40, y + 16, LEFT + 100, y + 16)

    for r in rows:
        draw_employee_page(r)

    return bytes(pdf.output())



def _daily_detail_for(co, employee, start, end):
    """Worked-day entries for one employee in a period, oldest
    first, for the pay stub's daily time detail table. Alias-
    resolved so an as-entered name lands on the canonical
    employee; 0h accidental-tap days are left out."""
    entries = resolve_aliases(
        [e for e in DB.get("entries", [])
         if e.get("company") == co["name"]],
        DB.get("aliases", []), co["name"])
    out = []
    for e in entries:
        day = e.get("date") or ""
        if ((e.get("employee") or "") != employee
                or not (start.isoformat() <= day <= end.isoformat())):
            continue
        try:
            hours = float(e.get("payroll_hours") or 0)
        except (TypeError, ValueError):
            hours = 0.0
        if hours <= 0:
            continue
        out.append(e)
    out.sort(key=lambda e: (
        e.get("date") or "",
        _clock_minutes(e.get("clock_in") or "") is None,
        _clock_minutes(e.get("clock_in") or "") or 0,
        e.get("id") or ""))
    return out


def _pay_stub_pdf_bytes(co, start, end, rows):
    """Employee pay stub PDF (Letter portrait, one stub per
    employee): summary (hours, worker rates, Gross Pay, advances,
    NET PAY) on top, then a Mon-Sun calendar of the period (each
    day cell: date, clock in-out, hours) sized so a full month
    fits on the same page; longer periods flow to a continued
    calendar on page 2. Worker pay only -- billing (client
    charge) rates never appear here."""
    from fpdf import FPDF

    LEFT, RIGHT, TOP = 15.0, 200.9, 14.0
    W = RIGHT - LEFT
    NAVY = (10, 48, 65)
    MUTED = (100, 116, 139)
    HDR_FILL = (230, 235, 240)
    NET_FILL = (214, 234, 248)
    ot_mult = _settings()["ot_multiplier"]

    def money(v):
        return "-" if v is None else f"${v:,.2f}"

    def hrs(v):
        return f"{v:,.2f}".rstrip("0").rstrip(".") or "0"

    def mdy(d):
        return f"{d.strftime('%b')} {d.day}, {d.year}"

    pdf = FPDF(orientation="P", unit="mm", format="Letter")
    pdf.set_auto_page_break(auto=False)
    pdf.set_margins(LEFT, TOP, 15.0)
    pdf.set_line_width(0.1)

    # Description | Hours | Rate | Amount
    COLS = [86.0, 28.0, 32.0, W - 86.0 - 28.0 - 32.0]

    def row(y, vals, bold=False, fill=None, size=8.5, h=6.5):
        x = LEFT
        pdf.set_font("helvetica", "B" if bold else "", size)
        pdf.set_text_color(0, 0, 0)
        for i, (w, v) in enumerate(zip(COLS, vals)):
            if fill:
                pdf.set_fill_color(*fill)
                pdf.rect(x, y, w, h, style="F")
            pdf.rect(x, y, w, h)
            txt = _pdf_text(v)
            while txt and pdf.get_string_width(txt) > w - 3:
                txt = txt[:-4].rstrip() + "..." if len(txt) > 4 else ""
            pdf.set_xy(x + 1.5, y)
            pdf.cell(w - 3, h, txt,
                     align="L" if i == 0 else "R")
            x += w
        return y + h

    # Daily detail calendar: Mon-Sun day cells + week total.
    WEEK_COL = 19.0
    DAY_COL = (W - WEEK_COL) / 7
    PAGE_BOTTOM = 268.0
    GREY_FILL = (243, 244, 246)
    WORK_FILL = (237, 246, 252)

    def cell_text(x, y, w, h, txt, size=7, bold=False,
                  color=(0, 0, 0), align="C"):
        """One line of text inside a calendar cell. Auto-adjust:
        shrink the font until it fits (floor 5.5pt), then truncate
        cleanly -- never overlap the neighbouring cell."""
        txt = _pdf_text(txt)
        fs = size
        pdf.set_font("helvetica", "B" if bold else "", fs)
        while txt and fs > 5.5 and \
                pdf.get_string_width(txt) > w - 1.6:
            fs -= 0.5
            pdf.set_font("helvetica", "B" if bold else "", fs)
        while txt and pdf.get_string_width(txt) > w - 1.6:
            txt = txt[:-4].rstrip() + "..." if len(txt) > 4 else ""
        pdf.set_text_color(*color)
        pdf.set_xy(x + 0.8, y)
        pdf.cell(w - 1.6, h, txt, align=align)

    def calendar_header(y):
        x = LEFT
        for label in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat",
                      "Sun"):
            pdf.set_fill_color(*HDR_FILL)
            pdf.rect(x, y, DAY_COL, 5.5, style="F")
            pdf.rect(x, y, DAY_COL, 5.5)
            cell_text(x, y, DAY_COL, 5.5, label, size=7.5, bold=True)
            x += DAY_COL
        pdf.set_fill_color(*HDR_FILL)
        pdf.rect(x, y, WEEK_COL, 5.5, style="F")
        pdf.rect(x, y, WEEK_COL, 5.5)
        cell_text(x, y, WEEK_COL, 5.5, "Week", size=7.5, bold=True)
        return y + 5.5

    def clock_txt(value):
        txt = _norm_clock(str(value or "").strip())
        if "T" in txt:  # legacy ISO datetime: keep the time part
            txt = txt.split("T", 1)[1][:5]
        return txt or "-"

    for r in rows:
        pdf.add_page()
        y = TOP
        logo_path = os.path.join(BASE_DIR, "static", "prism-logo.png")
        if os.path.exists(logo_path):
            pdf.image(logo_path, x=LEFT, y=y, w=40)
        pdf.set_xy(LEFT, y + 1)
        pdf.set_font("helvetica", "B", 15)
        pdf.set_text_color(*NAVY)
        pdf.cell(W, 7, "PAY STUB", align="R")
        y += 13
        pdf.set_draw_color(*NAVY)
        pdf.set_line_width(0.5)
        pdf.line(LEFT, y, RIGHT, y)
        pdf.set_line_width(0.1)
        pdf.set_draw_color(0, 0, 0)
        y += 6
        pdf.set_xy(LEFT, y)
        pdf.set_font("helvetica", "B", 12.5)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(W, 6.5, _pdf_text(r["employee"]))
        y += 7.5
        info = [("Company", co["name"]),
                ("Pay Period", f"{mdy(start)} - {mdy(end)}")]
        if r.get("position"):
            info.append(("Position", r["position"]))
        for label, val in info:
            pdf.set_xy(LEFT, y)
            pdf.set_font("helvetica", "", 8.5)
            pdf.set_text_color(*MUTED)
            pdf.cell(32, 5, label + ":")
            pdf.set_font("helvetica", "B", 8.5)
            pdf.set_text_color(0, 0, 0)
            pdf.cell(W - 32, 5, _pdf_text(val))
            y += 5.5
        y += 5
        y = row(y, ["Description", "Hours", "Rate", "Amount"],
                bold=True, fill=HDR_FILL)
        segs = r.get("rate_segments") or []
        multi = len([s for s in segs
                     if s["reg_hours"] + s["ot_hours"] > 0]) > 1
        for seg in segs:
            st = seg.get("staffing")
            tag = (f" ({seg['position']})"
                   if multi and seg.get("position") else "")
            if seg["reg_hours"]:
                amt = (None if st is None
                       else round(seg["reg_hours"] * st, 2))
                y = row(y, [f"Regular{tag}", hrs(seg["reg_hours"]),
                            money(st), money(amt)])
            if seg["ot_hours"]:
                ot_rate = None if st is None else round(st * ot_mult, 2)
                amt = (None if st is None else round(
                    seg["ot_hours"] * st * ot_mult, 2))
                y = row(y, [f"Overtime (1.5x){tag}", hrs(seg["ot_hours"]),
                            money(ot_rate), money(amt)])
        y = row(y, ["Total Hours", hrs(r["total_hours"]), "", ""],
                bold=True)
        for d in r.get("commissions") or []:
            if d.get("amount"):
                y = row(y, [
                    f"Commission - {d['referred_employee']}",
                    hrs(d["hours"]), money(d["rate"]),
                    money(d["amount"])])
        y += 4
        gross = r.get("gross_pay")
        y = row(y, ["Gross Pay", "", "", money(gross)], bold=True,
                fill=HDR_FILL)
        advs = r.get("advances") or []
        adv_total = r.get("advance_total") or 0.0
        if advs:
            y += 4
            for a in advs:
                d = _parse_date(a.get("date"), None)
                period = _advance_period(a)
                if period is not None:
                    pf, pt = period
                    if pf.year == pt.year and pf.month == pt.month:
                        per = f"{pf.strftime('%b')} {pf.day}-{pt.day}"
                    elif pf.year == pt.year:
                        per = (f"{pf.strftime('%b')} {pf.day}-"
                               f"{pt.strftime('%b')} {pt.day}")
                    else:
                        per = (f"{pf.strftime('%b')} {pf.day}, "
                               f"{pf.year}-{pt.strftime('%b')} "
                               f"{pt.day}, {pt.year}")
                    paid = (f"{d.strftime('%b')} {d.day}" if d
                            else a.get("date"))
                    label = (f"Less: Prepaid (advance paid {paid}, "
                             f"for period {per})")
                else:
                    label = ("Less: Prepaid (advance paid "
                             f"{mdy(d) if d else a.get('date')})")
                if (a.get("note") or "").strip():
                    label += f" - {a['note'].strip()}"
                y = row(y, [label, "", "",
                            "-" + money(float(a.get("amount") or 0))],
                        size=7.5 if len(label) > 48 else 8.5)
            y = row(y, ["Total Prepaid", "", "",
                        "-" + money(adv_total)], bold=True)
        y += 6
        net = r.get("net_pay")
        y = row(y, ["NET PAY", "", "", money(net)], bold=True,
                fill=NET_FILL, size=11, h=9.5)
        if gross is None:
            y += 6
            pdf.set_xy(LEFT, y)
            pdf.set_font("helvetica", "", 7.5)
            pdf.set_text_color(*MUTED)
            pdf.cell(W, 4.5, "Rate not set yet - pay amount to be "
                           "confirmed.")
            y += 5

        # ---- Daily time detail (calendar) ----
        def detail_title(y, continued=False):
            pdf.set_xy(LEFT, y)
            pdf.set_font("helvetica", "B", 9)
            pdf.set_text_color(0, 0, 0)
            pdf.cell(W, 5, "Daily Time Detail"
                     + (" (continued)" if continued else ""))
            return y + 6

        def new_detail_page():
            pdf.add_page()
            yy = TOP
            pdf.set_xy(LEFT, yy)
            pdf.set_font("helvetica", "B", 10.5)
            pdf.set_text_color(0, 0, 0)
            pdf.cell(W, 6, _pdf_text(r["employee"]))
            yy += 7
            pdf.set_xy(LEFT, yy)
            pdf.set_font("helvetica", "", 8)
            pdf.set_text_color(*MUTED)
            pdf.cell(W, 5, _pdf_text(
                f"{co['name']}  |  Pay Period: "
                f"{mdy(start)} - {mdy(end)}"))
            return calendar_header(detail_title(yy + 8,
                                                continued=True))

        # Aggregate worked entries per calendar day (a day can
        # hold several entries: hours/meal add up, clock shows
        # first in - last out).
        by_day = {}
        for e in _daily_detail_for(co, r["employee"], start, end):
            day = _parse_date(e.get("date"), None)
            if day is None:
                continue
            a = by_day.setdefault(day, {
                "hours": 0.0, "meal": 0.0, "in": None,
                "in_min": None, "out": None, "out_key": None,
                "overnight": False})
            try:
                e_hours = float(e.get("payroll_hours") or 0)
            except (TypeError, ValueError):
                e_hours = 0.0
            a["hours"] += e_hours
            try:
                gross_h = float(e.get("gross_hours"))
            except (TypeError, ValueError):
                gross_h = None
            if gross_h is not None and gross_h - e_hours > 0.005:
                a["meal"] += gross_h - e_hours
            elif e.get("meal_break"):
                a["meal"] += 1.0
            in_txt = clock_txt(e.get("clock_in"))
            in_min = _clock_minutes(e.get("clock_in") or "")
            if in_txt != "-" and (a["in"] is None or (
                    in_min is not None and a["in_min"] is not None
                    and in_min < a["in_min"])):
                a["in"], a["in_min"] = in_txt, in_min
            out_txt = clock_txt(e.get("clock_out"))
            out_day = _parse_date(e.get("clock_out_date"), None)
            if out_day is not None and out_day > day:
                a["overnight"] = True
            out_key = (out_day or day,
                       _clock_minutes(e.get("clock_out") or "") or 0)
            if out_txt != "-" and (a["out"] is None
                                   or out_key > a["out_key"]):
                a["out"], a["out_key"] = out_txt, out_key
        detail_total = round(sum(a["hours"] for a in by_day.values()),
                             2)

        # Whole Mon-Sun weeks covering the period.
        first_monday = start - timedelta(days=start.weekday())
        last_sunday = end + timedelta(days=6 - end.weekday())
        weeks = []
        cur = first_monday
        while cur <= last_sunday:
            weeks.append(cur)
            cur += timedelta(days=7)

        y += 10
        # Size the week rows so a full month (up to 6 weeks) fits
        # on this page under the summary; longer periods use a
        # comfortable height and flow to a continued calendar.
        # title/header/total/footer all stay on the page
        avail = PAGE_BOTTOM - (y + 6 + 5.5) - 8 - 12
        if len(weeks) <= 6:
            cell_h = max(11.5, min(16.0, avail / len(weeks)))
        else:
            cell_h = 14.5
        if y + 6 + 5.5 + cell_h > PAGE_BOTTOM:
            y = new_detail_page()
        else:
            y = calendar_header(detail_title(y))

        for monday in weeks:
            if y + cell_h > PAGE_BOTTOM:
                y = new_detail_page()
            week_total = 0.0
            x = LEFT
            for i in range(7):
                day = monday + timedelta(days=i)
                in_period = start <= day <= end
                a = by_day.get(day) if in_period else None
                if not in_period:
                    pdf.set_fill_color(*GREY_FILL)
                    pdf.rect(x, y, DAY_COL, cell_h, style="F")
                elif a:
                    pdf.set_fill_color(*WORK_FILL)
                    pdf.rect(x, y, DAY_COL, cell_h, style="F")
                pdf.rect(x, y, DAY_COL, cell_h)
                # Date number, top-left.
                cell_text(x, y + 0.6, 9, 4, str(day.day), size=8,
                          bold=bool(a),
                          color=(0, 0, 0) if a else MUTED,
                          align="L")
                if a:
                    week_total += a["hours"]
                    # Hours, top-right, bold.
                    cell_text(x + 9, y + 0.6, DAY_COL - 9, 4,
                              hrs(round(a["hours"], 2)) + "h",
                              size=8, bold=True, align="R")
                    line_h = (cell_h - 5.2) / 2
                    clock = f"{a['in'] or '-'}-{a['out'] or '-'}"
                    if a["overnight"]:
                        clock += " (+1d)"
                    cell_text(x, y + 5.0, DAY_COL, line_h, clock,
                              size=7)
                    if a["meal"] > 0.005:
                        cell_text(x, y + 5.0 + line_h, DAY_COL,
                                  line_h,
                                  f"Meal {hrs(round(a['meal'], 2))}h",
                                  size=6.5, color=MUTED)
                x += DAY_COL
            pdf.set_fill_color(*HDR_FILL)
            pdf.rect(x, y, WEEK_COL, cell_h, style="F")
            pdf.rect(x, y, WEEK_COL, cell_h)
            if week_total:
                cell_text(x, y + cell_h / 2 - 2.2, WEEK_COL, 4.4,
                          hrs(round(week_total, 2)) + "h",
                          size=8, bold=True)
            y += cell_h
        if y + 6 > PAGE_BOTTOM:
            y = new_detail_page()
        pdf.set_xy(LEFT, y + 1)
        pdf.set_font("helvetica", "B", 8.5)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(W, 5, f"Total Hours: {hrs(detail_total)}h",
                 align="R")
        y += 6

        y += 6
        if y + 5 > PAGE_BOTTOM:
            pdf.add_page()
            y = TOP
        pdf.set_xy(LEFT, y)
        pdf.set_font("helvetica", "", 7.5)
        pdf.set_text_color(*MUTED)
        pdf.cell(W, 4.5, _pdf_text(
            f"{INVOICE_COMPANY_NAME}  |  {INVOICE_CONTACT_EMAIL}"))
    return bytes(pdf.output())


@bp.get("/<company>/pay-stub/pdf")
def pay_stub_pdf(company):
    """Download ONE employee's pay stub for the period
    (?employee=<name>&from&to): hours, worker rates, Gross Pay,
    advances already paid in the period, NET PAY."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    employee = (request.args.get("employee") or "").strip()
    if not employee:
        return "Missing employee", 400
    start, end = _period_args()
    result = _attach_advances(co, _payroll_for(co, start, end),
                              start, end)
    rows = [r for r in result["rows"] if r["employee"] == employee]
    if not rows:
        return "Employee not in this period", 404
    data = _pay_stub_pdf_bytes(co, start, end, rows)
    safe = re.sub(r"[^A-Za-z0-9]+", "_", employee).strip("_")
    filename = (f"PayStub_{safe}_{start.isoformat()}_"
                f"{end.isoformat()}.pdf")
    return Response(data, mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="{filename}"'})


@bp.get("/<company>/pay-stubs/pdf")
def pay_stubs_pdf(company):
    """Download pay stubs for every employee in the period,
    one page each."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    result = _attach_advances(co, _payroll_for(co, start, end),
                              start, end)
    rows = [r for r in result["rows"]
            if r["total_hours"] or r.get("commission_total")]
    if not rows:
        return "No employees in this period", 404
    data = _pay_stub_pdf_bytes(co, start, end, rows)
    filename = (f"{co['name']}_PayStubs_{start.isoformat()}_"
                f"{end.isoformat()}.pdf")
    return Response(data, mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="{filename}"'})



def _advance_payload(co, employee, start, end):
    rows = _company_page_data(co, start, end)["result"]["rows"]
    row = next((r for r in rows if r["employee"] == employee), {})
    # Paid/Remaining repaint: prepaid counts inside Paid, so the
    # row split and the page totals (primary + Combine-with) move.
    summary_rows = []
    for _c in _page_companies(co):
        summary_rows.extend(
            _company_page_data(_c, start, end)["result"]["rows"])
    return {"advances": row.get("advances") or [],
            "advance_total": row.get("advance_total") or 0,
            "net_pay": row.get("net_pay"),
            "paid_gross": row.get("paid_gross"),
            "remaining_gross": row.get("remaining_gross"),
            "paid_summary": _paid_unpaid_summary(summary_rows)}

@bp.post("/<company>/advances")
def add_advance(company):
    """Record money already paid to a worker ahead of payday.
    With a pay period (period_from / period_to, defaulting in the
    form to the viewed period) it is deducted only when that
    period is viewed; without one it is deducted on the pay stub
    of the period its paid date falls in (NET PAY = Gross Pay -
    advances)."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    employee = (request.form.get("employee") or "").strip()
    day = _parse_date(request.form.get("date"), None)
    pf_raw = (request.form.get("period_from") or "").strip()
    pt_raw = (request.form.get("period_to") or "").strip()
    period_from = _parse_date(pf_raw, None)
    period_to = _parse_date(pt_raw, None)
    period_bad = bool(pf_raw or pt_raw) and (
        period_from is None or period_to is None
        or period_from > period_to)
    try:
        amount = round(float(request.form.get("amount") or 0), 2)
    except (TypeError, ValueError):
        amount = 0.0
    if not employee or day is None or amount <= 0 or period_bad:
        msg = ("Prepaid period needs a valid From and To date, "
               "From on or before To." if period_bad else
               "Prepaid needs an employee, a date and an "
               "amount over $0.")
        if _is_fetch():
            return jsonify({"ok": False, "message": msg}), 400
        flash(msg)
    else:
        rec = {
            "id": "adv-" + uuid.uuid4().hex[:8],
            "company": co["name"],
            "employee": employee,
            "date": day.isoformat(),
            "amount": amount,
            "note": (request.form.get("note") or "").strip(),
            "created_at": datetime.now(PHOENIX).isoformat(
                timespec="seconds"),
        }
        if period_from is not None and period_to is not None:
            rec["period_from"] = period_from.isoformat()
            rec["period_to"] = period_to.isoformat()
        DB.setdefault("advances", []).append(rec)
        save_db()
        for_period = (f" for period "
                      f"{_fmt_period(period_from, period_to)}"
                      if period_from is not None else "")
        if _is_fetch():
            return _fetch_ok(
                f"Prepaid {_money(amount)} recorded for {employee}"
                f"{for_period}.",
                **_advance_payload(co, employee, start, end))
        flash(f"Prepaid {_money(amount)} recorded for {employee} "
              f"on {day.isoformat()}{for_period}.")
    return redirect(url_for(".company_payroll", company=co["slug"],
                            combine=[c["slug"] for c in
                                     _combine_companies(co)],
                            **{"from": start.isoformat(),
                               "to": end.isoformat()}))


@bp.post("/<company>/advances/<adv_id>/delete")
def delete_advance(company, adv_id):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    advs = DB.setdefault("advances", [])
    _gone = next((a for a in advs if a.get("id") == adv_id
                  and a.get("company") == co["name"]), {})
    kept = [a for a in advs
            if not (a.get("id") == adv_id
                    and a.get("company") == co["name"])]
    if len(kept) != len(advs):
        DB["advances"] = kept
        save_db()
        if _is_fetch():
            return _fetch_ok(
                "Prepaid deleted.",
                **_advance_payload(co, _gone.get("employee") or "",
                                   start, end))
        flash("Prepaid deleted.")
    return redirect(url_for(".company_payroll", company=co["slug"],
                            combine=[c["slug"] for c in
                                     _combine_companies(co)],
                            **{"from": start.isoformat(),
                               "to": end.isoformat()}))


def _commission_payload(co, employee, start, end):
    rows = _company_page_data(co, start, end)["result"]["rows"]
    row = next((r for r in rows if r["employee"] == employee), {})
    summary_rows = []
    for _c in _page_companies(co):
        summary_rows.extend(
            _company_page_data(_c, start, end)["result"]["rows"])
    # Link list comes straight from the stored links, not the
    # period row: a recipient with no worked hours (or no
    # commission owed) in the default period has no row, and
    # returning [] then hid the just-added link's Remove button
    # on the Employees page until a manual refresh.
    detail = _commission_detail(co["name"], employee, start, end)
    return {"commissions": detail,
            "commission_total": row.get("commission_total") or 0,
            "gross_pay": row.get("gross_pay"),
            "paid_gross": row.get("paid_gross"),
            "remaining_gross": row.get("remaining_gross"),
            "paid_summary": _paid_unpaid_summary(summary_rows)}


def _commission_redirect(co, start, end):
    """Plain-form-post return: Employees page when the link was
    managed there, else the company payroll page."""
    if request.args.get("return_to") == "employees":
        return redirect(url_for(".employees"))
    return _paid_redirect(co, start, end)


@bp.post("/<company>/commissions")
def add_commission(company):
    """Link a referred employee to a recipient: the recipient
    earns rate $/hr (default $1) on every hour the referred
    employee works, added to Gross Pay each period."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    employee = (request.form.get("employee") or "").strip()
    raw = (request.form.get("referred") or "").strip()
    ref_slug, _, ref_name = raw.partition("||")
    ref_co = find_company(ref_slug)
    ref_name = ref_name.strip()
    try:
        rate = round(float(request.form.get("rate") or 1), 2)
    except (TypeError, ValueError):
        rate = 0.0
    error = None
    if not employee or ref_co is None or not ref_name:
        error = "Pick a referred employee first."
    elif rate <= 0 or rate > 100:
        error = "Commission rate must be over $0 (max $100/hr)."
    elif ref_name.lower() == employee.lower():
        error = "An employee cannot earn commission on themselves."
    elif any(c.get("company") == co["name"]
             and (c.get("employee") or "") == employee
             and (c.get("referred_employee") or "") == ref_name
             and c.get("referred_company") == ref_co["name"]
             for c in DB.get("commissions", [])):
        error = f"{ref_name} is already linked to {employee}."
    if error:
        if _is_fetch():
            return jsonify({"ok": False, "message": error}), 400
        flash(error)
        return _commission_redirect(co, start, end)
    DB.setdefault("commissions", []).append({
        "id": "comm-" + uuid.uuid4().hex[:8],
        "company": co["name"], "employee": employee,
        "referred_employee": ref_name,
        "referred_company": ref_co["name"], "rate": rate,
        "created_at": datetime.now(PHOENIX).isoformat(
            timespec="seconds")})
    save_db()
    if _is_fetch():
        return _fetch_ok(
            f"Commission linked: {employee} earns "
            f"{_money(rate)}/hr on {ref_name}'s hours.",
            **_commission_payload(co, employee, start, end))
    flash(f"Commission linked: {employee} earns {_money(rate)}/hr "
          f"on {ref_name}'s hours.")
    return _commission_redirect(co, start, end)


@bp.post("/<company>/commissions/<comm_id>/delete")
def delete_commission(company, comm_id):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    links = DB.setdefault("commissions", [])
    gone = next((c for c in links if c.get("id") == comm_id
                 and c.get("company") == co["name"]), {})
    kept = [c for c in links
            if not (c.get("id") == comm_id
                    and c.get("company") == co["name"])]
    if len(kept) != len(links):
        DB["commissions"] = kept
        save_db()
        if _is_fetch():
            return _fetch_ok(
                "Commission link removed.",
                **_commission_payload(
                    co, gone.get("employee") or "", start, end))
        flash("Commission link removed.")
    return _commission_redirect(co, start, end)


@bp.get("/<company>/invoice/pdf")
def invoice_pdf(company):
    """Download the invoice as a PDF in the Hanseong sheet format.
    The invoice page can pass per-download overrides as query params
    (phone / top / bottom); they apply to this download only and do
    not change the company's saved values. A period is required: with
    no ?from&to the user is sent back to the invoice page, which asks
    for a period, instead of saving a stray snapshot."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    period = _period_supplied()
    if period is None:
        return redirect(url_for(".invoice", company=co["slug"]))
    start, end = period
    # A combined invoice (?combine=<slug>&combine=<slug>) is built
    # the same way as the invoice page, so the PDF matches what was
    # previewed.
    combine_cos = _combine_companies(co)
    inv, _included = _invoice_data(co, start, end, combine_cos)
    number = invoice_number(co["prefix"], datetime.now(PHOENIX).date(),
                            co.get("prefix_end") or "")
    co = dict(co)
    phone = (request.args.get("phone") or "").strip()
    if phone:
        co["phone"] = phone
    top = (request.args.get("top") or "").strip()
    if top:
        co["pdf_top_margin"] = top
    bottom = (request.args.get("bottom") or "").strip()
    if bottom:
        co["pdf_bottom_margin"] = bottom
    # "Fit to one page" shrinks the item rows just enough for the
    # whole invoice to fit on one page; off means the default row
    # height (a long invoice flows to page 2). On by default.
    fit = (request.args.get("fit") or "1").strip() != "0"
    # Per-download spacing (row height / letter spacing / font
    # size); clamped inside _invoice_pdf_bytes.
    row_height = request.args.get("row_height")
    letter_spacing = request.args.get("letter_spacing")
    font_size = request.args.get("font_size")
    due_weeks = _due_weeks(request.args.get("due_weeks"))
    issue = datetime.now(PHOENIX).date()
    # Downloading also saves the invoice to the list, so it can be
    # viewed again later without recomputing from live payroll data.
    rec = _save_invoice(co, start, end, number, inv, fit_one_page=fit,
                        due_weeks=due_weeks, issue_date=issue)
    data = _invoice_pdf_bytes(co, start, end, number, inv,
                              _company_bank(co), fit_one_page=fit,
                              row_height=row_height,
                              letter_spacing=letter_spacing,
                              font_size=font_size, due_weeks=due_weeks,
                              due_date=rec.get("due_date"),
                              issue_date=rec.get("issue_date"))
    filename = f"{co['name']}_{number}.pdf"
    return Response(data, mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="{filename}"'})


@bp.get("/<company>/invoice/xlsx")
def invoice_xlsx(company):
    """Download the invoice as an editable Excel file with live
    formulas (line TOTAL = UNIT PRICE x QTY, Summary/Grand/TOTAL
    sum the lines), mirroring the PDF. Same period / combine /
    due_weeks params as the PDF download, and like the PDF it saves
    the invoice snapshot so it appears in Saved Invoices."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    period = _period_supplied()
    if period is None:
        return redirect(url_for(".invoice", company=co["slug"]))
    start, end = period
    combine_cos = _combine_companies(co)
    inv, _included = _invoice_data(co, start, end, combine_cos)
    number = invoice_number(co["prefix"], datetime.now(PHOENIX).date(),
                            co.get("prefix_end") or "")
    co = dict(co)
    phone = (request.args.get("phone") or "").strip()
    if phone:
        co["phone"] = phone
    due_weeks = _due_weeks(request.args.get("due_weeks"))
    issue = datetime.now(PHOENIX).date()
    rec = _save_invoice(co, start, end, number, inv,
                        due_weeks=due_weeks, issue_date=issue)
    data = _invoice_xlsx_bytes(co, start, end, number, inv,
                               _company_bank(co), due_weeks=due_weeks,
                               due_date=rec.get("due_date"),
                               issue_date=rec.get("issue_date"))
    filename = f"{co['name']}_{number}.xlsx"
    return Response(
        data,
        mimetype="application/vnd.openxmlformats-officedocument"
                 ".spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f'attachment; filename="{filename}"'})


@bp.get("/<company>/hours/pdf")
def hours_pdf(company):
    """Download a Payroll Recap PDF (Letter landscape), one week per
    page: employee name / shift / position, MON-SUN daily hours + week
    total, reg/OT split, invoice rate (reg, OT at 1.5x) and invoice
    total, with a yellow COLUMN TOTAL row."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    result = _payroll_for(co, start, end)
    data = _hours_pdf_bytes(co, start, end, result)
    filename = (f"{co['name']}_Hours_per_Day_"
                f"{start.isoformat()}_{end.isoformat()}.pdf")
    return Response(data, mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="{filename}"'})



@bp.get("/<company>/hours/xlsx")
def hours_xlsx(company):
    """Download an editable Excel version of the Payroll Recap
    (Hours per Day) PDF: same layout, one sheet per Mon-Sun week.
    Carries the page's combine checkboxes, so checked companies'
    employees are included (with a COMPANY column)."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    combine_cos = _combine_companies(co)
    company_results = [(c, _payroll_for(c, start, end))
                       for c in [co] + combine_cos]
    data = _hours_xlsx_bytes(co, start, end, company_results)
    filename = (f"{co['name']}_Hours_per_Day_"
                f"{start.isoformat()}_{end.isoformat()}.xlsx")
    return Response(
        data,
        mimetype="application/vnd.openxmlformats-officedocument"
                 ".spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f'attachment; filename="{filename}"'})

@bp.get("/<company>/timesheets/pdf")
def timesheets_pdf(company):
    """Download one printable timesheet page per employee (Letter
    portrait): each page shows that employee's hours as a Monday-first
    calendar grid (Regular as the main number, OT below-right in
    orange), a Regular / Overtime / Total summary, and a signature
    block where the employee confirms the hours and agrees to the
    document contents."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    result = _payroll_for(co, start, end)
    data = _timesheets_pdf_bytes(co, start, end, result)
    filename = (f"{co['name']}_Employee_Timesheets_"
                f"{start.isoformat()}_{end.isoformat()}.pdf")
    return Response(data, mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="{filename}"'})


@bp.post("/<company>/invoice/expense")
def add_expense(company):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    desc = (request.form.get("description") or "").strip()
    try:
        amount = float(request.form.get("amount") or 0)
    except ValueError:
        amount = 0
    if desc and amount:
        DB["expenses"].append({
            "id": uuid.uuid4().hex[:12], "company": co["name"],
            "description": desc, "amount": round(amount, 2),
            "from": start.isoformat(), "to": end.isoformat(),
        })
        save_db()
        flash(f"Expense added: {desc} ${_money(amount)[1:]}.")
    else:
        flash("Enter a description and an amount.")
    return redirect(url_for(".invoice", company=co["slug"],
                            **{"from": start.isoformat(),
                               "to": end.isoformat()}))


@bp.post("/<company>/invoice/expense/<exp_id>/delete")
def delete_expense(company, exp_id):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    before = len(DB["expenses"])
    DB["expenses"] = [e for e in DB["expenses"] if e.get("id") != exp_id]
    if len(DB["expenses"]) < before:
        save_db()
        if _is_fetch():
            return _fetch_ok("Expense removed. Totals update on next Show Invoice.")
        flash("Expense removed.")
    return redirect(url_for(".invoice", company=co["slug"],
                            **{"from": start.isoformat(),
                               "to": end.isoformat()}))


# ------------------------------------------------------------------- rates

def _rate_row_active(row):
    """Active/Inactive for a rate row, same store as employees page."""
    return _person_active({"name": row.get("name") or "",
                           "employee_id": row.get("employee_id")})


def _effective_from_value(value):
    """Valid YYYY-MM-DD or None (blank = applies from the start)."""
    v = (value or "").strip()
    if not v:
        return None
    try:
        return date.fromisoformat(v[:10]).isoformat()
    except ValueError:
        return None


def _latest_rate(rows):
    """Rate row with the latest effective_from (blank = earliest)."""
    if not rows:
        return None
    return max(rows, key=lambda r: (r.get("effective_from") or ""))


def _annotated_rates(rows):
    """Copies of rate rows with an `active` flag for templates
    (copies so the flag never persists into DB on save)."""
    return [dict(r, active=_rate_row_active(r),
                 group_value=employee_group(r.get("name"),
                                            r.get("company"), r))
            for r in rows]

@bp.route("/rates", methods=["GET", "POST"])
def rates():
    if request.method == "POST" and _payroll_scope() is not None:
        # A scoped user may only touch rates of their companies:
        # the add form's company name is gate-checked; row actions
        # carry a rate id, so check that row's company here.
        _rid = request.form.get("id") or ""
        _row = next((r for r in DB.get("rates", [])
                     if r.get("id") == _rid), None)
        if _row is not None and not _company_name_allowed(
                _row.get("company")):
            return _forbidden()
        if (request.form.get("action") or "") == "update_all":
            for r in DB.get("rates", []):
                if not _company_name_allowed(r.get("company")) and any(
                        request.form.get(k + str(r.get("id"))) is not None
                        for k in ("staffing_", "billing_",
                                  "billing_night_", "shift_",
                                  "position_", "payroll_company_", "group_",
                                  "effective_from_", "start_date_")):
                    return _forbidden()
    if request.method == "POST":
        action = request.form.get("action") or ""
        if action == "update":
            rid = request.form.get("id") or ""
            for r in DB["rates"]:
                if r.get("id") == rid:
                    try:
                        r["staffing"] = float(request.form.get("staffing"))
                    except (TypeError, ValueError):
                        r["staffing"] = None
                    try:
                        r["billing"] = float(request.form.get("billing"))
                    except (TypeError, ValueError):
                        r["billing"] = None
                    try:
                        r["billing_night"] = float(
                            request.form.get("billing_night"))
                    except (TypeError, ValueError):
                        r["billing_night"] = None
                    r["shift"] = (request.form.get("shift") or "").strip() or None
                    r["position"] = (request.form.get("position") or "").strip() or None
                    if "payroll_company" in request.form:
                        r["payroll_company"] = _payroll_company_value(
                            request.form.get("payroll_company"))
                    if "group" in request.form:
                        r["group"] = parse_group(
                            request.form.get("group"))
                    if "effective_from" in request.form:
                        r["effective_from"] = _effective_from_value(
                            request.form.get("effective_from"))
                    if "start_date" in request.form:
                        r["start_date"] = _effective_from_value(
                            request.form.get("start_date"))
                    save_db()
                    flash(f"Rate updated for {r['name']} ({r['company']}).")
                    break
        elif action == "update_all":
            # Bulk save: one Save all button posts every row's
            # staffing_<id> / billing_<id> / billing_night_<id> /
            # shift_<id> / position_<id> at once, so the user does not
            # have to press Save on each row one by one.
            updated = 0
            for r in DB["rates"]:
                sid = request.form.get("staffing_" + str(r.get("id")))
                bid = request.form.get("billing_" + str(r.get("id")))
                bnight = request.form.get("billing_night_"
                                          + str(r.get("id")))
                sh = request.form.get("shift_" + str(r.get("id")))
                po = request.form.get("position_" + str(r.get("id")))
                pc = request.form.get(
                    "payroll_company_" + str(r.get("id")))
                gr = request.form.get("group_" + str(r.get("id")))
                ef = request.form.get(
                    "effective_from_" + str(r.get("id")))
                sd = request.form.get(
                    "start_date_" + str(r.get("id")))
                if (sid is None and bid is None and bnight is None
                        and sh is None and po is None and pc is None
                        and gr is None
                        and ef is None and sd is None):
                    continue
                try:
                    r["staffing"] = float(sid) if sid not in (None, "") else None
                except (TypeError, ValueError):
                    r["staffing"] = None
                try:
                    r["billing"] = float(bid) if bid not in (None, "") else None
                except (TypeError, ValueError):
                    r["billing"] = None
                try:
                    r["billing_night"] = (
                        float(bnight) if bnight not in (None, "")
                        else None)
                except (TypeError, ValueError):
                    r["billing_night"] = None
                if sh is not None:
                    r["shift"] = sh.strip() or None
                if po is not None:
                    r["position"] = po.strip() or None
                if pc is not None:
                    r["payroll_company"] = _payroll_company_value(pc)
                if gr is not None:
                    r["group"] = parse_group(gr)
                if ef is not None:
                    r["effective_from"] = _effective_from_value(ef)
                if sd is not None:
                    r["start_date"] = _effective_from_value(sd)
                updated += 1
            if updated:
                save_db()
                flash(f"{updated} rate(s) updated.")
        elif action == "add":
            name = (request.form.get("name") or "").strip()
            comp = (request.form.get("company") or "").strip()
            if name and comp:
                try:
                    staffing = float(request.form.get("staffing"))
                except (TypeError, ValueError):
                    staffing = None
                try:
                    billing = float(request.form.get("billing"))
                except (TypeError, ValueError):
                    billing = None
                try:
                    billing_night = float(
                        request.form.get("billing_night"))
                except (TypeError, ValueError):
                    billing_night = None
                DB["rates"].append({
                    "id": "rate-" + uuid.uuid4().hex[:8], "name": name,
                    "company": comp, "staffing": staffing,
                    "billing": billing, "billing_night": billing_night,
                    "shift": (request.form.get("shift") or "").strip() or None,
                    "position": (request.form.get("position") or "").strip() or None,
                    "payroll_company": _payroll_company_value(
                        request.form.get("payroll_company")),
                    "group": parse_group(request.form.get("group")),
                    "effective_from": _effective_from_value(
                        request.form.get("effective_from")),
                    "start_date": _effective_from_value(
                        request.form.get("start_date")),
                })
                save_db()
                flash(f"Rate added for {name} ({comp}).")
            else:
                flash("Name and company are required.")
        elif action == "add_change":
            # Duplicate a rate row as a rate change from a date
            # (raise / position change); edit the new row's values.
            rid = request.form.get("id") or ""
            src = next((r for r in DB["rates"]
                        if r.get("id") == rid), None)
            eff = _effective_from_value(
                request.form.get("effective_from"))
            if src is not None and eff:
                DB["rates"].append(dict(
                    src, id="rate-" + uuid.uuid4().hex[:8],
                    effective_from=eff))
                save_db()
                flash(f"Rate change added for {src['name']} "
                      f"from {eff} — edit the new row, then Save.")
            else:
                flash("Pick a From date for the rate change.")
        elif action == "delete":
            rid = request.form.get("id") or ""
            before = len(DB["rates"])
            DB["rates"] = [r for r in DB["rates"] if r.get("id") != rid]
            if len(DB["rates"]) < before:
                save_db()
                flash("Rate removed.")
        # Stay on the employee who was being edited (picker page).
        back = (request.form.get("return_employee") or "").strip()
        if _is_fetch() and action in ("update", "update_all"):
            return _fetch_ok("Rates saved.")
        return redirect(url_for(".rates", employee=back) if back
                        else url_for(".rates"))
    grouped = {}
    for r in _annotated_rates(sorted(
            [r for r in DB["rates"]
             if _company_name_allowed(r.get("company"))],
            key=lambda x: ((x.get("company") or ""),
                           (x.get("name") or "").lower(),
                           (x.get("effective_from") or "")))):
        grouped.setdefault(r.get("company") or "", []).append(r)
    inactive_count = sum(1 for rows_ in grouped.values()
                         for r in rows_ if not r["active"])
    return render_template("payroll/rates.html", grouped=grouped,
                           inactive_count=inactive_count,
                           companies=_visible_companies(
                               DB.get("companies", [])),
                           prefill_name=request.args.get("name") or "",
                           prefill_company=request.args.get("company") or "")


@bp.route("/<company>/rates", methods=["GET", "POST"])
def company_rates(company):
    """Rates for ONE company only. Each company has its own rates
    page (linked from its row on the payroll index), so rates are
    edited per company instead of all mixed together."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    if request.method == "POST":
        action = request.form.get("action") or ""
        if action == "update":
            rid = request.form.get("id") or ""
            for r in DB["rates"]:
                if r.get("id") == rid and r.get("company") == co["name"]:
                    try:
                        r["staffing"] = float(request.form.get("staffing"))
                    except (TypeError, ValueError):
                        r["staffing"] = None
                    try:
                        r["billing"] = float(request.form.get("billing"))
                    except (TypeError, ValueError):
                        r["billing"] = None
                    try:
                        r["billing_night"] = float(
                            request.form.get("billing_night"))
                    except (TypeError, ValueError):
                        r["billing_night"] = None
                    r["shift"] = (request.form.get("shift") or "").strip() or None
                    r["position"] = (request.form.get("position") or "").strip() or None
                    if "payroll_company" in request.form:
                        r["payroll_company"] = _payroll_company_value(
                            request.form.get("payroll_company"))
                    if "group" in request.form:
                        r["group"] = parse_group(
                            request.form.get("group"))
                    if "effective_from" in request.form:
                        r["effective_from"] = _effective_from_value(
                            request.form.get("effective_from"))
                    if "start_date" in request.form:
                        r["start_date"] = _effective_from_value(
                            request.form.get("start_date"))
                    save_db()
                    flash(f"Rate updated for {r['name']} ({co['name']}).")
                    break
        elif action == "update_all":
            # Bulk save: one Save all button posts every row's
            # staffing_<id> / billing_<id> / billing_night_<id> /
            # shift_<id> / position_<id> at once, so the user does not
            # have to press Save on each row one by one.
            updated = 0
            for r in DB["rates"]:
                if r.get("company") != co["name"]:
                    continue
                sid = request.form.get("staffing_" + str(r.get("id")))
                bid = request.form.get("billing_" + str(r.get("id")))
                bnight = request.form.get("billing_night_"
                                          + str(r.get("id")))
                sh = request.form.get("shift_" + str(r.get("id")))
                po = request.form.get("position_" + str(r.get("id")))
                pc = request.form.get(
                    "payroll_company_" + str(r.get("id")))
                gr = request.form.get("group_" + str(r.get("id")))
                ef = request.form.get(
                    "effective_from_" + str(r.get("id")))
                sd = request.form.get(
                    "start_date_" + str(r.get("id")))
                if (sid is None and bid is None and bnight is None
                        and sh is None and po is None and pc is None
                        and gr is None
                        and ef is None and sd is None):
                    continue
                try:
                    r["staffing"] = float(sid) if sid not in (None, "") else None
                except (TypeError, ValueError):
                    r["staffing"] = None
                try:
                    r["billing"] = float(bid) if bid not in (None, "") else None
                except (TypeError, ValueError):
                    r["billing"] = None
                try:
                    r["billing_night"] = (
                        float(bnight) if bnight not in (None, "")
                        else None)
                except (TypeError, ValueError):
                    r["billing_night"] = None
                if sh is not None:
                    r["shift"] = sh.strip() or None
                if po is not None:
                    r["position"] = po.strip() or None
                if pc is not None:
                    r["payroll_company"] = _payroll_company_value(pc)
                if gr is not None:
                    r["group"] = parse_group(gr)
                if ef is not None:
                    r["effective_from"] = _effective_from_value(ef)
                if sd is not None:
                    r["start_date"] = _effective_from_value(sd)
                updated += 1
            if updated:
                save_db()
                flash(f"{updated} rate(s) updated for {co['name']}.")
        elif action == "add":
            name = (request.form.get("name") or "").strip()
            if name:
                try:
                    staffing = float(request.form.get("staffing"))
                except (TypeError, ValueError):
                    staffing = None
                try:
                    billing = float(request.form.get("billing"))
                except (TypeError, ValueError):
                    billing = None
                try:
                    billing_night = float(
                        request.form.get("billing_night"))
                except (TypeError, ValueError):
                    billing_night = None
                DB["rates"].append({
                    "id": "rate-" + uuid.uuid4().hex[:8], "name": name,
                    "company": co["name"], "staffing": staffing,
                    "billing": billing, "billing_night": billing_night,
                    "shift": (request.form.get("shift") or "").strip() or None,
                    "position": (request.form.get("position") or "").strip() or None,
                    "payroll_company": _payroll_company_value(
                        request.form.get("payroll_company")),
                    "group": parse_group(request.form.get("group")),
                    "effective_from": _effective_from_value(
                        request.form.get("effective_from")),
                    "start_date": _effective_from_value(
                        request.form.get("start_date")),
                })
                save_db()
                flash(f"Rate added for {name} ({co['name']}).")
            else:
                flash("Employee name is required.")
        elif action == "add_change":
            rid = request.form.get("id") or ""
            src = next((r for r in DB["rates"]
                        if r.get("id") == rid
                        and r.get("company") == co["name"]), None)
            eff = _effective_from_value(
                request.form.get("effective_from"))
            if src is not None and eff:
                DB["rates"].append(dict(
                    src, id="rate-" + uuid.uuid4().hex[:8],
                    effective_from=eff))
                save_db()
                flash(f"Rate change added for {src['name']} "
                      f"from {eff} — edit the new row, then Save.")
            else:
                flash("Pick a From date for the rate change.")
        elif action == "delete":
            rid = request.form.get("id") or ""
            before = len(DB["rates"])
            DB["rates"] = [r for r in DB["rates"]
                           if not (r.get("id") == rid
                                   and r.get("company") == co["name"])]
            if len(DB["rates"]) < before:
                save_db()
                flash("Rate removed.")
        # Stay on the employee who was being edited (picker page).
        back = (request.form.get("return_employee") or "").strip()
        if _is_fetch() and action in ("update", "update_all"):
            return _fetch_ok("Rates saved.")
        return redirect(url_for(".company_rates", company=co["slug"],
                                employee=back) if back
                        else url_for(".company_rates",
                                     company=co["slug"]))
    rows = _annotated_rates(sorted(
        (r for r in DB["rates"] if r.get("company") == co["name"]),
        key=lambda x: ((x.get("name") or "").lower(),
                       (x.get("effective_from") or ""))))
    # Employees who have payroll entries for this company but no rate
    # row at all — they never show up in the rates list, so the user
    # cannot tell who is missing a rate. List them here with an
    # inline Add so each one can be given a rate on the spot.
    # Resolve stored aliases first: "Francisco" is entered in the time
    # entries but the rate row is under the canonical name, so an
    # alias-covered worker is NOT missing a rate. The missing list
    # shows canonical names — that is the name a new rate row needs.
    alias_map = _alias_map(co)
    entry_names = sorted({alias_map.get((e.get("employee") or "").strip(),
                                        (e.get("employee") or "").strip())
                          for e in DB.get("entries", [])
                          if e.get("company") == co["name"]
                          and (e.get("employee") or "").strip()})
    rated = {(r.get("name") or "").strip() for r in rows}
    missing = [{"name": n,
                "active": _person_active({"name": n,
                                          "employee_id": None})}
               for n in entry_names if n not in rated]
    inactive_count = (sum(1 for r in rows if not r["active"])
                      + sum(1 for m in missing if not m["active"]))
    return render_template("payroll/rates_company.html", company=co,
                           rates=rows, missing=missing,
                           inactive_count=inactive_count,
                           companies=sorted(
                               _visible_companies(DB.get("companies", [])),
                               key=lambda c: (c.get("name") or "").lower()),
                           prefill_name=request.args.get("name") or "")


# ---------------------------------------------------------------- jobsites
# ------------------------------------------- tracker job-names sync
@bp.route("/api/job-names", methods=["POST"])
def api_job_names():
    """Server-to-server sync of tracker Job Names into the Days-list
    Payroll-Link picker. The main agent reads the project names from
    the Construction Project Tracker (which shares no data store with
    payroll) and POSTs them here as {"names": [...]}; the stored list
    FULLY REPLACES the previous one, so a project deleted in the
    tracker drops out of the picker automatically. The names are
    offered by _payroll_link_options() alongside the values already
    stored on entries and the jobsite codes.

    Auth: header X-Payroll-Token must match env
    PAYROLL_JOB_NAMES_TOKEN. No browser session is involved — the
    portal password gates only the portal page, not payroll routes —
    so this endpoint takes no session cookie and has no CSRF
    requirement. Missing/unknown token, or a missing server secret,
    is a 403 and changes nothing."""
    secret = os.environ.get("PAYROLL_JOB_NAMES_TOKEN", "")
    token = (request.headers.get("X-Payroll-Token") or "").strip()
    if not secret or not secrets.compare_digest(token, secret):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(
            payload.get("names"), list):
        return jsonify({"ok": False, "error": "names must be a list"}), 400
    seen = {}
    for raw in payload["names"]:
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if not name or len(name) > 100:
            continue
        if name.lower() not in seen:
            seen[name.lower()] = name
    DB["job_names"] = list(seen.values())
    save_db()
    return jsonify({"ok": True, "count": len(DB["job_names"])})


@bp.route("/<company>/request-job-names-sync", methods=["POST"])
def request_job_names_sync(company):
    """Timecard Sync button: the user asked payroll to pull the
    tracker Job Names NOW instead of waiting for the next automatic
    sync. The Flask app cannot read the Construction Project Tracker
    (separate store, no shared data), and the sync token must never
    leave the server, so this only drops a flag file. The 1-minute
    cron sees the flag, reads the tracker and POSTs the full list to
    /payroll/api/job-names, then removes the flag. Nothing changes
    in payroll data here; the company page reloads with a status."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    with open(FLAG_PATH, "w") as f:
        f.write("requested\n")
    start, end = _period_args()
    return redirect(url_for(".company_payroll", company=co["slug"],
                            **{"from": start.isoformat(),
                               "to": end.isoformat(),
                               "sync": "requested"}))


@bp.route("/jobsites", methods=["GET", "POST"])
def jobsites():
    """Jobsites: one per job won. Each jobsite pulls its labor revenue
    + labor cost from the time entries tagged with it (weekly OT
    allocated to the days that push the week over 40) and its other
    purchase costs from jobsite_costs; profit = revenue - labor -
    other. The list shows the P&L summary per jobsite.

    A jobsite can have locations under it (sub-jobsites): pick a
    parent when adding one. A parent's P&L rolls up its own entries
    and costs plus every location under it; each location keeps its
    own P&L too. Only two levels — a location cannot have locations
    of its own."""
    if request.method == "POST":
        code = (request.form.get("code") or "").strip()
        name = (request.form.get("name") or "").strip()
        company = (request.form.get("company") or "").strip()
        site = (request.form.get("site") or "").strip()
        parent = find_jobsite(request.form.get("parent_id") or "")
        # Where to go after saving: the Sites page posts here so the
        # user can add a payroll jobsite without leaving /staffing.
        # The Sites card and a site's Edit page both post here, and
        # the user should land back where they were adding from.
        # Only a path inside /staffing/sites is allowed, so the
        # redirect can never be pointed elsewhere.
        nxt = (request.form.get("next") or "").strip()
        back = (nxt if nxt == "/staffing/sites"
                or nxt.startswith("/staffing/sites/")
                else url_for(".jobsites"))
        if not code:
            flash("Jobsite ID is required.")
        elif not company:
            flash("Company is required.")
        elif any((j.get("code") or "").strip().lower() == code.lower()
                 and (j.get("company") or "").strip() == company
                 for j in DB.get("jobsites", [])):
            # One Jobsite ID (e.g. LGES) can have a row per Company —
            # the ID + Company together is what must be unique.
            flash(f"A jobsite with ID {code} already exists "
                  f"for {company}.")
        elif parent is not None and _jobsite_depth(parent) >= 2:
            flash(f"{parent['code']} is a Sub Site — a Sub Site "
                  "cannot have locations of its own. Pick a Jobsite "
                  "ID or a company split as the parent.")
        else:
            DB["jobsites"].append({
                "id": "job-" + uuid.uuid4().hex[:8], "code": code,
                "name": name or code, "company": company,
                "site": site, "status": "active",
                "parent_id": parent["id"] if parent else None,
            })
            save_db()
            flash(f"Jobsite {code} added.")
        return redirect(back)
    top = sorted((j for j in DB.get("jobsites", [])
                  if not (j.get("parent_id") or "")),
                 key=lambda x: (x.get("code") or "").lower())
    summaries = []
    for j in top:
        s = _jobsite_summary(j)
        summaries.append({"job": j, "summary": s})
    return render_template(
        "payroll/jobsites.html", summaries=summaries,
        companies=_visible_companies(DB.get("companies", [])),
        parent_jobsites=_jobsite_eligible_parents(),
        top_jobsites=top,
        total_count=len(DB.get("jobsites", [])))


@bp.post("/jobsites/<job_id>/delete")
def delete_jobsite(job_id):
    job = find_jobsite(job_id)
    if job is None:
        return "Unknown jobsite", 404
    has_entries = any((e.get("jobsite_id") or "") == job["id"]
                      for e in DB.get("entries", []))
    has_costs = any((c.get("jobsite_id") or "") == job["id"]
                    for c in DB.get("jobsite_costs", []))
    children = _jobsite_descendants(job)
    if children:
        flash(f"Cannot remove {job['code']}: it still has "
              f"{len(children)} location(s) under it. Remove the "
              "locations first.")
    elif has_entries or has_costs:
        flash(f"Cannot remove {job['code']}: it still has time entries "
              "or purchase costs. Reassign them first.")
    else:
        DB["jobsites"] = [j for j in DB.get("jobsites", [])
                          if j.get("id") != job["id"]]
        save_db()
        flash(f"Jobsite {job['code']} removed.")
    return redirect(url_for(".jobsites"))


@bp.route("/jobsites/<job_id>/edit", methods=["GET", "POST"])
def edit_jobsite(job_id):
    """Edit a jobsite's ID, name, company, site, or parent. The
    jobsite's id never changes, so tagged time entries and purchase
    costs stay attached. Guards: the code stays globally unique; a
    jobsite with locations under it cannot move under a company
    split (that would push its children to a fourth level); the
    parent must be a Jobsite ID or a company split, never a Sub
    Site, never the jobsite itself or one of its own children."""
    job = find_jobsite(job_id)
    if job is None:
        flash("Unknown jobsite.")
        return redirect(url_for(".jobsites"))
    # Where to go after saving: the Sites card and a site's Edit
    # page link here with ?next=..., so the user lands back where
    # they were editing from. Only a path inside /staffing/sites
    # is allowed, so the redirect can never be pointed elsewhere.
    raw_next = ((request.form.get("next") if request.method == "POST"
                 else request.args.get("next")) or "").strip()
    back = (raw_next if raw_next == "/staffing/sites"
            or raw_next.startswith("/staffing/sites/")
            else None)
    top = _jobsite_eligible_parents(exclude=job)
    if request.method == "GET":
        return render_template("payroll/edit_jobsite.html", job=job,
                               companies=_visible_companies(DB.get("companies", [])),
                               top_jobsites=top, back_url=back)
    code = (request.form.get("code") or "").strip()
    name = (request.form.get("name") or "").strip()
    company = (request.form.get("company") or "").strip()
    site = (request.form.get("site") or "").strip()
    parent = find_jobsite(request.form.get("parent_id") or "")
    if not code:
        flash("Jobsite ID is required.")
    elif not company:
        flash("Company is required.")
    elif any((j.get("code") or "").strip().lower() == code.lower()
             and (j.get("company") or "").strip() == company
             for j in DB.get("jobsites", []) if j is not job):
        # One Jobsite ID (e.g. LGES) can have a row per Company —
        # the ID + Company together is what must be unique.
        flash(f"A jobsite with ID {code} already exists "
              f"for {company}.")
    elif parent is not None and parent is job:
        flash("A jobsite cannot be its own parent.")
    elif (parent is not None
          and parent["id"] in {d["id"]
                               for d in _jobsite_descendants(job)}):
        flash("A jobsite cannot sit under one of its own locations.")
    elif parent is not None and _jobsite_depth(parent) >= 2:
        flash(f"{parent['code']} is a Sub Site — a Sub Site cannot "
              "have locations of its own. Pick a Jobsite ID or a "
              "company split as the parent.")
    elif (parent is not None and _jobsite_depth(parent) >= 1
          and _jobsite_children(job)):
        flash(f"{job['code']} still has "
              f"{len(_jobsite_children(job))} location(s) under it — "
              "a jobsite with locations cannot sit under a company "
              "split. Remove the locations first, or keep it as a "
              "top-level Jobsite ID.")
    else:
        job["code"] = code
        job["name"] = name or code
        job["company"] = company
        job["site"] = site
        job["parent_id"] = parent["id"] if parent else None
        save_db()
        flash(f"Jobsite {code} updated.")
        return redirect(back or url_for(".jobsite_detail",
                                        job_id=job["id"]))
    return render_template("payroll/edit_jobsite.html", job=job,
                           companies=_visible_companies(DB.get("companies", [])),
                           top_jobsites=top, back_url=back)


@bp.route("/jobsites/<job_id>")
def jobsite_detail(job_id):
    job = find_jobsite(job_id)
    if job is None:
        return "Unknown jobsite", 404
    s = _jobsite_summary(job)
    return render_template("payroll/jobsite.html", job=job, summary=s,
                           money=_money, fmt_hours=_fmt_hours,
                           jobsite_by_id={j.get("id"): j
                                          for j in DB.get("jobsites", [])})


@bp.post("/jobsites/<job_id>/costs")
def add_jobsite_cost(job_id):
    job = find_jobsite(job_id)
    if job is None:
        return "Unknown jobsite", 404
    desc = (request.form.get("description") or "").strip()
    day = _parse_entry_date(request.form.get("date"))
    try:
        amount = float(request.form.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0
    if desc and amount:
        DB["jobsite_costs"].append({
            "id": "jcost-" + uuid.uuid4().hex[:8],
            "jobsite_id": job["id"], "description": desc,
            "amount": round(amount, 2), "date": day,
        })
        save_db()
        flash(f"Cost added to {job['code']}: {desc} "
              f"${_money(amount)[1:]}.")
    else:
        flash("Enter a description and an amount.")
    return redirect(url_for(".jobsite_detail", job_id=job["id"]))


@bp.post("/jobsites/<job_id>/costs/<cost_id>/delete")
def delete_jobsite_cost(job_id, cost_id):
    job = find_jobsite(job_id)
    if job is None:
        return "Unknown jobsite", 404
    before = len(DB.get("jobsite_costs", []))
    DB["jobsite_costs"] = [
        c for c in DB.get("jobsite_costs", [])
        if not (c.get("id") == cost_id
                and c.get("jobsite_id") == job["id"])]
    if len(DB["jobsite_costs"]) < before:
        save_db()
        flash("Cost removed.")
    return redirect(url_for(".jobsite_detail", job_id=job["id"]))


# ----------------------------------------------------------------- entries
@bp.route("/<company>/entries", methods=["GET", "POST"])
def entries(company):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    if request.method == "POST":
        action = request.form.get("action") or ""
        if action == "delete":
            eid = request.form.get("id") or ""
            before = len(DB["entries"])
            DB["entries"] = [e for e in DB["entries"]
                             if e.get("id") != eid]
            if len(DB["entries"]) < before:
                save_db()
                flash("Entry removed.")
            # The Days list on the company page posts here too — go
            # back to where the delete came from, not the entries
            # page. Only a same-company payroll page is accepted.
            nxt = (request.form.get("next") or "").strip()
            if (nxt.startswith("/payroll/" + co["slug"])
                    and "//" not in nxt):
                return redirect(nxt)
        elif action == "move_company":
            # Move one worker's entries to another company (department).
            # The user picks the destination themselves — nothing is
            # guessed. Moves ALL of that employee's entries in this
            # company (not just the shown period), because a department
            # is a property of the worker. The Note field is applied
            # to every moved entry as typed.
            employee = (request.form.get("employee") or "").strip()
            to_slug = (request.form.get("to_company") or "").strip()
            notes = (request.form.get("notes") or "").strip()
            target = find_company(to_slug) if to_slug else None
            if not employee or target is None:
                flash("Pick a company to move to.")
            elif target["name"] == co["name"]:
                flash("That is already the current company.")
            else:
                count = 0
                for e in DB["entries"]:
                    if (e.get("company") == co["name"]
                            and (e.get("employee") or "") == employee):
                        e["company"] = target["name"]
                        e["notes"] = notes
                        count += 1
                if count:
                    save_db()
                    flash(f"Moved {count} entries for {employee} "
                          f"from {co['name']} to {target['name']}.")
                else:
                    flash(f"No entries found for {employee} "
                          f"in {co['name']}.")
        elif action == "assign_jobsite":
            # Tag every entry in this company + period that has no
            # jobsite yet with the chosen jobsite. Entries already
            # tagged to another jobsite are left alone — reassign
            # those one by one with Edit. When a company or Sub Site
            # button was tapped, the entries go to that instead.
            job = find_jobsite(request.form.get("jobsite_id") or "")
            sub = find_jobsite(request.form.get("sub_jobsite_id") or "")
            sub2 = find_jobsite(
                request.form.get("sub2_jobsite_id") or "")
            job = _resolve_jobsite_pick(job, sub, sub2)
            if job is None:
                flash("Pick a jobsite first.")
            else:
                count = 0
                for e in DB["entries"]:
                    if e.get("company") != co["name"]:
                        continue
                    if not (start.isoformat() <= (e.get("date") or "")
                            <= end.isoformat()):
                        continue
                    if (e.get("jobsite_id") or ""):
                        continue
                    e["jobsite_id"] = job["id"]
                    count += 1
                if count:
                    save_db()
                    flash(f"{count} entries tagged to {job['code']}.")
                else:
                    flash("No untagged entries in this period.")
        elif action == "bulk_add":
            # Bulk Add: up to 10 rows in one submit. Completely empty
            # rows are ignored; a row with content but no employee,
            # no parseable date, or no parseable hours is skipped;
            # exact duplicates (same key the CSV import uses) are
            # skipped too, so a double-submit adds nothing twice.
            candidates = []
            for i in range(10):
                p = f"rows[{i}]"
                employee = (request.form.get(p + "[employee]") or "").strip()
                raw_date = (request.form.get(p + "[date]") or "").strip()
                raw_hours = (request.form.get(p + "[payroll_hours]") or "").strip()
                clock_in = (request.form.get(p + "[clock_in]") or "").strip()
                clock_out = (request.form.get(p + "[clock_out]") or "").strip()
                site = (request.form.get(p + "[site]") or "").strip()
                notes = (request.form.get(p + "[notes]") or "").strip()
                meal_break = (request.form.get(p + "[meal_break]") == "1")
                if not any([employee, raw_date, raw_hours, clock_in,
                            clock_out, site, notes]):
                    continue
                day = _parse_entry_date(raw_date)
                try:
                    hours = float(raw_hours) if raw_hours else None
                except ValueError:
                    hours = None
                candidates.append((employee, day, hours, clock_in,
                                   clock_out, site, notes, meal_break))
            added, skipped = _insert_entries(co, candidates)
            if added:
                save_db()
            _flash_bulk_result(added, skipped)
        elif action == "monthly_add":
            # Monthly Add: one employee, one whole month. The employee
            # is picked once; each day of the month is a row. Rows
            # already entered for that employee+date (e.g. via Daily
            # Add) come prefilled, so saving a changed row UPDATES
            # the existing entry in place (never a second row for the
            # same employee+date); an unchanged row is skipped.
            # Blank days are ignored.
            employee = (request.form.get("employee") or "").strip()
            candidates = []
            updated = skipped = 0
            _to_sync = []
            for i in range(31):
                p = f"days[{i}]"
                raw_date = (request.form.get(p + "[date]") or "").strip()
                raw_hours = (request.form.get(p + "[payroll_hours]") or "").strip()
                clock_in = (request.form.get(p + "[clock_in]") or "").strip()
                clock_out = (request.form.get(p + "[clock_out]") or "").strip()
                site = (request.form.get(p + "[site]") or "").strip()
                notes = (request.form.get(p + "[notes]") or "").strip()
                meal_break = (request.form.get(p + "[meal_break]") == "1")
                # The date is always present (hidden field), so a day
                # with no hours and nothing else is just a day off —
                # ignore it, don't count it as skipped.
                if not any([raw_hours, clock_in,
                            clock_out, site, notes]):
                    continue
                day = _parse_entry_date(raw_date)
                try:
                    hours = float(raw_hours) if raw_hours else None
                except ValueError:
                    hours = None
                if hours is None:
                    skipped += 1
                    continue
                _existing = next(
                    (e for e in DB.get("entries", [])
                     if e.get("company") == co["name"]
                     and (e.get("employee") or "") == employee
                     and (e.get("date") or "") == day),
                    None)
                if _existing is not None:
                    # Only the fields the form edits; everything
                    # else (id, jobsite, gross) stays. The
                    # clock-out date is re-derived from the times,
                    # so a day shift that becomes a night shift
                    # (or the reverse) records the right date.
                    # Hours-only edits move clock-out to clock-in +
                    # hours (see _prep_entry_edit).
                    clock_in, clock_out, _out_date, _old = (
                        _prep_entry_edit(
                            _existing, day, clock_in, clock_out, hours))
                    _changed = (
                        float(_existing.get("payroll_hours") or 0) != hours
                        or (_existing.get("clock_in") or "") != clock_in
                        or (_existing.get("clock_out") or "") != clock_out
                        or (_existing.get("clock_out_date") or "")
                        != (_out_date or "")
                        or (_existing.get("site") or "") != site
                        or (_existing.get("notes") or "") != notes
                        or bool(_existing.get("meal_break")) != meal_break)
                    if not _changed:
                        skipped += 1
                        continue
                    _existing["payroll_hours"] = round(hours, 2)
                    _existing["clock_in"] = clock_in
                    _existing["clock_out"] = clock_out
                    _existing["clock_out_date"] = _out_date
                    _existing["site"] = site
                    _existing["notes"] = notes
                    _existing["meal_break"] = meal_break
                    updated += 1
                    _to_sync.append(_existing)
                    continue
                candidates.append((employee, day, hours, clock_in,
                                   clock_out, site, notes, meal_break))
            added, _sk = _insert_entries(co, candidates)
            skipped += _sk
            if added or updated:
                save_db()
                for _e in _to_sync:
                    _apply_patrol_reverse_sync(_e)
            _parts = []
            if added:
                _parts.append(f"Added {added} entries")
            if updated:
                _parts.append(f"Updated {updated} entries")
            if skipped:
                _parts.append(f"{skipped} skipped")
            flash(". ".join(_parts) + "." if _parts
                  else "No entries to add.")
        elif action == "daily_add":
            # Daily Add: one date, every employee in the company.
            # The date is picked once; each employee is a row with
            # hours + clock in/out. Rows already entered for that
            # date come prefilled, so saving a changed row UPDATES
            # the existing entry in place (never a second row for
            # the same employee+date); an unchanged row is skipped.
            # Blank rows are ignored. The roster is re-read here
            # (the GET list is not available in the POST branch).
            day = _parse_entry_date(request.form.get("date"))
            # Same roster as the GET list: rate rows plus anyone
            # with time entries in this company, so no-rate rows
            # save too (the form renders one row per roster entry,
            # in this same sorted order).
            _roster = sorted({r["name"] for r in DB.get("rates", [])
                              if r.get("company") == co["name"]}
                             | {(e.get("employee") or "").strip()
                                for e in DB.get("entries", [])
                                if e.get("company") == co["name"]
                                and (e.get("employee") or "").strip()})
            candidates = []
            updated = skipped = 0
            _to_sync = []
            for i in range(len(_roster)):
                p = f"rows[{i}]"
                employee = (request.form.get(p + "[employee]") or "").strip()
                raw_hours = (request.form.get(p + "[payroll_hours]") or "").strip()
                clock_in = (request.form.get(p + "[clock_in]") or "").strip()
                clock_out = (request.form.get(p + "[clock_out]") or "").strip()
                site = (request.form.get(p + "[site]") or "").strip()
                notes = (request.form.get(p + "[notes]") or "").strip()
                meal_break = (request.form.get(p + "[meal_break]") == "1")
                if not any([raw_hours, clock_in,
                            clock_out, site, notes]):
                    continue
                try:
                    hours = float(raw_hours) if raw_hours else None
                except ValueError:
                    hours = None
                if hours is None:
                    skipped += 1
                    continue
                _existing = next(
                    (e for e in DB.get("entries", [])
                     if e.get("company") == co["name"]
                     and (e.get("employee") or "") == employee
                     and (e.get("date") or "") == day),
                    None)
                if _existing is not None:
                    # Only the fields the form edits; everything
                    # else (id, jobsite, gross) stays. The
                    # clock-out date is re-derived from the times,
                    # so a day shift that becomes a night shift
                    # (or the reverse) records the right date.
                    # Hours-only edits move clock-out to clock-in +
                    # hours (see _prep_entry_edit).
                    clock_in, clock_out, _out_date, _old = (
                        _prep_entry_edit(
                            _existing, day, clock_in, clock_out, hours))
                    _changed = (
                        float(_existing.get("payroll_hours") or 0) != hours
                        or (_existing.get("clock_in") or "") != clock_in
                        or (_existing.get("clock_out") or "") != clock_out
                        or (_existing.get("clock_out_date") or "")
                        != (_out_date or "")
                        or (_existing.get("site") or "") != site
                        or (_existing.get("notes") or "") != notes
                        or bool(_existing.get("meal_break")) != meal_break)
                    if not _changed:
                        skipped += 1
                        continue
                    _existing["payroll_hours"] = round(hours, 2)
                    _existing["clock_in"] = clock_in
                    _existing["clock_out"] = clock_out
                    _existing["clock_out_date"] = _out_date
                    _existing["site"] = site
                    _existing["notes"] = notes
                    _existing["meal_break"] = meal_break
                    updated += 1
                    _to_sync.append(_existing)
                    continue
                candidates.append((employee, day, hours, clock_in,
                                   clock_out, site, notes, meal_break))
            added, _sk = _insert_entries(co, candidates)
            skipped += _sk
            if added or updated:
                save_db()
                for _e in _to_sync:
                    _apply_patrol_reverse_sync(_e)
            _parts = []
            if added:
                _parts.append(f"Added {added} entries")
            if updated:
                _parts.append(f"Updated {updated} entries")
            if skipped:
                _parts.append(f"{skipped} skipped")
            flash(". ".join(_parts) + "." if _parts
                  else "No entries to add.")
        else:
            employee = (request.form.get("employee") or "").strip()
            day = _parse_entry_date(request.form.get("date"))
            try:
                hours = float(request.form.get("payroll_hours") or 0)
            except ValueError:
                hours = 0
            jobsite_id = (request.form.get("jobsite_id") or "").strip()
            # A tapped company or Sub Site button overrides the
            # jobsite dropdown: the entry is tagged to the deepest
            # valid pick, not the parent.
            _picked = _resolve_jobsite_pick(
                find_jobsite(jobsite_id),
                find_jobsite(request.form.get("sub_jobsite_id") or ""),
                find_jobsite(request.form.get("sub2_jobsite_id") or ""))
            if _picked is not None:
                jobsite_id = _picked["id"]
            entry = _entry_from_values(
                co, employee, day, hours,
                (request.form.get("clock_in") or "").strip(),
                (request.form.get("clock_out") or "").strip(),
                (request.form.get("site") or "").strip(),
                (request.form.get("notes") or "").strip(),
                jobsite_id,
                meal_break=(request.form.get("meal_break") == "1"))
            if not employee or not day:
                flash("Employee and date are required.")
            elif action == "update":
                eid = request.form.get("id") or ""
                for e in DB["entries"]:
                    if e.get("id") == eid:
                        # Keep raw values the form does not edit
                        # (e.g. a clock-out date that disagrees with the
                        # entry date) — never silently "fix" them.
                        entry["clock_out_date"] = e.get("clock_out_date")
                        entry["gross_hours"] = e.get("gross_hours")
                        # Hours-only rule: unchanged times + changed
                        # hours move clock-out to clock-in + hours.
                        # (When the times did change, _prep re-derives
                        # the clock-out date from the new times.)
                        _ci, _co, _cod, _old = _prep_entry_edit(
                            e, entry["date"], entry["clock_in"],
                            entry["clock_out"], entry["payroll_hours"])
                        entry["clock_in"] = _ci
                        entry["clock_out"] = _co
                        entry["clock_out_date"] = _cod
                        e.update(entry)
                        save_db()
                        _apply_patrol_reverse_sync(e)
                        flash("Entry updated.")
                        break
            else:
                entry["id"] = uuid.uuid4().hex[:12]
                DB["entries"].append(entry)
                save_db()
                flash(f"Entry added: {employee}, {day}, {hours}h.")
        # Stay on the same add-method tab after saving, and keep the
        # loaded Daily/Monthly state so the user can keep entering
        # the next day/month without re-picking.
        _redir = {"from": start.isoformat(), "to": end.isoformat()}
        _tab = (request.form.get("tab") or "").strip()
        if _tab in ("single", "bulk", "monthly", "daily", "import"):
            _redir["tab"] = _tab
        if action == "daily_add":
            _day = (request.form.get("date") or "").strip()
            _next = (request.form.get("next_date") or "").strip()
            # "Save & Move" from the unsaved-changes prompt: after
            # saving, land on the day the user was moving to.
            if _next:
                _redir["daily_date"] = _next
            elif _day:
                _redir["daily_date"] = _day
        elif action == "monthly_add":
            _m = (request.form.get("monthly_month") or "").strip()
            _me = (request.form.get("employee") or "").strip()
            if _m:
                _redir["monthly_month"] = _m
            if _me:
                _redir["monthly_employee"] = _me
        return redirect(url_for(".entries", company=co["slug"], **_redir))
    rows = [e for e in DB.get("entries", [])
            if e.get("company") == co["name"]
            and start.isoformat() <= (e.get("date") or "") <= end.isoformat()]
    rows.sort(key=lambda e: ((e.get("date") or ""),
                             (e.get("employee") or "").lower()))
    edit_id = request.args.get("edit") or ""
    edit_entry = next((e for e in DB["entries"] if e.get("id") == edit_id),
                      None)
    names = sorted({r["name"] for r in DB.get("rates", [])
                    if r.get("company") == co["name"]})
    # Daily Add lists every employee known to the company — rate
    # rows AND anyone with time entries here — so hours can be
    # entered even before a rate is set. Pay and billing stay
    # blank for the no-rate rows until a rate is added.
    daily_names = sorted(set(names) | {
        (e.get("employee") or "").strip()
        for e in DB.get("entries", [])
        if e.get("company") == co["name"]
        and (e.get("employee") or "").strip()})
    unmatched = find_unmatched(
        [e for e in DB.get("entries", [])
         if start.isoformat() <= (e.get("date") or "") <= end.isoformat()],
        DB.get("rates", []), DB.get("aliases", []), co["name"])
    # Most common note per unmatched name in this company, so the
    # "Move to another company" form can prefill the Note field.
    from collections import Counter as _Counter
    unmatched_notes = {}
    for _n in unmatched:
        _notes = _Counter((e.get("notes") or "")
                          for e in DB.get("entries", [])
                          if e.get("company") == co["name"]
                          and (e.get("employee") or "") == _n)
        unmatched_notes[_n] = _notes.most_common(1)[0][0] if _notes else ""
    # Monthly Add: if a month was picked, list every day of it so the
    # template can render one row per day. The label shows the weekday
    # ("Thu 10/01") so weekends are easy to spot and skip.
    monthly_month = (request.args.get("monthly_month") or "").strip()
    monthly_employee = (request.args.get("monthly_employee") or "").strip()
    monthly_days = []
    monthly_existing = {}
    if monthly_month:
        try:
            _y, _m = int(monthly_month[:4]), int(monthly_month[5:7])
            _ndays = calendar.monthrange(_y, _m)[1]
            for _d in range(1, _ndays + 1):
                _dt = date(_y, _m, _d)
                monthly_days.append((_dt.isoformat(),
                                     _dt.strftime("%a %m/%d")))
        except (ValueError, IndexError):
            monthly_month = ""
            monthly_days = []
    # Monthly Add: rows already entered for that employee+month
    # come PREFILLED (same as Daily Add), so hours entered via
    # Daily Add show here too — and saving a changed row updates
    # the existing entry in place instead of skipping it as a
    # duplicate.
    if monthly_month and monthly_employee:
        for _e in DB.get("entries", []):
            if (_e.get("company") == co["name"]
                    and (_e.get("employee") or "") == monthly_employee
                    and (_e.get("date") or "").startswith(monthly_month)):
                monthly_existing.setdefault((_e.get("date") or ""), _e)
    # Daily Add: if a date was picked, list every employee with a
    # rate row for this company so the template can render one row
    # per employee. Employees who already have an entry on that date
    # carry the entry itself, so the form PREFILLS their hours +
    # clock in/out — the entered time shows, and saving a changed
    # row updates that entry in place (never a second row for the
    # same employee+date).
    daily_date = (request.args.get("daily_date") or "").strip()
    daily_existing = {}
    daily_weekday = ""
    if daily_date:
        try:
            _dd = date.fromisoformat(daily_date)
            daily_weekday = _dd.strftime("%a")
        except ValueError:
            daily_date = ""
        else:
            for _e in DB.get("entries", []):
                if (_e.get("company") == co["name"]
                        and (_e.get("date") or "") == daily_date):
                    # First entry per employee wins (an employee
                    # normally has one row per date).
                    daily_existing.setdefault(
                        (_e.get("employee") or ""), _e)
    # The Jobsite dropdown lists top-level jobsites only; locations
    # are picked by tapping a button (see the template). When editing
    # an entry tagged to a location, the dropdown shows its parent and
    # the location button comes pre-selected.
    all_jobs = sorted(DB.get("jobsites", []),
                      key=lambda j: (j.get("code") or "").lower())
    top_jobsites = [j for j in all_jobs if not (j.get("parent_id") or "")]
    subjobsites_by_parent = {}
    for _j in all_jobs:
        _pid = (_j.get("parent_id") or "")
        if _pid:
            subjobsites_by_parent.setdefault(_pid, []).append(_j)
    _by_id = {j.get("id"): j for j in all_jobs}
    edit_jobsite_id = ""
    edit_location_id = ""
    edit_subsite_id = ""
    if edit_entry and (edit_entry.get("jobsite_id") or ""):
        _ej = _by_id.get(edit_entry["jobsite_id"])
        if _ej is not None:
            if (_ej.get("parent_id") or ""):
                _ep = _by_id.get(_ej["parent_id"])
                if _ep is not None and (_ep.get("parent_id") or ""):
                    # Tagged to a Sub Site: top-level jobsite, then
                    # the company split, then the Sub Site.
                    edit_jobsite_id = _ep["parent_id"]
                    edit_location_id = _ep["id"]
                    edit_subsite_id = _ej["id"]
                else:
                    edit_jobsite_id = _ej["parent_id"]
                    edit_location_id = _ej["id"]
            else:
                edit_jobsite_id = _ej["id"]
    # Add-method tabs: only one add form shows at a time. The tab is
    # explicit (?tab=...), or inferred from a loaded Daily/Monthly
    # form so a reload after Load Employees / Load Days keeps the
    # right form open; otherwise the single Add Entry form.
    tab = (request.args.get("tab") or "").strip()
    if tab not in ("single", "bulk", "monthly", "daily", "import"):
        tab = ""
    if not tab:
        if daily_date:
            tab = "daily"
        elif monthly_month:
            tab = "monthly"
        else:
            tab = "single"
    return render_template(
        "payroll/entries.html", company=co, start=start.isoformat(),
        end=end.isoformat(), rows=rows, edit_entry=edit_entry,
        names=names, daily_names=daily_names, unmatched=unmatched,
        unmatched_notes=unmatched_notes,
        monthly_days=monthly_days,
        monthly_existing=monthly_existing,
        monthly_employee=monthly_employee,
        monthly_month=monthly_month,
        daily_date=daily_date,
        daily_weekday=daily_weekday,
        daily_existing=daily_existing,
        tab=tab,
        companies=sorted(_visible_companies(DB.get("companies", [])),
                         key=lambda c: (c.get("name") or "").lower()),
        jobsites=top_jobsites,
        subjobsites_by_parent=subjobsites_by_parent,
        edit_jobsite_id=edit_jobsite_id,
        edit_location_id=edit_location_id,
        edit_subsite_id=edit_subsite_id,
        jobsite_by_id={j.get("id"): j for j in DB.get("jobsites", [])},
        alias_map=_alias_map(co),
        aliases=[a for a in DB.get("aliases", [])
                 if (a.get("company") or "").strip() == co["name"]])


# ------------------------------------------------------------------ import
@bp.post("/<company>/import")
def import_csv(company):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    f = request.files.get("file")
    if f is None or not f.filename:
        flash("Choose a CSV file to import.")
        return redirect(url_for(".entries", company=co["slug"],
                                **{"from": start.isoformat(),
                                   "to": end.isoformat(),
                                   "tab": "import"}))
    try:
        text = f.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        flash("Could not read the file — it must be UTF-8 CSV.")
        return redirect(url_for(".entries", company=co["slug"],
                                **{"from": start.isoformat(),
                                   "to": end.isoformat(),
                                   "tab": "import"}))
    reader = csv.DictReader(io.StringIO(text))
    existing = {_entry_key(e) for e in DB.get("entries", [])}
    imported = skipped = bad = 0
    for raw in reader:
        row = {_norm_header(k): (v or "").strip()
               for k, v in (raw or {}).items() if k is not None}
        employee = row.get("employee", "")
        day = _parse_entry_date(row.get("date", ""))
        if not employee or not day:
            bad += 1
            continue
        try:
            hours = float(row.get("payrollhours") or 0)
        except ValueError:
            bad += 1
            continue
        try:
            gross = float(row.get("grosshours")) \
                if row.get("grosshours") not in (None, "") else None
        except ValueError:
            gross = None
        entry = {
            "id": uuid.uuid4().hex[:12], "company": co["name"],
            "employee": employee, "date": day,
            "payroll_hours": round(hours, 2),
            "clock_in": _norm_clock(row.get("clockin", "")),
            "clock_out": _norm_clock(row.get("clockout", "")),
            "clock_out_date": _parse_entry_date(
                row.get("clockoutdate", "")),
            "gross_hours": gross,
            "site": row.get("site", ""),
            "notes": row.get("notes", ""),
        }
        if _entry_key(entry) in existing:
            skipped += 1
            continue
        existing.add(_entry_key(entry))
        DB["entries"].append(entry)
        imported += 1
    if imported:
        save_db()
    msg = f"Imported {imported} row(s), skipped {skipped} duplicate(s)."
    if bad:
        msg += f" {bad} row(s) could not be read (missing employee/date or bad hours)."
    # Unmatched names are kept, never dropped — flag them for mapping.
    unmatched = find_unmatched(DB.get("entries", []), DB.get("rates", []),
                               DB.get("aliases", []), co["name"])
    if unmatched:
        msg += (" Names without a rate (kept as entered, pay left blank): "
                + ", ".join(unmatched)
                + ". Map them below.")
    flash(msg)
    return redirect(url_for(".entries", company=co["slug"],
                            **{"from": start.isoformat(),
                               "to": end.isoformat(),
                               "tab": "import"}))


# ----------------------------------------------------------------- employee
def _company_employee_names():
    """Map of company slug -> sorted employee names in that company.

    Names come from rate rows + time entries (deduped, sorted
    case-insensitively), so the employee-page top nav can offer every
    worker in a company as a pickable option.
    """
    _vis = _visible_companies(DB.get("companies", []))
    by_slug = {c.get("slug"): set() for c in _vis}
    slug_by_name = {c.get("name"): c.get("slug") for c in _vis}
    for r in DB.get("rates", []):
        slug = slug_by_name.get(r.get("company"))
        if slug in by_slug and (r.get("name") or "").strip():
            by_slug[slug].add((r.get("name") or "").strip())
    for e in DB.get("entries", []):
        slug = slug_by_name.get(e.get("company"))
        if slug in by_slug and (e.get("employee") or "").strip():
            by_slug[slug].add((e.get("employee") or "").strip())
    return {slug: sorted(names, key=lambda n: n.lower())
            for slug, names in by_slug.items()}


@bp.route("/<company>/employee", methods=["GET", "POST"])
def employee_page(company):
    """One page to edit everything about an employee in this company:
    their name, their company (department), their employee ID and their
    rate. Their time entries are listed below with an Edit link each.
    Renaming updates the rate row, the entries and the name mappings
    together; moving updates the rate row and the entries together. A
    rename is refused when the new name already has a rate row or
    entries in the target company, and an employee ID is refused when
    another worker in the target company already uses it."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    name = (request.args.get("name") or "").strip()
    if not name:
        return "Unknown employee", 404
    if request.method == "POST":
        new_name = (request.form.get("new_name") or "").strip() or name
        to_slug = (request.form.get("to_company") or "").strip()
        target = find_company(to_slug) if to_slug else co
        if target is None:
            target = co
        try:
            staffing = float(request.form.get("staffing"))
        except (TypeError, ValueError):
            staffing = None
        try:
            billing = float(request.form.get("billing"))
        except (TypeError, ValueError):
            billing = None
        try:
            billing_night = float(request.form.get("billing_night"))
        except (TypeError, ValueError):
            billing_night = None
        employee_id = (request.form.get("employee_id") or "").strip()
        shift = (request.form.get("shift") or "").strip() or None
        position = (request.form.get("position") or "").strip() or None
        payroll_company = _payroll_company_value(
            request.form.get("payroll_company"))
        # Refuse a rename that would collide with an existing worker
        # in the target company.
        if new_name != name:
            collision = any(
                r.get("company") == target["name"]
                and (r.get("name") or "") == new_name
                for r in DB.get("rates", []))
            if not collision:
                collision = any(
                    e.get("company") == target["name"]
                    and (e.get("employee") or "") == new_name
                    for e in DB.get("entries", []))
            if collision:
                flash(f"Cannot rename to {new_name}: that name already "
                      f"exists in {target['name']}.")
                return redirect(url_for(".employee_page",
                                        company=co["slug"], name=name))
        # Refuse an employee ID already used by another worker
        # anywhere (the ID identifies one person across companies).
        # The worker's own rate row (current company + old name) is
        # excluded, so renaming a worker who has an ID works — the
        # check was mistaking their own ID for a duplicate.
        if employee_id:
            dup = next((r for r in DB.get("rates", [])
                        if (r.get("employee_id") or "").strip() == employee_id
                        and (r.get("name") or "") != new_name
                        and not (r.get("company") == co["name"]
                                 and (r.get("name") or "") == name)), None)
            if dup is not None:
                flash(f"Employee ID {employee_id} is already used by "
                      f"{dup.get('name')} ({dup.get('company')}).")
                return redirect(url_for(".employee_page",
                                        company=co["slug"], name=name))
        # 1. Rename (within the current company).
        if new_name != name:
            for r in DB.get("rates", []):
                if (r.get("company") == co["name"]
                        and (r.get("name") or "") == name):
                    r["name"] = new_name
            for e in DB.get("entries", []):
                if (e.get("company") == co["name"]
                        and (e.get("employee") or "") == name):
                    e["employee"] = new_name
            for a in DB.get("aliases", []):
                if (a.get("company") or "").strip() == co["name"]:
                    if (a.get("alias") or "") == name:
                        a["alias"] = new_name
                    if (a.get("canonical") or "") == name:
                        a["canonical"] = new_name
        # 2. Move to another company (the renamed worker).
        if target["name"] != co["name"]:
            for r in DB.get("rates", []):
                if (r.get("company") == co["name"]
                        and (r.get("name") or "") == new_name):
                    r["company"] = target["name"]
            for e in DB.get("entries", []):
                if (e.get("company") == co["name"]
                        and (e.get("employee") or "") == new_name):
                    e["company"] = target["name"]
            for a in DB.get("aliases", []):
                if ((a.get("company") or "").strip() == co["name"]
                        and ((a.get("alias") or "") == new_name
                             or (a.get("canonical") or "") == new_name)):
                    a["company"] = target["name"]
        # 3. Rate for the (possibly new) name + company.
        rate = next((r for r in DB.get("rates", [])
                     if r.get("company") == target["name"]
                     and (r.get("name") or "") == new_name), None)
        if rate is not None:
            rate["staffing"] = staffing
            rate["billing"] = billing
            rate["billing_night"] = billing_night
            rate["employee_id"] = employee_id or None
            rate["shift"] = shift
            rate["position"] = position
            rate["payroll_company"] = payroll_company
        elif (staffing is not None or billing is not None
              or billing_night is not None or employee_id
              or shift or position or payroll_company):
            DB["rates"].append({
                "id": "rate-" + uuid.uuid4().hex[:8], "name": new_name,
                "company": target["name"], "staffing": staffing,
                "billing": billing, "billing_night": billing_night,
                "employee_id": employee_id or None,
                "shift": shift, "position": position,
                "payroll_company": payroll_company,
            })
        save_db()
        flash(f"Updated {new_name} ({target['name']}).")
        return redirect(url_for(".employee_page",
                                company=target["slug"], name=new_name))
    rate = next((r for r in DB.get("rates", [])
                 if r.get("company") == co["name"]
                 and (r.get("name") or "") == name), None)
    entries = sorted(
        [e for e in DB.get("entries", [])
         if e.get("company") == co["name"]
         and (e.get("employee") or "") == name],
        key=lambda e: (e.get("date") or ""))
    aliases = [a for a in DB.get("aliases", [])
               if (a.get("company") or "").strip() == co["name"]
               and ((a.get("alias") or "") == name
                    or (a.get("canonical") or "") == name)]
    total_hours = round(sum(float(e.get("payroll_hours") or 0)
                            for e in entries), 2)
    # Per-employee calendar (Part 1): Monday-first grid from payroll
    # entries. ?from/&to narrow it; with no range it covers the
    # employee's whole entry span so the calendar is never empty.
    cal_start = _parse_date(request.args.get("from"), None)
    cal_end = _parse_date(request.args.get("to"), None)
    if cal_start is None or cal_end is None:
        entry_dates = sorted(e.get("date") or "" for e in entries
                             if e.get("date"))
        if entry_dates:
            cal_start = date.fromisoformat(entry_dates[0])
            cal_end = date.fromisoformat(entry_dates[-1])
        else:
            _today = datetime.now(PHOENIX).date()
            cal_start = _today - timedelta(days=_today.weekday())
            cal_end = cal_start + timedelta(days=6)
    if cal_start > cal_end:
        cal_start, cal_end = cal_end, cal_start
    cal_data = _payroll_calendar_data(
        co["name"], name, cal_start.isoformat(), cal_end.isoformat())
    first_monday = cal_start - timedelta(days=cal_start.weekday())
    last_sunday = cal_end + timedelta(days=6 - cal_end.weekday())
    cal_weeks = []
    _cur = first_monday
    while _cur <= last_sunday:
        cal_weeks.append([(_cur + timedelta(days=i)).isoformat()
                          for i in range(7)])
        _cur += timedelta(days=7)
    email_subject = (f"Payroll summary {cal_start.strftime('%b')} "
                     f"{cal_start.day}, {cal_start.year} – "
                     f"{cal_end.strftime('%b')} {cal_end.day}, "
                     f"{cal_end.year}")
    email_body = _payroll_email_body(name, cal_start, cal_end, cal_data)
    # Profit (Payroll-Link): per-day exact profit for the same
    # From/To period as the calendar above.
    profit_rows, profit_totals = _profit_rows(
        co["name"], name, cal_start, cal_end)
    # Prepaid for the viewed period (same period-overlap rule as
    # the company page / pay stub): shown on this page only when
    # entries exist (user 2026-12-24: "여기도 Prepaid가 있으면
    # 나오게 해줘").
    prepaid = _advances_for(co["name"], name, cal_start, cal_end)
    prepaid_total = round(sum(float(a.get("amount") or 0)
                              for a in prepaid), 2)
    prepaid_net = (None if profit_totals.get("pay") is None
                   else round(profit_totals["pay"] - prepaid_total, 2))
    # Top nav: employees per company, so the Name picker can offer
    # every worker in the company. The current employee is always
    # in their own company's list, even if they only exist as an
    # alias spelling with no rate or entry under this exact name.
    company_employees = _company_employee_names()
    _cur = company_employees.get(co["slug"], [])
    if name not in _cur:
        company_employees[co["slug"]] = sorted(
            _cur + [name], key=lambda n: n.lower())
    return render_template(
        "payroll/employee.html", company=co, name=name, rate=rate,
        entries=entries, aliases=aliases, total_hours=total_hours,
        companies=sorted(_visible_companies(DB.get("companies", [])),
                         key=lambda c: (c.get("name") or "").lower()),
        company_employees=company_employees,
        money=_money, fmt_hours=_fmt_hours,
        cal_start=cal_start.isoformat(), cal_end=cal_end.isoformat(),
        cal_weeks=cal_weeks, cal_data=cal_data,
        today_iso=datetime.now(PHOENIX).date().isoformat(),
        email_subject=email_subject, email_body=email_body,
        profit_rows=profit_rows, profit_totals=profit_totals,
        prepaid=prepaid, prepaid_total=prepaid_total,
        prepaid_net=prepaid_net)


# ------------------------------------------------- calendar email + review
# Part 1 (2026-11-13): the CM calendar's "Email this payroll" +
# worker-review/corrections flow, rebuilt on data_payroll.json entries.
# The old CM flow (data_cm.json, /staffing/payroll/review/<token>,
# /staffing/timecards/payroll/corrections) is LEFT INTACT — its one
# pending correction (Adrian zamora, Oct 3) still lives there and keeps
# working exactly as before. This is a parallel payroll-native flow:
# tokens + corrections live in data_payroll.json and Apply updates
# payroll entries, never CM timecards.
@bp.post("/<company>/employee/calendar/email")
def calendar_email(company):
    """Send the employee's calendar payroll by email.

    The form shows the exact draft (to / subject / body) and the user
    taps Send once — nothing is sent without that tap. The HTML email
    carries the calendar table plus a token review link, like the
    retired CM email did. Sent via the Apps Script sendEmail action
    as info@prismxe.com."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    name = (request.form.get("name") or "").strip()
    start = (request.form.get("start") or "").strip()
    end = (request.form.get("end") or "").strip()
    to = (request.form.get("to") or "").strip()
    subject = (request.form.get("subject") or "").strip()
    body = request.form.get("body") or ""
    back = url_for(".employee_page", company=co["slug"], name=name,
                   **{"from": start, "to": end})
    if not name:
        flash("Unknown employee.")
        return redirect(url_for(".company_payroll", company=co["slug"]))
    if not to or "@" not in to:
        flash("Enter a valid email address.")
        return redirect(back)
    if not subject:
        subject = f"Payroll summary {start} – {end}"
    try:
        s_d = date.fromisoformat(start)
        e_d = date.fromisoformat(end)
    except ValueError:
        flash("Invalid date range.")
        return redirect(back)
    if s_d > e_d:
        s_d, e_d = e_d, s_d
        start, end = s_d.isoformat(), e_d.isoformat()
    data = _payroll_calendar_data(co["name"], name, start, end)
    import html as _html
    send_body = body
    html_body = _html.escape(body).replace("\n", "<br>")
    html_body += "<br><br>" + _payroll_calendar_html(s_d, e_d, data)
    tokens = DB.setdefault("payroll_review_tokens", [])
    tok = next((t for t in tokens
                if t.get("company") == co["name"]
                and (t.get("employee") or "") == name
                and t.get("start") == start and t.get("end") == end), None)
    if not tok:
        tok = {"id": uuid.uuid4().hex[:12],
               "token": secrets.token_urlsafe(32),
               "company": co["name"], "employee": name,
               "start": start, "end": end,
               "created_at": datetime.now(PHOENIX).isoformat()}
        tokens.append(tok)
        save_db()
    review_url = (BASE_URL.rstrip("/") + "/payroll/review/"
                  + tok["token"])
    send_body += f"\n\nReview or correct this payroll: {review_url}"
    html_body += (f'<br><br><a href="{review_url}" '
                  f'style="display:inline-block;padding:10px 18px;'
                  f'background:#2563eb;color:#fff;text-decoration:none;'
                  f'border-radius:6px">Review or correct this payroll</a>')
    res = sheets_post({"action": "sendEmail", "to": to, "subject": subject,
                       "body": send_body, "html": html_body}, timeout=30)
    if res and res.get("ok"):
        flash(f"Email sent to {to}.")
    else:
        flash("Email could not be sent. Please try again.")
    return redirect(back)


@bp.route("/review/<token>", methods=["GET", "POST"])
def payroll_review(token):
    """Public worker page: review the emailed payroll, confirm or
    correct it. Token link only, no login (same pattern as the COA
    confirmations and the old CM review page). Corrections are stored
    as requests — original payroll entries never change here; the
    admin reviews and applies them from /payroll/corrections."""
    tokens = DB.setdefault("payroll_review_tokens", [])
    tok = next((t for t in tokens if t.get("token") == token), None)
    if not tok:
        return render_template("payroll/payroll_review.html", tok=None), 404
    co_name = tok.get("company") or ""
    name = tok.get("employee") or ""
    start, end = tok["start"], tok["end"]
    days, data = _payroll_review_days(co_name, name, start, end)
    msg = None
    if request.method == "POST":
        action = request.form.get("action")
        note = (request.form.get("note") or "").strip()[:1000]
        if action == "confirm":
            DB.setdefault("payroll_corrections", []).append({
                "id": uuid.uuid4().hex[:12], "token": token,
                "company": co_name, "employee": name,
                "worker_name": name,
                "start": start, "end": end, "status": "confirmed",
                "note": note, "days": [], "submitted_at": now_iso(),
                "applied_at": None})
            save_db()
            msg = "confirmed"
        elif action == "correct":
            changed = []
            for d in days:
                iso = d["date"]
                nin = (request.form.get(f"in_{iso}") or "").strip()
                nout = (request.form.get(f"out_{iso}") or "").strip()
                oin, oout = d["in24"], d["out24"]
                if (not nin or nin == oin) and (not nout or nout == oout):
                    continue
                fin, fout = nin or oin, nout or oout
                if fin and fout:
                    _in_m = _parse_time12(fin)
                    _out_m = _parse_time12(fout)
                    if _in_m is not None and _out_m is not None:
                        nh = _fmt_hours(_span_hours(_in_m, _out_m))
                    else:
                        nh = d["hours"]
                else:
                    nh = d["hours"]
                changed.append({"date": iso, "orig_in": oin,
                                "orig_out": oout, "orig_hours": d["hours"],
                                "new_in": fin, "new_out": fout,
                                "new_hours": nh})
            if not changed:
                msg = "nochange"
            else:
                DB.setdefault("payroll_corrections", []).append({
                    "id": uuid.uuid4().hex[:12], "token": token,
                    "company": co_name, "employee": name,
                    "worker_name": name,
                    "start": start, "end": end, "status": "correction",
                    "note": note, "days": changed,
                    "submitted_at": now_iso(), "applied_at": None})
                save_db()
                diff_lines = []
                for cd in changed:
                    o_out = _t12(cd["orig_out"]) if cd["orig_out"] else "On shift"
                    diff_lines.append(
                        f"{cd['date']}: {_t12(cd['orig_in'])} – {o_out} "
                        f"({cd['orig_hours']}h) → {_t12(cd['new_in'])} – "
                        f"{_t12(cd['new_out'])} ({cd['new_hours']}h)")
                import html as _html
                body = ("\n".join([
                    f"Payroll correction from {name} ({co_name})",
                    f"Period: {start} – {end}",
                    f"Note: {note or '(no note)'}", ""] + diff_lines + [
                    "",
                    "Review: " + BASE_URL.rstrip("/")
                    + "/payroll/corrections"]))
                sheets_post({"action": "sendEmail", "to": "info@prismxe.com",
                             "subject": f"Payroll correction: {name} "
                                        f"{start} – {end}",
                             "body": body,
                             "html": _html.escape(body).replace("\n", "<br>")},
                            timeout=30)
                msg = "corrected"
    return render_template("payroll/payroll_review.html", tok=tok,
                           name=name, company=co_name, start=start, end=end,
                           days=days, data=data, msg=msg)


@bp.route("/corrections")
def payroll_corrections():
    recs = sorted(DB.setdefault("payroll_corrections", []),
                  key=lambda r: r.get("submitted_at") or "", reverse=True)
    return render_template("payroll/payroll_corrections.html", recs=recs,
                           t12=_t12)


@bp.post("/corrections/<cid>/apply")
def payroll_correction_apply(cid):
    """Apply one payroll correction: update the day's payroll entry
    clock-in / clock-out and recompute its hours. Original values
    stay in the correction record as the audit trail. An overnight
    span (out <= in) sets clock_out_date to the next day."""
    DB.setdefault("payroll_corrections", [])
    rec = next((r for r in DB["payroll_corrections"]
                if r.get("id") == cid), None)
    if not rec or rec.get("status") != "correction":
        flash("Nothing to apply.")
        return redirect(url_for(".payroll_corrections"))
    co_name = rec.get("company") or ""
    employee = rec.get("employee") or rec.get("worker_name") or ""
    for cd in rec["days"]:
        d = cd["date"]
        rows = sorted(
            [e for e in DB.get("entries", [])
             if e.get("company") == co_name
             and (e.get("employee") or "") == employee
             and (e.get("date") or "") == d],
            key=lambda e: _parse_time12(e.get("clock_in") or "")
            if _parse_time12(e.get("clock_in") or "") is not None
            else 24 * 60)
        if not rows:
            continue
        first, last = rows[0], rows[-1]
        touched = set()
        if cd.get("new_in") and cd["new_in"] != cd.get("orig_in"):
            first["clock_in"] = _fmt_time12(_parse_time12(cd["new_in"]))
            touched.add(first.get("id"))
        if cd.get("new_out") and cd["new_out"] != cd.get("orig_out"):
            last["clock_out"] = _fmt_time12(_parse_time12(cd["new_out"]))
            touched.add(last.get("id"))
        for t in rows:
            if t.get("id") in touched:
                in_m = _parse_time12(t.get("clock_in") or "")
                out_m = _parse_time12(t.get("clock_out") or "")
                if in_m is not None and out_m is not None:
                    if out_m <= in_m:
                        t["clock_out_date"] = (
                            date.fromisoformat(d)
                            + timedelta(days=1)).isoformat()
                    else:
                        t["clock_out_date"] = None
                    t["payroll_hours"] = _span_hours(in_m, out_m)
    rec["status"] = "applied"
    rec["applied_at"] = now_iso()
    save_db()
    flash(f"Applied corrections from {rec.get('worker_name', '—')}.")
    return redirect(url_for(".payroll_corrections"))


def now_iso():
    return datetime.now(PHOENIX).isoformat(timespec="seconds")


def _group_employees():
    """Group rate rows + time entries into persons (one worker across
    all companies).

    A person is keyed by employee_id when one is set, else by name. A
    rate row without an ID joins the person with the same name, so a
    worker who has an ID in one company and no ID yet in another is
    still one person. Returns a list of person dicts, sorted by name:
      {key, name, employee_id, companies: {company: rate row},
       entries: [...]}
    """
    persons = {}
    by_name = {}

    def _person_for(name, employee_id):
        eid = (employee_id or "").strip() or None
        if eid:
            key = ("id", eid)
            if key not in persons:
                # Merge in a no-ID person with this name, if any.
                nkey = ("name", name)
                if nkey in persons:
                    p = persons.pop(nkey)
                    p["key"] = key
                    p["employee_id"] = eid
                    persons[key] = p
                else:
                    persons[key] = {"key": key, "name": name,
                                    "employee_id": eid, "companies": {},
                                    "entries": []}
            by_name[name] = key
            return persons[key]
        key = by_name.get(name)
        if key is not None and key in persons:
            return persons[key]
        key = ("name", name)
        if key not in persons:
            persons[key] = {"key": key, "name": name,
                            "employee_id": None, "companies": {},
                            "entries": []}
            by_name.setdefault(name, key)
        return persons[key]

    for r in DB.get("rates", []):
        p = _person_for(r.get("name") or "", r.get("employee_id"))
        cur = p["companies"].get(r.get("company"))
        if cur is None or (r.get("effective_from") or "") >= \
                (cur.get("effective_from") or ""):
            p["companies"][r.get("company")] = r
        if (r.get("employee_id") or "").strip():
            p["employee_id"] = (r.get("employee_id") or "").strip()
    for e in DB.get("entries", []):
        p = _person_for(e.get("employee") or "", None)
        p["entries"].append(e)
    persons_list = sorted(persons.values(),
                          key=lambda p: (p["name"] or "").lower())
    for p in persons_list:
        p["active"] = _person_active(p)
    return persons_list


def _person_status_key(person):
    """The durable key for one worker's Active/Inactive status:
    their employee ID when set, else their name."""
    eid = (person.get("employee_id") or "").strip()
    if eid:
        return "id:" + eid
    return "name:" + (person.get("name") or "")


def _person_active(person):
    """True unless this worker was marked Inactive. Stored in
    DB["employee_status"] as {key: False} for inactive workers
    only; everyone else is Active by default. An ID key wins;
    a name key still applies when the worker has no ID yet."""
    status = DB.get("employee_status", {})
    if person.get("employee_id"):
        key = "id:" + person["employee_id"]
        if key in status:
            return bool(status[key])
    key = "name:" + (person.get("name") or "")
    if key in status:
        return bool(status[key])
    return True


def _set_person_active(person, active):
    """Mark one worker Active/Inactive. Clears any stale key (ID
    or name) first, so a worker who gains an ID keeps the status
    they were given."""
    status = DB.setdefault("employee_status", {})
    eid = (person.get("employee_id") or "").strip()
    if eid:
        status.pop("id:" + eid, None)
    status.pop("name:" + (person.get("name") or ""), None)
    if not active:
        status[_person_status_key(person)] = False


def _person_url_key(person):
    """The URL key for a person: their employee ID when set, else name."""
    return person.get("employee_id") or person.get("name") or ""


def _find_person(key):
    """Find one person by employee_id or by name (URL key)."""
    key = (key or "").strip()
    if not key:
        return None
    for p in _group_employees():
        if (p.get("employee_id") or "") == key:
            return p
        if (p.get("name") or "") == key:
            return p
    return None


def _person_db_rows(person):
    """The DB rows belonging to one person: (rate rows, entries,
    aliases). A rate row belongs to the person when its employee_id
    matches the person's ID or its name matches the person's name."""
    eid = person.get("employee_id")
    name = person.get("name") or ""
    rates = [r for r in DB.get("rates", [])
             if ((eid and (r.get("employee_id") or "").strip() == eid)
                 or (r.get("name") or "") == name)]
    entries = [e for e in DB.get("entries", [])
               if (e.get("employee") or "") == name]
    aliases = [a for a in DB.get("aliases", [])
               if (a.get("alias") or "") == name
               or (a.get("canonical") or "") == name]
    return rates, entries, aliases


@bp.get("/employees")
def employees():
    """Employees, company first then employee: every company with its
    workers (name, ID, rates, entries, hours in that company). One
    worker can appear under several companies."""
    persons = _group_employees()
    companies = sorted(_visible_companies(DB.get("companies", [])),
                       key=lambda c: (c.get("name") or "").lower())
    # Per company: the persons who have a rate row or entries there.
    by_company = {c["name"]: [] for c in companies}
    for p in persons:
        p_companies = set(p["companies"].keys())
        for e in p["entries"]:
            p_companies.add(e.get("company"))
        for cname in p_companies:
            if cname not in by_company:
                continue
            rate = p["companies"].get(cname)
            centries = [e for e in p["entries"]
                        if e.get("company") == cname]
            hours = round(sum(float(e.get("payroll_hours") or 0)
                              for e in centries), 2)
            by_company[cname].append({
                "person": p, "rate": rate,
                "entries": len(centries), "hours": hours})
    for cname in by_company:
        by_company[cname].sort(key=lambda r: (r["person"]["name"] or "").lower())
    commissions_by = {}
    for link in DB.get("commissions", []):
        if not _company_name_allowed(link.get("company")):
            continue
        commissions_by.setdefault(
            (link.get("company"), link.get("employee")), []).append(link)
    return render_template(
        "payroll/employees.html", companies=companies,
        by_company=by_company,
        total=len({r["person"]["key"] for rows_ in by_company.values()
                   for r in rows_}),
        commission_options=_commission_options(),
        commissions_by=commissions_by,
        money=_money, fmt_hours=_fmt_hours)


@bp.post("/employees")
def employees_add():
    """Add a new employee to a company (creates their rate row)."""
    name = (request.form.get("name") or "").strip()
    to_slug = (request.form.get("to_company") or "").strip()
    co = find_company(to_slug) if to_slug else None
    employee_id = (request.form.get("employee_id") or "").strip()
    shift = (request.form.get("shift") or "").strip() or None
    position = (request.form.get("position") or "").strip() or None
    payroll_company = _payroll_company_value(
        request.form.get("payroll_company"))
    try:
        staffing = float(request.form.get("staffing"))
    except (TypeError, ValueError):
        staffing = None
    try:
        billing = float(request.form.get("billing"))
    except (TypeError, ValueError):
        billing = None
    if not name or co is None:
        flash("Pick a company and enter a name.")
        return redirect(url_for(".employees"))
    if any(r.get("company") == co["name"]
           and (r.get("name") or "") == name
           for r in DB.get("rates", [])):
        flash(f"{name} already has a rate row in {co['name']}.")
        return redirect(url_for(".employees"))
    if employee_id:
        dup = next((r for r in DB.get("rates", [])
                    if (r.get("employee_id") or "").strip() == employee_id
                    and (r.get("name") or "") != name), None)
        if dup is not None:
            flash(f"Employee ID {employee_id} is already used by "
                  f"{dup.get('name')} ({dup.get('company')}).")
            return redirect(url_for(".employees"))
    DB["rates"].append({
        "id": "rate-" + uuid.uuid4().hex[:8], "name": name,
        "company": co["name"], "staffing": staffing,
        "billing": billing, "employee_id": employee_id or None,
        "shift": shift, "position": position,
        "payroll_company": payroll_company,
        "group": (parse_group(request.form.get("group"))
                  if "group" in request.form
                  else employee_group(name, co["name"])),
    })
    save_db()
    flash(f"Added {name} to {co['name']}.")
    return redirect(url_for(".employee_detail",
                            person=_person_url_key(
                                _find_person(employee_id or name))))


@bp.get("/employees/<person>")
def employee_detail(person):
    """One page to manage everything about one worker: their name and
    employee ID, their rate in every company they belong to, adding
    them to another company, and all their time entries."""
    p = _find_person(person)
    if p is None:
        return "Unknown employee", 404
    rates, entries, aliases = _person_db_rows(p)
    if _payroll_scope() is not None:
        rates = [r for r in rates
                 if _company_name_allowed(r.get("company"))]
        entries = [e for e in entries
                   if _company_name_allowed(e.get("company"))]
        aliases = [a for a in aliases
                   if _company_name_allowed(a.get("company"))]
        if not rates and not entries:
            return _forbidden()
    companies = sorted(_visible_companies(DB.get("companies", [])),
                       key=lambda c: (c.get("name") or "").lower())
    in_companies = {r.get("company") for r in rates}
    other_companies = [c for c in companies
                       if c["name"] not in in_companies]
    entries_sorted = sorted(entries, key=lambda e: (e.get("date") or ""))
    total_hours = round(sum(float(e.get("payroll_hours") or 0)
                            for e in entries), 2)
    return render_template(
        "payroll/employee_detail.html", person=p, rates=rates,
        entries=entries_sorted, aliases=aliases,
        companies=companies, other_companies=other_companies,
        total_hours=total_hours, money=_money, fmt_hours=_fmt_hours)


def _history_period_args():
    """(start, end) for the work history; default = last 30 days."""
    today = datetime.now(PHOENIX).date()
    start = _parse_date(request.args.get("from"),
                        today - timedelta(days=29))
    end = _parse_date(request.args.get("to"), today)
    if start > end:
        start, end = end, start
    return start, end


def _history_data(person, start, end):
    """One worker's work in a period: (rows, total hours, per-company
    hours). Rows are one per day, newest first, with a weekday label.
    Entries filed under an alias of this person are included too."""
    _rates, _entries, aliases = _person_db_rows(person)
    names = {person.get("name") or ""}
    for a in aliases:
        if (a.get("canonical") or "") == (person.get("name") or ""):
            names.add((a.get("alias") or "").strip())
        if (a.get("alias") or "") == (person.get("name") or ""):
            names.add((a.get("canonical") or "").strip())
    names.discard("")
    rows = [e for e in DB.get("entries", [])
            if _company_name_allowed(e.get("company"))
            and (e.get("employee") or "") in names
            and start.isoformat() <= (e.get("date") or "")
            <= end.isoformat()]
    rows.sort(key=lambda e: (e.get("date") or ""), reverse=True)
    display = []
    for e in rows:
        try:
            _wd = date.fromisoformat(e.get("date") or "").strftime("%a")
        except ValueError:
            _wd = ""
        d = dict(e)
        d["weekday"] = _wd
        display.append(d)
    rows = display
    total = round(sum(float(e.get("payroll_hours") or 0) for e in rows), 2)
    by_company = {}
    for e in rows:
        co = e.get("company") or ""
        by_company[co] = (by_company.get(co, 0.0)
                          + float(e.get("payroll_hours") or 0))
    by_company = sorted(((co, round(h, 2))
                         for co, h in by_company.items()),
                        key=lambda x: -x[1])
    return rows, total, by_company


@bp.get("/employees/<person>/history")
def employee_history(person):
    """One worker's work across every company: which day they worked
    where, and how many hours. One row per day, newest first, with a
    per-company hours breakdown for the shown period."""
    p = _find_person(person)
    if p is None:
        return "Unknown employee", 404
    start, end = _history_period_args()
    rows, total, by_company = _history_data(p, start, end)
    companies = sorted(_visible_companies(DB.get("companies", [])),
                       key=lambda c: (c.get("name") or "").lower())
    return render_template(
        "payroll/employee_history.html", person=p, rows=rows,
        start=start, end=end, total_hours=total,
        by_company=by_company, companies=companies,
        money=_money, fmt_hours=_fmt_hours)


@bp.get("/work-history")
def work_history():
    """Work History, front and centre: pick any employee and see
    which day they worked where, and how many hours. Same table as
    the per-employee history page, with the picker on top so it is
    one click from the top nav."""
    persons = _group_employees()
    if _payroll_scope() is not None:
        persons = [p for p in persons
                   if any(_company_name_allowed(c)
                          for c in p["companies"])
                   or any(_company_name_allowed(e.get("company"))
                          for e in p["entries"])]
    key = (request.args.get("employee") or "").strip()
    p = _find_person(key) if key else None
    start, end = _history_period_args()
    rows, total, by_company = _history_data(p, start, end) if p \
        else ([], 0.0, [])
    companies = sorted(_visible_companies(DB.get("companies", [])),
                       key=lambda c: (c.get("name") or "").lower())
    return render_template(
        "payroll/work_history.html", persons=persons, person=p,
        rows=rows, start=start, end=end, total_hours=total,
        by_company=by_company, companies=companies,
        money=_money, fmt_hours=_fmt_hours)


@bp.post("/employees/<person>")
def employee_detail_post(person):
    """Save changes for one worker: their name/ID, one company's rate,
    adding them to another company, or removing them from one."""
    p = _find_person(person)
    if p is None:
        return "Unknown employee", 404
    action = request.form.get("action") or ""
    rates, entries, aliases = _person_db_rows(p)
    if _payroll_scope() is not None:
        if action in ("save_person", "set_status"):
            return _forbidden()
        if not any(_company_name_allowed(r.get("company"))
                   for r in rates) and not any(
                _company_name_allowed(e.get("company"))
                for e in entries):
            return _forbidden()
    old_name = p["name"]
    old_id = p.get("employee_id")

    if action == "set_status":
        active = (request.form.get("active") == "1")
        _set_person_active(p, active)
        save_db()
        flash(f"{old_name} is now {'Active' if active else 'Inactive'}.")
        return redirect(url_for(".employee_detail",
                                person=_person_url_key(p)))

    if action == "save_person":
        new_name = (request.form.get("new_name") or "").strip() or old_name
        new_id = (request.form.get("employee_id") or "").strip() or None
        # The worker is the same person under the new name/ID: keep
        # their Active/Inactive status (captured before the rename).
        was_active = p.get("active", True)
        # Refuse a rename that would collide with a different person,
        # and an ID already used by a different person.
        for other in _group_employees():
            if other["key"] == p["key"]:
                continue
            if (other.get("name") or "") == new_name:
                flash(f"Cannot rename to {new_name}: that name already "
                      f"belongs to another employee.")
                return redirect(url_for(".employee_detail",
                                        person=_person_url_key(p)))
            if new_id and (other.get("employee_id") or "") == new_id:
                flash(f"Employee ID {new_id} is already used by "
                      f"{other.get('name')}.")
                return redirect(url_for(".employee_detail",
                                        person=_person_url_key(p)))
        for r in rates:
            r["name"] = new_name
            r["employee_id"] = new_id
        for e in entries:
            e["employee"] = new_name
        for a in aliases:
            if (a.get("alias") or "") == old_name:
                a["alias"] = new_name
            if (a.get("canonical") or "") == old_name:
                a["canonical"] = new_name
        # Move their Active/Inactive status to the new name/ID.
        _status = DB.setdefault("employee_status", {})
        if old_id:
            _status.pop("id:" + old_id, None)
        _status.pop("name:" + old_name, None)
        if not was_active:
            if new_id:
                _status["id:" + new_id] = False
            else:
                _status["name:" + new_name] = False
        if not rates and new_id:
            # No rate row to hold the ID: create one in the company of
            # their earliest entry (or the first company).
            first_co = None
            if entries:
                first_co = sorted(entries,
                                  key=lambda e: (e.get("date") or ""))[0].get("company")
            if not first_co and DB.get("companies"):
                first_co = DB["companies"][0]["name"]
            if first_co:
                DB["rates"].append({
                    "id": "rate-" + uuid.uuid4().hex[:8], "name": new_name,
                    "company": first_co, "staffing": None, "billing": None,
                    "employee_id": new_id,
                })
        save_db()
        flash(f"Updated {new_name}.")
        return redirect(url_for(".employee_detail",
                                person=new_id or new_name))

    if action == "save_rate":
        to_slug = (request.form.get("to_company") or "").strip()
        co = find_company(to_slug) if to_slug else None
        if co is None:
            flash("Unknown company.")
            return redirect(url_for(".employee_detail",
                                    person=_person_url_key(p)))
        try:
            staffing = float(request.form.get("staffing"))
        except (TypeError, ValueError):
            staffing = None
        try:
            billing = float(request.form.get("billing"))
        except (TypeError, ValueError):
            billing = None
        try:
            billing_night = float(request.form.get("billing_night"))
        except (TypeError, ValueError):
            billing_night = None
        shift = (request.form.get("shift") or "").strip() or None
        position = (request.form.get("position") or "").strip() or None
        payroll_company = _payroll_company_value(
            request.form.get("payroll_company"))
        rid = request.form.get("rate_id") or ""
        rate = next((r for r in rates if r.get("id") == rid), None) \
            or _latest_rate([r for r in rates
                             if r.get("company") == co["name"]])
        if rate is None:
            flash(f"{old_name} is not in {co['name']} yet — "
                  f"add them to that company first.")
        else:
            rate["staffing"] = staffing
            rate["billing"] = billing
            rate["billing_night"] = billing_night
            rate["shift"] = shift
            rate["position"] = position
            rate["payroll_company"] = payroll_company
            if "effective_from" in request.form:
                rate["effective_from"] = _effective_from_value(
                    request.form.get("effective_from"))
            save_db()
            flash(f"Updated {old_name}'s rate in {co['name']}.")
        return redirect(url_for(".employee_detail",
                                person=_person_url_key(p)))

    if action == "add_affiliation":
        to_slug = (request.form.get("to_company") or "").strip()
        co = find_company(to_slug) if to_slug else None
        if co is None:
            flash("Pick a company.")
            return redirect(url_for(".employee_detail",
                                    person=_person_url_key(p)))
        if any(r.get("company") == co["name"] for r in rates):
            flash(f"{old_name} is already in {co['name']}.")
            return redirect(url_for(".employee_detail",
                                    person=_person_url_key(p)))
        try:
            staffing = float(request.form.get("staffing"))
        except (TypeError, ValueError):
            staffing = None
        try:
            billing = float(request.form.get("billing"))
        except (TypeError, ValueError):
            billing = None
        try:
            billing_night = float(request.form.get("billing_night"))
        except (TypeError, ValueError):
            billing_night = None
        shift = (request.form.get("shift") or "").strip() or None
        position = (request.form.get("position") or "").strip() or None
        payroll_company = _payroll_company_value(
            request.form.get("payroll_company"))
        DB["rates"].append({
            "id": "rate-" + uuid.uuid4().hex[:8], "name": old_name,
            "company": co["name"], "staffing": staffing,
            "billing": billing, "billing_night": billing_night,
            "employee_id": old_id,
            "shift": shift, "position": position,
            "payroll_company": payroll_company,
        })
        save_db()
        flash(f"Added {old_name} to {co['name']}.")
        return redirect(url_for(".employee_detail",
                                person=_person_url_key(p)))

    if action == "remove_affiliation":
        to_slug = (request.form.get("to_company") or "").strip()
        co = find_company(to_slug) if to_slug else None
        if co is None:
            flash("Unknown company.")
            return redirect(url_for(".employee_detail",
                                    person=_person_url_key(p)))
        if any(e.get("company") == co["name"] for e in entries):
            flash(f"{old_name} has time entries in {co['name']} — "
                  f"remove those first.")
            return redirect(url_for(".employee_detail",
                                    person=_person_url_key(p)))
        before = len(DB["rates"])
        DB["rates"] = [r for r in DB["rates"]
                       if not (r.get("company") == co["name"]
                               and (r.get("name") or "") == old_name)]
        if len(DB["rates"]) < before:
            save_db()
            flash(f"Removed {old_name} from {co['name']}.")
        return redirect(url_for(".employee_detail",
                                person=_person_url_key(p)))

    return redirect(url_for(".employee_detail", person=_person_url_key(p)))


@bp.post("/employees/<person>/status")
def employee_status(person):
    """Flip one worker Active/Inactive from the employees index.
    Same status store as the detail page; returns to the index."""
    p = _find_person(person)
    if p is None:
        return "Unknown employee", 404
    if _payroll_scope() is not None:
        return _forbidden()
    active = (request.form.get("active") == "1")
    _set_person_active(p, active)
    save_db()
    if _is_fetch():
        return _fetch_ok(
            f"{p['name']} is now {'Active' if active else 'Inactive'}.",
            active=active)
    flash(f"{p['name']} is now {'Active' if active else 'Inactive'}.")
    return redirect(url_for(".employees"))


# ----------------------------------------------------------------- aliases
@bp.post("/<company>/aliases")
def save_alias(company):
    """Map an as-entered name to an existing rate row (or remove a map).

    The mapping is stored and applied automatically on every later
    import and payroll run. Nothing is ever auto-guessed: only the
    exact (alias + company) pair the user saved here is applied.
    """
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    action = request.form.get("action") or ""
    if action == "delete":
        aid = request.form.get("id") or ""
        before = len(DB["aliases"])
        DB["aliases"] = [a for a in DB["aliases"] if a.get("id") != aid]
        if len(DB["aliases"]) < before:
            save_db()
            flash("Name mapping removed.")
    else:
        alias = (request.form.get("alias") or "").strip()
        canonical = (request.form.get("canonical") or "").strip()
        if alias and canonical:
            known = {(r.get("name") or "").strip()
                     for r in DB.get("rates", [])
                     if (r.get("company") or "").strip() == co["name"]}
            if canonical not in known:
                flash(f"No rate row named '{canonical}' for "
                      f"{co['name']} — add the rate first.")
            else:
                for a in DB["aliases"]:
                    if ((a.get("alias") or "").strip() == alias
                            and (a.get("company") or "").strip()
                            == co["name"]):
                        a["canonical"] = canonical
                        save_db()
                        flash(f"'{alias}' is now mapped to "
                              f"'{canonical}'.")
                        break
                else:
                    DB["aliases"].append({
                        "id": "alias-" + uuid.uuid4().hex[:8],
                        "company": co["name"], "alias": alias,
                        "canonical": canonical,
                    })
                    save_db()
                    flash(f"'{alias}' is now mapped to '{canonical}'. "
                          f"Future imports map it automatically.")
        else:
            flash("Pick a rate row to map the name to.")
    nxt = (request.form.get("next") or "").strip()
    if nxt.startswith("/payroll/"):
        return redirect(nxt)
    return redirect(url_for(".entries", company=co["slug"],
                            **{"from": start.isoformat(),
                               "to": end.isoformat()}))


# ------------------------------------------------------- import from app
@bp.get("/<company>/import-app")
def import_app(company):
    """Pick a source + period, preview derived hours, then confirm.

    Preview-first, always: nothing is imported from this page. The
    preview re-derives rows from the source files on every load, so
    the confirm step sees exactly what the user saw."""
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    source = (request.args.get("source") or "").strip().lower()
    preview = None
    preview_url = ""
    if source in SOURCES:
        preview = build_preview(BASE_DIR, source, co["name"],
                                DB.get("rates", []), DB.get("aliases", []),
                                start, end)
        preview_url = url_for(".import_app", company=co["slug"],
                              source=source,
                              **{"from": start.isoformat(),
                                 "to": end.isoformat()})
    unmatched = sorted({r["employee"]
                        for r in (preview["rows"] if preview else [])
                        if not r.get("matched")})
    names = sorted({r["name"] for r in DB.get("rates", [])
                    if r.get("company") == co["name"]})
    return render_template(
        "payroll/import_app.html", company=co,
        start=start.isoformat(), end=end.isoformat(),
        sources=SOURCES, source=source, preview=preview,
        unmatched=unmatched, names=names, preview_url=preview_url,
        hours_rule=HOURS_RULE_TEXT)


@bp.post("/<company>/import-app/confirm")
def import_app_confirm(company):
    co = find_company(company)
    if co is None:
        return "Unknown company", 404
    start, end = _period_args()
    source = (request.form.get("source") or "").strip().lower()
    if source not in SOURCES:
        flash("Pick a source first.")
        return redirect(url_for(".import_app", company=co["slug"],
                                **{"from": start.isoformat(),
                                   "to": end.isoformat()}))
    # Re-derive from the source files — never trust posted row data.
    preview = build_preview(BASE_DIR, source, co["name"],
                            DB.get("rates", []), DB.get("aliases", []),
                            start, end)
    to_add, n_dupes, unmatched = import_rows(
        preview["rows"], DB.get("entries", []), co["name"],
        DB.get("aliases", []), source_label=preview["label"],
        source=source,
        dedupe_by_date=(SOURCES[source]["kind"] == "punches"))
    for e in to_add:
        e["id"] = uuid.uuid4().hex[:12]
        DB["entries"].append(e)
    if to_add:
        save_db()
    msg = (f"Imported {len(to_add)} row(s) from {preview['label']}, "
           f"skipped {n_dupes} duplicate(s).")
    if unmatched:
        names = sorted({r["employee"] for r in unmatched})
        msg += (f" {len(unmatched)} row(s) without a rate match were NOT "
                f"imported: " + ", ".join(names)
                + ". Map them on the preview and confirm again.")
    if preview["skipped"]:
        msg += (f" {len(preview['skipped'])} open shift(s) skipped "
                f"(still clocked in).")
    flash(msg)
    return redirect(url_for(".entries", company=co["slug"],
                            **{"from": start.isoformat(),
                               "to": end.isoformat()}))
