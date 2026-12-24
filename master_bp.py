"""Master admin console (/master/): one place to manage every app's
password, the master admins, and each app's users.

Sign-in: a master admin's name + password, or the master password
(MASTER_PASSWORD env, else the portal password; can be changed here).
Changing a password here writes a hashed override to data_master.json
and takes effect immediately — modules check the override first
(see master_auth.py). "Reset to default" removes the override.

Removing a worker never deletes their work records: workers are
deactivated (status/active flag). Only Bible accounts and AI Office
roster entries can be deleted outright (no work records attached).
"""
import json
import os
import secrets
import uuid
from datetime import date, datetime
from functools import wraps

from flask import (Blueprint, abort, flash, redirect, render_template,
                   request, session, url_for)

import master_auth

bp = Blueprint('master', __name__, url_prefix='/master',
               template_folder='templates')
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# key, name, url, auth description, password key (None = no password),
# users kind (None = no user list)
APPS = [
    ('master', 'Master Console', '/master/',
     'Master password or a master admin account', 'master', None),
    ('portal', 'Portal (home page)', '/',
     'Portal password (also COA chat admin + AI Office)', 'portal', None),
    ('payroll', 'Payroll', '/payroll/',
     'ID + password login. Admin (password set here) sees every '
     'company; payroll users below see only their companies',
     'payroll', 'payroll'),
    ('coa', 'COA Dashboard + Chat', '/coa/',
     'Admin = portal password; workers use device token', 'portal', 'coa'),
    ('cm', 'Construction Manager / Staffing', '/staffing/',
     'No admin password — workers below', None, 'cm'),
    ('patrol', 'Hanseong Patrol', '/Hanseong/patrol/',
     'Admin login + page password for Timecard/Settings',
     'patrol_admin', 'patrol_hanseong'),
    ('patrol_page', 'Patrol Page Password', '/Hanseong/patrol/',
     'Unlocks Patrol Timecard / Email Hours / Schedule / Settings',
     'patrol_page', None),
    ('patrol_coa', 'Patrol-COA (merged into EyePatrol)', '/patrol-coa/',
     'Same admin + page passwords as Hanseong Patrol',
     'patrol_admin', 'patrol_coa'),
    ('eyepatrol', 'EyePatrol', '/eyepatrol/',
     'Admin login (same password as Patrol)', 'patrol_admin', 'eyepatrol'),
    ('gauge', 'Gauge Check', '/Hanseong/gauge/',
     'Admin password for calibration', 'gauge_admin', None),
    ('ai_office', 'AI Office', '/ai-office/',
     'Portal password; roster below', 'portal', 'ai_roster'),
    ('bible', 'Bible', '/bible/',
     'Each user has own email + password', None, 'bible'),
    ('checklist', 'Check List (Android backend)', '/checklist/',
     'No web login — MNT code is in the Android app', None, None),
    ('burner', 'Burner Guide', '/burner/',
     'No login, no users', None, None),
]
PASSWORD_KEYS = {a[4] for a in APPS if a[4]}
PERM_LABELS = [('portal', 'Portal'), ('payroll', 'Payroll'),
               ('coa', 'COA'), ('cm', 'CM/Staffing'),
               ('patrol', 'Patrol'), ('patrol_coa', 'Patrol-COA'),
               ('eyepatrol', 'EyePatrol'), ('gauge', 'Gauge'),
               ('ai_office', 'AI Office'), ('bible', 'Bible'),
               ('checklist', 'Checklist'), ('burner', 'Burner')]
# password key -> app key that grants managing it
PW_APP = {'master': 'master', 'portal': 'portal', 'payroll': 'payroll',
          'patrol_admin': 'patrol', 'patrol_page': 'patrol',
          'gauge_admin': 'gauge'}
# users kind -> app key
KIND_APP = {'payroll': 'payroll', 'coa': 'coa', 'cm': 'cm',
            'patrol_hanseong': 'patrol', 'patrol_coa': 'patrol_coa',
            'eyepatrol': 'eyepatrol', 'bible': 'bible',
            'ai_roster': 'ai_office'}


def _role():
    return session.get('master_role') or 'master'


