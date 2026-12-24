#!/usr/bin/env python3
"""Master console: login gate, password change takes effect, account
roles/permissions block unchecked apps, add/deactivate user.
Run: python3 test_master.py"""
import json
import os
import shutil
import sys
import tempfile
import types

SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="master_test_")
for f in os.listdir(SRC):
    if f.endswith(".py") and not f.startswith("test_"):
        shutil.copy(os.path.join(SRC, f), TMP)
shutil.copytree(os.path.join(SRC, "templates"), os.path.join(TMP, "templates"))
os.makedirs(os.path.join(TMP, "static"), exist_ok=True)
os.makedirs(os.path.join(TMP, "ai_office"), exist_ok=True)
with open(os.path.join(TMP, "ai_office", "roster.json"), "w") as f:
    json.dump({"staff": []}, f)
with open(os.path.join(TMP, "ai_office", "orders.json"), "w") as f:
    json.dump({"orders": []}, f)

# staging copy lacks some root templates; stub the ones this test hits
for _t in ("portal_login.html", "portal.html", "coa/dashboard.html"):
    _p = os.path.join(TMP, "templates", _t)
    os.makedirs(os.path.dirname(_p), exist_ok=True)
    if not os.path.exists(_p):
        with open(_p, "w") as f:
            f.write("portal stub")
sys.modules["drive_backup"] = types.SimpleNamespace(
    restore=lambda: None, backup_one_async=lambda *a: None,
    backup_now=lambda: (True, ""), ALL_BACKUPS=[])
for mod in ("cv2", "numpy"):
    sys.modules.setdefault(mod, types.ModuleType(mod))

os.environ["PORTAL_PASSWORD"] = "portal-old"
for k in list(os.environ):
    if k.endswith("SHEETS_URL") or k in ("MASTER_PASSWORD",):
        os.environ.pop(k, None)
sys.path.insert(0, TMP)
os.chdir(TMP)

import app as appmod  # noqa: E402

app = appmod.app
app.config["TESTING"] = True
fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def client():
    return app.test_client()


c = client()
r = c.get("/master/")
check("master gated", r.status_code == 302 and "/master/login" in r.headers["Location"])
r = c.post("/master/login", data={"name": "", "password": "wrong"})
check("wrong master pw rejected", b"Wrong" in r.data)
r = c.post("/master/login", data={"name": "", "password": "portal-old"})
check("master login with portal pw", r.status_code == 302)
r = c.get("/master/")
check("dashboard lists apps+accounts",
      r.status_code == 200 and b"Payroll" in r.data
      and b"Master accounts" in r.data and b"EyePatrol" in r.data)

# add accounts: viewer payroll-only, admin coa-only
c.post("/master/admins/add", data={"name": "viewer1", "password": "view1234",
                                   "role": "viewer", "perms": ["payroll"]})
c.post("/master/admins/add", data={"name": "admin1", "password": "adm1234",
                                   "role": "admin", "perms": ["coa"]})
import master_auth  # noqa: E402
check("accounts saved with perms",
      len(master_auth.list_admins()) == 2
      and master_auth.verify_admin("viewer1", "view1234")["role"] == "viewer")

# add + deactivate a COA user from Master
c.post("/master/users/coa/add", data={"name": "Test Worker",
                                      "email": "tw@x.com", "extra": "Cleaner"})
r = c.get("/master/users/coa")
check("coa user added", b"Test Worker" in r.data)
import coa_bp  # noqa: E402
w = next(x for x in coa_bp.DB["workers"] if x["name"] == "Test Worker")
c.post(f"/master/users/coa/{w['id']}/toggle")
check("coa user deactivated, record kept",
      w["status"] == "inactive"
      and any(x["id"] == w["id"] for x in coa_bp.DB["workers"]))

# change portal password in Master -> takes effect immediately
c.post("/master/password/portal", data={"password": "portal-new"})
c.get("/master/logout")
c2 = client()
r = c2.post("/", data={"password": "portal-old"})
check("old portal pw no longer works", b"portal" in r.data.lower()
      and r.status_code == 200)
r = c2.post("/", data={"password": "portal-new"})
check("new portal pw works", r.status_code == 302)

# viewer: payroll only
v = client()
v.post("/master/login", data={"name": "viewer1", "password": "view1234"})
r = v.get("/master/")
check("viewer dashboard hides unchecked apps",
      b"Payroll" in r.data and b"COA Dashboard" not in r.data
      and b"Master accounts" not in r.data)
