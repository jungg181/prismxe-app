"""Shared password overrides + master admins for the /master/ console.

One place (data_master.json) holds:
- passwords: {key: sha256 hex} overrides set from /master/. A module
  checks the override first; with no override it falls back to its
  existing env var / built-in default, so nothing changes until the
  owner sets a new password in Master.
- admins: [{id, name, pw_hash, active}] people who can sign in to
  /master/ with their own name + password.

Passwords are only ever stored as SHA-256 hashes, never in plain text.
"""
import hashlib
import hmac
import json
import os
import threading
import uuid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.environ.get(
    'MASTER_DATA_PATH', os.path.join(BASE_DIR, 'data_master.json'))
_lock = threading.Lock()

# Built-in default admin hash shared by Patrol + EyePatrol (same value
# those modules already ship with; env ADMIN_PASSWORD_HASH overrides).
DEFAULT_ADMIN_HASH = ('3a5d9797c6b9313b4e79eed8c8d369e94eabe3700cf864c'
                      '625e510ebba02f5b7')


def _hash(pw):
    return hashlib.sha256((pw or '').encode('utf-8')).hexdigest()


def load():
    try:
        with open(DATA_PATH) as f:
            d = json.load(f)
        if isinstance(d, dict):
            d.setdefault('passwords', {})
            d.setdefault('admins', [])
            d.setdefault('payroll_users', [])
            for u in d['payroll_users']:
                # Accounting sees Billing by default. Accounts
                # approved before that rule (can_billing False from
                # the old unchecked default, no explicit marker)
                # get it too; an explicit Master uncheck sticks.
                if (u.get('active') is True
                        and u.get('status') != 'pending'
                        and not u.get('billing_explicit')):
                    u['can_billing'] = True
            return d
    except Exception:  # noqa: BLE001
        pass
    return {'passwords': {}, 'admins': [], 'payroll_users': []}


def save(d):
    with _lock:
        tmp = DATA_PATH + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DATA_PATH)


def override_hash(key):
    return (load().get('passwords') or {}).get(key) or ''


def is_set(key):
    return bool(override_hash(key))


def set_password(key, pw):
    d = load()
    d['passwords'][key] = _hash(pw)
    save(d)


def clear_password(key):
    d = load()
    d['passwords'].pop(key, None)
    save(d)


def check(key, pw, fallback_plain=None, fallback_hash=None):
    """True if pw matches the Master override for key, else the
    module's existing fallback (plain env value or stored hash)."""
    oh = override_hash(key)
    if oh:
        return hmac.compare_digest(_hash(pw), oh)
    if fallback_hash:
        return hmac.compare_digest(_hash(pw), fallback_hash)
    if fallback_plain:
        return hmac.compare_digest(pw or '', fallback_plain)
    return False


def gate_active(key, fallback_plain=None, fallback_hash=None):
    return bool(override_hash(key) or fallback_plain or fallback_hash)


# ---- specific gates -------------------------------------------------

def portal_gate_active():
    return gate_active('portal', fallback_plain=os.environ.get(
        'PORTAL_PASSWORD', ''))


def check_portal(pw):
    return check('portal', pw,
                 fallback_plain=os.environ.get('PORTAL_PASSWORD', ''))


def check_patrol_admin(pw):
    return check('patrol_admin', pw, fallback_hash=os.environ.get(
        'ADMIN_PASSWORD_HASH', DEFAULT_ADMIN_HASH))


def patrol_page_gate_active():
    return gate_active('patrol_page', fallback_plain=os.environ.get(
        'PATROL_ADMIN_PASSWORD', ''))


def check_patrol_page(pw):
    return check('patrol_page', pw, fallback_plain=os.environ.get(
        'PATROL_ADMIN_PASSWORD', ''))


def check_gauge(pw, fallback_plain=''):
    return check('gauge_admin', pw, fallback_plain=fallback_plain)


PAYROLL_ADMIN_ID = 'Admin'


def payroll_gate_active():
    """Payroll stays open until the owner sets the Admin password in
    Master (passwords.payroll) or an ACTIVE payroll/accounting user
    exists; then the ID + password gate turns on. A pending signup
    alone does not lock payroll."""
    return is_set('payroll') or any(
        _payroll_user_active(u) for u in list_payroll_users())


def check_payroll(pw):
    """Admin password check (the old password-only payroll password
    is now the Admin account's password)."""
    return check('payroll', pw)