def _perms():
    return session.get('master_perms') or []


def _can_view(app_key):
    return _role() == 'master' or app_key in _perms()


def _can_manage(app_key):
    return _role() == 'master' or (
        _role() == 'admin' and app_key in _perms())


def _require_manage(app_key):
    if not _can_manage(app_key):
        abort(403)


def _authed():
    return session.get('master_authed') is True


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **k):
        if master_auth.master_gate_active() and not _authed():
            return redirect(url_for('master.login', next=request.path))
        return fn(*a, **k)
    return wrapper


@bp.route('/login', methods=['GET', 'POST'])
def login():
    if _authed():
        # Say who this browser is signed in as instead of silently
        # bouncing in — a stale Master session otherwise looks like
        # a pending signup was let through.
        return render_template(
            'master/login.html', error='',
            already=session.get('master_who') or 'Master')
    if not master_auth.master_gate_active():
        return redirect(url_for('master.dashboard'))
    error = ''
    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()
        pw = request.form.get('password') or ''
        acct = master_auth.verify_admin(name, pw) if name else None
        if name:
            ok, who = bool(acct), name
        else:
            ok, who = master_auth.check_master(pw), 'Master'
        if ok:
            session['master_authed'] = True
            session['master_who'] = who
            session['master_role'] = acct.get('role', 'admin') if acct else 'master'
            session['master_perms'] = acct.get('perms', []) if acct else []
            session['master_billing'] = bool(
                acct.get('can_billing')) if acct else True
            return redirect(url_for('master.dashboard'))
        if name and master_auth.payroll_user_state(name) == 'pending':
            error = ('Your Accounting account is waiting for admin '
                     'confirmation. You cannot sign in yet.')
        else:
            error = 'Wrong name or password.'
    return render_template('master/login.html', error=error)


@bp.route('/signup', methods=['GET', 'POST'])
def signup():
    """Public Accounting signup: person picks own ID + password.
    Account stays pending (cannot sign in) until Master confirms
    in the console and chooses which companies they can see."""
    error = ''
    done = False
    if request.method == 'POST':
        pw = request.form.get('password') or ''
        if pw != (request.form.get('password2') or ''):
            error = 'Passwords do not match.'
        else:
            _, error = master_auth.signup_accounting(
                request.form.get('username'),
                request.form.get('name'), pw)
            error = error or ''
            done = not error
            if done:
                # No session may ride along with a fresh signup: if
                # this browser was signed in as Master/Admin, that
                # session made Payroll open right after signup and
                # looked like the pending account got in. Sign out.
                for k in ('master_authed', 'master_who', 'master_role',
                          'master_perms', 'master_billing',
                          'payroll_authed', 'payroll_user',
                          'payroll_companies', 'master_no_billing'):
                    session.pop(k, None)
    return render_template('master/signup.html', error=error, done=done)


@bp.route('/logout')
def logout():
    for k in ('master_authed', 'master_who', 'master_role',
              'master_perms', 'master_billing'):
        session.pop(k, None)
    return redirect(url_for('master.login'))


@bp.route('/')
@login_required
def dashboard():
    apps = []
    for key, name, url, auth, pw_key, users in APPS:
        if key != 'master' and not _can_view(key):
            continue
        if key == 'master' and _role() != 'master':
            continue
        apps.append({'key': key, 'name': name, 'url': url, 'auth': auth,
                     'pw_key': pw_key,
                     'pw_set': master_auth.is_set(pw_key) if pw_key else False,
                     'users': users,
                     'user_count': _user_count(users) if users else None})
    admins = master_auth.list_admins()
    for a in admins:
        a.setdefault('role', 'admin')
        a.setdefault('perms', [])
        a.setdefault('can_billing', False)
    payroll_companies = []
    try:
        import payroll_bp
        payroll_companies = sorted(
            payroll_bp.DB.get('companies', []),
            key=lambda c: (c.get('name') or '').lower())
    except Exception:  # noqa: BLE001
        pass
    return render_template('master/dashboard.html', apps=apps,
                           admins=admins, role=_role(),
                           payroll_users=[u for u in master_auth.list_payroll_users()
                                          if u.get('status') != 'pending'],
                           pending_users=master_auth.list_pending_users(),
                           payroll_companies=payroll_companies,
                           can_payroll=_can_view('payroll'),
                           can_manage_payroll=_can_manage('payroll'),
                           can_manage=_role() in ('master', 'admin'),
                           perm_apps=PERM_LABELS,
                           who=session.get('master_who', 'Master'))