check("viewer opens payroll", v.get("/payroll/").status_code == 200)
check("viewer blocked from coa direct URL",
      v.get("/coa/").status_code == 403)
check("viewer blocked from patrol", v.get("/Hanseong/patrol/").status_code == 403)
check("viewer users payroll ok, coa 403",
      v.get("/master/users/payroll").status_code == 200
      and v.get("/master/users/coa").status_code == 403)
check("viewer cannot change passwords",
      v.post("/master/password/portal",
             data={"password": "hacked1"}).status_code == 403)
check("viewer cannot add users",
      v.post("/master/users/payroll/add",
             data={"name": "X"}).status_code == 403)

# admin coa-only
a = client()
a.post("/master/login", data={"name": "admin1", "password": "adm1234"})
check("admin opens coa", a.get("/coa/").status_code in (200, 302))
check("admin blocked from payroll", a.get("/payroll/").status_code == 403)

# master: everything + patrol password change takes effect
m = client()
m.post("/master/login", data={"name": "", "password": "portal-new"})
check("master opens payroll+coa",
      m.get("/payroll/").status_code == 200
      and m.get("/coa/").status_code in (200, 302))
m.post("/master/password/patrol_admin", data={"password": "patrol-new"})
p = client()
r = p.post("/Hanseong/patrol/login", data={"password": "patrol-new"})
check("patrol login with master-set password", r.status_code == 302)
# bible user add + reset + login
m.post("/master/users/bible/add", data={"name": "Bee", "email": "bee@x.com",
                                        "extra": "bee1234"})
b = client()
r = b.post("/bible/api/login", json={"email": "bee@x.com",
                                     "password": "bee1234"})
check("bible user added in master can log in", r.status_code == 200)

# payroll login: open until Admin password set in Master, then
# ID + password enforced; payroll users see only their companies
import payroll_bp  # noqa: E402
payroll_bp.DB["companies"] = [
    {"name": "Hanseong", "slug": "hanseong", "active": True},
    {"name": "COA - Carpenter", "slug": "coa-carpenter",
     "active": True}]
payroll_bp.DB["rates"] = [
    {"id": "r1", "name": "Han Worker", "company": "Hanseong"},
    {"id": "r2", "name": "Coa Worker", "company": "COA - Carpenter"}]
payroll_bp.DB["entries"] = []
fresh = client()
check("payroll open before password set",
      fresh.get("/payroll/").status_code == 200)
r = m.get("/master/")
check("master prompts to set payroll Admin password",
      b"No Admin password yet" in r.data and b"Payroll users" in r.data)
m.post("/master/password/payroll", data={"password": "pay1234"})
check("payroll gate active after set", master_auth.payroll_gate_active())
fresh = client()
r = fresh.get("/payroll/")
check("payroll login required after set",
      r.status_code == 302 and "/payroll/login" in r.headers["Location"])
r = fresh.get("/payroll/login")
check("payroll login asks ID + password",
      b'name="username"' in r.data and b'value="Admin"' in r.data)
r = fresh.post("/payroll/login",
               data={"username": "Admin", "password": "wrong"})
check("wrong Admin pw rejected", b"Wrong" in r.data
      and fresh.get("/payroll/").status_code == 302)
r = fresh.post("/payroll/login",
               data={"username": "Nobody", "password": "pay1234"})
check("wrong ID rejected even with Admin pw", b"Wrong" in r.data)
r = fresh.post("/payroll/login",
               data={"username": "Admin", "password": "pay1234"})
check("Admin login works, sees all companies",
      r.status_code == 302
      and b"Hanseong" in fresh.get("/payroll/").data
      and b"COA - Carpenter" in fresh.get("/payroll/").data
      and fresh.get("/payroll/coa-carpenter").status_code == 200)
fresh.get("/payroll/logout")
check("payroll lock button re-locks",
      fresh.get("/payroll/").status_code == 302)
# add a Hanseong-only payroll user in Master
m.post("/master/payroll-users/add",
       data={"username": "hanmgr", "password": "han1234",
             "companies": ["hanseong"]})
check("payroll user saved hashed with companies",
      master_auth.verify_payroll_login("hanmgr", "han1234")["companies"]
      == ["hanseong"])
u = client()
r = u.post("/payroll/login",
           data={"username": "hanmgr", "password": "han1234"})