# ---- payroll users (company-scoped) ---------------------------------
# Stored in data_master.json as payroll_users:
#   [{id, username, pw_hash (sha256 hex), companies: [company slug],
#     active}]
# The Admin account is NOT in this list: its ID is "Admin" and its
# password hash is passwords.payroll (set in Master). Admin sees
# every company; a payroll user sees only their assigned companies.

def list_payroll_users():
    return load().get('payroll_users') or []


def _payroll_user_active(u):
    """Only an explicitly confirmed account may sign in. A pending
    signup (status='pending', active=False) never can, and neither
    can a legacy record missing both fields (no implicit active)."""
    if u.get('status') == 'pending':
        return False
    return u.get('active') is True


def payroll_user_state(username):
    """'active' | 'pending' | 'inactive' | None for a payroll ID."""
    username = (username or '').strip().lower()
    if username == PAYROLL_ADMIN_ID.lower():
        return 'active' if is_set('payroll') else None
    for u in list_payroll_users():
        if (u.get('username') or '').lower() == username:
            if u.get('status') == 'pending':
                return 'pending'
            return 'active' if _payroll_user_active(u) else 'inactive'
    return None


def _clean_companies(companies):
    out = []
    for c in companies or []:
        c = (c or '').strip().lower()
        if c and c not in out:
            out.append(c)
    return out


def _id_taken(d, username):
    u = username.lower()
    return u == PAYROLL_ADMIN_ID.lower() or any(
        (x.get('username') or '').lower() == u
        for x in d['payroll_users']) or any(
        (a.get('name') or '').lower() == u for a in d['admins'])


def add_payroll_user(username, pw, companies, name='',
                     can_billing=True):
    """Direct add by Master: active Accounting account."""
    username = (username or '').strip()
    if not username or len(pw or '') < 4:
        return None, 'Enter an ID and a password of 4+ characters.'
    d = load()
    if _id_taken(d, username):
        return None, 'That ID is already taken.'
    u = {'id': uuid.uuid4().hex[:8], 'username': username,
         'name': (name or '').strip(), 'role': 'accounting',
         'status': 'active', 'pw_hash': _hash(pw),
         'companies': _clean_companies(companies),
         'can_billing': bool(can_billing),
         'billing_explicit': True, 'active': True}
    d['payroll_users'].append(u)
    save(d)
    return u, None


def signup_accounting(username, name, pw):
    """Public signup: pending Accounting account. Cannot sign in
    until Master confirms and picks visible companies."""
    username = (username or '').strip()
    name = (name or '').strip()
    if not username or not name or len(pw or '') < 4:
        return None, 'Enter your name, an ID, and a password of 4+ characters.'
    d = load()
    if _id_taken(d, username):
        return None, 'That ID is already taken. Pick another ID.'
    u = {'id': uuid.uuid4().hex[:8], 'username': username,
         'name': name, 'role': 'accounting', 'status': 'pending',
         'pw_hash': _hash(pw), 'companies': [],
         'can_billing': True, 'active': False}
    d['payroll_users'].append(u)
    save(d)
    return u, None


def list_pending_users():
    return [u for u in list_payroll_users()
            if u.get('status') == 'pending']


def approve_payroll_user(uid, companies, can_billing=True):
    d = load()
    u = _find_payroll_user(d, uid)
    if not u or u.get('status') != 'pending':
        return None
    u['status'] = 'active'
    u['active'] = True
    u['companies'] = _clean_companies(companies)
    u['can_billing'] = bool(can_billing)
    u['billing_explicit'] = True
    save(d)
    return u


def _find_payroll_user(d, uid):
    return next((u for u in d['payroll_users']
                 if u.get('id') == uid), None)


def remove_payroll_user(uid):
    d = load()
    d['payroll_users'] = [u for u in d['payroll_users']
                          if u.get('id') != uid]
    save(d)


def reset_payroll_user_password(uid, pw):
    if len(pw or '') < 4:
        return False
    d = load()
    u = _find_payroll_user(d, uid)
    if not u:
        return False
    u['pw_hash'] = _hash(pw)
    save(d)
    return True


def set_payroll_user_companies(uid, companies, can_billing=None):
    d = load()
    u = _find_payroll_user(d, uid)
    if not u:
        return None
    u['companies'] = _clean_companies(companies)
    if can_billing is not None:
        u['can_billing'] = bool(can_billing)
        u['billing_explicit'] = True
    save(d)
    return u


