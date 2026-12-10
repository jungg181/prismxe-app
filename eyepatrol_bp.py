"""EyePatrol — LGES site security patrol clock in / out.

A deliberately SIMPLE sibling of the Patrol board: no timetable, no
equipment, no shifts. Security guards patrolling the whole LGES site
clock in / out from their phones (QR code -> this page), exactly like
the Patrol clock page:

- identity = name + email, remembered on the phone (localStorage)
- punches stored as in/out events; GPS captured on each punch and
  pinged every ~60 s while on duty (staff locations on the admin page)
- admin page (password): who is on duty now, all records with
  edit/delete, worker list, CSV export
- weekly payroll grid + .xlsx download, same layout as Patrol payroll
- QR code image at /eyepatrol/qr.png (points at the clock page)

Data: data_eyepatrol.json next to this file, auto-backed-up to Google
Sheets when the EYEPATROL_SHEETS_URL env var points at the deployed
Apps Script web app (see sheets_apps_script_eyepatrol.js) — same
saveData / getData / punch protocol as the Patrol app, and restored
from Sheets on startup when the local file is missing.
"""
import os
import io
import csv
import json
import uuid
import hashlib
import secrets
import threading
import urllib.request
from functools import wraps
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import (Blueprint, render_template, request, redirect, url_for,
                   session, jsonify, send_file, abort, make_response)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'data_eyepatrol.json')
TZ = ZoneInfo("America/Phoenix")
BASE_URL = os.environ.get("BASE_URL", "https://app.prismxe.com")

bp = Blueprint('eyepatrol', __name__, url_prefix='/eyepatrol',
               template_folder='templates/eyepatrol')

# Same admin password as the Patrol board unless rotated via env var.
ADMIN_PASSWORD_HASH = os.environ.get(
    'ADMIN_PASSWORD_HASH',
    '3a5d9797c6b9313b4e79eed8c8d369e94eabe3700cf864c625e510ebba02f5b7')
ADMIN_SESSION_KEY = 'eyepatrol_admin'

SHEETS_URL = os.environ.get('EYEPATROL_SHEETS_URL', '')


# ================= Sheets backup (best effort, never raises) =================

def sheets_post(payload, timeout=12):
    if not SHEETS_URL:
        return None
    try:
        req = urllib.request.Request(
            SHEETS_URL, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"eyepatrol sheets_post failed: {e}", flush=True)
        return None