@bp.route('/password/<key>', methods=['POST'])
@login_required
def set_password(key):
    if key not in PASSWORD_KEYS:
        abort(404)
    _require_manage(PW_APP.get(key, key))
    pw = request.form.get('password') or ''
    if len(pw) < 4:
        flash('Password must be at least 4 characters.')
    else:
        master_auth.set_password(key, pw)
        flash('Password updated. It works right away.')
    return redirect(url_for('master.dashboard'))


@bp.route('/password/<key>/reset', methods=['POST'])
@login_required
def reset_password(key):
    if key not in PASSWORD_KEYS:
        abort(404)
    _require_manage(PW_APP.get(key, key))
    master_auth.clear_password(key)
    flash('Password reset to the previous (env/default) one.')
    return redirect(url_for('master.dashboard'))


# ---- master admins ---------------------------------------------------

@bp.route('/admins/add', methods=['POST'])
@login_required
def admin_add():
    _require_manage('master')
    _, err = master_auth.add_admin(
        request.form.get('name'), request.form.get('password'),
        role=request.form.get('role') or 'admin',
        perms=request.form.getlist('perms'),
        can_billing=bool(request.form.get('can_billing')))
    flash(err or 'Admin added.')
    return redirect(url_for('master.dashboard'))


@bp.route('/admins/<aid>/delete', methods=['POST'])
@login_required
def admin_delete(aid):
    _require_manage('master')
    master_auth.remove_admin(aid)
    flash('Admin removed.')
    return redirect(url_for('master.dashboard'))


@bp.route('/admins/<aid>/reset', methods=['POST'])
@login_required
def admin_reset(aid):
    _require_manage('master')
    ok = master_auth.reset_admin_password(
        aid, request.form.get('password') or '')
    flash('Admin password reset.' if ok
          else 'Password must be at least 4 characters.')
    return redirect(url_for('master.dashboard'))


@bp.route('/admins/<aid>/toggle', methods=['POST'])
@login_required
def admin_toggle(aid):
    _require_manage('master')
    master_auth.toggle_admin(aid)
    return redirect(url_for('master.dashboard'))


@bp.route('/admins/<aid>/perms', methods=['POST'])
@login_required
def admin_perms(aid):
    _require_manage('master')
    master_auth.set_admin_perms(
        aid, request.form.get('role') or 'admin',
        request.form.getlist('perms'),
        bool(request.form.get('can_billing')))
    flash('Permissions saved. They apply at next sign-in.')
    return redirect(url_for('master.dashboard'))


# ---- payroll users (company-scoped) -----------------------------------

@bp.route('/payroll-users/add', methods=['POST'])
@login_required
def payroll_user_add():
    _require_manage('payroll')
    _, err = master_auth.add_payroll_user(
        request.form.get('username'), request.form.get('password'),
        request.form.getlist('companies'),
        name=request.form.get('name'),
        can_billing=bool(request.form.get('can_billing')))
    flash(err or 'Accounting account added.')
    return redirect(url_for('master.dashboard'))


@bp.route('/payroll-users/<uid>/companies', methods=['POST'])
@login_required
def payroll_user_companies(uid):
    _require_manage('payroll')
    master_auth.set_payroll_user_companies(
        uid, request.form.getlist('companies'),
        can_billing=bool(request.form.get('can_billing')))
    flash('Payroll user companies saved. They apply at next sign-in.')
    return redirect(url_for('master.dashboard'))


@bp.route('/payroll-users/<uid>/reset', methods=['POST'])
@login_required
def payroll_user_reset(uid):
    _require_manage('payroll')
    ok = master_auth.reset_payroll_user_password(
        uid, request.form.get('password') or '')
    flash('Payroll user password reset.' if ok
          else 'Password must be at least 4 characters.')
    return redirect(url_for('master.dashboard'))


