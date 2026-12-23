"""
COA — Cleaners of America: fully separate time-clock module.

This is NOT part of /cm/. COA is a different company, so it has its own
blueprint (/coa), its own database file (data_coa.json), and its own
templates (templates/coa/). Data persists in two ways:

1. Google Drive folder (user-designated): every save backs up the full DB
   as COA_Data.json plus a human-readable COA_Timecards.csv, via the
   existing Apps Script web app (saveCoaBackup action).
2. On a fresh deploy (Render wipes the disk), the DB is restored from
   that Drive folder via the getCoaBackup action.
"""
import os
import io
import csv
import json
import uuid
import hmac
import hashlib
import secrets
import threading
import urllib.parse
import urllib.request
import drive_backup
from datetime import datetime, timedelta

from flask import (Blueprint, render_template, request, redirect, url_for,
                   jsonify, abort, send_file, session)

bp = Blueprint('coa', __name__, url_prefix='/coa', template_folder='templates')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'data_coa.json')
BASE_URL = os.environ.get('BASE_URL', 'https://app.prismxe.com')
# Same Apps Script web app as CM — used only as a transport to the
# COA Drive folder. COA data never touches the CM spreadsheet.
SHEETS_URL = os.environ.get('CM_SHEETS_URL', '')
COA_DRIVE_FOLDER_ID = '1b5hO9wUMl1GO4UBhRd6YUdptGdSRC0r7'

COLLECTIONS = ['sites', 'workers', 'timecards', 'confirmations', 'messages',
               'chat_rooms']

# Google sign-in (Google Identity Services). The OAuth Web client ID is set
# in the server env; with no client ID the Google button is simply hidden
# and workers register with name + email as before.
GOOGLE_CLIENT_ID = (os.environ.get('COA_GOOGLE_CLIENT_ID')
                    or os.environ.get('GOOGLE_CLIENT_ID') or '').strip()
# Admin chat is gated by the same password as the portal (PORTAL_PASSWORD).
PORTAL_PASSWORD = os.environ.get('PORTAL_PASSWORD', '')
CHAT_MAX_LEN = 1000
# Chat attachments (images + videos). Files live next to the DB on the
# server and are served only to the admin or a member of the conversation.
CHAT_UPLOAD_DIR = os.environ.get(
    'COA_CHAT_UPLOAD_DIR', os.path.join(BASE_DIR, 'chat_uploads'))
CHAT_IMAGE_EXTS = {'jpg', 'jpeg', 'png', 'gif', 'webp'}
CHAT_VIDEO_EXTS = {'mp4', 'webm', 'mov'}
CHAT_IMAGE_MAX = 10 * 1024 * 1024    # 10 MB
CHAT_VIDEO_MAX = 50 * 1024 * 1024    # 50 MB
MAX_DEVICE_TOKENS = 5

POSITION_LIST = ['Carpenter', 'Spotter', 'Accounting', 'Maintenance',
                 'Building Manager', 'Janitor', 'Cleaner', 'Security',
                 'Landscaper', 'HVAC Technician', 'Electrician', 'Plumber',
                 'Supervisor', 'General Labor']


# ---------- small helpers ----------

# All COA times are wall-clock times at the jobsite (Arizona, no DST). The
# server may run in UTC, so never use the bare server clock for punches.
try:
    from zoneinfo import ZoneInfo
    COA_TZ = ZoneInfo(os.environ.get('COA_TZ', 'America/Phoenix'))
except Exception:  # noqa: BLE001
    # No tz database on the server: Arizona has no DST, so UTC-7 is exact.
    from datetime import timezone as _tz
    COA_TZ = _tz(timedelta(hours=-7), 'MST')


def local_now():
    """Naive datetime in the jobsite timezone (America/Phoenix)."""
    if COA_TZ is None:
        return datetime.now()
    return datetime.now(COA_TZ).replace(tzinfo=None)


def new_id():
    return uuid.uuid4().hex[:8]


def now_iso():
    return local_now().isoformat(timespec='seconds')


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def find(coll, _id):
    return next((r for r in DB[coll] if r.get('id') == _id), None)


def site_name(site_id):
    s = find('sites', site_id)
    return s['name'] if s else '—'


def worker_name(worker_id):
    w = find('workers', worker_id)
    return w['name'] if w else '—'


def compute_hours(clock_in_iso, clock_out_iso):
    """Shift hours; 1h meal break auto-deducted for shifts >= 5h."""
    ci, co = parse_iso(clock_in_iso), parse_iso(clock_out_iso)
    if not ci or not co:
        return 0.0
    h = (co - ci).total_seconds() / 3600.0
    if h >= 5:
        h -= 1.0
    return round(max(h, 0.0), 2)


def fmt_dt(iso):
    dt = parse_iso(iso)
    return dt.strftime('%m/%d %I:%M %p') if dt else '—'