def sheets_get_data(timeout=15):
    if not SHEETS_URL:
        return None
    try:
        with urllib.request.urlopen(SHEETS_URL + "?action=getData",
                                    timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")).get("data")
    except Exception as e:  # noqa: BLE001
        print(f"eyepatrol sheets_get_data failed: {e}", flush=True)
        return None


def sheets_post_async(payload):
    if SHEETS_URL:
        threading.Thread(target=sheets_post, args=(payload,),
                         daemon=True).start()


def sync_data_to_sheets():
    if SHEETS_URL:
        sheets_post_async({"action": "saveData", "data": DB})


# ================= DB =================

def seed():
    return {"workers": [], "punches": [], "checkpoints": [], "scans": [],
            "settings": {"round_hours": 2}}


def _defaults(d):
    for k in ('workers', 'punches', 'checkpoints', 'scans', 'alerts'):
        d.setdefault(k, [])
    d.setdefault('settings', {}).setdefault('round_hours', 2)
    return d


def load_db():
    try:
        with open(DB_PATH) as f:
            d = json.load(f)
        return _defaults(d)
    except Exception:
        pass
    # Local file missing (fresh deploy / wiped disk): restore from Sheets.
    d = sheets_get_data()
    if isinstance(d, dict) and ('workers' in d or 'punches' in d):
        _defaults(d)
        try:
            with open(DB_PATH, 'w') as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
        return d
    return seed()


DB = load_db()


def save_db(sync=True):
    try:
        with open(DB_PATH, 'w') as f:
            json.dump(DB, f, ensure_ascii=False, indent=1)
    except Exception as e:  # noqa: BLE001
        print(f"eyepatrol save_db failed: {e}", flush=True)
    if sync:
        sync_data_to_sheets()


def new_id():
    return uuid.uuid4().hex[:12]


def now_iso():
    return datetime.now(TZ).isoformat(timespec='seconds')


def local_now():
    return datetime.now(TZ)


def find(coll, _id):
    for x in DB.get(coll, []):
        if x.get('id') == _id:
            return x
    return None


def worker_by_email(email):
    email = (email or '').strip().lower()
    for w in DB.get('workers', []):
        if (w.get('email') or '').strip().lower() == email:
            return w
    return None


def punch_status(email):
    email = (email or '').strip().lower()
    last = None
    for p in DB.get('punches', []):
        if (p.get('email') or '').strip().lower() == email:
            if last is None or (p.get('ts') or '') >= (last.get('ts') or ''):
                last = p
    if last and last.get('action') == 'in':
        return True, last
    return False, last


def clean_phone(raw):
    """Digits only; US 10-digit (a leading 1 is dropped). '' if not valid."""
    digits = ''.join(ch for ch in str(raw or '') if ch.isdigit())
    if len(digits) == 11 and digits.startswith('1'):
        digits = digits[1:]
    return digits if 10 <= len(digits) <= 15 else ''


def fmt_phone(p):
    p = p or ''
    return f'({p[:3]}) {p[3:6]}-{p[6:]}' if len(p) == 10 else p


def upsert_worker(name, email, phone=None):
    """Find the guard by email or add them; fill name/phone when missing.
    A phone sent by the phone app replaces an older one."""
    w = worker_by_email(email)
    if w is None:
        w = {"id": new_id(), "name": name, "email": email}
        DB['workers'].append(w)
    elif not w.get('name'):
        w['name'] = name
    ph = clean_phone(phone)
    if ph:
        w['phone'] = ph
    return w


@bp.route('/api/register', methods=['POST'])
def api_register():
    """First-time sign-up from the phone: name + phone + email."""
    d = request.get_json(force=True, silent=True) or {}
    name = (d.get('name') or '').strip()[:80]
    email = (d.get('email') or '').strip()[:120]
    if not name:
        return jsonify({'ok': False, 'error': 'Enter your full name.'}), 400
    if not clean_phone(d.get('phone')):
        return jsonify({'ok': False, 'error': 'Enter a valid phone number.'}), 400
    if '@' not in email or '.' not in email.split('@')[-1]:
        return jsonify({'ok': False, 'error': 'Enter a valid email address.'}), 400
    w = upsert_worker(name, email, d.get('phone'))
    save_db()
    return jsonify({'ok': True, 'name': w.get('name') or name, 'phone': w.get('phone', '')})


def on_duty_now():
    seen = {}
    for p in DB.get('punches', []):
        em = (p.get('email') or '').strip().lower()
        if not em:
            continue
        if em not in seen or (p.get('ts') or '') >= (seen[em].get('ts') or ''):
            seen[em] = p
    out = []
    for em, p in seen.items():
        if p.get('action') == 'in':
            p = dict(p)
            w = worker_by_email(em)
            if w:
                p['last_lat'] = w.get('last_lat')
                p['last_lng'] = w.get('last_lng')
                p['last_loc_ts'] = w.get('last_loc_ts')
            out.append(p)
    out.sort(key=lambda p: p.get('ts') or '')
    return out


def paired_records():
    """Pair in/out punches per email for records & payroll, newest first."""
    by_email = {}
    for p in sorted(DB.get('punches', []), key=lambda x: x.get('ts') or ''):
        by_email.setdefault((p.get('email') or '').strip().lower(),
                            []).append(p)
    rows = []
    for em, ps in by_email.items():
        i = 0
        while i < len(ps):
            if ps[i].get('action') == 'in':
                in_id = ps[i].get('id')
                cin = ps[i].get('ts')
                cout = None
                hours = None
                out_id = None
                name = ps[i].get('name')
                if i + 1 < len(ps) and ps[i + 1].get('action') == 'out':
                    cout = ps[i + 1].get('ts')
                    out_id = ps[i + 1].get('id')
                    try:
                        dt_in = datetime.fromisoformat(cin)
                        dt_out = datetime.fromisoformat(cout)
                        hours = round((dt_out - dt_in).total_seconds() / 3600, 2)
                    except (ValueError, TypeError):
                        pass
                    i += 2
                else:
                    i += 1
                rows.append({"email": em, "name": name,
                             "clock_in": cin, "clock_out": cout,
                             "hours": hours,
                             "in_id": in_id, "out_id": out_id})
            else:
                i += 1
    rows.sort(key=lambda r: r['clock_in'] or '', reverse=True)
    return rows


def hours_summary(start_s, end_s):
    """Every worker with their paired shifts inside [start_s, end_s]."""
    by_email = {}
    for r in paired_records():
        cin = r.get('clock_in') or ''
        if cin and start_s <= cin[:10] <= end_s:
            key = (r.get('email') or '').strip().lower()
            by_email.setdefault(key, []).append(r)
    out = []
    for w in sorted(DB['workers'], key=lambda x: x.get('name', '')):
        em = (w.get('email') or '').strip().lower()
        shifts = by_email.get(em, []) if em else []
        total = round(sum(s['hours'] for s in shifts
                          if s.get('hours') is not None), 2)
        out.append({'name': w.get('name', ''),
                    'email': w.get('email', ''),
                    'shifts': shifts, 'total': total})
    return out


# ================= WEEKLY PAYROLL (same math as Patrol) =================

def _week_monday(arg):
    """Monday (date) of the week containing arg (YYYY-MM-DD) or today."""
    try:
        d0 = datetime.fromisoformat(arg).date() if arg else None
    except (ValueError, TypeError):
        d0 = None
    if d0 is None:
        d0 = datetime.now(TZ).date()
    return d0 - timedelta(days=d0.weekday())


def _payroll_week(monday):
    """Attendance-sheet style week grid built from paired punches.

    One row per worker with shifts that week:
    {name, email, days: [ {in, out, hours} | None x7 ], total, reg, ot}.
    Times are minute-truncated 'HH:MM'; hours come from those minutes
    (overnight shifts wrap past midnight), matching the paper sheet.
    """
    days = [monday + timedelta(days=i) for i in range(7)]
    rows = []
    for entry in hours_summary(days[0].isoformat(), days[-1].isoformat()):
        cells = {}
        exact = {}
        for s in entry['shifts']:
            cin = s.get('clock_in') or ''
            if not cin:
                continue
            dkey = cin[:10]
            in_hm = cin[11:16]
            out_hm = (s['clock_out'][11:16] if s.get('clock_out') else '')
            hrs = None
            if out_hm:
                im = int(in_hm[:2]) * 60 + int(in_hm[3:5])
                om = int(out_hm[:2]) * 60 + int(out_hm[3:5])
                if om < im:
                    om += 24 * 60
                hrs = (om - im) / 60
            if dkey in cells and cells[dkey]['hours'] is not None \
                    and hrs is not None:
                prev = cells[dkey]
                exact[dkey] += hrs
                prev['hours'] = round(exact[dkey], 2)
                prev['out'] = out_hm
            else:
                exact[dkey] = hrs or 0
                cells[dkey] = {'in': in_hm, 'out': out_hm,
                               'hours': (round(hrs, 2)
                                         if hrs is not None else None)}
        if not cells:
            continue
        day_list = [cells.get(d.isoformat()) for d in days]
        total = round(sum(exact.values()), 2)
        rows.append({'name': entry['name'], 'email': entry['email'],
                     'days': day_list, 'total': total,
                     'reg': min(total, 40),
                     'ot': round(max(total - 40, 0), 2)})
    return rows


def _payroll_xlsx_bytes(monday, rows):
    """The week grid as an .xlsx in the paper Attendance Sheet layout.

    In/Out are real time values; Hours/Total/Reg/OT are formulas so
    edited times recalculate. The Sign column is left blank for the
    worker's signature.
    """
    from datetime import time as _time
    from openpyxl import Workbook
    from openpyxl.styles import (Font, Alignment, Border, Side,
                                 PatternFill)
    from openpyxl.utils import get_column_letter
    days = [monday + timedelta(days=i) for i in range(7)]
    day_names = ['Monday', 'Tuesday', 'Wednesday', 'Thursday',
                 'Friday', 'Saturday', 'Sunday']
    wb = Workbook()
    ws = wb.active
    ws.title = 'Weekly Payroll'
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.paperSize = ws.PAPERSIZE_LETTER
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.print_options.horizontalCentered = True
    thin = Side(style='thin', color='808080')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill('solid', fgColor='D9D9D9')
    center = Alignment(horizontal='center', vertical='center',
                       wrap_text=True)
    ncols = 14
    for col, w in {'A': 5, 'B': 22, 'C': 11, 'K': 9, 'L': 9,
                   'M': 9, 'N': 26}.items():
        ws.column_dimensions[col].width = w
    for i in range(7):
        ws.column_dimensions[get_column_letter(4 + i)].width = 10
    ws.merge_cells(start_row=1, start_column=1, end_row=1,
                   end_column=ncols)
    c = ws.cell(row=1, column=1, value='Weekly Payroll — EyePatrol')
    c.font = Font(bold=True, size=16)
    c.alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 26
    ws.merge_cells(start_row=2, start_column=1, end_row=2,
                   end_column=ncols)
    c = ws.cell(row=2, column=1,
                value=f"Week of Monday, {days[0].strftime('%B %d, %Y')}"
                      f" – Sunday, {days[-1].strftime('%B %d, %Y')}")
    c.font = Font(bold=True, size=11)
    c.alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[2].height = 18
    hr = 3
    for col, label in [(1, 'No'), (2, 'Name'), (3, 'Day / Date')]:
        ws.merge_cells(start_row=hr, start_column=col,
                       end_row=hr + 1, end_column=col)
        c = ws.cell(row=hr, column=col, value=label)
        c.font = Font(bold=True, size=10)
        c.fill = hdr_fill
        c.alignment = center
    for i, day in enumerate(days):
        col = 4 + i
        for r, val in [(hr, day_names[i]),
                       (hr + 1, day.strftime('%Y/%m/%d'))]:
            c = ws.cell(row=r, column=col, value=val)
            c.font = Font(bold=True, size=10)
            c.fill = hdr_fill
            c.alignment = center
    for col, label in [(11, 'Total Hours'), (12, 'Regular (≤40)'),
                       (13, 'Overtime (>40)'), (14, 'Sign')]:
        ws.merge_cells(start_row=hr, start_column=col,
                       end_row=hr + 1, end_column=col)
        c = ws.cell(row=hr, column=col, value=label)
        c.font = Font(bold=True, size=10)
        c.fill = hdr_fill
        c.alignment = center
    for r in (hr, hr + 1):
        for col in range(1, ncols + 1):
            ws.cell(row=r, column=col).border = border
    row = hr + 2
    first = row
    for idx, entry in enumerate(rows, start=1):
        base = row
        for col in (1, 2, 11, 12, 13, 14):
            ws.merge_cells(start_row=base, start_column=col,
                           end_row=base + 2, end_column=col)
        c = ws.cell(row=base, column=1, value=idx)
        c.alignment = center
        c = ws.cell(row=base, column=2, value=entry['name'])
        c.alignment = Alignment(horizontal='left', vertical='center')
        for j, label in enumerate(['Check In', 'Check Out', 'Hours']):
            c = ws.cell(row=base + j, column=3, value=label)
            c.alignment = center
            c.font = Font(size=9, italic=(j == 2))
        for i in range(7):
            col = 4 + i
            L = get_column_letter(col)
            cell = entry['days'][i]
            ci = ws.cell(row=base, column=col)
            co = ws.cell(row=base + 1, column=col)
            if cell:
                if cell['in']:
                    ci.value = _time(int(cell['in'][:2]),
                                     int(cell['in'][3:5]))
                    ci.number_format = 'h:mm'
                if cell['out']:
                    co.value = _time(int(cell['out'][:2]),
                                         int(cell['out'][3:5]))
                    co.number_format = 'h:mm'
            ci.alignment = center
            co.alignment = center
            h = ws.cell(row=base + 2, column=col)
            h.value = (f'=IF(OR({L}{base}="",{L}{base + 1}=""),"",'
                       f'({L}{base + 1}-{L}{base}'
                       f'+IF({L}{base + 1}<{L}{base},1,0))*24)')
            h.number_format = '0.00'
            h.alignment = center
        tot = ws.cell(row=base, column=11,
                      value=f'=SUM(D{base + 2}:J{base + 2})')
        tot.number_format = '0.00'
        tot.alignment = center
        tot.font = Font(bold=True)
        reg = ws.cell(row=base, column=12, value=f'=MIN(K{base},40)')
        reg.number_format = '0.00'
        reg.alignment = center
        ot = ws.cell(row=base, column=13,
                     value=f'=MAX(K{base}-40,0)')
        ot.number_format = '0.00'
        ot.alignment = center
        for r in range(base, base + 3):
            for col in range(1, ncols + 1):
                ws.cell(row=r, column=col).border = border
        row += 3
    ws.cell(row=row, column=2, value='TOTAL').font = Font(bold=True)
    bases = [first + 3 * i for i in range(len(rows))]
    for col, letter in [(11, 'K'), (12, 'L'), (13, 'M')]:
        c = ws.cell(row=row, column=col,
                    value='=' + '+'.join(f'{letter}{b}' for b in bases))
        c.font = Font(bold=True)
        c.alignment = center
        c.number_format = '0.00'
    for col in range(1, ncols + 1):
        ws.cell(row=row, column=col).border = border
    row += 2
    for label in ['Confirmed by', 'Manager', 'Approved']:
        ws.cell(row=row, column=2, value=label).font = Font(bold=True,
                                                            size=11)
        ws.merge_cells(start_row=row, start_column=3, end_row=row,
                       end_column=6)
        ws.cell(row=row, column=8, value='Sign').font = Font(bold=True,
                                                             size=11)
        ws.merge_cells(start_row=row, start_column=9, end_row=row,
                       end_column=12)
        for col in range(3, 7):
            ws.cell(row=row, column=col).border = Border(bottom=thin)
        for col in range(9, 13):
            ws.cell(row=row, column=col).border = Border(bottom=thin)
        row += 2
    ws.print_area = f'A1:N{row - 1}'
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ================= AUTH =================

def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **k):
        if session.get(ADMIN_SESSION_KEY) is not True:
            return redirect(url_for('eyepatrol.login',
                                    next=request.path))
        return fn(*a, **k)
    return wrapper


