"""
AI Office — the AI team's status board and virtual office (/ai-office/).

Who works here (ai_office/roster.json): the CEO (human, approvals), Builder
(Claude — builds, pushes, sends the [AI 팀 발주] order email), XE (Muse —
deploys over SSH), Checker (Claude scheduled run — verifies live).

Data:
- ai_office/orders.json (in the repo): one row per order. The Builder adds
  a row in the commit right after each pushed change, so the board ships
  with the code it describes.
- Deployed status is NOT typed by anyone: the server asks its own git
  checkout whether each order's commit is an ancestor of the running HEAD.
- data_ai_office.json (server only, never deleted): "verified" marks and
  notes added from the board.

Pages are gated by the portal password (PORTAL_PASSWORD, same session as
the portal). /ai-office/api/status exposes only the running commit, so the
scheduled Checker can confirm a deploy without the password.
"""
import json
import os
import subprocess
import threading
import time
import hmac
from datetime import datetime

from flask import (Blueprint, render_template, request, redirect, url_for,
                   jsonify, session, abort)

bp = Blueprint('ai_office', __name__, url_prefix='/ai-office',
               template_folder='templates')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROSTER_PATH = os.path.join(BASE_DIR, 'ai_office', 'roster.json')
ORDERS_PATH = os.path.join(BASE_DIR, 'ai_office', 'orders.json')
STATE_PATH = os.path.join(BASE_DIR, 'data_ai_office.json')
PORTAL_PASSWORD = os.environ.get('PORTAL_PASSWORD', '')

_lock = threading.Lock()
_git_cache = {'at': 0.0, 'head': None, 'anc': {}}
GIT_TTL = 60  # seconds


# ---------- data ----------

def _read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def load_roster():
    return _read_json(ROSTER_PATH, {'staff': []}).get('staff', [])


def load_orders():
    rows = _read_json(ORDERS_PATH, {'orders': []}).get('orders', [])
    return sorted(rows, key=lambda o: o.get('pushed_at') or '', reverse=True)


def load_state():
    st = _read_json(STATE_PATH, {})
    st.setdefault('verified', {})
    st.setdefault('notes', [])
    return st


def save_state(st):
    tmp = STATE_PATH + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


# ---------- git: what is the server running? ----------

def _git(*args):
    try:
        r = subprocess.run(['git', *args], cwd=BASE_DIR, capture_output=True,
                           text=True, timeout=4)
        return r.returncode, r.stdout.strip()
    except Exception:  # noqa: BLE001
        return None, ''


def running_head():
    with _lock:
        if time.time() - _git_cache['at'] > GIT_TTL:
            rc, out = _git('rev-parse', 'HEAD')
            head = out if rc == 0 and out else None
            if head != _git_cache['head']:
                _git_cache['anc'] = {}
            _git_cache.update(at=time.time(), head=head)
        return _git_cache['head']


def is_deployed(commit):
    """True / False, or None when the server can't tell (no git, unknown
    commit)."""
    head = running_head()
    if not head or not commit:
        return None
    with _lock:
        if commit in _git_cache['anc']:
            return _git_cache['anc'][commit]
    rc, _ = _git('merge-base', '--is-ancestor', commit, head)
    val = True if rc == 0 else (False if rc == 1 else None)
    with _lock:
        _git_cache['anc'][commit] = val
    return val


def order_rows():
    st = load_state()
    rows = []
    for o in load_orders():
        c = o.get('commit') or ''
        v = st['verified'].get(c)
        dep = is_deployed(c)
        if v:
            stage = 'verified'
        elif dep:
            stage = 'deployed'
        elif dep is False:
            stage = 'pushed'
        else:
            stage = 'unknown'
        rows.append(dict(o, stage=stage, verified=v))
    return rows