def haversine_km(lat1, lng1, lat2, lng2):
    try:
        lat1, lng1, lat2, lng2 = map(float, (lat1, lng1, lat2, lng2))
    except (TypeError, ValueError):
        return None
    import math
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.sin(dlng / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


def clock_in_distance_km(t):
    s = find('sites', t.get('site_id'))
    if not s:
        return None
    return haversine_km(t.get('clock_in_lat'), t.get('clock_in_lng'),
                        s.get('lat'), s.get('lng'))


def clock_out_distance_km(t):
    s = find('sites', t.get('site_id'))
    if not s:
        return None
    return haversine_km(t.get('clock_out_lat'), t.get('clock_out_lng'),
                        s.get('lat'), s.get('lng'))


def fmt_coords(lat, lng):
    """Short 'lat, lng' string for at-a-glance display, or None."""
    try:
        return f"{float(lat):.4f}, {float(lng):.4f}"
    except (TypeError, ValueError):
        return None


def open_timecard(worker_id, site_id=None):
    for t in DB['timecards']:
        if t['worker_id'] == worker_id and t['status'] == 'clocked_in':
            if site_id is None or t['site_id'] == site_id:
                return t
    return None


def gmaps_link(lat, lng):
    if lat in (None, '') or lng in (None, ''):
        return None
    return f"https://www.google.com/maps?q={lat},{lng}"


# ---------- persistence: Drive folder backup + restore ----------

def _drive_post(payload, timeout=25):
    if not SHEETS_URL:
        return None
    try:
        req = urllib.request.Request(
            SHEETS_URL, data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8'))
    except Exception:
        return None


def load_db():
    if not os.path.exists(DB_PATH):
        # Fresh deploy — restore from the Drive folder backup.
        restored = drive_backup.restore()
        coa_data = restored.get('coa') if isinstance(restored, dict) else None
        if isinstance(coa_data, dict):
            db = coa_data
            for c in COLLECTIONS:
                db.setdefault(c, [])
            print('coa: restored DB from Drive folder', flush=True)
        else:
            db = {c: [] for c in COLLECTIONS}
        with open(DB_PATH, 'w') as f:
            json.dump(db, f, indent=2)
    else:
        with open(DB_PATH) as f:
            db = json.load(f)
        for c in COLLECTIONS:
            db.setdefault(c, [])
    return db


def save_db():
    with open(DB_PATH, 'w') as f:
        json.dump(DB, f, indent=2)
    drive_backup.backup_one_async('data_coa.json')
    # Piggyback on the CM Sheets sync so COA data survives Render deploys
    # even before the Apps Script update (the old script blind-stores the
    # saveData blob, wrapped as {"cm":..., "coa":...}).
    try:
        from cm_bp import sheets_sync_db
        sheets_sync_db()
    except Exception as e:  # noqa: BLE001
        print(f"coa: sheets sync failed: {e}", flush=True)


DB = load_db()


# ---------- clock engine ----------

def _perform_clock(site_id, action, worker_id, lat, lng, at_iso=None,
                   offline=False, reported_hours=None):
    w = find('workers', worker_id)
    if not w:
        return False, {'error': 'Worker not found.'}
    now = at_iso or now_iso()
    try:
        rh = float(reported_hours) if reported_hours not in (None, '') else None
        if rh is not None and (rh < 0 or rh > 24):
            rh = None
    except (TypeError, ValueError):
        rh = None
    if action == 'clock_in':
        if open_timecard(worker_id):
            return False, {'error': f"{w['name']} is already clocked in.",
                           'already_in': True}
        t = {'id': new_id(), 'worker_id': worker_id, 'site_id': site_id,
             'clock_in': now, 'clock_in_lat': lat, 'clock_in_lng': lng,
             'clock_out': None, 'clock_out_lat': None, 'clock_out_lng': None,
             'hours': 0.0, 'status': 'clocked_in', 'notes': 'COA clock-in',
             'offline': offline}
        DB['timecards'].append(t)
        save_db()
        return True, {'action': 'clock_in', 'site_id': site_id,
                      'site_name': site_name(site_id), 'worker_name': w['name'],
                      'clock_in': now, 'clock_out': None, 'hours': 0.0}
    t = open_timecard(worker_id, site_id) or open_timecard(worker_id)
    if not t:
        return False, {'error': f"No open shift found for {w['name']}."}
    t['clock_out'] = now
    t['clock_out_lat'] = lat
    t['clock_out_lng'] = lng
    t['hours'] = compute_hours(t['clock_in'], now)
    t['status'] = 'clocked_out'
    if rh is not None:
        t['reported_hours'] = round(rh, 2)
    if offline:
        t['offline'] = True
    save_db()
    return True, {'action': 'clock_out', 'site_id': t['site_id'],
                  'site_name': site_name(t['site_id']), 'worker_name': w['name'],
                  'clock_in': t['clock_in'], 'clock_out': now,
                  'hours': t['hours'],
                  'reported_hours': t.get('reported_hours')}


def _find_or_register_worker(name, email, phone, site_id, position=None):
    """Email is the identity key; falls back to phone, then name."""
    email = (email or '').strip().lower()
    phone = (phone or '').strip()
    name = (name or '').strip()
    position = (position or '').strip()
    if '@' not in email or '.' not in email.split('@')[-1]:
        return None, 'Enter a valid email address.'
    if not name:
        return None, 'Enter your name.'
    w = next((x for x in DB['workers']
              if (x.get('email') or '').strip().lower() == email), None)
    if not w and phone:
        w = next((x for x in DB['workers']
                  if (x.get('phone') or '').strip() == phone), None)
    if not w:
        w = next((x for x in DB['workers']
                  if x.get('name', '').strip().lower() == name.lower()), None)
    if not w:
        w = {'id': new_id(), 'name': name, 'email': email, 'phone': phone,
             'position': position,
             'site_id': site_id or '', 'status': 'active',
             'created_at': now_iso()}
        DB['workers'].append(w)
    else:
        if not w.get('email'):
            w['email'] = email
        if phone and not w.get('phone'):
            w['phone'] = phone
        if position and not w.get('position'):
            w['position'] = position
    return w, None


# ---------- worker device tokens (chat identity) ----------
# Registering on a phone issues a random device token. Only its SHA-256 is
# stored on the worker row; the phone keeps the token. Chat requires it, so
# knowing a worker_id alone is not enough to read someone's messages.

def _hash_token(tok):
    return hashlib.sha256((tok or '').encode('utf-8')).hexdigest()


def _issue_device_token(w):
    tok = secrets.token_urlsafe(24)
    hashes = [h for h in (w.get('device_tokens') or []) if h]
    hashes.append(_hash_token(tok))
    w['device_tokens'] = hashes[-MAX_DEVICE_TOKENS:]
    return tok


def _worker_from_token():
    """The worker named by the X-COA-Worker / X-COA-Token headers, or None
    when the token does not match one of that worker's devices."""
    wid = request.headers.get('X-COA-Worker') or ''
    tok = request.headers.get('X-COA-Token') or ''
    w = find('workers', wid) if wid else None
    if not w or not tok:
        return None
    h = _hash_token(tok)
    if any(hmac.compare_digest(h, x) for x in (w.get('device_tokens') or [])):
        return w
    return None


def _verify_google_credential(credential):
    """Verify a Google Identity Services ID token with Google's tokeninfo
    endpoint. Returns {'email','name','sub'} or None."""
    if not GOOGLE_CLIENT_ID or not credential:
        return None
    try:
        url = ('https://oauth2.googleapis.com/tokeninfo?id_token='
               + urllib.parse.quote(credential))
        with urllib.request.urlopen(url, timeout=10) as r:
            info = json.loads(r.read().decode('utf-8'))
    except Exception:
        return None
    if info.get('aud') != GOOGLE_CLIENT_ID:
        return None
    if info.get('iss') not in ('accounts.google.com',
                               'https://accounts.google.com'):
        return None
    if str(info.get('email_verified')).lower() != 'true':
        return None
    try:
        if int(info.get('exp', 0)) < int(datetime.now().timestamp()):
            return None
    except (TypeError, ValueError):
        return None
    email = (info.get('email') or '').strip().lower()
    if not email:
        return None
    return {'email': email, 'name': (info.get('name') or '').strip(),
            'sub': info.get('sub') or ''}


def _register_device(d):
    """Register (or recognise) a worker on this phone and issue a device
    token. Google sign-in verifies the email; otherwise name + email.
    Returns (worker, token, error)."""
    site_id = d.get('site_id') or ''
    if site_id and not find('sites', site_id):
        site_id = ''
    g = None
    if d.get('google_credential'):
        g = _verify_google_credential(d.get('google_credential'))
        if not g:
            return None, None, 'Google sign-in could not be verified. Try again.'
        email = g['email']
        name = (d.get('name') or '').strip() or g['name'] or email.split('@')[0]
    else:
        email = (d.get('email') or '').strip().lower()
        name = (d.get('name') or '').strip()
    w = next((x for x in DB['workers']
              if (x.get('email') or '').strip().lower() == email), None) \
        if email else None
    if w:
        # A Google-verified account can only be claimed again with Google.
        if w.get('google_sub') and not g:
            return None, None, ('This email is registered with Google. '
                                'Tap "Sign in with Google".')
        if not w.get('name') and name:
            w['name'] = name
        phone = (d.get('phone') or '').strip()
        if phone and not w.get('phone'):
            w['phone'] = phone
        if (d.get('position') or '').strip() and not w.get('position'):
            w['position'] = d['position'].strip()
        if site_id and not w.get('site_id'):
            w['site_id'] = site_id
    else:
        w, err = _find_or_register_worker(name, email, d.get('phone'),
                                          site_id, d.get('position'))
        if not w:
            return None, None, err
        # Matched an older row by phone/name that already has a different
        # email — don't silently merge two people.
        if (w.get('email') or '').strip().lower() not in ('', email):
            return None, None, ('That name is already registered with another '
                                'email. Use that email or ask your supervisor.')
    if g:
        w['google_sub'] = g['sub']
        w['google_verified'] = True
    tok = _issue_device_token(w)
    save_db()
    return w, tok, None


# ---------- chat ----------

def _next_seq():
    return max((m.get('seq') or 0 for m in DB['messages']), default=0) + 1


def _save_attachment(file_storage):
    """Validate + store an uploaded chat image/video. Returns
    (attachment_dict, None) or (None, error)."""
    name = (getattr(file_storage, 'filename', '') or '').strip()
    if not name:
        return None, 'Choose a photo or video.'
    ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
    if ext in CHAT_IMAGE_EXTS:
        kind, cap = 'image', CHAT_IMAGE_MAX
    elif ext in CHAT_VIDEO_EXTS:
        kind, cap = 'video', CHAT_VIDEO_MAX
    else:
        return None, 'Only photos (JPG, PNG, GIF, WebP) and videos (MP4, WebM, MOV) can be sent.'
    data = file_storage.read(cap + 1)
    if len(data) > cap:
        return None, ('That %s is too large (max %d MB).'
                      % (kind, cap // (1024 * 1024)))
    if not data:
        return None, 'That file is empty.'
    os.makedirs(CHAT_UPLOAD_DIR, exist_ok=True)
    stored = '%s.%s' % (uuid.uuid4().hex, ext)
    with open(os.path.join(CHAT_UPLOAD_DIR, stored), 'wb') as f:
        f.write(data)
    return {'kind': kind, 'filename': stored,
            'original': name[:120], 'size': len(data)}, None


def _add_message(worker_id, sender, text, room_id=None, sender_worker=None,
                 attachment=None):
    text = (text or '').strip()[:CHAT_MAX_LEN]
    if not text and not attachment:
        return None
    m = {'id': new_id(), 'seq': _next_seq(), 'worker_id': worker_id,
         'room_id': room_id, 'sender': sender, 'text': text,
         'at': now_iso(),
         'read_by_admin': sender == 'admin',
         'read_by_worker': sender == 'worker'}
    if sender_worker is not None:
        m['sender_worker_id'] = sender_worker.get('id')
        m['sender_name'] = sender_worker.get('name') or ''
    if attachment:
        m['attachment'] = attachment
    DB['messages'].append(m)
    save_db()
    return m


def _thread(worker_id, after=0):
    return [m for m in DB['messages']
            if not m.get('room_id')
            and m.get('worker_id') == worker_id and (m.get('seq') or 0) > after]


def _room_messages(room_id, after=0):
    return [m for m in DB['messages']
            if m.get('room_id') == room_id and (m.get('seq') or 0) > after]


def _msg_json(m):
    att = m.get('attachment')
    return {'seq': m['seq'], 'sender': m['sender'], 'text': m.get('text', ''),
            'at': m['at'], 'time': fmt_dt(m['at']),
            'sender_name': m.get('sender_name') or '',
            'sender_worker_id': m.get('sender_worker_id') or '',
            'attachment': ({'kind': att.get('kind'),
                            'url': url_for('coa.chat_file',
                                           filename=att.get('filename')),
                            'original': att.get('original') or ''}
                           if att else None)}


def _admin_unread_total():
    return sum(1 for m in DB['messages']
               if m.get('sender') == 'worker' and not m.get('read_by_admin'))


def _room(room_id):
    return find('chat_rooms', room_id)


def _room_member(room, worker_id):
    return bool(room) and worker_id in (room.get('member_ids') or [])


def _room_unread(room, worker_id):
    seen = (room.get('read_seq') or {}).get(worker_id, 0)
    return sum(1 for m in DB['messages']
               if m.get('room_id') == room['id']
               and (m.get('seq') or 0) > seen
               and m.get('sender_worker_id') != worker_id)


def _room_json(room, worker_id=None):
    msgs = _room_messages(room['id'])
    last = msgs[-1] if msgs else None
    return {'id': room['id'], 'name': room.get('name') or 'Chat room',
            'member_ids': room.get('member_ids') or [],
            'members': [{'id': wid, 'name': worker_name(wid)}
                        for wid in (room.get('member_ids') or [])],
            'last_text': (last.get('text') or
                          ('Photo' if (last.get('attachment') or {}).get('kind') == 'image'
                           else 'Video' if last and last.get('attachment') else ''))
                         if last else '',
            'last_time': fmt_dt(last['at']) if last else '',
            'unread': _room_unread(room, worker_id) if worker_id else 0}


def _admin_authed():
    return (not PORTAL_PASSWORD) or session.get('portal_authed') is True


@bp.context_processor
def _coa_template_globals():
    try:
        unread = _admin_unread_total()
    except Exception:  # noqa: BLE001
        unread = 0
    return {'coa_chat_unread': unread}


# ================= WORKER APP =================

@bp.route('/clock')
def clock_page():
    sites = [s for s in DB['sites'] if s.get('status') == 'active']
    # ?site=<site_id> — opened from a jobsite QR code: the site is fixed.
    fixed_site = find('sites', request.args.get('site') or '')
    if fixed_site and fixed_site.get('status') != 'active':
        fixed_site = None
    # No public list of registered workers on this page — a returning
    # worker on a new phone re-registers with the same email (or Google)
    # and is recognised.
    return render_template('coa/clock.html', sites=sites,
                           fixed_site=fixed_site,
                           positions=position_list(),
                           google_client_id=GOOGLE_CLIENT_ID)


@bp.route('/api/register', methods=['POST'])
def api_register():
    """First-time registration on a phone (opened from the jobsite QR).
    Returns the worker id + a device token the phone keeps for chat."""
    d = request.get_json(force=True, silent=True) or {}
    w, tok, err = _register_device(d)
    if not w:
        return jsonify({'ok': False, 'error': err}), 400
    return jsonify({'ok': True, 'worker_id': w['id'], 'worker_name': w['name'],
                    'email': w.get('email', ''), 'token': tok,
                    'google': bool(w.get('google_sub'))})


@bp.route('/api/chat', methods=['GET', 'POST'])
def api_chat():
    """Worker side of the chat. GET ?after=<seq> returns newer messages and
    marks the supervisor's messages as read; POST {text} sends one."""
    w = _worker_from_token()
    if not w:
        return jsonify({'ok': False, 'error': 'verify',
                        'message': 'Verify your registration to use chat.'}), 401
    if request.method == 'POST':
        att, err = None, None
        if request.files.get('file'):
            att, err = _save_attachment(request.files['file'])
            if err:
                return jsonify({'ok': False, 'error': err}), 400
            text = request.form.get('text')
        else:
            d = request.get_json(force=True, silent=True) or {}
            text = d.get('text')
        m = _add_message(w['id'], 'worker', text, attachment=att)
        if not m:
            return jsonify({'ok': False, 'error': 'Type a message.'}), 400
        return jsonify({'ok': True, 'message': _msg_json(m)})
    try:
        after = int(request.args.get('after', 0))
    except (TypeError, ValueError):
        after = 0
    rows = _thread(w['id'], after)
    changed = False
    for m in rows:
        if m['sender'] == 'admin' and not m.get('read_by_worker'):
            m['read_by_worker'] = True
            changed = True
    if changed:
        save_db()
    return jsonify({'ok': True, 'messages': [_msg_json(m) for m in rows]})


@bp.route('/api/chat/unread')
def api_chat_unread():
    w = _worker_from_token()
    if not w:
        return jsonify({'ok': False, 'unread': 0}), 401
    n = sum(1 for m in DB['messages']
            if not m.get('room_id') and m.get('worker_id') == w['id']
            and m.get('sender') == 'admin' and not m.get('read_by_worker'))
    n += sum(_room_unread(r, w['id']) for r in DB['chat_rooms']
             if _room_member(r, w['id']))
    return jsonify({'ok': True, 'unread': n})


@bp.route('/api/chat/rooms')
def api_chat_rooms():
    """Rooms this worker belongs to."""
    w = _worker_from_token()
    if not w:
        return jsonify({'ok': False, 'error': 'verify'}), 401
    rooms = [_room_json(r, w['id']) for r in DB['chat_rooms']
             if _room_member(r, w['id'])]
    return jsonify({'ok': True, 'rooms': rooms})


@bp.route('/api/chat/rooms/<rid>', methods=['GET', 'POST'])
def api_chat_room(rid):
    """Worker side of a chat room. Members only — a removed member gets
    403 immediately. GET ?after=<seq>; POST text and/or file."""
    w = _worker_from_token()
    if not w:
        return jsonify({'ok': False, 'error': 'verify'}), 401
    room = _room(rid)
    if not room:
        return jsonify({'ok': False, 'error': 'Room not found.'}), 404
    if not _room_member(room, w['id']):
        return jsonify({'ok': False,
                        'error': 'You are not a member of this room.'}), 403
    if request.method == 'POST':
        att, err = None, None
        if request.files.get('file'):
            att, err = _save_attachment(request.files['file'])
            if err:
                return jsonify({'ok': False, 'error': err}), 400
            text = request.form.get('text')
        else:
            d = request.get_json(force=True, silent=True) or {}
            text = d.get('text')
        m = _add_message(None, 'worker', text, room_id=rid,
                         sender_worker=w, attachment=att)
        if not m:
            return jsonify({'ok': False, 'error': 'Type a message.'}), 400
        room.setdefault('read_seq', {})[w['id']] = m['seq']
        save_db()
        return jsonify({'ok': True, 'message': _msg_json(m)})
    try:
        after = int(request.args.get('after', 0))
    except (TypeError, ValueError):
        after = 0
    rows = _room_messages(rid, after)
    if rows:
        room.setdefault('read_seq', {})[w['id']] = rows[-1]['seq']
        save_db()
    return jsonify({'ok': True, 'room': _room_json(room, w['id']),
                    'messages': [_msg_json(m) for m in rows]})


@bp.route('/chat/file/<filename>')
def chat_file(filename):
    """Serve a chat attachment to the admin, the 1:1 worker, or a member
    of the room it was posted in. Nobody else."""
    if filename != os.path.basename(filename):
        abort(404)
    msg = next((m for m in DB['messages']
                if (m.get('attachment') or {}).get('filename') == filename),
               None)
    if not msg:
        abort(404)
    if not _admin_authed():
        w = _worker_from_token()
        if not w:
            abort(403)
        if msg.get('room_id'):
            if not _room_member(_room(msg['room_id']), w['id']):
                abort(403)
        elif msg.get('worker_id') != w['id']:
            abort(403)
    path = os.path.join(CHAT_UPLOAD_DIR, filename)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path)


@bp.route('/sw.js')
def service_worker():
    """Serve the COA service worker from the /coa scope so installed
    home-screen app works offline."""
    return send_file(os.path.join(BASE_DIR, 'static', 'coa', 'sw.js'),
                     mimetype='application/javascript')


@bp.route('/qr/clock.png')
def qr_clock():
    """Printable QR code for the Clock Page. Workers scan it to open the COA
    clock directly — first-time workers register there, returning workers
    clock in/out."""
    try:
        import qrcode
    except ImportError:
        abort(500, 'qrcode library not installed')
    url = BASE_URL.rstrip('/') + '/coa/clock'
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png')


@bp.route('/qr/<site_id>.png')
def qr_image(site_id):
    """Printable QR code for a jobsite. Workers scan it to open the COA
    clock with that site pre-selected — the same code registers them and
    punches their timecards."""
    try:
        import qrcode
    except ImportError:
        abort(500, 'qrcode library not installed')
    s = find('sites', site_id)
    if not s:
        abort(404)
    url = BASE_URL.rstrip('/') + '/coa/clock?site=' + site_id
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png')


@bp.route('/api/workers')
def api_workers():
    return jsonify([{'id': w['id'], 'name': w['name'],
                     'email': w.get('email', ''), 'phone': w.get('phone', '')}
                    for w in sorted(DB['workers'], key=lambda w: w['name'].lower())])


@bp.route('/api/clock', methods=['POST'])
def api_clock():
    """Clock in/out. Registers the worker by email on first use (main
    flow), records the punch with GPS, and backs everything up to Drive."""
    d = request.get_json(force=True)
    w = find('workers', d.get('worker_id')) if d.get('worker_id') else None
    if not w:
        w, err = _find_or_register_worker(d.get('name'), d.get('email'),
                                          d.get('phone'), d.get('site_id'),
                                          d.get('position'))
        if not w:
            return jsonify({'ok': False, 'error': err}), 400
    worker_id = w['id']
    action = d.get('action')
    if action not in ('clock_in', 'clock_out'):
        action = 'clock_out' if open_timecard(worker_id) else 'clock_in'
    site_id = d.get('site_id') or w.get('site_id') or ''
    if action == 'clock_in':
        if not find('sites', site_id):
            return jsonify({'ok': False, 'error': 'Choose a jobsite first.'}), 400
        w['site_id'] = site_id
    ok, info = _perform_clock(site_id, action, worker_id,
                              d.get('lat'), d.get('lng'),
                              reported_hours=d.get('reported_hours'))
    info['ok'] = ok
    info['worker_id'] = worker_id
    info['worker_name'] = w['name']
    return jsonify(info), (200 if ok else 400)


@bp.route('/api/worker-status/<worker_id>')
def api_worker_status(worker_id):
    w = find('workers', worker_id)
    if not w:
        abort(404)
    t = open_timecard(worker_id)
    return jsonify({'worker_id': worker_id, 'worker_name': w['name'],
                    'clocked_in': t is not None,
                    'site_id': t['site_id'] if t else None,
                    'site_name': site_name(t['site_id']) if t else None,
                    'clock_in': t.get('clock_in') if t else None})


@bp.route('/api/my-timecards/<worker_id>')
def api_my_timecards(worker_id):
    try:
        days = max(1, min(90, int(request.args.get('days', 7))))
    except (TypeError, ValueError):
        days = 7
    cutoff = (local_now() - timedelta(days=days - 1)).date().isoformat()
    rows = []
    for t in DB['timecards']:
        if t['worker_id'] != worker_id:
            continue
        if (t.get('clock_in') or '')[:10] < cutoff:
            continue
        rows.append({'date': (t.get('clock_in') or '')[:10],
                     'site_name': site_name(t.get('site_id')),
                     'clock_in': fmt_dt(t.get('clock_in')),
                     'clock_out': fmt_dt(t.get('clock_out')) if t.get('clock_out') else None,
                     'hours': t.get('hours') or compute_hours(t.get('clock_in'), t.get('clock_out')),
                     'status': t.get('status')})
    rows.sort(key=lambda r: r['date'], reverse=True)
    return jsonify(rows)


@bp.route('/api/sync-clock', methods=['POST'])
def api_sync_clock():
    """Accept a clock action captured offline (site_id based). Stamped with
    the client time and flagged offline=True."""
    d = request.get_json(force=True)
    site_id = d.get('site_id')
    if not site_id or not find('sites', site_id):
        return jsonify({'ok': False, 'error': 'Unknown jobsite.'}), 400
    client_at = parse_iso(d.get('client_at'))
    if client_at is not None and client_at.tzinfo is not None:
        # Phones send UTC ("...Z"); store jobsite wall-clock time like
        # every other punch.
        client_at = (client_at.astimezone(COA_TZ) if COA_TZ else client_at).replace(tzinfo=None)
    client_at = client_at.isoformat(timespec='seconds') if client_at else now_iso()
    worker_id = d.get('worker_id')
    w = find('workers', worker_id) if worker_id else None
    if not w:
        w, err = _find_or_register_worker(d.get('name'), d.get('email'),
                                          d.get('phone'), site_id,
                                          d.get('position'))
        if not w:
            return jsonify({'ok': False, 'error': err}), 400
        worker_id = w['id']
    action = d.get('action')
    if action not in ('clock_in', 'clock_out'):
        return jsonify({'ok': False, 'error': 'Invalid action.'}), 400
    ok, info = _perform_clock(site_id, action, worker_id,
                              d.get('lat'), d.get('lng'),
                              at_iso=client_at, offline=True,
                              reported_hours=d.get('reported_hours'))
    info['ok'] = ok
    info['worker_id'] = worker_id
    info['worker_name'] = w['name']
    return jsonify(info), (200 if ok else 400)


# ================= ADMIN =================

@bp.route('/')
def dashboard():
    today = local_now().date().isoformat()
    on_shift = [t for t in DB['timecards'] if t.get('status') == 'clocked_in']
    today_hours = sum(t.get('hours') or compute_hours(t.get('clock_in'), t.get('clock_out'))
                      for t in DB['timecards']
                      if (t.get('clock_in') or '').startswith(today) and t.get('clock_out'))
    now = local_now()
    shift_rows = []
    long_open = []
    for t in sorted(on_shift, key=lambda t: t.get('clock_in') or ''):
        w = find('workers', t['worker_id']) or {}
        ci = parse_iso(t.get('clock_in'))
        row = {'worker_id': t['worker_id'],
               'worker': w.get('name') or '—',
               'position': w.get('position') or '',
               'site': site_name(t['site_id']),
               'clock_in': fmt_dt(t.get('clock_in')),
               'clock_in_time': ci.strftime('%I:%M %p').lstrip('0') if ci else '',
               'elapsed_s': int((now - ci).total_seconds()) if ci else 0,
               'timecard_id': t['id']}
        shift_rows.append(row)
        # Open for 12h+ — probably a forgotten clock-out.
        if ci and (now - ci).total_seconds() >= 12 * 3600:
            long_open.append(dict(row, hours_open=int((now - ci).total_seconds() // 3600)))
    pending_approval = sum(1 for t in DB['timecards'] if t.get('status') == 'clocked_out')
    # Latest message per worker, newest first (top 5).
    last_by_worker = {}
    for m in DB['messages']:
        cur = last_by_worker.get(m['worker_id'])
        if cur is None or (m.get('seq') or 0) > (cur.get('seq') or 0):
            last_by_worker[m['worker_id']] = m
    recent_chats = []
    for wid, m in sorted(last_by_worker.items(), key=lambda kv: -(kv[1].get('seq') or 0))[:5]:
        unread = sum(1 for x in DB['messages'] if x['worker_id'] == wid
                     and x.get('sender') == 'worker' and not x.get('read_by_admin'))
        recent_chats.append({'worker_id': wid, 'name': worker_name(wid),
                             'text': m['text'], 'mine': m['sender'] == 'admin',
                             'time': fmt_dt(m['at']), 'unread': unread})
    return render_template('coa/dashboard.html',
                           n_workers=len(DB['workers']),
                           n_sites=len([s for s in DB['sites'] if s.get('status') == 'active']),
                           shift_rows=shift_rows,
                           long_open=long_open,
                           long_ids={r['timecard_id'] for r in long_open},
                           pending_approval=pending_approval,
                           recent_chats=recent_chats,
                           today_label=now.strftime('%a %b %d').replace(' 0', ' '),
                           today_hours=round(today_hours, 1),
                           total_timecards=len(DB['timecards']))


@bp.route('/sites')
def sites():
    return render_template('coa/sites.html',
                           sites=sorted(DB['sites'], key=lambda s: s['name'].lower()))


@bp.route('/sites/new', methods=['GET', 'POST'])
def site_new():
    if request.method == 'POST':
        s = {'id': new_id(),
             'name': request.form.get('name', '').strip(),
             'address': request.form.get('address', '').strip(),
             'lat': _f(request.form.get('lat')),
             'lng': _f(request.form.get('lng')),
             'status': 'active',
             'created_at': now_iso()}
        if not s['name']:
            return render_template('coa/site_form.html', site=None, error='Name is required.')
        DB['sites'].append(s)
        save_db()
        return redirect(url_for('coa.sites'))
    return render_template('coa/site_form.html', site=None, error=None)


@bp.route('/sites/<sid>/edit', methods=['GET', 'POST'])
def site_edit(sid):
    s = find('sites', sid)
    if not s:
        abort(404)
    if request.method == 'POST':
        s['name'] = request.form.get('name', '').strip()
        s['address'] = request.form.get('address', '').strip()
        s['lat'] = _f(request.form.get('lat'))
        s['lng'] = _f(request.form.get('lng'))
        s['status'] = request.form.get('status', 'active')
        save_db()
        return redirect(url_for('coa.sites'))
    return render_template('coa/site_form.html', site=s, error=None)


@bp.route('/sites/<sid>/delete', methods=['POST'])
def site_delete(sid):
    s = find('sites', sid)
    if s:
        DB['sites'].remove(s)
        save_db()
    return redirect(url_for('coa.sites'))


@bp.route('/workers')
def workers():
    q = (request.args.get('q') or '').lower()
    rows = [w for w in DB['workers']
            if not q or q in f"{w['name']} {w.get('email','')} {w.get('phone','')}".lower()]
    rows.sort(key=lambda w: w['name'].lower())
    # Per-worker snapshot for the cards: on shift now, hours this week,
    # last clock-in, unread chat.
    monday = _week_monday_coa(None).isoformat()
    info = {}
    for t in DB['timecards']:
        wid = t.get('worker_id')
        i = info.setdefault(wid, {'week': 0.0, 'last': '', 'open': None, 'cards': 0})
        i['cards'] += 1
        ci = t.get('clock_in') or ''
        if ci > i['last']:
            i['last'] = ci
        if t.get('status') == 'clocked_in':
            i['open'] = t
        if ci[:10] >= monday and t.get('clock_out'):
            i['week'] += t.get('hours') or compute_hours(t.get('clock_in'), t.get('clock_out'))
    unread = {}
    for m in DB['messages']:
        if m.get('sender') == 'worker' and not m.get('read_by_admin'):
            unread[m['worker_id']] = unread.get(m['worker_id'], 0) + 1
    cards = []
    for w in rows:
        i = info.get(w['id'], {})
        o = i.get('open')
        cards.append({'w': w, 'on_shift': bool(o),
                      'since': fmt_dt(o['clock_in']) if o else '',
                      'site': site_name(o['site_id'] if o else w.get('site_id')) if (o or w.get('site_id')) else '',
                      'week': round(i.get('week', 0.0), 2),
                      'last': fmt_dt(i['last']) if i.get('last') else '',
                      'cards': i.get('cards', 0), 'unread': unread.get(w['id'], 0),
                      'app': bool(w.get('device_tokens')), 'google': bool(w.get('google_sub'))})
    return render_template('coa/workers.html', rows=rows, cards=cards, q=request.args.get('q', ''),
                           n_on=sum(1 for c in cards if c['on_shift']))


def position_list():
    """Positions the admin has set up (Workers → Positions). Until the admin
    changes the list, the built-in POSITION_LIST is used."""
    p = DB.get('positions')
    return list(p) if isinstance(p, list) else list(POSITION_LIST)


@bp.route('/workers/positions', methods=['GET', 'POST'])
def positions():
    """Add / delete the preset positions shown in Edit Worker and on the
    clock registration card. Deleting a position does not change workers
    who already have it."""
    gate = _require_admin()
    if gate:
        return gate
    plist = position_list()
    msg = err = ''
    if request.method == 'POST':
        action = request.form.get('action')
        name = ' '.join((request.form.get('name') or '').split())[:60]
        if action == 'add':
            if not name:
                err = 'Type a position name.'
            elif any(p.lower() == name.lower() for p in plist):
                err = f'"{name}" is already in the list.'
            else:
                plist.append(name)
                msg = f'Added "{name}".'
        elif action == 'delete' and name in plist:
            plist.remove(name)
            msg = f'Deleted "{name}".'
        if msg:
            DB['positions'] = plist
            save_db()
    counts = {}
    for w in DB['workers']:
        if w.get('position'):
            counts[w['position']] = counts.get(w['position'], 0) + 1
    return render_template('coa/positions.html', positions=plist,
                           counts=counts, msg=msg, err=err)


@bp.route('/workers/<wid>/edit', methods=['GET', 'POST'])
def worker_edit(wid):
    """Edit a worker's name, email, phone, or position."""
    w = find('workers', wid)
    if not w:
        abort(404)
    if request.method == 'POST':
        w['name'] = request.form.get('name', '').strip() or w.get('name')
        w['email'] = request.form.get('email', '').strip().lower() or w.get('email')
        w['phone'] = request.form.get('phone', '').strip()
        w['position'] = request.form.get('position', '').strip()
        save_db()
        return redirect(url_for('coa.workers'))
    return render_template('coa/worker_form.html', w=w,
                           positions=position_list())


@bp.route('/workers/<wid>/delete', methods=['POST'])
def worker_delete(wid):
    """Delete a worker. Their timecards stay (shown as —)."""
    w = find('workers', wid)
    if w:
        DB['workers'].remove(w)
        save_db()
    return redirect(url_for('coa.workers'))


def _worker_days(worker_id, dfrom, dto):
    """Every date from dfrom to dto (max 62) with that worker's timecards
    (one row per card; a blank row for a day with none)."""
    by_day = {}
    for t in DB['timecards']:
        if t.get('worker_id') == worker_id:
            by_day.setdefault((t.get('clock_in') or '')[:10], []).append(t)
    rows, total = [], 0.0
    d = dfrom
    while d <= dto and len(rows) < 400:
        key = d.isoformat()
        cards = sorted(by_day.get(key, []), key=lambda t: t.get('clock_in') or '')
        for t in cards or [None]:
            hrs = (t.get('hours') or compute_hours(t.get('clock_in'), t.get('clock_out'))) if t else 0
            total += hrs or 0
            rows.append({'date': key, 'label': d.strftime('%a %m/%d'), 'weekend': d.weekday() >= 5,
                         'today': key == local_now().date().isoformat(), 't': t, 'hours': hrs})
        d += timedelta(days=1)
    return rows, round(total, 2)


@bp.route('/timecards')
def timecards():
    fworker = request.args.get('worker') or ''
    if fworker and find('workers', fworker):
        monday = _week_monday_coa(None)
        try:
            dfrom = datetime.strptime(request.args.get('from') or '', '%Y-%m-%d').date()
        except ValueError:
            dfrom = monday
        try:
            dto = datetime.strptime(request.args.get('to') or '', '%Y-%m-%d').date()
        except ValueError:
            dto = dfrom + timedelta(days=6)
        if dto < dfrom:
            dfrom, dto = dto, dfrom
        if (dto - dfrom).days > 61:
            dto = dfrom + timedelta(days=61)
        w = find('workers', fworker)
        day_rows, total_hours = _worker_days(fworker, dfrom, dto)
        this_mon = monday
        return render_template('coa/timecards_worker.html', w=w,
                               workers=sorted(DB['workers'], key=lambda x: (x.get('name') or '').lower()),
                               sites=[x for x in DB['sites'] if x.get('status') == 'active'] or DB['sites'],
                               day_rows=day_rows, total_hours=total_hours,
                               dfrom=dfrom.isoformat(), dto=dto.isoformat(),
                               presets=[('This week', this_mon, this_mon + timedelta(days=6)),
                                        ('Last week', this_mon - timedelta(days=7), this_mon - timedelta(days=1)),
                                        ('This month', local_now().date().replace(day=1), local_now().date())],
                               site_name=site_name, fmt_coords=fmt_coords, gmaps_link=gmaps_link)
    fsite = request.args.get('site') or 'all'
    fstatus = request.args.get('status') or 'all'
    sort = request.args.get('sort') or 'newest'
    rows = [t for t in DB['timecards']
            if (fsite == 'all' or t.get('site_id') == fsite)
            and (fstatus == 'all' or t.get('status') == fstatus)]
    rows.sort(key=lambda t: t.get('clock_in') or '', reverse=(sort == 'newest'))
    gps_n = sum(1 for t in rows if t.get('clock_in_lat') not in (None, ''))
    return render_template('coa/timecards.html', rows=rows,
                           fsite=fsite, fstatus=fstatus, sort=sort,
                           sites=DB['sites'],
                           total=len(rows),
                           gps_pct=round(100 * gps_n / len(rows)) if rows else 0,
                           active_now=sum(1 for t in DB['timecards'] if t.get('status') == 'clocked_in'),
                           fmt_dt=fmt_dt, gmaps_link=gmaps_link,
                           compute_hours=compute_hours,
                           clock_in_distance_km=clock_in_distance_km,
                           clock_out_distance_km=clock_out_distance_km,
                           fmt_coords=fmt_coords,
                           worker_name=worker_name, out_day_note=_out_day_note,
                           workers=sorted(DB['workers'], key=lambda x: (x.get('name') or '').lower()))


def _week_monday_coa(arg):
    """Monday (date) of the week containing arg (YYYY-MM-DD) or today."""
    try:
        d0 = datetime.fromisoformat(arg).date() if arg else None
    except (ValueError, TypeError):
        d0 = None
    if d0 is None:
        d0 = local_now().date()
    return d0 - timedelta(days=d0.weekday())


def _weekly_payroll_data_coa(monday):
    """Weekly grid rows + per-pair detail rows for the COA XLSX export.

    Grid cells mirror the patrol attendance sheet: one cell per worker
    per day, in = first clock-in, out = last clock-out, hours = SUM of
    the day's pairs (meal-adjusted hours via compute_hours). Split days
    are flagged and every pair is listed in the detail rows.
    Returns (grid_rows, detail_rows).
    """
    days = [monday + timedelta(days=i) for i in range(7)]
    day_set = {d.isoformat() for d in days}
    grouped = {}
    detail = []
    for t in DB['timecards']:
        if not t.get('clock_out'):
            continue
        d = (t.get('clock_in') or '')[:10]
        if d not in day_set:
            continue
        ci = parse_iso(t.get('clock_in'))
        co = parse_iso(t.get('clock_out'))
        if not ci or not co:
            continue
        hours = t.get('hours') or compute_hours(t.get('clock_in'),
                                                t.get('clock_out'))
        wid = t.get('worker_id')
        cell = grouped.setdefault((wid, d), {'name': worker_name(wid),
                                             'pairs': []})
        cell['pairs'].append({'in': ci.strftime('%H:%M'),
                              'out': co.strftime('%H:%M'),
                              'hours': hours})
        detail.append({
            'employee': worker_name(wid), 'site': site_name(t.get('site_id')),
            'date': d, 'ci': ci, 'co': co, 'hours': hours,
            'reported': t.get('reported_hours'),
            'status': (t.get('status', '') or '').replace('_', ' ').title(),
        })
    detail.sort(key=lambda r: (r['employee'].lower(), r['date'], r['ci']))
    workers = {}
    for (wid, d), cell in grouped.items():
        pairs = sorted(cell['pairs'], key=lambda p: p['in'])
        workers.setdefault(cell['name'], {})[d] = {
            'in': pairs[0]['in'], 'out': pairs[-1]['out'],
            'hours': round(sum(p['hours'] for p in pairs), 2),
            'split': len(pairs) > 1, 'pairs': pairs}
    grid = []
    for name in sorted(workers):
        day_cells = [workers[name].get(d.isoformat()) for d in days]
        total = round(sum(c['hours'] for c in day_cells if c), 2)
        grid.append({'name': name, 'days': day_cells, 'total': total,
                     'reg': min(total, 40),
                     'ot': round(max(total - 40, 0), 2)})
    return grid, detail


def _weekly_payroll_xlsx_coa(monday, grid, detail):
    """Weekly grid + Detail sheet as .xlsx bytes, patrol-sheet layout."""
    from openpyxl import Workbook
    from openpyxl.styles import (Font, Alignment, Border, Side, PatternFill)
    from openpyxl.comments import Comment
    from openpyxl.utils import get_column_letter
    from datetime import time as _time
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
    c = ws.cell(row=1, column=1, value='Weekly Payroll — COA')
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
    for idx, entry in enumerate(grid, start=1):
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
            if cell and cell.get('split'):
                h.value = cell['hours']
                pairs_txt = ', '.join(
                    f"{p['in']}–{p['out']}" for p in cell['pairs'])
                h.comment = Comment(f'Split shift: {pairs_txt}', 'Payroll')
            else:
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
    bases = [first + 3 * i for i in range(len(grid))]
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
    det = wb.create_sheet('Detail')
    det.sheet_properties.pageSetUpPr.fitToPage = True
    det.page_setup.orientation = 'landscape'
    det.page_setup.paperSize = det.PAPERSIZE_LETTER
    det.page_setup.fitToWidth = 1
    det.page_setup.fitToHeight = 0
    widths = {'A': 22, 'B': 18, 'C': 12, 'D': 11, 'E': 11, 'F': 10,
              'G': 14, 'H': 14}
    for col, w in widths.items():
        det.column_dimensions[col].width = w
    headers = ['Employee', 'Jobsite', 'Date', 'Clock-In', 'Clock-Out',
               'Hours', 'Reported Hours', 'Status']
    for col, label in enumerate(headers, start=1):
        c = det.cell(row=1, column=col, value=label)
        c.font = Font(bold=True, size=10)
        c.fill = hdr_fill
        c.alignment = center
        c.border = border
    r = 2
    for d in detail:
        det.cell(row=r, column=1, value=d['employee'])
        det.cell(row=r, column=2, value=d['site'])
        det.cell(row=r, column=3, value=d['date'])
        ci = det.cell(row=r, column=4,
                      value=_time(d['ci'].hour, d['ci'].minute))
        ci.number_format = 'h:mm'
        co = det.cell(row=r, column=5,
                      value=_time(d['co'].hour, d['co'].minute))
        co.number_format = 'h:mm'
        hc = det.cell(row=r, column=6, value=d['hours'])
        hc.number_format = '0.00'
        if d['reported'] is not None:
            rc = det.cell(row=r, column=7, value=d['reported'])
            rc.number_format = '0.00'
        det.cell(row=r, column=8, value=d['status'])
        for col in range(1, 9):
            det.cell(row=r, column=col).border = border
            det.cell(row=r, column=col).alignment = center
        det.cell(row=r, column=1).alignment = Alignment(
            horizontal='left', vertical='center')
        r += 1
    det.freeze_panes = 'A2'
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@bp.route('/timecards/payroll.xlsx')
def payroll_xlsx():
    monday = _week_monday_coa(request.args.get('monday'))
    grid, detail = _weekly_payroll_data_coa(monday)
    data = _weekly_payroll_xlsx_coa(monday, grid, detail)
    fn = (f'Weekly_Payroll_COA_{monday.isoformat()}_'
          f'{(monday + timedelta(days=6)).isoformat()}.xlsx')
    return send_file(
        io.BytesIO(data),
        mimetype='application/vnd.openxmlformats-officedocument.'
                 'spreadsheetml.sheet',
        as_attachment=True, download_name=fn)


@bp.route('/timecards/<tid>/approve', methods=['POST'])
def timecard_approve(tid):
    t = find('timecards', tid)
    if t and t.get('status') == 'clocked_out':
        t['status'] = 'approved'
        save_db()
    return redirect(url_for('coa.timecards'))


@bp.route('/timecards/<tid>/edit', methods=['GET', 'POST'])
def timecard_edit(tid):
    """Manually fix clock in/out times (e.g. worker forgot to clock out)."""
    t = find('timecards', tid)
    if not t:
        abort(404)
    if request.method == 'POST':
        date = request.form.get('date', '').strip()
        in_date = request.form.get('clock_in_date', '').strip() or date
        out_date = request.form.get('clock_out_date', '').strip() or in_date
        ci = request.form.get('clock_in', '').strip()
        co = request.form.get('clock_out', '').strip()
        if in_date and ci:
            t['clock_in'] = f"{in_date}T{ci}:00"
        if out_date and co:
            t['clock_out'] = f"{out_date}T{co}:00"
            # Night shift: a clock-out at/before the clock-in is the next day.
            if t.get('clock_in') and t['clock_out'] <= t['clock_in']:
                nd = (datetime.fromisoformat(t['clock_out']) + timedelta(days=1))
                t['clock_out'] = nd.isoformat(timespec='seconds')
            if t.get('status') == 'clocked_in':
                t['status'] = 'clocked_out'
        if t.get('clock_in') and t.get('clock_out'):
            t['hours'] = compute_hours(t['clock_in'], t['clock_out'])
        t['worker_id'] = request.form.get('worker_id') or t.get('worker_id')
        t['site_id'] = request.form.get('site_id') or t.get('site_id')
        rh = request.form.get('reported_hours', '').strip()
        try:
            t['reported_hours'] = float(rh) if rh else None
        except ValueError:
            pass
        save_db()
        return redirect(url_for('coa.timecards'))
    return render_template('coa/timecard_form.html', t=t,
                           workers=DB['workers'], sites=DB['sites'])


_HHMM = __import__('re').compile(r'^([01]?\d|2[0-3]):([0-5]\d)$')


def _parse_shift(day, ci, co, out_day=None):
    """(clock_in dt, clock_out dt or None, error). HH:MM Arizona times.
    out_day is the clock-out date (defaults to the clock-in date); a
    same-date clock-out at/before the clock-in is the next day (night
    shift) and >20h is refused. An explicit later clock-out date is
    taken as-is, so multi-day cards recalculate across dates."""
    try:
        base = datetime.strptime((day or '').strip(), '%Y-%m-%d')
    except ValueError:
        return None, None, 'Enter a valid clock-in date.'
    out_base = base
    if (out_day or '').strip():
        try:
            out_base = datetime.strptime(out_day.strip(), '%Y-%m-%d')
        except ValueError:
            return None, None, 'Enter a valid clock-out date.'
    ci, co = (ci or '').strip(), (co or '').strip()
    if not _HHMM.match(ci):
        return None, None, 'Enter the clock-in time (e.g. 07:00).'
    if co and not _HHMM.match(co):
        return None, None, 'Enter the clock-out time (e.g. 15:30) or leave it blank.'
    h, m = map(int, ci.split(':'))
    new_in = base.replace(hour=h, minute=m)
    new_out = None
    if co:
        h2, m2 = map(int, co.split(':'))
        new_out = out_base.replace(hour=h2, minute=m2)
        if out_base == base and new_out <= new_in:
            new_out += timedelta(days=1)
        elif new_out <= new_in:
            return None, None, 'Clock-out is before clock-in — check the dates.'
        if out_base == base and new_out - new_in > timedelta(hours=20):
            return None, None, 'That shift would be over 20 hours — check the times.'
    return new_in, new_out, None


def _out_day_note(clock_in, clock_out):
    """'' same day, 'next day', or '+N days' for the list note."""
    if not clock_in or not clock_out:
        return ''
    try:
        d = (datetime.fromisoformat(clock_out).date()
             - datetime.fromisoformat(clock_in).date()).days
    except ValueError:
        return ''
    return '' if d <= 0 else ('next day' if d == 1 else f'+{d} days')


@bp.route('/timecards/add-times', methods=['POST'])
def timecard_add_times():
    """Create a timecard from the worker day list (a day with no record):
    worker + jobsite + date + in (+ out). Marked as added by admin."""
    d = request.get_json(force=True, silent=True) or {}
    w = find('workers', d.get('worker_id') or '')
    if not w:
        return jsonify({'ok': False, 'error': 'Choose a worker.'}), 400
    site_id = d.get('site_id') or w.get('site_id') or ''
    if not find('sites', site_id):
        return jsonify({'ok': False, 'error': 'Choose a jobsite.'}), 400
    new_in, new_out, err = _parse_shift(d.get('clock_in_date') or d.get('date'),
                                        d.get('clock_in'), d.get('clock_out'),
                                        d.get('clock_out_date'))
    if err:
        return jsonify({'ok': False, 'error': err}), 400
    if not new_out and open_timecard(w['id']):
        return jsonify({'ok': False, 'error': 'This worker already has an open shift — add a clock-out time.'}), 400
    t = {'id': new_id(), 'worker_id': w['id'], 'site_id': site_id,
         'clock_in': new_in.isoformat(timespec='seconds'), 'clock_in_lat': None, 'clock_in_lng': None,
         'clock_out': new_out.isoformat(timespec='seconds') if new_out else None,
         'clock_out_lat': None, 'clock_out_lng': None,
         'hours': compute_hours(new_in.isoformat(), new_out.isoformat()) if new_out else 0.0,
         'status': 'clocked_out' if new_out else 'clocked_in',
         'notes': 'Added by admin', 'added_by_admin': True,
         'edits': [{'at': now_iso(), 'by': 'admin', 'before': None,
                    'after': {'clock_in': new_in.isoformat(timespec='seconds'),
                              'clock_out': new_out.isoformat(timespec='seconds') if new_out else None}}]}
    DB['timecards'].append(t)
    save_db()
    return jsonify({'ok': True, 'id': t['id'], 'hours': t['hours'], 'status': t['status'],
                    'status_label': t['status'].replace('_', ' ').title(),
                    'clock_out_next_day': bool(new_out and new_out.date() != new_in.date()),
                    'more_url': url_for('coa.timecard_edit', tid=t['id']),
                    'delete_url': url_for('coa.timecard_delete', tid=t['id'])})


@bp.route('/timecards/<tid>/times', methods=['POST'])
def timecard_times(tid):
    """Quick inline fix from the Timecards list: clock-in date + time and
    clock-out date + time (HH:MM, Arizona time). A same-date clock-out
    at/before the clock-in is the next day (night shift); a later
    clock-out date recalculates across dates. Blank clock-out = still on
    shift. Hours are recalculated; an approved card goes back to Clocked
    Out for re-approval. Every change is kept in the card's 'edits'
    history."""
    t = find('timecards', tid)
    if not t:
        return jsonify({'ok': False, 'error': 'Timecard not found.'}), 404
    d = request.get_json(force=True, silent=True) or {}
    new_in, new_out, err = _parse_shift(d.get('clock_in_date') or d.get('date'),
                                        d.get('clock_in'), d.get('clock_out'),
                                        d.get('clock_out_date'))
    if err:
        return jsonify({'ok': False, 'error': err}), 400
    if not new_out and open_timecard(t['worker_id']) not in (None, t):
        return jsonify({'ok': False, 'error': 'This worker already has another open shift.'}), 400
    before = {'clock_in': t.get('clock_in'), 'clock_out': t.get('clock_out'),
              'hours': t.get('hours'), 'status': t.get('status')}
    t['clock_in'] = new_in.isoformat(timespec='seconds')
    t['clock_out'] = new_out.isoformat(timespec='seconds') if new_out else None
    if new_out:
        t['hours'] = compute_hours(t['clock_in'], t['clock_out'])
        t['status'] = 'clocked_out'
    else:
        t['hours'] = 0.0
        t['status'] = 'clocked_in'
        t['clock_out_lat'] = t['clock_out_lng'] = None
    after = {'clock_in': t['clock_in'], 'clock_out': t['clock_out'],
             'hours': t['hours'], 'status': t['status']}
    if after != before:
        t.setdefault('edits', []).append({'at': now_iso(), 'by': 'admin', 'before': before, 'after': after})
        save_db()
    return jsonify({'ok': True, 'hours': t['hours'], 'status': t['status'],
                    'status_label': t['status'].replace('_', ' ').title(),
                    'clock_in_date': new_in.date().isoformat(),
                    'clock_out_date': new_out.date().isoformat() if new_out else '',
                    'clock_out_next_day': bool(new_out and new_out.date() != new_in.date()),
                    'clock_out_note': _out_day_note(t['clock_in'], t['clock_out']),
                    'edited': len(t.get('edits', []))})


@bp.route('/timecards/<tid>/delete', methods=['POST'])
def timecard_delete(tid):
    t = find('timecards', tid)
    if t:
        DB['timecards'].remove(t)
        save_db()
    return redirect(url_for('coa.timecards'))


@bp.route('/api/backup-now', methods=['POST'])
def api_backup_now():
    """Manual trigger: back up the COA DB to the Drive folder right now."""
    drive_backup.backup_async()
    return jsonify({'ok': True})


# ================= PAY-PERIOD CONFIRMATIONS =================
# A few days before payday the admin picks the worked date range and sends
# each worker a confirmation email (everyone registers with an email).
# The worker opens their personal link, reviews their hours and taps
# "No problem" or "There's a problem" — the admin sees the results here.

def _email_available():
    """True when the deployed Apps Script supports sendEmail."""
    res = _drive_post({'action': 'sendEmail', 'probe': True}, timeout=15)
    return bool(res and res.get('ok'))


def _send_email(to, subject, body, html):
    res = _drive_post({'action': 'sendEmail', 'to': to, 'subject': subject,
                       'body': body, 'html': html}, timeout=30)
    return bool(res and res.get('ok'))


def _site_name(site_id):
    s = find('sites', site_id)
    return s['name'] if s else '—'


def _period_rows(worker_id, start, end):
    """Completed timecards for a worker with clock-in date in [start, end]."""
    rows = [t for t in DB['timecards']
            if t.get('worker_id') == worker_id
            and t.get('status') in ('clocked_out', 'approved')
            and start <= (t.get('clock_in') or '')[:10] <= end]
    rows.sort(key=lambda t: t.get('clock_in') or '')
    return rows


def _period_hours(rows):
    total = 0.0
    for t in rows:
        h = t.get('hours')
        if h is None:
            h = compute_hours(t.get('clock_in'), t.get('clock_out'))
        try:
            total += float(h)
        except (TypeError, ValueError):
            pass
    return round(total, 2)


def _confirm_url(rec):
    return BASE_URL.rstrip('/') + '/coa/confirm/' + rec['token']


def _reported_cell(t):
    rep = t.get('reported_hours')
    if rep is None:
        return '—'
    try:
        h = t.get('hours')
        if h is None:
            h = compute_hours(t.get('clock_in'), t.get('clock_out'))
        mark = '⚠️' if abs(float(rep) - float(h or 0)) >= 0.5 else '✓'
    except (TypeError, ValueError):
        mark = ''
    return f'{rep} h {mark}'


def _confirmation_email(rec):
    link = _confirm_url(rec)
    shift_rows = ''.join(
        '<tr><td style="padding:6px 10px;border-bottom:1px solid #eee">%s</td>'
        '<td style="padding:6px 10px;border-bottom:1px solid #eee">%s</td>'
        '<td style="padding:6px 10px;border-bottom:1px solid #eee">%s – %s</td>'
        '<td style="padding:6px 10px;border-bottom:1px solid #eee">%s h</td>'
        '<td style="padding:6px 10px;border-bottom:1px solid #eee">%s</td></tr>'
        % ((t.get('clock_in') or '')[:10], _site_name(t.get('site_id')),
           fmt_dt(t.get('clock_in')), fmt_dt(t.get('clock_out')),
           t.get('hours') if t.get('hours') is not None
           else compute_hours(t.get('clock_in'), t.get('clock_out')),
           _reported_cell(t))
        for t in rec['details'])
    subject = f"Please confirm your hours — {rec['period_start']} to {rec['period_end']}"
    body = (f"Hi {rec['worker_name']},\n\n"
            f"Please review your hours for {rec['period_start']} to {rec['period_end']}.\n"
            f"Total: {rec['hours']} hours.\n\n"
            f"Open this link to confirm: {link}\n\n"
            f"Tap 'No problem' if the hours are correct, or 'There's a problem' "
            f"and tell us what's wrong.\n\n— Cleaners of America")
    html = (f"<p>Hi {rec['worker_name']},</p>"
            f"<p>Please review your hours for <b>{rec['period_start']}</b> to "
            f"<b>{rec['period_end']}</b>.</p>"
            f"<table style='border-collapse:collapse'>"
            f"<tr><th style='text-align:left;padding:6px 10px'>Date</th>"
            f"<th style='text-align:left;padding:6px 10px'>Jobsite</th>"
            f"<th style='text-align:left;padding:6px 10px'>Shift</th>"
            f"<th style='text-align:left;padding:6px 10px'>Hours</th>"
            f"<th style='text-align:left;padding:6px 10px'>Reported</th></tr>"
            f"{shift_rows}</table>"
            f"<p><b>Total: {rec['hours']} hours</b></p>"
            f"<p><a href='{link}' style='display:inline-block;background:#0d4f3c;"
            f"color:#fff;padding:12px 24px;border-radius:10px;text-decoration:none;"
            f"font-weight:700'>Review &amp; Confirm My Hours</a></p>"
            f"<p>If the button doesn't work, open this link:<br>{link}</p>"
            f"<p>— Cleaners of America</p>")
    return subject, body, html


def _build_confirmation(worker, start, end):
    rows = _period_rows(worker['id'], start, end)
    if not rows:
        return None
    details = [{
        'date': (t.get('clock_in') or '')[:10],
        'site': _site_name(t.get('site_id')),
        'clock_in': t.get('clock_in'), 'clock_out': t.get('clock_out'),
        'hours': t.get('hours') if t.get('hours') is not None
                 else compute_hours(t.get('clock_in'), t.get('clock_out')),
        'reported_hours': t.get('reported_hours'),
        'status': t.get('status'),
    } for t in rows]
    return {
        'id': uuid.uuid4().hex[:12],
        'worker_id': worker['id'],
        'worker_name': worker.get('name', '—'),
        'email': worker.get('email', ''),
        'period_start': start, 'period_end': end,
        'hours': _period_hours(rows),
        'details': details,
        'token': secrets.token_urlsafe(32),
        'status': 'pending',  # pending | confirmed | disputed
        'note': '',
        'sent_at': None, 'responded_at': None,
        'created_at': now_iso(),
    }


@bp.route('/confirmations')
def confirmations():
    start = request.args.get('start', '')
    end = request.args.get('end', '')
    preview = []
    if start and end and start <= end:
        for w in DB['workers']:
            rec = _build_confirmation(w, start, end)
            if rec:
                preview.append(rec)
        preview.sort(key=lambda r: r['worker_name'].lower())
    email_ok = _email_available()
    recs = sorted(DB['confirmations'], key=lambda r: r.get('created_at') or '',
                  reverse=True)
    return render_template('coa/confirmations.html', start=start, end=end,
                           preview=preview, recs=recs, email_ok=email_ok,
                           worker_name=worker_name)


@bp.route('/confirmations/send', methods=['POST'])
def confirmations_send():
    start = request.form.get('start', '').strip()
    end = request.form.get('end', '').strip()
    if not (start and end and start <= end):
        return redirect(url_for('coa.confirmations'))
    sent, skipped, failed = 0, 0, 0
    email_ok = _email_available()
    for w in DB['workers']:
        # don't duplicate a pending confirmation for the same worker+period
        dup = any(r['worker_id'] == w['id'] and r['period_start'] == start
                  and r['period_end'] == end and r['status'] == 'pending'
                  for r in DB['confirmations'])
        if dup:
            skipped += 1
            continue
        rec = _build_confirmation(w, start, end)
        if not rec:
            continue
        if email_ok and rec['email']:
            subject, body, html = _confirmation_email(rec)
            if _send_email(rec['email'], subject, body, html):
                rec['sent_at'] = now_iso()
                sent += 1
            else:
                failed += 1
        else:
            # no email delivery (no address or old Apps Script) — the record
            # is still created so the admin can copy the link manually.
            failed += 1
        DB['confirmations'].append(rec)
    save_db()
    return redirect(url_for('coa.confirmations', start=start, end=end,
                            sent=sent, failed=failed, skipped=skipped,
                            _anchor='results'))


@bp.route('/confirmations/<cid>/resend', methods=['POST'])
def confirmation_resend(cid):
    rec = find('confirmations', cid)
    if rec and rec.get('email') and _email_available():
        subject, body, html = _confirmation_email(rec)
        if _send_email(rec['email'], subject, body, html):
            rec['sent_at'] = now_iso()
            rec['status'] = 'pending'
            rec['responded_at'] = None
            save_db()
    return redirect(url_for('coa.confirmations', _anchor='results'))


@bp.route('/confirm/<token>', methods=['GET', 'POST'])
def confirm_hours(token):
    """Public worker page: review hours and tap No problem / There's a problem."""
    rec = next((r for r in DB['confirmations'] if r.get('token') == token), None)
    if not rec:
        return render_template('coa/confirm.html', rec=None), 404
    msg = None
    if request.method == 'POST' and rec['status'] == 'pending':
        choice = request.form.get('choice')
        if choice == 'ok':
            rec['status'] = 'confirmed'
            rec['responded_at'] = now_iso()
            msg = 'ok'
        elif choice == 'problem':
            rec['status'] = 'disputed'
            rec['note'] = request.form.get('note', '').strip()[:1000]
            rec['responded_at'] = now_iso()
            msg = 'problem'
            # notify the admin (script owner) by email — best effort
            _drive_post({'action': 'notifyDispute',
                         'worker': f"{rec['worker_name']} <{rec['email']}>",
                         'period': f"{rec['period_start']} to {rec['period_end']}",
                         'note': rec['note'] or '(no note)'}, timeout=20)
        save_db()
    return render_template('coa/confirm.html', rec=rec, msg=msg,
                           site_name=_site_name)


# ================= EMPLOYEE CONTACTS =================
# Phone directory: COA cleaners + CM crew, tap to call / text.

def _fmt_phone(phone):
    """(480) 555-0101 for 10-digit US numbers (or 1 + 10); else as typed."""
    digits = ''.join(ch for ch in phone if ch.isdigit())
    if len(digits) == 11 and digits.startswith('1'):
        digits = digits[1:]
    if len(digits) == 10:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    return phone


def _contact_list():
    contacts = []
    for w in DB['workers']:
        phone = (w.get('phone') or '').strip()
        if not phone:
            continue
        name = w.get('name') or '—'
        sub = w.get('position') or w.get('email') or 'COA'
        contacts.append({
            'name': name, 'phone': phone,
            'phone_display': _fmt_phone(phone), 'sub': sub, 'team': 'coa',
            'search': f"{name} {phone} {sub}".lower(),
        })
    try:
        from cm_bp import DB as CM_DB
        for w in CM_DB.get('workers', []):
            phone = (w.get('phone') or '').strip()
            if not phone:
                continue
            name = w.get('name') or '—'
            parts = [p for p in (w.get('company'), w.get('trade')) if p]
            sub = ' · '.join(parts) if parts else 'CM Crew'
            contacts.append({
                'name': name, 'phone': phone,
                'phone_display': _fmt_phone(phone), 'sub': sub, 'team': 'cm',
                'search': f"{name} {phone} {sub}".lower(),
            })
    except Exception:  # noqa: BLE001
        pass
    contacts.sort(key=lambda c: c['name'].lower())
    return contacts


@bp.route('/contacts')
def contacts():
    return render_template('coa/contacts.html', contacts=_contact_list())


# ================= BACKUP STATUS =================

@bp.route('/backup', methods=['GET'])
def backup_page():
    probes_raw = drive_backup.probe()
    probes = [(a, label, probes_raw.get(a, False))
              for a, label in drive_backup.PROBE_ACTIONS]
    drive_ok = bool(probes_raw.get('saveCoaBackup') and probes_raw.get('getCoaBackup'))
    coa_counts = {c: len(DB.get(c, [])) for c in ('workers', 'timecards', 'sites')}
    script_code = ''
    if not drive_ok:
        try:
            with open(os.path.join(BASE_DIR, 'sheets_apps_script_cm.js')) as f:
                script_code = f.read()
        except Exception:
            script_code = ''
    return render_template('coa/backup.html', probes=probes, drive_ok=drive_ok,
                           coa_counts=coa_counts, last=drive_backup.last_result(),
                           script_code=script_code,
                           backup_msg=request.args.get('msg'),
                           backup_ok=request.args.get('ok') == '1')


@bp.route('/backup/now', methods=['POST'])
def backup_now():
    ok, detail = drive_backup.backup_now()
    return redirect(url_for('coa.backup_page', ok='1' if ok else '0',
                            msg='' if ok else detail[:200]))


# ================= CHAT (admin) =================
# Supervisor side of the worker chat. Gated by the portal password
# (PORTAL_PASSWORD) — the same session as the portal, so a supervisor who
# unlocked the portal goes straight in.

@bp.route('/chat/login', methods=['GET', 'POST'])
def chat_login():
    nxt = request.values.get('next') or url_for('coa.chat_inbox')
    if not nxt.startswith('/coa/'):
        nxt = url_for('coa.chat_inbox')
    if _admin_authed():
        return redirect(nxt)
    error = False
    if request.method == 'POST':
        if hmac.compare_digest(request.form.get('password') or '',
                               PORTAL_PASSWORD):
            session['portal_authed'] = True
            return redirect(nxt)
        error = True
    return render_template('coa/chat_login.html', next=nxt, error=error)


def _require_admin():
    if not _admin_authed():
        return redirect(url_for('coa.chat_login', next=request.full_path
                                if request.query_string else request.path))
    return None


@bp.route('/chat')
def chat_inbox():
    gate = _require_admin()
    if gate:
        return gate
    threads = {}
    for m in DB['messages']:
        if m.get('room_id') or not m.get('worker_id'):
            continue
        t = threads.setdefault(m['worker_id'], {'last': None, 'unread': 0})
        if t['last'] is None or (m.get('seq') or 0) > (t['last'].get('seq') or 0):
            t['last'] = m
        if m.get('sender') == 'worker' and not m.get('read_by_admin'):
            t['unread'] += 1
    rows = []
    for wid, t in threads.items():
        w = find('workers', wid)
        rows.append({'worker_id': wid,
                     'name': w['name'] if w else '(removed worker)',
                     'position': (w or {}).get('position', ''),
                     'last_text': t['last']['text'],
                     'last_sender': t['last']['sender'],
                     'last_time': fmt_dt(t['last']['at']),
                     'last_seq': t['last'].get('seq') or 0,
                     'unread': t['unread']})
    rows.sort(key=lambda r: (r['unread'] == 0, -r['last_seq']))
    workers = sorted(DB['workers'], key=lambda w: (w.get('name') or '').lower())
    rooms = [_room_json(r) for r in DB['chat_rooms']]
    return render_template('coa/chat_inbox.html', rows=rows, workers=workers,
                           rooms=rooms)


@bp.route('/chat/rooms', methods=['POST'])
def chat_room_create():
    """Admin creates a room and picks its first members (several at once)."""
    gate = _require_admin()
    if gate:
        return gate
    name = (request.form.get('name') or '').strip()[:80] or 'Chat room'
    member_ids = [wid for wid in request.form.getlist('member_ids')
                  if find('workers', wid)]
    room = {'id': new_id(), 'name': name, 'member_ids': member_ids,
            'created_at': now_iso(), 'created_by': 'admin', 'read_seq': {}}
    DB['chat_rooms'].append(room)
    save_db()
    return redirect(url_for('coa.chat_room', rid=room['id']))


@bp.route('/chat/room/<rid>')
def chat_room(rid):
    gate = _require_admin()
    if gate:
        return gate
    room = _room(rid)
    if not room:
        abort(404)
    msgs = _room_messages(rid)
    changed = False
    for m in msgs:
        if m['sender'] == 'worker' and not m.get('read_by_admin'):
            m['read_by_admin'] = True
            changed = True
    if changed:
        save_db()
    workers = sorted(DB['workers'], key=lambda w: (w.get('name') or '').lower())
    return render_template('coa/chat_room.html', room=_room_json(room),
                           messages=[_msg_json(m) for m in msgs],
                           workers=workers)


@bp.route('/chat/room/<rid>/poll')
def chat_room_poll(rid):
    if not _admin_authed():
        return jsonify({'ok': False}), 401
    if not _room(rid):
        abort(404)
    try:
        after = int(request.args.get('after', 0))
    except (TypeError, ValueError):
        after = 0
    rows = _room_messages(rid, after)
    changed = False
    for m in rows:
        if m['sender'] == 'worker' and not m.get('read_by_admin'):
            m['read_by_admin'] = True
            changed = True
    if changed:
        save_db()
    return jsonify({'ok': True, 'messages': [_msg_json(m) for m in rows],
                    'unread_total': _admin_unread_total()})


@bp.route('/chat/room/<rid>/send', methods=['POST'])
def chat_room_send(rid):
    if not _admin_authed():
        return jsonify({'ok': False, 'error': 'Password required.'}), 401
    if not _room(rid):
        abort(404)
    att, err = None, None
    if request.files.get('file'):
        att, err = _save_attachment(request.files['file'])
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        text = request.form.get('text')
    else:
        d = request.get_json(force=True, silent=True) or {}
        text = d.get('text')
    m = _add_message(None, 'admin', text, room_id=rid, attachment=att)
    if not m:
        return jsonify({'ok': False, 'error': 'Type a message.'}), 400
    return jsonify({'ok': True, 'message': _msg_json(m)})


@bp.route('/chat/room/<rid>/members', methods=['POST'])
def chat_room_add_member(rid):
    """Admin adds one or several members at once."""
    gate = _require_admin()
    if gate:
        return gate
    room = _room(rid)
    if not room:
        abort(404)
    for wid in request.form.getlist('member_ids'):
        if find('workers', wid) and wid not in room['member_ids']:
            room['member_ids'].append(wid)
    save_db()
    return redirect(url_for('coa.chat_room', rid=rid))


@bp.route('/chat/room/<rid>/members/<wid>/remove', methods=['POST'])
def chat_room_remove_member(rid, wid):
    """Admin force-removes a member; access ends immediately."""
    gate = _require_admin()
    if gate:
        return gate
    room = _room(rid)
    if not room:
        abort(404)
    room['member_ids'] = [x for x in room['member_ids'] if x != wid]
    save_db()
    return redirect(url_for('coa.chat_room', rid=rid))


@bp.route('/chat/room/<rid>/delete', methods=['POST'])
def chat_room_delete(rid):
    """Admin deletes a room: the room, all its messages and their
    attachment files go; members lose access immediately."""
    gate = _require_admin()
    if gate:
        return gate
    room = _room(rid)
    if not room:
        abort(404)
    filenames = {(m.get('attachment') or {}).get('filename')
                 for m in DB['messages'] if m.get('room_id') == rid}
    DB['messages'] = [m for m in DB['messages']
                      if m.get('room_id') != rid]
    DB['chat_rooms'] = [r for r in DB['chat_rooms'] if r['id'] != rid]
    save_db()
    still_used = {(m.get('attachment') or {}).get('filename')
                  for m in DB['messages']}
    for filename in filenames - still_used:
        if not filename or filename != os.path.basename(filename):
            continue
        try:
            os.remove(os.path.join(CHAT_UPLOAD_DIR, filename))
        except OSError:
            pass
    return redirect(url_for('coa.chat_inbox'))


@bp.route('/chat/<wid>')
def chat_thread(wid):
    gate = _require_admin()
    if gate:
        return gate
    w = find('workers', wid)
    if not w:
        abort(404)
    msgs = _thread(wid)
    changed = False
    for m in msgs:
        if m['sender'] == 'worker' and not m.get('read_by_admin'):
            m['read_by_admin'] = True
            changed = True
    if changed:
        save_db()
    t = open_timecard(wid)
    return render_template('coa/chat_thread.html', w=w,
                           messages=[_msg_json(m) for m in msgs],
                           on_shift=t is not None,
                           shift_site=site_name(t['site_id']) if t else '',
                           has_device=bool(w.get('device_tokens')))


@bp.route('/chat/<wid>/poll')
def chat_poll(wid):
    if not _admin_authed():
        return jsonify({'ok': False}), 401
    if not find('workers', wid):
        abort(404)
    try:
        after = int(request.args.get('after', 0))
    except (TypeError, ValueError):
        after = 0
    rows = _thread(wid, after)
    changed = False
    for m in rows:
        if m['sender'] == 'worker' and not m.get('read_by_admin'):
            m['read_by_admin'] = True
            changed = True
    if changed:
        save_db()
    return jsonify({'ok': True, 'messages': [_msg_json(m) for m in rows],
                    'unread_total': _admin_unread_total()})


@bp.route('/chat/<wid>/send', methods=['POST'])
def chat_send(wid):
    if not _admin_authed():
        return jsonify({'ok': False, 'error': 'Password required.'}), 401
    if not find('workers', wid):
        abort(404)
    att, err = None, None
    if request.files.get('file'):
        att, err = _save_attachment(request.files['file'])
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        text = request.form.get('text')
    else:
        d = request.get_json(force=True, silent=True) or {}
        text = d.get('text')
    m = _add_message(wid, 'admin', text, attachment=att)
    if not m:
        return jsonify({'ok': False, 'error': 'Type a message.'}), 400
    return jsonify({'ok': True, 'message': _msg_json(m)})


@bp.route('/chat/unread')
def chat_unread_admin():
    if not _admin_authed():
        return jsonify({'ok': False}), 401
    return jsonify({'ok': True, 'unread': _admin_unread_total()})