@bp.route('/login', methods=['GET', 'POST'])
def login():
    err = ''
    if request.method == 'POST':
        pw = request.form.get('password', '')
        if hashlib.sha256(pw.encode()).hexdigest() == ADMIN_PASSWORD_HASH:
            session[ADMIN_SESSION_KEY] = True
            nxt = request.form.get('next') or url_for('eyepatrol.admin')
            if not nxt.startswith('/eyepatrol'):
                nxt = url_for('eyepatrol.admin')
            return redirect(nxt)
        err = 'Wrong password.'
    return render_template('eyepatrol/login.html', error=err,
                           next=request.args.get('next', ''))


@bp.route('/logout')
def logout():
    session.pop(ADMIN_SESSION_KEY, None)
    return redirect(url_for('eyepatrol.clock'))


# ================= WORKER CLOCK PAGE =================

@bp.route('/')
def clock():
    return render_template('eyepatrol/clock.html', alert_reasons=ALERT_REASONS)


@bp.route('/sw.js')
def service_worker():
    """Service worker served from /eyepatrol/ so the installed phone app's
    scope is the whole EyePatrol site."""
    resp = send_file(os.path.join(BASE_DIR, 'static', 'eyepatrol', 'sw.js'),
                     mimetype='application/javascript')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@bp.route('/api/status')
def api_status():
    email = request.args.get('email', '')
    clocked_in, last = punch_status(email)
    return jsonify({'email': email, 'clocked_in': clocked_in,
                    'since': last.get('ts') if last else None})


@bp.route('/api/mine')
def api_mine():
    email = (request.args.get('email') or '').strip().lower()
    rows = [p for p in DB.get('punches', [])
            if (p.get('email') or '').strip().lower() == email]
    rows.sort(key=lambda p: p.get('ts') or '', reverse=True)
    return jsonify({'punches': rows[:30]})


@bp.route('/api/punch', methods=['POST'])
def api_punch():
    d = request.get_json(force=True)
    email = (d.get('email') or '').strip()
    name = (d.get('name') or '').strip()
    action = (d.get('action') or '').strip().lower()
    if '@' not in email or '.' not in email.split('@')[-1]:
        return jsonify({'ok': False,
                        'error': 'Enter a valid email address.'}), 400
    if not name:
        return jsonify({'ok': False, 'error': 'Enter your name.'}), 400
    if action not in ('in', 'out'):
        return jsonify({'ok': False, 'error': 'Invalid action.'}), 400
    clocked_in, _ = punch_status(email)
    if action == 'in' and clocked_in:
        return jsonify({'ok': False, 'error': 'Already clocked in.'}), 400
    if action == 'out' and not clocked_in:
        return jsonify({'ok': False, 'error': 'Not clocked in.'}), 400
    DB['punches'].append({"id": new_id(), "email": email, "name": name,
                          "action": action, "ts": now_iso(),
                          "source": "qr"})
    # auto-register worker by email
    worker = upsert_worker(name, email, d.get('phone'))
    # optional GPS from the phone — shown on the admin page
    try:
        lat = float(d.get('lat')) if d.get('lat') is not None else None
        lng = float(d.get('lng')) if d.get('lng') is not None else None
    except (TypeError, ValueError):
        lat = lng = None
    if lat is not None and lng is not None \
            and -90 <= lat <= 90 and -180 <= lng <= 180:
        worker['last_lat'] = lat
        worker['last_lng'] = lng
        worker['last_loc_ts'] = now_iso()
    save_db()
    sheets_post_async({"action": "punch", "punch": DB['punches'][-1]})
    clocked_in, last = punch_status(email)
    return jsonify({'ok': True, 'clocked_in': clocked_in,
                    'since': last.get('ts') if last else None})