@bp.route('/payroll-users/<uid>/delete', methods=['POST'])
@login_required
def payroll_user_delete(uid):
    _require_manage('payroll')
    master_auth.remove_payroll_user(uid)
    flash('Payroll user removed.')
    return redirect(url_for('master.dashboard'))


@bp.route('/payroll-users/<uid>/approve', methods=['POST'])
@login_required
def payroll_user_approve(uid):
    _require_manage('payroll')
    u = master_auth.approve_payroll_user(
        uid, request.form.getlist('companies'),
        can_billing=bool(request.form.get('can_billing')))
    flash('Confirmed — %s can now sign in to Payroll.' % u['username']
          if u else 'That signup is no longer pending.')
    return redirect(url_for('master.dashboard'))


@bp.route('/payroll-users/<uid>/reject', methods=['POST'])
@login_required
def payroll_user_reject(uid):
    _require_manage('payroll')
    master_auth.remove_payroll_user(uid)
    flash('Signup rejected and removed.')
    return redirect(url_for('master.dashboard'))


# ---- users -----------------------------------------------------------
# Each kind returns rows: {id, name, detail, active} and supports
# add(name, email, extra), set_active(id, bool), delete(id) or None,
# reset_password(id, pw) or None.

def _now():
    return datetime.now().isoformat(timespec='seconds')


def _worker_rows(workers, detail_fn, active_fn):
    return [{'id': w.get('id'), 'name': w.get('name') or '',
             'detail': detail_fn(w), 'active': active_fn(w)}
            for w in sorted(workers,
                            key=lambda x: (x.get('name') or '').lower())]


def _kind_cm():
    import cm_bp
    db, save = cm_bp.DB, cm_bp.save_db

    def add(name, email, extra):
        db['workers'].append({
            'id': uuid.uuid4().hex[:8], 'name': name, 'email': email,
            'phone': '', 'trade': extra or 'Other',
            'employment_type': 'Contract', 'hourly_rate': 0.0,
            'site_id': None, 'status': 'active',
            'emergency_contact': '', 'photo_url': None,
            'created_at': _now()})
        save()

    def set_active(wid, active):
        w = next((x for x in db['workers'] if x.get('id') == wid), None)
        if w:
            w['status'] = 'active' if active else 'inactive'
            save()
    return {'title': 'Construction Manager workers', 'extra_label': 'Trade',
            'rows': lambda: _worker_rows(
                db['workers'],
                lambda w: ' · '.join(x for x in [w.get('email'),
                                                 w.get('trade')] if x),
                lambda w: w.get('status', 'active') == 'active'),
            'add': add, 'set_active': set_active, 'delete': None,
            'reset': None}


def _kind_coa():
    import coa_bp
    db, save = coa_bp.DB, coa_bp.save_db

    def add(name, email, extra):
        db['workers'].append({
            'id': uuid.uuid4().hex[:8], 'name': name, 'email': email,
            'phone': '', 'position': extra, 'site_id': '',
            'status': 'active', 'created_at': _now()})
        save()

    def set_active(wid, active):
        w = next((x for x in db['workers'] if x.get('id') == wid), None)
        if w:
            w['status'] = 'active' if active else 'inactive'
            save()
    return {'title': 'COA workers', 'extra_label': 'Position',
            'rows': lambda: _worker_rows(
                db['workers'],
                lambda w: ' · '.join(x for x in [w.get('email'),
                                                 w.get('position')] if x),
                lambda w: w.get('status', 'active') == 'active'),
            'add': add, 'set_active': set_active, 'delete': None,
            'reset': None}


def _kind_patrol(company_id):
    import patrol_bp
    inst = next(i for i in patrol_bp.PATROL_INSTANCES
                if i['company_id'] == company_id)
    db, save = inst['DB'], inst['save_db']

    def add(name, email, extra):
        db['workers'].append({'id': uuid.uuid4().hex[:8], 'name': name,
                              'email': email, 'shift_id': '',
                              'role': extra, 'active': True})
        save()

    def set_active(wid, active):
        w = next((x for x in db['workers'] if x.get('id') == wid), None)
        if w:
            w['active'] = bool(active)
            save()
    label = 'Hanseong Patrol' if company_id == 'hanseong' else 'Patrol-COA'
    return {'title': label + ' workers', 'extra_label': 'Role',
            'rows': lambda: _worker_rows(
                db['workers'],
                lambda w: ' · '.join(x for x in [w.get('email'),
                                                 w.get('role')] if x),
                lambda w: w.get('active', True) is not False),
            'add': add, 'set_active': set_active, 'delete': None,
            'reset': None}


