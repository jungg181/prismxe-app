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

# payroll password: open until set in Master, then enforced
fresh = client()
check("payroll open before password set",
      fresh.get("/payroll/").status_code == 200)
r = m.get("/master/")
check("master prompts to set payroll password",
      b"No password yet" in r.data)
m.post("/master/password/payroll", data={"password": "pay1234"})
check("payroll gate active after set", master_auth.payroll_gate_active())
fresh = client()
r = fresh.get("/payroll/")
check("payroll login required after set",
      r.status_code == 302 and "/payroll/login" in r.headers["Location"])
r = fresh.post("/payroll/login", data={"password": "wrong"})
check("wrong payroll pw rejected", b"Wrong" in r.data
      and fresh.get("/payroll/").status_code == 302)
r = fresh.post("/payroll/login", data={"password": "pay1234"})
check("payroll login works", r.status_code == 302
      and fresh.get("/payroll/").status_code == 200)
fresh.get("/payroll/logout")
check("payroll lock button re-locks",
      fresh.get("/payroll/").status_code == 302)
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
# removing the password in Master reopens payroll
m.post("/master/password/payroll/reset")
check("payroll open again after remove",
      client().get("/payroll/").status_code == 200)

print("FAILURES:", fails or "none")
sys.exit(1 if fails else 0)