@bp.route('/api/location', methods=['POST'])
def api_location():
    d = request.get_json(force=True) or {}
    email = (d.get('email') or '').strip().lower()
    try:
        lat = float(d.get('lat'))
        lng = float(d.get('lng'))
    except (TypeError, ValueError):
        return jsonify({'ok': False}), 400
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return jsonify({'ok': False}), 400
    w = worker_by_email(email)
    if w is None:
        return jsonify({'ok': False, 'error': 'Unknown worker'}), 404
    w['last_lat'] = lat
    w['last_lng'] = lng
    w['last_loc_ts'] = now_iso()
    save_db(sync=False)  # GPS pings every ~60s; not worth a Sheets sync
    return jsonify({'ok': True})


@bp.after_request
def add_cors(resp):
    if request.path.startswith('/eyepatrol/api/'):
        resp.headers['Access-Control-Allow-Origin'] = '*'
        resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        resp.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    return resp


# ================= QR CODE =================

@bp.route('/qr.png')
def qr_png():
    try:
        import qrcode
    except ImportError:
        abort(501)
    url = BASE_URL.rstrip('/') + '/eyepatrol/'
    img = qrcode.make(url, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png')


# ================= ADMIN =================

@bp.route('/admin')
@login_required
def admin():
    date_from = request.args.get('from', '')
    date_to = request.args.get('to', '')
    records = paired_records()
    if date_from:
        records = [r for r in records
                   if (r.get('clock_in') or '')[:10] >= date_from]
    if date_to:
        records = [r for r in records
                   if (r.get('clock_in') or '')[:10] <= date_to]
    workers = sorted(DB.get('workers', []),
                     key=lambda w: (w.get('name') or '').lower())
    return render_template('eyepatrol/admin.html',
                           on_duty=on_duty_now(),
                           records=records[:200],
                           workers=workers,
                           punches=sorted(DB.get('punches', []),
                                          key=lambda p: p.get('ts') or '',
                                          reverse=True)[:200],
                           date_from=date_from, date_to=date_to,
                           now=local_now())


@bp.route('/admin/workers/add', methods=['POST'])
@login_required
def worker_add():
    name = (request.form.get('name') or '').strip()
    email = (request.form.get('email') or '').strip()
    if name and email and worker_by_email(email) is None:
        upsert_worker(name, email, request.form.get('phone'))
        save_db()
    return _back()


@bp.route('/admin/workers/<wid>/delete', methods=['POST'])
@login_required
def worker_delete(wid):
    DB['workers'] = [w for w in DB['workers'] if w.get('id') != wid]
    save_db()
    return _back()


def _back():
    b = request.form.get('back') or ''
    return redirect(b if b.startswith('/eyepatrol/') else url_for('eyepatrol.admin'))


@bp.route('/admin/punch/edit', methods=['POST'])
@login_required
def punch_edit():
    pid = request.form.get('id', '')
    p = find('punches', pid)
    if p is not None:
        ts = (request.form.get('ts') or '').strip()
        if ts:
            try:
                dt = datetime.fromisoformat(ts)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=TZ)
                p['ts'] = dt.isoformat(timespec='seconds')
            except ValueError:
                pass
        name = (request.form.get('name') or '').strip()
        if name:
            p['name'] = name
        save_db()
    return redirect(url_for('eyepatrol.admin'))


@bp.route('/admin/punch/delete', methods=['POST'])
@login_required
def punch_delete():
    pid = request.form.get('id', '')
    DB['punches'] = [p for p in DB['punches'] if p.get('id') != pid]
    save_db()
    return redirect(url_for('eyepatrol.admin'))


@bp.route('/admin/export')
@login_required
def export_csv():
    date_from = request.args.get('from', '')
    date_to = request.args.get('to', '')
    records = paired_records()
    if date_from:
        records = [r for r in records
                   if (r.get('clock_in') or '')[:10] >= date_from]
    if date_to:
        records = [r for r in records
                   if (r.get('clock_in') or '')[:10] <= date_to]
    records = list(reversed(records))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['Name', 'Email', 'Clock In', 'Clock Out', 'Hours'])
    for r in records:
        w.writerow([r.get('name') or '', r.get('email') or '',
                    r.get('clock_in') or '', r.get('clock_out') or '',
                    r.get('hours') if r.get('hours') is not None else ''])
    resp = make_response(buf.getvalue())
    resp.headers['Content-Type'] = 'text/csv'
    resp.headers['Content-Disposition'] = \
        'attachment; filename=eyepatrol-timecard.csv'
    return resp


# ================= PAYROLL =================

@bp.route('/payroll')
@login_required
def payroll():
    monday = _week_monday(request.args.get('start'))
    days = [monday + timedelta(days=i) for i in range(7)]
    rows = _payroll_week(monday)
    return render_template(
        'eyepatrol/payroll.html', monday=monday, days=days, rows=rows,
        prev=(monday - timedelta(days=7)).isoformat(),
        next=(monday + timedelta(days=7)).isoformat())