def _kind_eyepatrol():
    import eyepatrol_bp
    db, save = eyepatrol_bp.DB, eyepatrol_bp.save_db

    def add(name, email, extra):
        eyepatrol_bp.upsert_worker(name, email, extra)
        save()

    def set_active(wid, active):
        w = next((x for x in db['workers'] if x.get('id') == wid), None)
        if w:
            w['active'] = bool(active)
            save()
    return {'title': 'EyePatrol guards', 'extra_label': 'Phone',
            'rows': lambda: _worker_rows(
                db['workers'],
                lambda w: ' · '.join(x for x in [w.get('email'),
                                                 w.get('phone')] if x),
                lambda w: w.get('active', True) is not False),
            'add': add, 'set_active': set_active, 'delete': None,
            'reset': None}


def _kind_bible():
    import bible_bp

    def rows():
        users = bible_bp.load_users().get('users', {})
        return [{'id': email, 'name': u.get('name') or '',
                 'detail': email, 'active': True}
                for email, u in sorted(users.items())]

    def add(name, email, extra):
        if not email or '@' not in email:
            raise ValueError('Enter a valid email.')
        users = bible_bp.load_users()
        if email in users['users']:
            raise ValueError('That email already exists.')
        salt = secrets.token_hex(8)
        users['users'][email] = {
            'name': name, 'salt': salt,
            'pw': bible_bp.hash_pw(extra or '1234', salt),
            'created': date.today().isoformat(), 'read': {}, 'last': None,
            'plan_start': date.today().isoformat()}
        bible_bp.save_users(users)

    def delete(email):
        users = bible_bp.load_users()
        users['users'].pop(email, None)
        bible_bp.save_users(users)

    def reset(email, pw):
        if len(pw or '') < 4:
            return False
        users = bible_bp.load_users()
        u = users['users'].get(email)
        if not u:
            return False
        u['salt'] = secrets.token_hex(8)
        u['pw'] = bible_bp.hash_pw(pw, u['salt'])
        bible_bp.save_users(users)
        return True
    return {'title': 'Bible users', 'extra_label': 'Password (default 1234)',
            'rows': rows, 'add': add, 'set_active': None,
            'delete': delete, 'reset': reset}


def _kind_ai_roster():
    path = os.path.join(BASE_DIR, 'ai_office', 'roster.json')

    def load():
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return {'staff': []}

    def save(d):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            json.dump(d, f, ensure_ascii=False, indent=2)

    def rows():
        return [{'id': str(i), 'name': s.get('name') or str(s),
                 'detail': s.get('role') or s.get('title') or '',
                 'active': True}
                for i, s in enumerate(load().get('staff', []))
                if isinstance(s, dict)]

    def add(name, email, extra):
        d = load()
        d.setdefault('staff', []).append(
            {'name': name, 'role': extra or email})
        save(d)

    def delete(idx):
        d = load()
        staff = d.get('staff', [])
        i = int(idx)
        if 0 <= i < len(staff):
            staff.pop(i)
            save(d)
    return {'title': 'AI Office roster', 'extra_label': 'Role',
            'rows': rows, 'add': add, 'set_active': None,
            'delete': delete, 'reset': None}


