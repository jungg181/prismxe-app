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
    st.setdefault('deploy_requests', {})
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
        req = st['deploy_requests'].get(c) if stage == 'pushed' else None
        rows.append(dict(o, stage=stage, verified=v, deploy_request=req))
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
    nreq = sum(1 for r in to_deploy if r.get('deploy_request'))
    out['xe'] = ({'state': 'busy', 'line': f"{len(to_deploy)} order"
                  f"{'s' if len(to_deploy) != 1 else ''} to deploy"
                  + (f" · {nreq} requested by the CEO" if nreq else '')}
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
    dirs = directives()
    status = staff_status(rows)
    if dirs:
        open_b = [d for d in dirs if d['assignee'] == 'builder' and d['status'] in ('new', 'in-progress')]
        open_x = [d for d in dirs if d['assignee'] == 'xe' and d['status'] in ('new', 'in-progress')]
        need = [d for d in dirs if d['status'] == 'needs-ceo']
        if open_b:
            status['builder'] = {'state': 'working', 'line': f"{len(open_b)} directive{'s' if len(open_b) != 1 else ''} from the CEO"}
        if open_x and status['xe']['state'] == 'idle':
            status['xe'] = {'state': 'busy', 'line': f"{len(open_x)} directive{'s' if len(open_x) != 1 else ''} from the CEO"}
        if need:
            status['ceo'] = {'state': 'waiting', 'line': f"{len(need)} question{'s' if len(need) != 1 else ''} waiting for you"}
    waiting = sorted([r for r in rows if r['stage'] == 'pushed'], key=lambda r: r.get('pushed_at') or '')
    for i, r in enumerate(waiting):
        r['deploy_text'] = _deploy_text(r, waiting[:i])
        r['covers_older'] = i
    return {'rows': rows, 'waiting': waiting, 'staff': load_roster(), 'status': status,
            'head': head, 'counts': counts, 'dirs': dirs,
            'connected': bool(get_token()),
            'notes': list(reversed(load_state()['notes']))[:20]}


@bp.route('/')
def board():
    gate = _gate()
    if gate:
        return gate
    return render_template('ai_office/board.html', view='board', **_common())


def office_payload(ctx):
    """What the 3D office shows: each staff member, their state line and
    the items on their desk (orders they hold + CEO directives)."""
    rows, dirs = ctx['rows'], ctx.get('dirs') or []
    held = {'xe': [r for r in rows if r['stage'] == 'pushed'],
            'checker': [r for r in rows if r['stage'] == 'deployed']}
    staff = []
    for p in ctx['staff']:
        st = ctx['status'].get(p['id'], {})
        items = []
        for d in dirs:
            if d['status'] not in ('new', 'in-progress', 'needs-ceo'):
                continue
            mine = (p['id'] == 'ceo' and d['status'] == 'needs-ceo') or \
                   (p['id'] == d['assignee'] and d['status'] != 'needs-ceo')
            if mine:
                items.append({'kind': 'directive', 'title': d['title'],
                              'sub': {'new': 'Sent', 'in-progress': 'In progress',
                                      'needs-ceo': 'Needs your answer'}[d['status']],
                              'url': url_for('ai_office.directive', number=d['number'])})
        for o in held.get(p['id'], []):
            items.append({'kind': 'order', 'title': o['title'], 'commit': o['commit'],
                          'stage': o['stage'], 'requested': bool(o.get('deploy_request')),
                          'sub': ('Deploy requested · ' if o.get('deploy_request') else ('To deploy · ' if o['stage'] == 'pushed' else 'To verify · ')) + o['commit'],
                          'url': url_for('ai_office.board') + '#deploy'})
        staff.append({'id': p['id'], 'name': p['name'], 'title': p['title'],
                      'kind': p.get('kind', 'ai'), 'color': p.get('color', '#0fa37f'),
                      'desc': p.get('desc', ''), 'state': st.get('state', 'idle'),
                      'line': st.get('line', ''), 'items': items})
    return {'staff': staff, 'counts': ctx['counts'],
            'head': (ctx['head'] or '')[:7] or None}


@bp.route('/office')
def office():
    gate = _gate()
    if gate:
        return gate
    ctx = _common()
    return render_template('ai_office/office3d.html', view='office',
                           payload=office_payload(ctx), **ctx)


@bp.route('/office/simple')
def office_simple():
    gate = _gate()
    if gate:
        return gate
    return render_template('ai_office/office.html', view='office', **_common())


@bp.route('/api/office')
def api_office():
    if not _authed():
        return jsonify({'error': 'Password required.'}), 401
    return jsonify(office_payload(_common()))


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


# ---------- deploy queue: the CEO approves deploys one by one ----------
# A request is recorded here and handed to XE (who does the deploy over
# SSH): as a GitHub "to-xe" directive when GitHub is connected — the
# Builder forwards it to info@ by email — and as ready-to-paste text for
# XE's chat. Deploying a commit also deploys every older waiting commit
# (git merge --ff-only <commit>), so the queue lists oldest first.

def _deploy_text(o, older):
    lines = [f"XE, please deploy {o['commit']} now ({o['title']}).",
             'Steps: back up the data files, then on the server: git fetch origin && '
             f"git merge --ff-only {o['commit']}, restart the app, check the live pages."]
    if older:
        lines.append('This also brings the older waiting orders: ' + ', '.join(f"{x['commit']} {x['title']}" for x in older) + '.')
    steps = [f"{x['commit']}: {x['data_steps']}" for x in older + [o] if x.get('data_steps')]
    if steps:
        lines.append('Data steps: ' + ' | '.join(steps))
    lines.append('Reply with the result when done.')
    return '\n'.join(lines)


def request_deploy(commit, who='CEO'):
    rows = [r for r in order_rows() if r['stage'] == 'pushed']
    rows.sort(key=lambda r: r.get('pushed_at') or '')
    idx = next((i for i, r in enumerate(rows) if r['commit'] == commit), None)
    if idx is None:
        return None, 'That order is not waiting for a deploy.'
    o, older = rows[idx], rows[:idx]
    text = _deploy_text(o, older)
    issue = None
    if get_token():
        st_, i = gh('POST', f'/repos/{REPO}/issues', {
            'title': f"Deploy {o['commit']} — {o['title']}"[:120],
            'body': text + '\n\n---\nFrom: **CEO** via AI Office (deploy queue) · Assigned to: **XE**',
            'labels': [LABEL_ROOT, ASSIGNEES['xe'], 'status:new']})
        if st_ == 201:
            issue = i.get('number')
            _dir_cache['at'] = 0
    st = load_state()
    at = datetime.now().isoformat(timespec='seconds')
    for r in older + [o]:
        st['deploy_requests'].setdefault(r['commit'], {'by': who, 'at': at, 'issue': issue, 'via': o['commit']})
    save_state(st)
    return {'commit': o['commit'], 'issue': issue, 'text': text,
            'covers': [r['commit'] for r in older + [o]]}, None


@bp.route('/deploy/<commit>', methods=['POST'])
def deploy(commit):
    gate = _gate()
    if gate:
        return (jsonify({'ok': False, 'error': 'Password required.'}), 401) if request.is_json else gate
    res, err = request_deploy(commit)
    if request.is_json or request.headers.get('X-Requested-With') == 'fetch':
        return (jsonify({'ok': True, **res}) if res else (jsonify({'ok': False, 'error': err}), 400))
    return redirect(url_for('ai_office.board') + '#deploy')


@bp.route('/deploy/<commit>/cancel', methods=['POST'])
def deploy_cancel(commit):
    gate = _gate()
    if gate:
        return gate
    st = load_state()
    via = (st['deploy_requests'].get(commit) or {}).get('via', commit)
    st['deploy_requests'] = {c: r for c, r in st['deploy_requests'].items() if r.get('via') != via}
    save_state(st)
    return redirect(url_for('ai_office.board') + '#deploy')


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


# ================= CEO DIRECTIVES (GitHub Issues as the channel) =========
# The CEO writes a directive on the board; the server opens a GitHub issue
# in the app repo (labels: ceo-directive, to-builder|to-xe, status:*). The
# Builder's scheduled run reads those issues, works, and answers in the
# issue comments, which the board shows as a thread. The GitHub token
# (fine-grained, this repo, Issues read/write) is typed by the CEO into
# /ai-office/settings and kept ONLY in secret_ai_office.json on the server
# (not in git, not in the Drive backups, never shown again).

import urllib.request
import urllib.error

SECRET_PATH = os.path.join(BASE_DIR, 'secret_ai_office.json')
REPO = os.environ.get('AI_OFFICE_REPO', 'jungg181/prismxe-app')
LABEL_ROOT = 'ceo-directive'
ASSIGNEES = {'builder': 'to-builder', 'xe': 'to-xe'}
STATUSES = ['status:new', 'status:needs-ceo', 'status:in-progress', 'status:done']
LABEL_COLORS = {'ceo-directive': 'f59e0b', 'to-builder': '0fa37f', 'to-xe': '2563eb',
                'status:new': 'e5e7eb', 'status:needs-ceo': 'fca5a5',
                'status:in-progress': 'fde68a', 'status:done': 'a7f3d0'}
_dir_cache = {'at': 0.0, 'rows': None}
DIR_TTL = 20


def get_token():
    return (_read_json(SECRET_PATH, {}).get('github_token') or '').strip()


def _save_token(tok):
    tmp = SECRET_PATH + '.tmp'
    with open(tmp, 'w') as f:
        json.dump({'github_token': tok, 'saved_at': datetime.now().isoformat(timespec='seconds')}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SECRET_PATH)


def gh(method, path, body=None, token=None):
    """Tiny GitHub REST client. Returns (status, json-or-None)."""
    tok = token or get_token()
    if not tok:
        return 0, None
    req = urllib.request.Request(
        'https://api.github.com' + path, method=method,
        data=json.dumps(body).encode('utf-8') if body is not None else None,
        headers={'Authorization': 'Bearer ' + tok,
                 'Accept': 'application/vnd.github+json',
                 'X-GitHub-Api-Version': '2022-11-28',
                 'User-Agent': 'prismxe-ai-office',
                 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            raw = r.read().decode('utf-8')
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode('utf-8') or 'null')
        except Exception:  # noqa: BLE001
            return e.code, None
    except Exception:  # noqa: BLE001
        return -1, None


def _ensure_labels(token=None):
    for name, color in LABEL_COLORS.items():
        gh('POST', f'/repos/{REPO}/labels', {'name': name, 'color': color}, token=token)


def _issue_to_row(i):
    names = [l.get('name') for l in (i.get('labels') or [])]
    assignee = next((k for k, v in ASSIGNEES.items() if v in names), 'builder')
    if i.get('state') == 'closed':
        status = 'done'
    else:
        status = next((n.split(':', 1)[1] for n in names if n in STATUSES), 'new')
    body = i.get('body') or ''
    text = body.split('\n---', 1)[0].strip()
    return {'number': i.get('number'), 'title': i.get('title') or '',
            'text': text, 'assignee': assignee, 'status': status,
            'created_at': (i.get('created_at') or '').replace('Z', '+00:00'),
            'updated_at': (i.get('updated_at') or '').replace('Z', '+00:00'),
            'comments': i.get('comments') or 0, 'url': i.get('html_url')}


def directives(force=False):
    """Recent directives, newest first. None when GitHub isn't connected
    or can't be reached."""
    if not get_token():
        return None
    with _lock:
        if not force and _dir_cache['rows'] is not None and time.time() - _dir_cache['at'] < DIR_TTL:
            return _dir_cache['rows']
    st, data = gh('GET', f'/repos/{REPO}/issues?labels={LABEL_ROOT}&state=all&per_page=40&sort=created&direction=desc')
    rows = [_issue_to_row(i) for i in data] if st == 200 and isinstance(data, list) else None
    with _lock:
        _dir_cache.update(at=time.time(), rows=rows)
    return rows


def _set_status(number, status):
    st, i = gh('GET', f'/repos/{REPO}/issues/{number}')
    if st != 200:
        return False
    names = [l.get('name') for l in (i.get('labels') or []) if l.get('name') not in STATUSES]
    names.append('status:' + status)
    st, _ = gh('PUT', f'/repos/{REPO}/issues/{number}/labels', {'labels': names})
    return st == 200


@bp.route('/directive', methods=['POST'])
def new_directive():
    gate = _gate()
    if gate:
        return gate
    text = (request.form.get('text') or '').strip()[:4000]
    who = request.form.get('assignee') if request.form.get('assignee') in ASSIGNEES else 'builder'
    if not text:
        return redirect(url_for('ai_office.board'))
    title = (request.form.get('title') or '').strip()[:90] or (text.splitlines()[0][:80])
    body = (text + '\n\n---\nFrom: **CEO** via AI Office · Assigned to: **'
            + ('Builder' if who == 'builder' else 'XE') + '**\n'
            + 'Agents: reply in comments starting with your name (e.g. "**Builder**: ..."). '
            'Follow AGENTS.md. Ask before anything ambiguous or destructive.')
    st, i = gh('POST', f'/repos/{REPO}/issues',
               {'title': title, 'body': body,
                'labels': [LABEL_ROOT, ASSIGNEES[who], 'status:new']})
    if st != 201:
        return render_template('ai_office/error.html', view='board', head=running_head(),
                               msg=f'GitHub did not accept the directive (HTTP {st}). '
                                   'Check the token on the Settings tab.'), 502
    _dir_cache['at'] = 0
    return redirect(url_for('ai_office.directive', number=i['number']))


@bp.route('/d/<int:number>')
def directive(number):
    gate = _gate()
    if gate:
        return gate
    st, i = gh('GET', f'/repos/{REPO}/issues/{number}')
    if st != 200 or not i or LABEL_ROOT not in [l.get('name') for l in i.get('labels') or []]:
        abort(404)
    st, comments = gh('GET', f'/repos/{REPO}/issues/{number}/comments?per_page=100')
    thread = []
    for c in (comments if st == 200 and isinstance(comments, list) else []):
        body = (c.get('body') or '').strip()
        who = 'Builder' if body.startswith('**Builder**') else (
            'XE' if body.startswith('**XE**') else (
                'Checker' if body.startswith('**Checker**') else (
                    'CEO' if body.startswith('**CEO**') else (c.get('user') or {}).get('login', '?'))))
        text = body.split(':', 1)[1].strip() if body.startswith('**') and ':' in body[:40] else body
        thread.append({'who': who, 'text': text,
                       'at': (c.get('created_at') or '').replace('Z', '+00:00')})
    return render_template('ai_office/directive.html', view='board', head=running_head(),
                           d=_issue_to_row(i), thread=thread)


@bp.route('/d/<int:number>/reply', methods=['POST'])
def directive_reply(number):
    gate = _gate()
    if gate:
        return gate
    text = (request.form.get('text') or '').strip()[:4000]
    if text:
        gh('POST', f'/repos/{REPO}/issues/{number}/comments',
           {'body': '**CEO** (via AI Office): ' + text})
        # An answer hands the directive back to the agent.
        cur = next((r for r in (directives(force=True) or []) if r['number'] == number), None)
        if cur and cur['status'] == 'needs-ceo':
            _set_status(number, 'new')
        _dir_cache['at'] = 0
    return redirect(url_for('ai_office.directive', number=number))


@bp.route('/d/<int:number>/close', methods=['POST'])
def directive_close(number):
    gate = _gate()
    if gate:
        return gate
    reopen = request.form.get('reopen') == '1'
    _set_status(number, 'new' if reopen else 'done')
    gh('PATCH', f'/repos/{REPO}/issues/{number}', {'state': 'open' if reopen else 'closed'})
    _dir_cache['at'] = 0
    return redirect(url_for('ai_office.directive', number=number))


@bp.route('/settings', methods=['GET', 'POST'])
def settings():
    gate = _gate()
    if gate:
        return gate
    msg, ok = None, None
    if request.method == 'POST':
        if request.form.get('disconnect') == '1':
            try:
                os.remove(SECRET_PATH)
            except FileNotFoundError:
                pass
            msg, ok = 'GitHub disconnected.', True
        else:
            tok = (request.form.get('token') or '').strip()
            st, repo = gh('GET', f'/repos/{REPO}', token=tok) if tok else (0, None)
            if st != 200:
                msg, ok = (f'That token could not open {REPO} (HTTP {st}). '
                           'Check it is for this repository with Issues: Read and write.'), False
            else:
                # Probe write access the safe way: creating labels needs Issues write.
                _ensure_labels(token=tok)
                lst, _l = gh('GET', f'/repos/{REPO}/labels/{LABEL_ROOT}', token=tok)
                if lst != 200:
                    msg, ok = ('The token can read the repository but cannot create labels. '
                               'Give it Issues: Read and write.'), False
                else:
                    _save_token(tok)
                    _dir_cache['at'] = 0
                    msg, ok = 'Connected. Directives now go to GitHub issues.', True
    return render_template('ai_office/settings.html', view='settings', head=running_head(),
                           connected=bool(get_token()), repo=REPO, msg=msg, ok=ok)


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
