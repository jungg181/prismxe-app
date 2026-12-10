#!/usr/bin/env python3
"""AI Office (/ai-office/): deployed status read from the server's own git
HEAD, verify / undo, notes, password gate, status API, office view.

Builds a throwaway git repo in a temp dir (never touches real data). Run:
    python3 test_ai_office.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="ai_office_test_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith("data_"):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)


def git(*a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          cwd=TMP, capture_output=True, text=True, check=True).stdout.strip()


git("init", "-q")
git("add", "-A")
git("commit", "-qm", "base")
c_old = git("rev-parse", "--short", "HEAD")
open(os.path.join(TMP, "x.txt"), "w").write("deployed change")
git("add", "x.txt")
git("commit", "-qm", "deployed change")
c_dep = git("rev-parse", "--short", "HEAD")
# A commit that exists but is NOT in the running HEAD (pushed, not deployed)
git("checkout", "-qb", "ahead")
open(os.path.join(TMP, "y.txt"), "w").write("not deployed yet")
git("add", "y.txt")
git("commit", "-qm", "ahead")
c_ahead = git("rev-parse", "--short", "HEAD")
git("checkout", "-q", "-")  # server runs c_dep

orders = {"orders": [
    {"commit": c_old, "title": "Old order", "pushed_at": "2026-12-01T10:00", "summary": "s1", "files": ["a.py"], "data_steps": ""},
    {"commit": c_dep, "title": "Deployed order", "pushed_at": "2026-12-02T10:00", "summary": "s2", "files": ["b.py"], "data_steps": ""},
    {"commit": c_ahead, "title": "Waiting order", "pushed_at": "2026-12-03T10:00", "summary": "s3", "files": ["c.py"],
     "data_steps": "Run the cleanup script"},
]}
with open(os.path.join(TMP, "ai_office", "orders.json"), "w") as f:
    json.dump(orders, f)

os.environ["PORTAL_PASSWORD"] = "pw-test"
os.environ.pop("CM_SHEETS_URL", None)
sys.path.insert(0, TMP)
os.chdir(TMP)

passed, failed = [], []


def check(name, cond, extra=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra and not cond else ""))


try:
    import app as appmod
    import ai_office_bp as ab
    c = appmod.app.test_client()

    check("11 blueprints incl. ai_office",
          sorted(appmod.app.blueprints) == sorted(["ai_office", "bible", "burner", "checklist", "cm", "coa",
                                                    "eyepatrol", "gauge", "patrol", "patrol_coa", "payroll"]),
          sorted(appmod.app.blueprints))

    # ---- gate ----
    r = c.get("/ai-office/")
    check("board needs password", r.status_code == 302 and "/ai-office/login" in r.headers["Location"])
    r = c.post("/ai-office/verify/" + c_dep)
    check("verify needs password", r.status_code == 302)
    r = c.post("/ai-office/login", data={"password": "nope"})
    check("wrong password rejected", b"Wrong password" in r.data)
    r = c.post("/ai-office/login", data={"password": "pw-test", "next": "https://evil.example/"})
    check("login ignores off-site next", r.headers["Location"].endswith("/ai-office/"))

    # ---- status API (public, minimal) ----
    d = c.get("/ai-office/api/status").get_json()
    check("api status = running HEAD", d["head_short"] == c_dep, d)
    check("api status has no other data", set(d) == {"head", "head_short"}, d)

    # ---- stages from git ----
    stages = {r["commit"]: r["stage"] for r in ab.order_rows()}
    check("ancestor commit -> deployed", stages[c_old] == "deployed", stages)
    check("HEAD commit -> deployed", stages[c_dep] == "deployed", stages)
    check("commit not in HEAD -> pushed", stages[c_ahead] == "pushed", stages)

    t = c.get("/ai-office/").get_data(as_text=True)
    check("board renders orders", all(x in t for x in ("Old order", "Deployed order", "Waiting order")))
    check("board shows running commit", c_dep in t)
    check("board counts: 1 waiting to deploy", ">1</b><span>waiting for XE to deploy" in t)
    check("data step shown for pushed order", "Run the cleanup script" in t)
    check("staff lines: XE has 1 to deploy", "1 order to deploy" in t)
    check("staff lines: Checker has 2 to verify", "2 deploys to verify" in t)

    # ---- verify / undo ----
    r = c.post("/ai-office/verify/" + c_dep, data={"by": "CEO"})
    check("verify redirects", r.status_code == 302)
    stages = {r["commit"]: r["stage"] for r in ab.order_rows()}
    check("verified stage", stages[c_dep] == "verified", stages)
    st = json.load(open(os.path.join(TMP, "data_ai_office.json")))
    check("verify persisted to data_ai_office.json", c_dep in st["verified"])
    r = c.post("/ai-office/verify/" + c_dep, data={"undo": "1"})
    stages = {r["commit"]: r["stage"] for r in ab.order_rows()}
    check("undo back to deployed", stages[c_dep] == "deployed", stages)
    r = c.post("/ai-office/verify/deadbee")
    check("verify unknown order -> 404", r.status_code == 404)

    # ---- notes ----
    c.post("/ai-office/note", data={"by": "CEO", "text": "<b>Deploy tonight</b>"})
    t = c.get("/ai-office/").get_data(as_text=True)
    check("note shown, escaped", "&lt;b&gt;Deploy tonight&lt;/b&gt;" in t and "<b>Deploy tonight</b>" not in t)

    # ---- office view ----
    t = c.get("/ai-office/office").get_data(as_text=True)
    check("3D office page loads three.js locally", "ai_office/vendor/three/three.module.min.js" in t and "importmap" in t)
    check("3D office embeds payload", 'id="office-data"' in t and "Waiting order" in t)
    check("vendored three.js files exist", all(os.path.exists(os.path.join(TMP, "static", "ai_office", "vendor", "three", f))
                                                for f in ("three.module.min.js", "OrbitControls.js", "LICENSE")))
    r = c.get("/static/ai_office/vendor/three/three.module.min.js")
    check("three.js served", r.status_code == 200 and len(r.data) > 500000)
    r.close()
    d = c.get("/ai-office/api/office").get_json()
    check("api/office: 4 staff with state + items", len(d["staff"]) == 4 and all("state" in p and "items" in p for p in d["staff"]))
    xe = next(p for p in d["staff"] if p["id"] == "xe")
    check("api/office: XE holds the waiting order", [i["title"] for i in xe["items"]] == ["Waiting order"], xe["items"])
    anon = appmod.app.test_client()
    check("api/office needs password", anon.get("/ai-office/api/office").status_code == 401)
    check("3D office needs password", anon.get("/ai-office/office").status_code == 302)
    t = c.get("/ai-office/office/simple").get_data(as_text=True)
    check("simple office renders 4 desks", t.count('class="desk ') == 4, t.count('class="desk '))
    check("XE desk holds the waiting order", "Waiting order" in t)
    check("office shows state labels", "busy" in t and "working" in t)

    # ---- deploy queue ----
    t = c.get("/ai-office/").get_data(as_text=True)
    check("deploy queue lists the waiting order", 'id="deploy"' in t and "Copy for XE" in t and "Waiting order" in t)
    r = c.post("/ai-office/deploy/" + c_dep, json={}, headers={"X-Requested-With": "fetch"})
    check("deploy of an already-deployed order refused", r.status_code == 400, r.get_json())
    r = c.post("/ai-office/deploy/" + c_ahead, json={}, headers={"X-Requested-With": "fetch"})
    d = r.get_json()
    check("deploy request ok", r.status_code == 200 and d["ok"] and d["covers"] == [c_ahead], d)
    check("deploy text has the commit and the data step",
          c_ahead in d["text"] and "git merge --ff-only " + c_ahead in d["text"] and "Run the cleanup script" in d["text"], d["text"])
    check("no GitHub -> no issue", d["issue"] is None)
    st = json.load(open(os.path.join(TMP, "data_ai_office.json")))
    check("request persisted", c_ahead in st["deploy_requests"])
    row = next(r for r in ab.order_rows() if r["commit"] == c_ahead)
    check("order still pushed but requested", row["stage"] == "pushed" and row["deploy_request"]["by"] == "CEO")
    t = c.get("/ai-office/").get_data(as_text=True)
    check("board shows Requested", "Requested" in t and "1 requested by the CEO" in t)
    xe = next(p for p in c.get("/ai-office/api/office").get_json()["staff"] if p["id"] == "xe")
    check("3D data: XE item marked requested", xe["items"][0]["requested"] is True and xe["items"][0]["commit"] == c_ahead)
    c.post("/ai-office/deploy/" + c_ahead + "/cancel")
    st = json.load(open(os.path.join(TMP, "data_ai_office.json")))
    check("cancel removes request", c_ahead not in st["deploy_requests"])
    r = c.post("/ai-office/deploy/" + c_ahead)
    check("form deploy redirects to the queue", r.status_code == 302 and r.headers["Location"].endswith("#deploy"))
    r = appmod.app.test_client().post("/ai-office/deploy/" + c_ahead, json={}, headers={"X-Requested-With": "fetch"})
    check("deploy needs password", r.status_code == 401)

    # ---- no git -> unknown, never crashes ----
    ab._git_cache.update(at=0.0, head=None, anc={})
    real = ab._git
    ab._git = lambda *a: (None, "")
    try:
        stages = {r["commit"]: r["stage"] for r in ab.order_rows()}
        check("no git -> unknown stage", set(stages.values()) == {"unknown"}, stages)
        t = c.get("/ai-office/").get_data(as_text=True)
        check("board warns when git unreadable", "could not read its own git checkout" in t)
    finally:
        ab._git = real
        ab._git_cache.update(at=0.0, head=None, anc={})

    # ---- portal card ----
    with c.session_transaction() as s:
        s["portal_authed"] = True
    cat = c.get("/api/apps").get_json()["companies"]
    check("portal has AI Office card", any(a["url"] == "/ai-office/" for g in cat for a in g["apps"]))
finally:
    os.chdir(SRC)
    shutil.rmtree(TMP, ignore_errors=True)

print("\n%d passed, %d failed" % (len(passed), len(failed)))
if failed:
    print("FAILED:", failed)
    sys.exit(1)