check("scoped user login works", r.status_code == 302)
r = u.get("/payroll/")
check("scoped user sees only Hanseong card",
      b"Hanseong" in r.data and b"COA - Carpenter" not in r.data)
check("scoped user opens Hanseong",
      u.get("/payroll/hanseong").status_code == 200)
check("scoped user blocked from COA company",
      u.get("/payroll/coa-carpenter").status_code == 404)
check("scoped user blocked from COA invoice/hours/stub",
      u.get("/payroll/coa-carpenter/invoice").status_code == 404
      and u.get("/payroll/coa-carpenter/hours/pdf").status_code == 404
      and u.get("/payroll/coa-carpenter/pay-stubs/pdf").status_code == 404)
r = u.get("/payroll/employees")
check("scoped employees filtered",
      b"Han Worker" in r.data and b"Coa Worker" not in r.data)
r = u.get("/payroll/rates")
check("scoped rates filtered",
      b"Han Worker" in r.data and b"Coa Worker" not in r.data)
for _path in ("/payroll/", "/payroll/hanseong", "/payroll/employees",
              "/payroll/rates", "/payroll/work-history",
              "/payroll/hanseong/invoice",
              "/payroll/hanseong/employee?name=Han+Worker"):
    _r = u.get(_path)
    check(f"no unassigned company leak {_path}",
          _r.status_code == 200 and b"COA - Carpenter" not in _r.data
          and b"coa-carpenter" not in _r.data)
