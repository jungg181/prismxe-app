#!/usr/bin/env python3
"""COA time clock upgrade: QR registration (email + Google), device tokens,
worker <-> supervisor chat, admin password gate, portal cards.

Runs against a throwaway copy of the repo in a temp dir with seeded data,
so it never touches real data files. Run:  python3 test_coa_chat.py"""
import json
import os
import shutil
import sys
import tempfile

SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="coa_chat_test_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith("data_"):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)

SITE = {"id": "2fd3fd9b", "name": "LGES - Arizona", "status": "active"}
with open(os.path.join(TMP, "data_coa.json"), "w") as f:
    json.dump({"sites": [SITE],
               "workers": [{"id": "old1", "name": "Old Worker",
                            "email": "old@x.com", "phone": "", "site_id": "2fd3fd9b",
                            "status": "active"}],
               "timecards": [], "confirmations": []}, f)

os.environ["PORTAL_PASSWORD"] = "pw-test"
os.environ["COA_GOOGLE_CLIENT_ID"] = "cid-test.apps.googleusercontent.com"
for k in ("CM_SHEETS_URL", "EYEPATROL_SHEETS_URL"):
    os.environ.pop(k, None)
sys.path.insert(0, TMP)
os.chdir(TMP)

passed, failed = [], []


def check(name, cond, extra=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)) if extra and not cond else ""))