@bp.route('/payroll.xlsx')
@login_required
def payroll_xlsx():
    monday = _week_monday(request.args.get('start'))
    rows = _payroll_week(monday)
    data = _payroll_xlsx_bytes(monday, rows)
    return send_file(
        io.BytesIO(data),
        mimetype='application/vnd.openxmlformats-officedocument'
                 '.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'eyepatrol-payroll-{monday.isoformat()}.xlsx')


# ================= BACKUP =================

@bp.route('/data/backup')
def data_backup():
    return jsonify(DB)



# ================= CHECKPOINT PATROL (guard tour) =================
# ~30 checkpoints around the site, each with a QR sticker. A guard scans
# the sticker with the phone camera -> /eyepatrol/cp/<code> records the
# visit (time, GPS, guard). Rounds are fixed windows of round_hours
# (default 2h) from local midnight; a round is complete when every active
# checkpoint has been visited in that window, in any order, by any guard.

def round_hours():
    try:
        h = float(DB.get('settings', {}).get('round_hours', 2))
    except (TypeError, ValueError):
        h = 2
    return min(max(h, 0.5), 12)


def window_for(dt):
    """(start, end) of the round window containing dt (aware, Arizona)."""
    h = round_hours()
    day = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    idx = int(((dt - day).total_seconds() / 3600) // h)
    start = day + timedelta(hours=idx * h)
    return start, min(start + timedelta(hours=h), day + timedelta(days=1))


def active_checkpoints():
    return sorted([c for c in DB.get('checkpoints', []) if c.get('active', True)],
                  key=lambda c: (c.get('no') or 0, c.get('name') or ''))


def checkpoint_by_code(code):
    return next((c for c in DB.get('checkpoints', []) if c.get('code') == code), None)


def _parse_ts(ts):
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ)


def round_status(start, end):
    """Per active checkpoint: first visit in [start, end) or None."""
    visits = {}
    for sc in DB.get('scans', []):
        t = _parse_ts(sc.get('ts'))
        if t is None or not (start <= t < end):
            continue
        cur = visits.get(sc['checkpoint_id'])
        if cur is None or sc['ts'] < cur['ts']:
            visits[sc['checkpoint_id']] = sc
    rows = []
    for c in active_checkpoints():
        v = visits.get(c['id'])
        rows.append({'cp': c, 'visit': v,
                     'time': _parse_ts(v['ts']).strftime('%-I:%M %p') if v else '',
                     'by': (v.get('name') or v.get('email')) if v else ''})
    done = sum(1 for r in rows if r['visit'])
    return rows, done


def _fmt_window(start, end):
    return f"{start.strftime('%-I:%M %p')} – {end.strftime('%-I:%M %p')}"


@bp.route('/cp/<code>')
def checkpoint_scan_page(code):
    """Landing page of a checkpoint QR sticker (public, like the clock)."""
    cp = checkpoint_by_code(code)
    if cp is None or not cp.get('active', True):
        return render_template('eyepatrol/checkpoint.html', cp=None, code=code), 404
    return render_template('eyepatrol/checkpoint.html', cp=cp, code=code,
                           total=len(active_checkpoints()))


@bp.route('/api/scan', methods=['POST'])
def api_scan():
    d = request.get_json(force=True, silent=True) or {}
    cp = checkpoint_by_code((d.get('code') or '').strip())
    if cp is None or not cp.get('active', True):
        return jsonify({'ok': False, 'error': 'Unknown checkpoint — this sticker is not active.'}), 404
    email = (d.get('email') or '').strip()
    name = (d.get('name') or '').strip()
    if '@' not in email or not name:
        return jsonify({'ok': False, 'error': 'register'}), 400
    w = upsert_worker(name, email, d.get('phone'))
    try:
        lat = float(d['lat']) if d.get('lat') is not None else None
        lng = float(d['lng']) if d.get('lng') is not None else None
        if lat is not None and not (-90 <= lat <= 90 and -180 <= lng <= 180):
            lat = lng = None
    except (TypeError, ValueError, KeyError):
        lat = lng = None
    now = local_now()
    # Same guard, same point within 2 minutes = one visit (double scans).
    recent = next((sc for sc in reversed(DB['scans'])
                   if sc['checkpoint_id'] == cp['id']
                   and (sc.get('email') or '').lower() == email.lower()
                   and (now - _parse_ts(sc['ts'])).total_seconds() < 120), None)
    dup = recent is not None
    if not dup:
        on_duty, _ = punch_status(email)
        DB['scans'].append({'id': new_id(), 'checkpoint_id': cp['id'], 'email': email,
                            'name': w.get('name') or name, 'ts': now_iso(),
                            'lat': lat, 'lng': lng, 'on_duty': on_duty})
        if lat is not None:
            w['last_lat'], w['last_lng'], w['last_loc_ts'] = lat, lng, now_iso()
        save_db()
    start, end = window_for(now)
    rows, done = round_status(start, end)
    clocked_in, _ = punch_status(email)
    return jsonify({'ok': True, 'duplicate': dup, 'checkpoint': {'no': cp.get('no'), 'name': cp.get('name')},
                    'time': now.strftime('%-I:%M %p'), 'window': _fmt_window(start, end),
                    'done': done, 'total': len(rows), 'clocked_in': clocked_in,
                    'remaining': [{'no': r['cp'].get('no'), 'name': r['cp'].get('name')}
                                  for r in rows if not r['visit']][:40]})


@bp.route('/cp/<code>/qr.png')
def checkpoint_qr(code):
    cp = checkpoint_by_code(code)
    if cp is None:
        abort(404)
    try:
        import qrcode
    except ImportError:
        abort(501)
    img = qrcode.make(BASE_URL.rstrip('/') + '/eyepatrol/cp/' + code, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png')


@bp.route('/admin/rounds')
@login_required
def rounds():
    now = local_now()
    try:
        day = datetime.strptime(request.args.get('day') or '', '%Y-%m-%d').replace(tzinfo=TZ)
    except ValueError:
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    h = round_hours()
    windows = []
    t = day
    while t < day + timedelta(days=1):
        s_, e_ = t, min(t + timedelta(hours=h), day + timedelta(days=1))
        rows, done = round_status(s_, e_)
        windows.append({'start': s_, 'end': e_, 'label': _fmt_window(s_, e_), 'done': done,
                        'total': len(rows), 'rows': rows,
                        'state': 'future' if s_ > now else ('now' if e_ > now else 'past')})
        t = e_
    try:
        sel = int(request.args.get('w'))
    except (TypeError, ValueError):
        sel = next((i for i, w in enumerate(windows) if w['state'] == 'now'), len(windows) - 1)
    sel = max(0, min(sel, len(windows) - 1))
    return render_template('eyepatrol/rounds.html', windows=windows, sel=sel, cur=windows[sel],
                           day=day, now=now, round_h=h, on_duty=on_duty_now(),
                           prev_day=(day - timedelta(days=1)).strftime('%Y-%m-%d'),
                           next_day=(day + timedelta(days=1)).strftime('%Y-%m-%d'),
                           is_today=day.date() == now.date(),
                           n_cp=len(active_checkpoints()))


@bp.route('/admin/checkpoints', methods=['GET'])
@login_required
def checkpoints():
    cps = sorted(DB.get('checkpoints', []), key=lambda c: (c.get('no') or 0, c.get('name') or ''))
    last = {}
    for sc in DB.get('scans', []):
        if sc['checkpoint_id'] not in last or sc['ts'] > last[sc['checkpoint_id']]['ts']:
            last[sc['checkpoint_id']] = sc
    return render_template('eyepatrol/checkpoints.html', cps=cps, last=last, round_h=round_hours(),
                           msg=request.args.get('msg', ''), parse_ts=_parse_ts)


def _next_no():
    return max([c.get('no') or 0 for c in DB.get('checkpoints', [])] or [0]) + 1


def _new_checkpoint(name):
    cp = {'id': new_id(), 'no': _next_no(), 'name': name[:60] or f'Checkpoint {_next_no()}',
          'code': secrets.token_urlsafe(9), 'active': True, 'created': now_iso()}
    DB['checkpoints'].append(cp)
    return cp


@bp.route('/admin/checkpoints/add', methods=['POST'])
@login_required
def checkpoint_add():
    try:
        count = max(0, min(int(request.form.get('count') or 0), 60))
    except ValueError:
        count = 0
    name = (request.form.get('name') or '').strip()
    if count:
        for _ in range(count):
            _new_checkpoint(f'Checkpoint {_next_no()}')
        msg = f'Created {count} checkpoints — rename them below, then print the QR stickers.'
    elif name:
        _new_checkpoint(name)
        msg = f'Added "{name}".'
    else:
        return redirect(url_for('eyepatrol.checkpoints'))
    save_db()
    return redirect(url_for('eyepatrol.checkpoints', msg=msg))


@bp.route('/admin/checkpoints/<cid>/edit', methods=['POST'])
@login_required
def checkpoint_edit(cid):
    cp = find('checkpoints', cid)
    if cp is None:
        abort(404)
    d = request.get_json(force=True, silent=True) if request.is_json else request.form
    if 'name' in d:
        cp['name'] = (d.get('name') or '').strip()[:60] or cp['name']
    if 'no' in d:
        try:
            cp['no'] = max(1, int(d.get('no')))
        except (TypeError, ValueError):
            pass
    if 'active' in d:
        cp['active'] = str(d.get('active')).lower() in ('1', 'true', 'on', 'yes')
    if 'location' in d:
        cp['location'] = (d.get('location') or '').strip()[:120]
    save_db()
    if request.is_json:
        return jsonify({'ok': True, 'checkpoint': {k: cp.get(k) for k in ('id', 'no', 'name', 'active', 'location')}})
    return redirect(url_for('eyepatrol.checkpoints'))


@bp.route('/admin/checkpoints/<cid>/delete', methods=['POST'])
@login_required
def checkpoint_delete(cid):
    cp = find('checkpoints', cid)
    if cp is None:
        abort(404)
    if any(sc['checkpoint_id'] == cid for sc in DB.get('scans', [])):
        cp['active'] = False   # keep history: scanned checkpoints are only retired
        msg = f'"{cp["name"]}" has scan history, so it was turned off instead of deleted.'
    else:
        DB['checkpoints'] = [c for c in DB['checkpoints'] if c['id'] != cid]
        msg = f'Deleted "{cp["name"]}".'
    save_db()
    return redirect(url_for('eyepatrol.checkpoints', msg=msg))


@bp.route('/admin/checkpoints/<cid>/new-code', methods=['POST'])
@login_required
def checkpoint_new_code(cid):
    """Replace a lost / damaged sticker: the old QR stops working."""
    cp = find('checkpoints', cid)
    if cp is None:
        abort(404)
    cp['code'] = secrets.token_urlsafe(9)
    save_db()
    return redirect(url_for('eyepatrol.checkpoints', msg=f'New QR for "{cp["name"]}" — print and replace the sticker.'))


@bp.route('/admin/settings', methods=['POST'])
@login_required
def eyepatrol_settings():
    try:
        h = float(request.form.get('round_hours') or 2)
    except ValueError:
        h = 2
    DB.setdefault('settings', {})['round_hours'] = min(max(h, 0.5), 12)
    save_db()
    return redirect(url_for('eyepatrol.checkpoints', msg=f'Round length set to {round_hours():g} hours.'))


@bp.route('/admin/checkpoints/print')
@login_required
def checkpoints_print():
    return render_template('eyepatrol/checkpoints_print.html', cps=active_checkpoints())


# ================= GUARDS + TIMECARDS (same way as COA) =================
# A "timecard" here is one shift = an 'in' punch + the next 'out' punch of
# the same guard (paired_records). Admin edits rewrite those two punches
# only, keep the old times in punch['edits'], and refuse overlaps so the
# in/out pairing can never get mixed up.

def _hm(v):
    v = (v or '').strip()
    try:
        t = datetime.strptime(v, '%H:%M')
        return t.hour, t.minute
    except ValueError:
        return None


def _shift_times(date_s, cin_s, cout_s):
    """(in_dt, out_dt or None, error). Out earlier than In = next day."""
    try:
        day = datetime.strptime(date_s or '', '%Y-%m-%d')
    except ValueError:
        return None, None, 'Bad date.'
    hi = _hm(cin_s)
    if hi is None:
        return None, None, 'Enter the In time.'
    din = day.replace(hour=hi[0], minute=hi[1], tzinfo=TZ)
    if not (cout_s or '').strip():
        return din, None, None
    ho = _hm(cout_s)
    if ho is None:
        return None, None, 'Bad Out time.'
    dout = day.replace(hour=ho[0], minute=ho[1], tzinfo=TZ)
    if dout <= din:
        dout += timedelta(days=1)
    return din, dout, None


def _overlaps(email, din, dout, skip_ids):
    """True if the shift [din, dout] (dout None = still on duty) would not
    sit cleanly between this guard's other punches: the punch just before
    it must be an 'out' (or none) and nothing may fall inside it; an open
    shift must be the guard's latest punch."""
    em = (email or '').strip().lower()
    others = []
    for p in DB.get('punches', []):
        if p.get('id') in skip_ids or (p.get('email') or '').strip().lower() != em:
            continue
        t = _parse_ts(p.get('ts'))
        if t is not None:
            others.append((t, p.get('action')))
    others.sort(key=lambda x: x[0])
    before = [a for t, a in others if t < din]
    if before and before[-1] == 'in':
        return True                       # inside / after an open shift
    if dout is None:
        return any(t >= din for t, _ in others)
    return any(din <= t <= dout for t, _ in others)


def _log_edit(p, before):
    p.setdefault('edits', []).append({'at': now_iso(), 'by': 'admin', 'ts_before': before})


def _shift_json(din, dout, in_id, out_id):
    hours = round((dout - din).total_seconds() / 3600, 2) if dout else None
    return {'ok': True, 'in_id': in_id, 'out_id': out_id, 'hours': hours if hours is not None else '',
            'open': dout is None, 'next_day': bool(dout and dout.date() != din.date())}


@bp.route('/admin/timecards/save', methods=['POST'])
@login_required
def timecard_save():
    """Inline save from the Timecards page: edit a shift or add a new one."""
    d = request.get_json(force=True, silent=True) or {}
    pin = find('punches', d.get('in_id') or '') if d.get('in_id') else None
    pout = find('punches', d.get('out_id') or '') if d.get('out_id') else None
    if d.get('in_id') and pin is None:
        return jsonify({'ok': False, 'error': 'This shift no longer exists — reload.'}), 404
    if pin is not None:
        email, name = pin.get('email'), pin.get('name')
    else:
        w = find('workers', d.get('worker_id') or '')
        if w is None:
            return jsonify({'ok': False, 'error': 'Pick a guard.'}), 400
        email, name = w.get('email'), w.get('name')
    din, dout, err = _shift_times(d.get('date'), d.get('clock_in'), d.get('clock_out'))
    if err:
        return jsonify({'ok': False, 'error': err}), 400
    if dout and (dout - din) > timedelta(hours=24):
        return jsonify({'ok': False, 'error': 'Shift longer than 24 h.'}), 400
    skip = {x.get('id') for x in (pin, pout) if x}
    if _overlaps(email, din, dout, skip):
        return jsonify({'ok': False, 'error': 'Overlaps another shift of this guard.'}), 400
    iso_in = din.isoformat(timespec='seconds')
    if pin is None:
        pin = {'id': new_id(), 'email': email, 'name': name, 'action': 'in',
               'ts': iso_in, 'source': 'admin'}
        DB['punches'].append(pin)
    elif pin.get('ts') != iso_in:
        _log_edit(pin, pin.get('ts'))
        pin['ts'] = iso_in
    if dout is not None:
        iso_out = dout.isoformat(timespec='seconds')
        if pout is None:
            pout = {'id': new_id(), 'email': email, 'name': name, 'action': 'out',
                    'ts': iso_out, 'source': 'admin'}
            DB['punches'].append(pout)
        elif pout.get('ts') != iso_out:
            _log_edit(pout, pout.get('ts'))
            pout['ts'] = iso_out
    elif pout is not None:
        # Out cleared -> shift is open again; the old out punch is kept
        # as a removed record in the in punch's edit history.
        _log_edit(pin, 'out removed: ' + (pout.get('ts') or ''))
        DB['punches'] = [x for x in DB['punches'] if x.get('id') != pout.get('id')]
        pout = None
    save_db()
    res = _shift_json(din, dout, pin['id'], pout['id'] if pout else None)
    res['delete_url'] = url_for('eyepatrol.timecard_delete')
    return jsonify(res)


@bp.route('/admin/timecards/delete', methods=['POST'])
@login_required
def timecard_delete():
    ids = {request.form.get('in_id') or '', request.form.get('out_id') or ''} - {''}
    if ids:
        DB['punches'] = [p for p in DB['punches'] if p.get('id') not in ids]
        save_db()
    back = request.form.get('back') or url_for('eyepatrol.timecards')
    return redirect(back if back.startswith('/eyepatrol/') else url_for('eyepatrol.timecards'))


@bp.route('/admin/timecards')
@login_required
def timecards():
    now = local_now()
    today = now.date()
    workers = sorted(DB.get('workers', []), key=lambda w: (w.get('name') or '').lower())
    w = find('workers', request.args.get('guard') or '') if request.args.get('guard') else None

    def _d(arg, default):
        try:
            return datetime.strptime(request.args.get(arg) or '', '%Y-%m-%d').date()
        except ValueError:
            return default
    monday = today - timedelta(days=today.weekday())
    dfrom = _d('from', monday if w else today - timedelta(days=13))
    dto = _d('to', monday + timedelta(days=6) if w else today)
    if dto < dfrom:
        dfrom, dto = dto, dfrom
    if (dto - dfrom).days > 92:
        dto = dfrom + timedelta(days=92)
    records = [r for r in paired_records()
               if r.get('clock_in') and dfrom.isoformat() <= r['clock_in'][:10] <= dto.isoformat()]
    by_email = {(x.get('email') or '').strip().lower(): x for x in workers}
    for r in records:
        x = by_email.get(r['email'])
        r['guard'] = (x.get('name') if x else None) or r.get('name') or r['email']
        r['wid'] = x.get('id') if x else ''
        ci, co = _parse_ts(r['clock_in']), _parse_ts(r['clock_out']) if r.get('clock_out') else None
        r['date'] = ci.date().isoformat()
        r['label'] = ci.strftime('%a %b %-d')
        r['in_hm'] = ci.strftime('%H:%M')
        r['out_hm'] = co.strftime('%H:%M') if co else ''
        r['next_day'] = bool(co and co.date() != ci.date())
        pin = find('punches', r['in_id'])
        pout = find('punches', r['out_id']) if r.get('out_id') else None
        r['edits'] = len((pin or {}).get('edits', [])) + len((pout or {}).get('edits', []))
        r['admin'] = (pin or {}).get('source') == 'admin'
        r['lat'], r['lng'] = (pin or {}).get('lat'), (pin or {}).get('lng')
    day_rows, total = [], 0
    if w:
        em = (w.get('email') or '').strip().lower()
        mine = sorted([r for r in records if r['email'] == em], key=lambda r: r['clock_in'])
        dd = dfrom
        while dd <= dto:
            ds = dd.isoformat()
            shifts = [r for r in mine if r['date'] == ds] or [None]
            for i, r in enumerate(shifts):
                day_rows.append({'date': ds, 'label': dd.strftime('%a %b %-d'), 'r': r, 'first': i == 0,
                                 'weekend': dd.weekday() >= 5, 'today': dd == today})
            dd += timedelta(days=1)
        total = round(sum(r['hours'] or 0 for r in mine), 2)
    else:
        total = round(sum(r['hours'] or 0 for r in records), 2)
    presets = None
    if w:
        lm = monday - timedelta(days=7)
        presets = [('This week', monday, monday + timedelta(days=6)), ('Last week', lm, lm + timedelta(days=6)),
                   ('Last 14 days', today - timedelta(days=13), today)]
    return render_template('eyepatrol/timecards.html', workers=workers, w=w, records=records,
                           day_rows=day_rows, total=total, dfrom=dfrom, dto=dto, presets=presets,
                           today=today, now=now, back=request.full_path)


@bp.route('/admin/guards')
@login_required
def guards():
    now = local_now()
    monday = (now - timedelta(days=now.weekday())).date().isoformat()
    on = {(p.get('email') or '').strip().lower(): p for p in on_duty_now()}
    week = {}
    for r in paired_records():
        if (r.get('clock_in') or '')[:10] >= monday and r.get('hours'):
            week[r['email']] = week.get(r['email'], 0) + r['hours']
    last_scan = {}
    for sc in DB.get('scans', []):
        k = (sc.get('email') or '').strip().lower()
        if k not in last_scan or sc['ts'] > last_scan[k]['ts']:
            last_scan[k] = sc
    q = (request.args.get('q') or '').strip().lower()
    cards = []
    for w in sorted(DB.get('workers', []), key=lambda x: (x.get('name') or '').lower()):
        k = (w.get('email') or '').strip().lower()
        if q and q not in ' '.join([w.get('name') or '', w.get('email') or '', w.get('phone') or '']).lower():
            continue
        ls = last_scan.get(k)
        cards.append({'w': w, 'on': on.get(k), 'week': round(week.get(k, 0), 2),
                      'last_scan': _parse_ts(ls['ts']).strftime('%b %-d, %-I:%M %p') if ls else ''})
    return render_template('eyepatrol/guards.html', cards=cards, q=q, n_on=len(on),
                           total=len(DB.get('workers', [])), msg=request.args.get('msg', ''))


@bp.route('/admin/guards/<wid>/edit', methods=['POST'])
@login_required
def guard_edit(wid):
    w = find('workers', wid)
    if w is None:
        abort(404)
    name = (request.form.get('name') or '').strip()[:80]
    email = (request.form.get('email') or '').strip()[:120]
    phone_raw = (request.form.get('phone') or '').strip()
    if not name or '@' not in email:
        return redirect(url_for('eyepatrol.guards', msg='Name and a valid email are required.'))
    phone = clean_phone(phone_raw)
    if phone_raw and not phone:
        return redirect(url_for('eyepatrol.guards', msg='Phone number not valid — not saved.'))
    old = (w.get('email') or '').strip().lower()
    other = worker_by_email(email)
    if email.lower() != old and other is not None and other is not w:
        return redirect(url_for('eyepatrol.guards', msg=f'{email} already belongs to {other.get("name")}.'))
    if email.lower() != old or name != w.get('name'):
        # Punches and scans are linked by email: carry them to the new
        # email / name so the guard's history and payroll stay together.
        for coll in ('punches', 'scans'):
            for p in DB.get(coll, []):
                if (p.get('email') or '').strip().lower() == old:
                    p['email'] = email
                    p['name'] = name
    w['name'], w['email'] = name, email
    if phone:
        w['phone'] = phone
    elif not phone_raw:
        w.pop('phone', None)
    save_db()
    return redirect(url_for('eyepatrol.guards', msg=f'Saved {name}.'))


# ================= BACKUP ALERTS (guard calls other guards) =================
# A guard in trouble taps CALL BACKUP: the alert (reason, note, GPS) shows
# on every other guard's open EyePatrol page within ~15 s (banner, vibrate,
# sound, map, "I'm coming") and on every admin page. The phone also offers
# a one-tap group text with the location to all guards and quick calls.
# Alerts close when the caller taps "I'm safe", the admin resolves them,
# or after ALERT_TTL_MIN. Kept forever as history.

ALERT_TTL_MIN = 60
ALERT_REASONS = ['Need help', 'Intruder', 'Medical', 'Fire / smoke', 'Suspicious', 'Other']


def _alert_open(a, now=None):
    if a.get('status') != 'open':
        return False
    t = _parse_ts(a.get('ts'))
    now = now or local_now()
    return t is not None and (now - t) < timedelta(minutes=ALERT_TTL_MIN)


def open_alerts():
    now = local_now()
    return [a for a in reversed(DB.get('alerts', [])) if _alert_open(a, now)]


def _dist_m(lat1, lng1, lat2, lng2):
    from math import radians, sin, cos, asin, sqrt
    try:
        la1, lo1, la2, lo2 = map(radians, (float(lat1), float(lng1), float(lat2), float(lng2)))
    except (TypeError, ValueError):
        return None
    h = sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2
    return int(2 * 6371000 * asin(sqrt(h)))


def _alert_view(a, viewer_email=''):
    t = _parse_ts(a.get('ts'))
    ve = (viewer_email or '').strip().lower()
    me = worker_by_email(ve) if ve else None
    dist = _dist_m(a.get('lat'), a.get('lng'), me.get('last_lat'), me.get('last_lng')) if me else None
    return {'id': a['id'], 'name': a.get('name'), 'phone': a.get('phone') or '',
            'reason': a.get('reason'), 'note': a.get('note') or '',
            'lat': a.get('lat'), 'lng': a.get('lng'), 'ts': a.get('ts'),
            'time': t.strftime('%-I:%M %p') if t else '',
            'age_min': int((local_now() - t).total_seconds() // 60) if t else 0,
            'responders': [r.get('name') for r in a.get('responders', [])],
            'mine': (a.get('email') or '').strip().lower() == ve,
            'coming': any((r.get('email') or '').strip().lower() == ve for r in a.get('responders', [])),
            'dist_m': dist}


def _guard_contacts(exclude_email):
    """Other guards with a phone, on-duty first (for texts / calls)."""
    ex = (exclude_email or '').strip().lower()
    on = {(p.get('email') or '').strip().lower() for p in on_duty_now()}
    out = []
    for w in DB.get('workers', []):
        em = (w.get('email') or '').strip().lower()
        if em == ex or not w.get('phone'):
            continue
        out.append({'name': w.get('name'), 'phone': w['phone'], 'on_duty': em in on})
    out.sort(key=lambda x: (not x['on_duty'], (x['name'] or '').lower()))
    return out


@bp.route('/api/alert', methods=['POST'])
def api_alert():
    d = request.get_json(force=True, silent=True) or {}
    email = (d.get('email') or '').strip()
    w = worker_by_email(email) if '@' in email else None
    if w is None:
        name = (d.get('name') or '').strip()
        if not name or '@' not in email:
            return jsonify({'ok': False, 'error': 'register'}), 400
        w = upsert_worker(name, email, d.get('phone'))
    reason = (d.get('reason') or 'Need help').strip()[:40]
    note = (d.get('note') or '').strip()[:200]
    try:
        lat = float(d['lat']) if d.get('lat') is not None else None
        lng = float(d['lng']) if d.get('lng') is not None else None
        if lat is not None and not (-90 <= lat <= 90 and -180 <= lng <= 180):
            lat = lng = None
    except (TypeError, ValueError, KeyError):
        lat = lng = None
    em = (w.get('email') or '').strip().lower()
    a = next((x for x in open_alerts() if (x.get('email') or '').strip().lower() == em), None)
    if a is None:
        a = {'id': new_id(), 'email': w.get('email'), 'name': w.get('name'), 'phone': w.get('phone', ''),
             'ts': now_iso(), 'status': 'open', 'responders': []}
        DB['alerts'].append(a)
    a['reason'], a['note'] = reason, note
    if lat is not None:
        a['lat'], a['lng'] = lat, lng
        w['last_lat'], w['last_lng'], w['last_loc_ts'] = lat, lng, now_iso()
    a['updated'] = now_iso()
    save_db()
    return jsonify({'ok': True, 'alert': _alert_view(a, email), 'guards': _guard_contacts(email)})


@bp.route('/api/alerts')
def api_alerts():
    email = (request.args.get('email') or '').strip()
    if worker_by_email(email) is None:
        return jsonify({'ok': True, 'alerts': []})
    return jsonify({'ok': True, 'alerts': [_alert_view(a, email) for a in open_alerts()],
                    'guards': _guard_contacts(email)})


@bp.route('/api/alert/<aid>/respond', methods=['POST'])
def api_alert_respond(aid):
    d = request.get_json(force=True, silent=True) or {}
    w = worker_by_email((d.get('email') or '').strip())
    a = find('alerts', aid)
    if w is None or a is None or not _alert_open(a):
        return jsonify({'ok': False, 'error': 'This alert is closed.'}), 404
    em = (w.get('email') or '').strip().lower()
    if not any((r.get('email') or '').strip().lower() == em for r in a['responders']):
        a['responders'].append({'email': w.get('email'), 'name': w.get('name'), 'ts': now_iso()})
        save_db()
    return jsonify({'ok': True, 'alert': _alert_view(a, w.get('email'))})


@bp.route('/api/alert/<aid>/resolve', methods=['POST'])
def api_alert_resolve(aid):
    d = request.get_json(force=True, silent=True) or {}
    email = (d.get('email') or '').strip().lower()
    a = find('alerts', aid)
    if a is None:
        return jsonify({'ok': False, 'error': 'Not found.'}), 404
    if (a.get('email') or '').strip().lower() != email:
        return jsonify({'ok': False, 'error': 'Only the guard who called can close it.'}), 403
    a['status'], a['resolved_at'], a['resolved_by'] = 'resolved', now_iso(), a.get('name')
    save_db()
    return jsonify({'ok': True})


@bp.route('/admin/alerts/<aid>/resolve', methods=['POST'])
@login_required
def admin_alert_resolve(aid):
    a = find('alerts', aid)
    if a is not None and a.get('status') == 'open':
        a['status'], a['resolved_at'], a['resolved_by'] = 'resolved', now_iso(), 'admin'
        save_db()
    return _back()



@bp.route('/admin/alerts/ids')
@login_required
def admin_alert_ids():
    return jsonify({'ids': [a['id'] for a in open_alerts()]})

bp.add_app_template_global(lambda: [_alert_view(a) for a in open_alerts()], 'ep_open_alerts')


bp.add_app_template_filter(fmt_phone, 'ep_phone')


# ---------- /patrol-coa/ is now EyePatrol ----------
# The COA patrol board is merged into EyePatrol (CEO, 2026-12-10). Its pages
# redirect here; the patrol_coa blueprint and data_patrol_coa.json stay as
# they are (nothing deleted), so POST/API calls still work.
@bp.before_app_request
def _patrol_coa_to_eyepatrol():
    pth = request.path
    if request.method == 'GET' and (pth == '/patrol-coa' or pth.startswith('/patrol-coa/')) \
            and not pth.startswith(('/patrol-coa/api/', '/patrol-coa/static/')) \
            and not pth.endswith(('.png', '.js', '.json', '.webmanifest')):
        target = '/eyepatrol/' if ('clock' in pth) else '/eyepatrol/admin/rounds'
        return redirect(target, code=302)