def staff_status(rows):
    """One short line per staff member, derived from the orders."""
    to_deploy = [r for r in rows if r['stage'] == 'pushed']
    to_verify = [r for r in rows if r['stage'] == 'deployed']
    last = rows[0] if rows else None
    out = {}
    out['builder'] = ({'state': 'working', 'line': 'Last push: ' + last['title'],
                       'since': last.get('pushed_at')}
                      if last else {'state': 'idle', 'line': 'No orders yet'})
    out['xe'] = ({'state': 'busy', 'line': f"{len(to_deploy)} order"
                  f"{'s' if len(to_deploy) != 1 else ''} to deploy"}
                 if to_deploy else {'state': 'idle', 'line': 'All orders deployed'})
    out['checker'] = ({'state': 'busy', 'line': f"{len(to_verify)} deploy"
                       f"{'s' if len(to_verify) != 1 else ''} to verify"}
                      if to_verify else {'state': 'idle', 'line': 'Nothing to verify'})
    waiting = len(to_deploy)
    out['ceo'] = ({'state': 'waiting', 'line': f"Waiting on {waiting} deploy"
                   f"{'s' if waiting != 1 else ''}"}
                  if waiting else {'state': 'idle', 'line': 'Nothing waiting'})
    if any(r['stage'] == 'unknown' for r in rows) and not to_deploy:
        out['xe'] = {'state': 'unknown',
                     'line': "Can't read the server's git checkout"}
    return out


# ---------- auth (portal password) ----------

def _authed():
    return (not PORTAL_PASSWORD) or session.get('portal_authed') is True


def _gate():
    if not _authed():
        return redirect(url_for('ai_office.login', next=request.path))
    return None


@bp.route('/login', methods=['GET', 'POST'])
def login():
    nxt = request.values.get('next') or url_for('ai_office.board')
    if not nxt.startswith('/ai-office/'):
        nxt = url_for('ai_office.board')
    if _authed():
        return redirect(nxt)
    error = False
    if request.method == 'POST':
        if hmac.compare_digest(request.form.get('password') or '',
                               PORTAL_PASSWORD):
            session['portal_authed'] = True
            return redirect(nxt)
        error = True
    return render_template('ai_office/login.html', next=nxt, error=error)


# ---------- pages ----------

def _common():
    rows = order_rows()
    head = running_head()
    counts = {k: sum(1 for r in rows if r['stage'] == k)
              for k in ('pushed', 'deployed', 'verified', 'unknown')}
    return {'rows': rows, 'staff': load_roster(), 'status': staff_status(rows),
            'head': head, 'counts': counts,
            'notes': list(reversed(load_state()['notes']))[:20]}


@bp.route('/')
def board():
    gate = _gate()
    if gate:
        return gate
    return render_template('ai_office/board.html', view='board', **_common())


@bp.route('/office')
def office():
    gate = _gate()
    if gate:
        return gate
    return render_template('ai_office/office.html', view='office', **_common())


@bp.route('/verify/<commit>', methods=['POST'])
def verify(commit):
    gate = _gate()
    if gate:
        return gate
    if not any(o.get('commit') == commit for o in load_orders()):
        abort(404)
    who = (request.form.get('by') or 'CEO').strip()[:40] or 'CEO'
    note = (request.form.get('note') or '').strip()[:300]
    st = load_state()
    if request.form.get('undo') == '1':
        st['verified'].pop(commit, None)
    else:
        st['verified'][commit] = {'by': who, 'at': datetime.now().isoformat(timespec='seconds'),
                                  'note': note}
    save_state(st)
    return redirect(request.form.get('back') or url_for('ai_office.board'))


@bp.route('/note', methods=['POST'])
def add_note():
    gate = _gate()
    if gate:
        return gate
    text = (request.form.get('text') or '').strip()[:500]
    if text:
        st = load_state()
        st['notes'].append({'by': (request.form.get('by') or 'CEO').strip()[:40] or 'CEO',
                            'text': text, 'at': datetime.now().isoformat(timespec='seconds')})
        st['notes'] = st['notes'][-200:]
        save_state(st)
    return redirect(request.form.get('back') or url_for('ai_office.board'))


@bp.route('/api/status')
def api_status():
    """Public, minimal: the commit this server is running. Used by the
    scheduled Checker to confirm a deploy without the portal password."""
    head = running_head()
    return jsonify({'head': head, 'head_short': head[:7] if head else None})


@bp.app_template_filter('ago')
def _ago(iso):
    try:
        dt = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return ''
    # Order times carry their offset (-07:00, Arizona); server-made
    # timestamps are naive server-local. Compare like with like.
    now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
    s = int((now - dt).total_seconds())
    if s < 0:
        return dt.strftime('%b %d %H:%M')
    if s < 60:
        return 'just now'
    if s < 3600:
        return f'{s // 60}m ago'
    if s < 86400:
        return f'{s // 3600}h ago'
    return dt.strftime('%b %d')
