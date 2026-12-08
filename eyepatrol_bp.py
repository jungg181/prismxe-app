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
    return {"workers": [], "punches": []}


def load_db():
    try:
        with open(DB_PATH) as f:
            d = json.load(f)
        d.setdefault('workers', [])
        d.setdefault('punches', [])
        return d
    except Exception:
        pass
    # Local file missing (fresh deploy / wiped disk): restore from Sheets.
    d = sheets_get_data()
    if isinstance(d, dict) and ('workers' in d or 'punches' in d):
        d.setdefault('workers', [])
        d.setdefault('punches', [])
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
    return render_template('eyepatrol/clock.html')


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
    worker = worker_by_email(email)
    if worker is None:
        worker = {"id": new_id(), "name": name, "email": email}
        DB['workers'].append(worker)
    elif not worker.get('name'):
        worker['name'] = name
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
        DB['workers'].append({"id": new_id(), "name": name,
                              "email": email})
        save_db()
    return redirect(url_for('eyepatrol.admin'))


@bp.route('/admin/workers/<wid>/delete', methods=['POST'])
@login_required
def worker_delete(wid):
    DB['workers'] = [w for w in DB['workers'] if w.get('id') != wid]
    save_db()
    return redirect(url_for('eyepatrol.admin'))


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