check("scoped user blocked from backup/companies",
      u.get("/payroll/backup.zip",
            headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 404
      and u.post("/payroll/companies",
                 data={"name": "X"}).status_code == 404)
r = u.get("/payroll/hanseong?combine=coa-carpenter")
check("combine-with unassigned company filtered out",
      r.status_code == 200 and b"Coa Worker" not in r.data)
# edit companies + reset + remove in Master
uid = master_auth.list_payroll_users()[0]["id"]
m.post(f"/master/payroll-users/{uid}/companies",
       data={"companies": ["hanseong", "coa-carpenter"]})
check("companies edit saved",
      set(master_auth.list_payroll_users()[0]["companies"])
      == {"hanseong", "coa-carpenter"})
m.post(f"/master/payroll-users/{uid}/reset",
       data={"password": "han5678"})
check("payroll user pw reset",
      master_auth.verify_payroll_login("hanmgr", "han5678") is not None
      and master_auth.verify_payroll_login("hanmgr", "han1234") is None)
m.post(f"/master/payroll-users/{uid}/delete")
check("payroll user removed",
      master_auth.verify_payroll_login("hanmgr", "han5678") is None)
# master account with Payroll permission passes without payroll pw
v2 = client()
v2.post("/master/login", data={"name": "viewer1", "password": "view1234"})
check("master account with payroll perm passes",
      v2.get("/payroll/").status_code == 200)
# master account without Payroll permission: 403
a2 = client()
a2.post("/master/login", data={"name": "admin1", "password": "adm1234"})
check("master account without payroll perm 403",
      a2.get("/payroll/").status_code == 403)
# internal endpoints stay as before
anon = client()
r = anon.post("/payroll/api/job-names", json={"names": []})
check("job-names token endpoint not session-blocked",
      r.status_code == 403 and r.get_json().get("error") == "forbidden")
r = anon.get("/payroll/review/nope")
check("worker review token link not gated", r.status_code == 404)
r = anon.get("/payroll/backup.zip")
check("backup.zip localhost cron still works", r.status_code == 200)
r = anon.get("/payroll/backup.zip",
             headers={"X-Forwarded-For": "203.0.113.9"})
check("backup.zip via browser gated", r.status_code == 302)
# removing the Admin password in Master reopens payroll
m.post("/master/password/payroll/reset")
check("payroll open again after remove",
      client().get("/payroll/").status_code == 200)

# ---- accounting signup + approval ----
su = client()
r = su.get("/master/signup")
check("signup page public", r.status_code == 200 and b"Accounting sign up" in r.data)
r = su.post("/master/signup", data={"name": "Acct One", "username": "acct1",
                                    "password": "acct1234", "password2": "acct1234"})
check("signup received", b"waiting for admin confirmation" in r.data)
check("pending cannot login",
      master_auth.verify_payroll_login("acct1", "acct1234") == {"pending": True, "username": "acct1"}
      and len(master_auth.list_pending_users()) == 1)
m.post("/master/password/payroll", data={"password": "adminpw123"})
pc = client()
r = pc.post("/payroll/login", data={"username": "acct1", "password": "acct1234"})
check("pending payroll login blocked with waiting msg",
      r.status_code == 200 and b"waiting for admin confirmation" in r.data
      and pc.get("/payroll/").status_code == 302)
r = client().post("/master/login", data={"name": "acct1", "password": "acct1234"})
check("pending master login blocked with waiting msg",
      b"waiting for admin" in r.data)
# signup in a Master-signed-in browser must sign that browser out
ms = client()
ms.post("/master/login", data={"name": "", "password": "portal-new"})
check("master session opens payroll login as already",
      b"already signed in as" in ms.get("/payroll/login").data)
ms.post("/master/signup", data={"name": "Acct Nine", "username": "acct9",
                                "password": "acct1234", "password2": "acct1234"})
check("signup clears master+payroll session",
      ms.get("/payroll/").status_code == 302
      and ms.get("/master/").status_code == 302)
pid9 = [u for u in master_auth.list_pending_users()
        if u["username"] == "acct9"][0]["id"]
m.post(f"/master/payroll-users/{pid9}/reject")
r = client().post("/master/signup", data={"name": "Dup", "username": "ACCT1",
                                          "password": "dup12345", "password2": "dup12345"})
check("duplicate ID rejected", b"already taken" in r.data)
r = m.get("/master/")
check("pending shown in Master with Confirm",
      b"Pending approvals" in r.data and b"acct1" in r.data and b"Confirm" in r.data)
check("billing checked by default on approval + direct add",
      r.data.count(b'name="can_billing" style="width:auto" checked') == 2)
pid = master_auth.list_pending_users()[0]["id"]
m.post(f"/master/payroll-users/{pid}/approve", data={"companies": ["hanseong"], "can_billing": "on"})
check("approved active accounting, hanseong only",
      master_auth.verify_payroll_login("acct1", "acct1234")["companies"] == ["hanseong"]
      and master_auth.verify_payroll_login("acct1", "acct1234")["role"] == "accounting"
      and not master_auth.list_pending_users())
ac = client()
r = ac.post("/payroll/login", data={"username": "acct1", "password": "acct1234"})
check("approved accounting login, scoped",
      r.status_code == 302 and b"Hanseong" in ac.get("/payroll/").data
      and b"COA - Carpenter" not in ac.get("/payroll/").data
      and ac.get("/payroll/coa-carpenter").status_code == 404)
check("accounting has no Master console",
      ac.get("/master/").status_code == 302)
check("accounting sees Billing (Show Billing button)",
      master_auth.verify_payroll_login("acct1", "acct1234")["can_billing"] is True
      and b"Show Billing" in ac.get(
          "/payroll/hanseong?from=2026-12-01&to=2026-12-31").data)
# reject path
client().post("/master/signup", data={"name": "Acct Two", "username": "acct2",
                                      "password": "acct1234", "password2": "acct1234"})
pid2 = master_auth.list_pending_users()[0]["id"]
m.post(f"/master/payroll-users/{pid2}/reject")
check("rejected signup removed",
      not master_auth.list_pending_users()
      and master_auth.verify_payroll_login("acct2", "acct1234") is None)
# direct add by Master
m.post("/master/payroll-users/add", data={"name": "Acct Three", "username": "acct3",
                                         "password": "acct1234",
                                         "companies": ["coa-carpenter"]})
check("direct accounting add works",
      master_auth.verify_payroll_login("acct3", "acct1234")["companies"] == ["coa-carpenter"])
# legacy approved accounting (can_billing False, no explicit marker)
# gets Billing; explicit Master uncheck sticks
d = master_auth.load()
for u in d["payroll_users"]:
    if u["username"] == "acct3":
        u["can_billing"] = False
        u.pop("billing_explicit", None)
master_auth.save(d)
check("existing accounting gets Billing by default",
      master_auth.verify_payroll_login("acct3", "acct1234")["can_billing"] is True)
uid3 = [u for u in master_auth.list_payroll_users()
        if u["username"] == "acct3"][0]["id"]
m.post(f"/master/payroll-users/{uid3}/companies",
       data={"companies": ["coa-carpenter"]})
check("explicit billing uncheck respected",
      master_auth.verify_payroll_login("acct3", "acct1234")["can_billing"] is False)

print("FAILURES:", fails or "none")
sys.exit(1 if fails else 0)