def payroll_user_can_billing(username):
    username = (username or '').strip().lower()
    if username == PAYROLL_ADMIN_ID.lower():
        return True
    for u in list_payroll_users():
        if (u.get('username') or '').lower() == username:
            return bool(u.get('can_billing'))
    return False


def verify_payroll_login(username, pw):
    """{'username', 'admin': bool, 'companies': [slug] or None=all}
    on success, else None. Admin = ID "Admin" + passwords.payroll."""
    username = (username or '').strip()
    if username.lower() == PAYROLL_ADMIN_ID.lower():
        if is_set('payroll') and check_payroll(pw):
            return {'username': PAYROLL_ADMIN_ID, 'admin': True,
                    'role': 'admin', 'can_billing': True,
                    'companies': None}
        return None
    for u in list_payroll_users():
        if (u.get('username') or '').lower() == username.lower():
            if not _payroll_user_active(u):
                # Pending / inactive: never sign in, even with the
                # right password. Tell the caller so the login page
                # can say "waiting for approval" instead of letting
                # them in or claiming a wrong password.
                if u.get('status') == 'pending' and hmac.compare_digest(
                        _hash(pw), u.get('pw_hash') or ''):
                    return {'pending': True,
                            'username': u.get('username')}
                return None
            if hmac.compare_digest(_hash(pw), u.get('pw_hash') or ''):
                return {'username': u.get('username'),
                        'admin': False, 'role': u.get('role', 'accounting'),
                        'can_billing': bool(u.get('can_billing')),
                        'companies': _clean_companies(
                            u.get('companies'))}
            return None
    return None


def check_master(pw):
    """Master sign-in password: Master override, else MASTER_PASSWORD
    env, else the portal password."""
    if is_set('master'):
        return check('master', pw)
    env = os.environ.get('MASTER_PASSWORD', '')
    if env:
        return hmac.compare_digest(pw or '', env)
    return check_portal(pw)


def master_gate_active():
    return bool(is_set('master') or os.environ.get('MASTER_PASSWORD')
                or portal_gate_active())


# ---- master admins --------------------------------------------------

def list_admins():
    return load().get('admins') or []


PERM_APPS = ['portal', 'payroll', 'coa', 'cm', 'patrol', 'patrol_coa',
             'eyepatrol', 'gauge', 'ai_office', 'bible', 'checklist',
             'burner']


def _clean_perms(perms):
    return [p for p in (perms or []) if p in PERM_APPS]


def add_admin(name, pw, role='admin', perms=None, can_billing=False):
    name = (name or '').strip()
    if not name or len(pw or '') < 4:
        return None, 'Enter a name and a password of 4+ characters.'
    d = load()
    if any((a.get('name') or '').lower() == name.lower()
           for a in d['admins']):
        return None, 'An admin with that name already exists.'
    if role not in ('master', 'admin', 'viewer'):
        role = 'admin'
    a = {'id': uuid.uuid4().hex[:8], 'name': name,
         'pw_hash': _hash(pw), 'active': True, 'role': role,
         'perms': _clean_perms(perms), 'can_billing': bool(can_billing)}
    d['admins'].append(a)
    save(d)
    return a, None


def _find_admin(d, aid):
    return next((a for a in d['admins'] if a.get('id') == aid), None)


def remove_admin(aid):
    d = load()
    d['admins'] = [a for a in d['admins'] if a.get('id') != aid]
    save(d)


def reset_admin_password(aid, pw):
    if len(pw or '') < 4:
        return False
    d = load()
    a = _find_admin(d, aid)
    if not a:
        return False
    a['pw_hash'] = _hash(pw)
    save(d)
    return True


def toggle_admin(aid):
    d = load()
    a = _find_admin(d, aid)
    if a:
        a['active'] = not a.get('active', True)
        save(d)
    return a


def verify_admin(name, pw):
    """The account dict on success (role/perms included), else None."""
    name = (name or '').strip().lower()
    for a in list_admins():
        if (a.get('name') or '').lower() == name and a.get('active', True):
            if hmac.compare_digest(_hash(pw), a.get('pw_hash') or ''):
                a.setdefault('role', 'admin')
                a.setdefault('perms', [])
                a.setdefault('can_billing', False)
                return a
            return None
    return None


def set_admin_perms(aid, role, perms, can_billing):
    d = load()
    a = _find_admin(d, aid)
    if not a:
        return None
    if role in ('master', 'admin', 'viewer'):
        a['role'] = role
    a['perms'] = _clean_perms(perms)
    a['can_billing'] = bool(can_billing)
    save(d)
    return a