def _kind_payroll():
    import payroll_bp
    db, save = payroll_bp.DB, payroll_bp.save_db

    def people():
        seen = {}
        for r in db.get('rates', []):
            name = (r.get('name') or '').strip()
            if name:
                seen.setdefault(name.lower(),
                                {'name': name, 'companies': set()})
                seen[name.lower()]['companies'].add(r.get('company') or '')
        return seen

    def rows():
        status = db.get('employee_status', {})
        out = []
        for p in people().values():
            active = status.get('name:' + p['name'], True) is not False
            out.append({'id': p['name'], 'name': p['name'],
                        'detail': ', '.join(sorted(p['companies'])),
                        'active': active})
        return sorted(out, key=lambda x: x['name'].lower())

    def add(name, email, extra):
        company = extra or (db['companies'][0]['name']
                            if db.get('companies') else '')
        if not company:
            raise ValueError('Enter the company name.')
        db.setdefault('rates', []).append({
            'id': 'rate-' + uuid.uuid4().hex[:8], 'name': name,
            'company': company, 'staffing': None, 'billing': None,
            'billing_night': None, 'employee_id': '', 'shift': '',
            'position': '', 'payroll_company': '', 'effective_from': '',
            'start_date': ''})
        save()

    def set_active(name, active):
        status = db.setdefault('employee_status', {})
        if active:
            status.pop('name:' + name, None)
        else:
            status['name:' + name] = False
        save()
    return {'title': 'Payroll employees',
            'extra_label': 'Company (exact name)',
            'rows': rows, 'add': add, 'set_active': set_active,
            'delete': None, 'reset': None}


KINDS = {
    'cm': _kind_cm,
    'coa': _kind_coa,
    'patrol_hanseong': lambda: _kind_patrol('hanseong'),
    'patrol_coa': lambda: _kind_patrol('coa'),
    'eyepatrol': _kind_eyepatrol,
    'bible': _kind_bible,
    'ai_roster': _kind_ai_roster,
    'payroll': _kind_payroll,
}


def _kind(kind):
    if kind not in KINDS:
        abort(404)
    return KINDS[kind]()


def _user_count(kind):
    try:
        return len(_kind(kind)['rows']())
    except Exception:  # noqa: BLE001
        return None


@bp.route('/users/<kind>')
@login_required
def users(kind):
    if not _can_view(KIND_APP.get(kind, kind)):
        abort(403)
    k = _kind(kind)
    return render_template('master/users.html', kind=kind, title=k['title'],
                           extra_label=k['extra_label'], rows=k['rows'](),
                           can_deactivate=bool(k['set_active']),
                           can_delete=bool(k['delete']),
                           can_reset=bool(k['reset']),
                           can_manage=_can_manage(KIND_APP.get(kind, kind)))


@bp.route('/users/<kind>/add', methods=['POST'])
@login_required
def user_add(kind):
    _require_manage(KIND_APP.get(kind, kind))
    k = _kind(kind)
    name = (request.form.get('name') or '').strip()
    email = (request.form.get('email') or '').strip().lower()
    extra = (request.form.get('extra') or '').strip()
    if not name:
        flash('Enter a name.')
    else:
        try:
            k['add'](name, email, extra)
            flash('User added.')
        except ValueError as e:
            flash(str(e))
    return redirect(url_for('master.users', kind=kind))


@bp.route('/users/<kind>/<path:uid>/toggle', methods=['POST'])
@login_required
def user_toggle(kind, uid):
    _require_manage(KIND_APP.get(kind, kind))
    k = _kind(kind)
    if not k['set_active']:
        abort(404)
    row = next((r for r in k['rows']() if str(r['id']) == uid), None)
    if row:
        k['set_active'](uid, not row['active'])
    return redirect(url_for('master.users', kind=kind))


@bp.route('/users/<kind>/<path:uid>/delete', methods=['POST'])
@login_required
def user_delete(kind, uid):
    _require_manage(KIND_APP.get(kind, kind))
    k = _kind(kind)
    if not k['delete']:
        abort(404)
    k['delete'](uid)
    flash('User deleted.')
    return redirect(url_for('master.users', kind=kind))


@bp.route('/users/<kind>/<path:uid>/reset', methods=['POST'])
@login_required
def user_reset(kind, uid):
    _require_manage(KIND_APP.get(kind, kind))
    k = _kind(kind)
    if not k['reset']:
        abort(404)
    ok = k['reset'](uid, request.form.get('password') or '')
    flash('Password reset.' if ok
          else 'Password must be at least 4 characters.')
    return redirect(url_for('master.users', kind=kind))