try:
    import app as appmod
    import coa_bp as cb

    # Google verification is faked (real one calls Google's tokeninfo).
    def fake_verify(cred):
        if cred == "good-google":
            return {"email": "gina@gmail.com", "name": "Gina Google", "sub": "g-123"}
        return None
    cb._verify_google_credential = fake_verify

    c = appmod.app.test_client()

    # ---- blueprints intact ----
    check("all 10 blueprints registered",
          sorted(appmod.app.blueprints) == sorted(
              ["bible", "burner", "checklist", "cm", "coa", "eyepatrol",
               "gauge", "patrol", "patrol_coa", "payroll"]),
          sorted(appmod.app.blueprints))

    # ---- clock page (QR) ----
    t = c.get("/coa/clock?site=2fd3fd9b").get_data(as_text=True)
    check("QR clock page shows the site", "LGES - Arizona" in t)
    check("clock page has Google button script", "accounts.google.com/gsi/client" in t)
    check("clock page no longer lists other workers' emails", "old@x.com" not in t)
    check("clock page has Chat tab", 'data-tab="chat"' in t)

    # ---- email registration ----
    r = c.post("/coa/api/register", json={"name": "Ana Lopez", "email": "Ana@Mail.com",
                                         "phone": "4805550101", "position": "Cleaner",
                                         "site_id": "2fd3fd9b"})
    d = r.get_json()
    check("email register ok", r.status_code == 200 and d["ok"], d)
    ana, ana_tok = d["worker_id"], d["token"]
    w = cb.find("workers", ana)
    check("email stored lower-case", w["email"] == "ana@mail.com", w.get("email"))
    check("token stored only as hash", ana_tok not in json.dumps(cb.DB)
          and len(w["device_tokens"]) == 1)
    check("registered to QR site", w["site_id"] == "2fd3fd9b")

    r = c.post("/coa/api/register", json={"name": "", "email": "bad"})
    check("invalid email rejected", r.status_code == 400)

    # same email on a second phone -> same worker, second token
    d2 = c.post("/coa/api/register", json={"name": "Ana Lopez", "email": "ana@mail.com"}).get_json()
    check("re-register same email = same worker", d2["worker_id"] == ana)
    check("second device token kept", len(cb.find("workers", ana)["device_tokens"]) == 2)

    # existing worker (registered before this upgrade) claims a token by email
    d3 = c.post("/coa/api/register", json={"email": "old@x.com"}).get_json()
    check("existing worker verifies by email", d3["ok"] and d3["worker_id"] == "old1", d3)

    # ---- Google registration ----
    d = c.post("/coa/api/register", json={"google_credential": "good-google",
                                         "site_id": "2fd3fd9b"}).get_json()
    check("google register ok", d["ok"] and d["worker_name"] == "Gina Google", d)
    gina = d["worker_id"]
    check("google sub stored", cb.find("workers", gina).get("google_sub") == "g-123")
    r = c.post("/coa/api/register", json={"google_credential": "forged"})
    check("bad google credential rejected", r.status_code == 400)
    r = c.post("/coa/api/register", json={"name": "Gina", "email": "gina@gmail.com"})
    check("google account cannot be claimed by email only", r.status_code == 400,
          r.get_json())

    # ---- clock in / out still works ----
    r = c.post("/coa/api/clock", json={"worker_id": ana, "action": "clock_in",
                                      "site_id": "2fd3fd9b", "lat": 33.2, "lng": -111.6})
    check("clock in", r.status_code == 200 and r.get_json()["ok"], r.get_json())
    st = c.get("/coa/api/worker-status/" + ana).get_json()
    check("status on shift", st["clocked_in"] is True)
    r = c.post("/coa/api/clock", json={"worker_id": ana, "action": "clock_out",
                                      "reported_hours": "7.5"})
    check("clock out", r.status_code == 200 and r.get_json()["ok"], r.get_json())
    tc = [t for t in cb.DB["timecards"] if t["worker_id"] == ana][-1]
    check("timecard closed with reported hours",
          tc["status"] == "clocked_out" and tc["reported_hours"] == 7.5)

    # ---- worker chat ----
    H = {"X-COA-Worker": ana, "X-COA-Token": ana_tok}
    r = c.get("/coa/api/chat")
    check("chat without token -> 401", r.status_code == 401)
    r = c.get("/coa/api/chat", headers={"X-COA-Worker": ana, "X-COA-Token": "wrong"})
    check("chat with wrong token -> 401", r.status_code == 401)
    r = c.get("/coa/api/chat", headers={"X-COA-Worker": gina, "X-COA-Token": ana_tok})
    check("another worker's token -> 401", r.status_code == 401)
    r = c.post("/coa/api/chat", headers=H, json={"text": "  I forgot to clock out yesterday  "})
    d = r.get_json()
    check("worker sends message", d["ok"] and d["message"]["text"] == "I forgot to clock out yesterday", d)
    r = c.post("/coa/api/chat", headers=H, json={"text": "   "})
    check("empty message rejected", r.status_code == 400)
    long = "x" * 5000
    d = c.post("/coa/api/chat", headers=H, json={"text": long}).get_json()
    check("message capped at 1000 chars", len(d["message"]["text"]) == 1000)

    # ---- admin gate ----
    r = c.get("/coa/chat")
    check("admin inbox redirects to password", r.status_code == 302 and "/coa/chat/login" in r.headers["Location"])
    r = c.post("/coa/chat/" + ana + "/send", json={"text": "hi"})
    check("admin send blocked without password", r.status_code == 401)
    r = c.post("/coa/chat/login", data={"password": "nope", "next": "/coa/chat"})
    check("wrong password rejected", r.status_code == 200 and b"Wrong password" in r.data)
    r = c.post("/coa/chat/login", data={"password": "pw-test", "next": "https://evil.example/"})
    check("login ignores off-site next", r.status_code == 302 and r.headers["Location"].endswith("/coa/chat"))

    # ---- admin chat ----
    t = c.get("/coa/chat").get_data(as_text=True)
    check("inbox lists Ana's thread with last message", "Ana Lopez" in t and "x" * 50 in t)
    check("nav shows unread badge", "nav-chat-badge" in t)
    t = c.get("/coa/chat/" + ana).get_data(as_text=True)
    check("thread shows message", "I forgot to clock out yesterday" in t)
    check("opening thread marks read", cb._admin_unread_total() == 0)
    d = c.post("/coa/chat/" + ana + "/send", json={"text": "No problem — I fixed it to 3:30 PM."}).get_json()
    check("admin replies", d["ok"])
    seq_admin = d["message"]["seq"]
    u = c.get("/coa/api/chat/unread", headers=H).get_json()
    check("worker sees 1 unread", u["unread"] == 1, u)
    d = c.get("/coa/api/chat?after=0", headers=H).get_json()
    check("worker receives reply", any(m["sender"] == "admin" and m["seq"] == seq_admin for m in d["messages"]))
    u = c.get("/coa/api/chat/unread", headers=H).get_json()
    check("reading clears worker unread", u["unread"] == 0, u)
    d = c.get("/coa/api/chat?after=%d" % seq_admin, headers=H).get_json()
    check("after= returns only newer", d["messages"] == [])
    p = c.get("/coa/chat/" + ana + "/poll?after=0").get_json()
    check("admin poll returns thread", len(p["messages"]) == 3, len(p["messages"]))
    r = c.get("/coa/chat/nope")
    check("unknown worker thread 404", r.status_code == 404)
    t = c.get("/coa/chat/" + gina).get_data(as_text=True)
    check("thread with no messages renders", "No messages yet" in t)

    # XSS: stored text is escaped on the admin pages
    c.post("/coa/api/chat", headers=H, json={"text": "<script>alert(1)</script>"})
    t = c.get("/coa/chat/" + ana).get_data(as_text=True)
    check("chat text escaped in thread", "<script>alert(1)</script>" not in t)
    t = c.get("/coa/chat").get_data(as_text=True)
    check("chat text escaped in inbox", "<script>alert(1)</script>" not in t)

    # ---- persistence ----
    with open(os.path.join(TMP, "data_coa.json")) as f:
        saved = json.load(f)
    check("messages persisted to data_coa.json", len(saved.get("messages", [])) == 4,
          len(saved.get("messages", [])))
    check("existing collections kept", all(k in saved for k in ("sites", "workers", "timecards", "confirmations")))

    # ---- portal ----
    with c.session_transaction() as s:
        s["portal_authed"] = True
    cat = c.get("/api/apps").get_json()["companies"]
    coa = next((g for g in cat if g["name"] == "COA"), None)
    names = [a["name"] for a in (coa or {}).get("apps", [])]
    check("portal COA group has Dashboard / Time Clock / Chat",
          coa and {"COA Dashboard", "COA Time Clock", "COA Chat"} <= set(names), names)
    check("no stray 'Coa' card", not any(a["name"] == "Coa" for g in cat for a in g["apps"]))
    check("Payroll portal entry still there", any(a["url"] == "/payroll/" for g in cat for a in g["apps"]))
    check("Android download flag kept", any(a.get("download") for g in cat for a in g["apps"]))

    # ---- dashboard (live board) ----
    c.post("/coa/api/clock", json={"worker_id": gina, "action": "clock_in", "site_id": "2fd3fd9b"})
    old_tc = next(t for t in cb.DB["timecards"] if t["worker_id"] == gina and t["status"] == "clocked_in")
    from datetime import datetime as _dt, timedelta as _td
    old_tc["clock_in"] = (_dt.now() - _td(hours=13)).isoformat(timespec="seconds")
    t = c.get("/coa/").get_data(as_text=True)
    check("dashboard shows live board", "on shift now" in t and "Gina Google" in t and 'data-elapsed="' in t)
    check("dashboard flags 13h open shift", "no clock-out" in t)
    check("dashboard shows pending approval", "waiting for approval" in t)
    check("dashboard lists recent chat", "Ana Lopez" in t)

    # ---- other admin pages still render ----
    for url in ("/coa/", "/coa/timecards", "/coa/workers", "/coa/sites", "/coa/contacts", "/qr-codes"):
        r = c.get(url)
        check("renders " + url, r.status_code == 200, r.status_code)
    for old, new in (("/patrol", "/Hanseong/patrol"), ("/gauge", "/Hanseong/gauge"), ("/cm", "/staffing")):
        r = c.get(old)
        check("legacy redirect " + old, r.status_code == 308 and new in r.headers["Location"])
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("\n%d passed, %d failed" % (len(passed), len(failed)))
if failed:
    print("FAILED:", failed)
    sys.exit(1)
