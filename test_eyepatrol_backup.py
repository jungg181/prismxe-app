#!/usr/bin/env python3
"""EyePatrol CALL BACKUP: guard sends alert (reason, note, GPS), other
guards see it with distance and answer "I'm coming", caller closes it,
admin sees + resolves, alerts expire, phones only for known guards.
Runs on a temp copy.  Run:  python3 test_eyepatrol_backup.py"""
import hashlib, json, os, shutil, sys, tempfile
SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="eyepatrol_sos_test_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith(("data_", "secret_")):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)
with open(os.path.join(TMP, "data_eyepatrol.json"), "w") as f:
    json.dump({"workers": [
        {"id": "g1", "name": "Ana Ruiz", "email": "ana@x.com", "phone": "4805550001", "last_lat": 33.2400, "last_lng": -111.6000},
        {"id": "g2", "name": "Ben Cole", "email": "ben@x.com", "phone": "4805550002", "last_lat": 33.2410, "last_lng": -111.6000},
        {"id": "g3", "name": "Cy Lo", "email": "cy@x.com"}],
        "punches": [{"id": "p1", "email": "ben@x.com", "name": "Ben Cole", "action": "in", "ts": "2026-12-10T05:00:00-07:00"}]}, f)
os.environ["ADMIN_PASSWORD_HASH"] = hashlib.sha256(b"pw").hexdigest()
os.environ.pop("EYEPATROL_SHEETS_URL", None)
sys.path.insert(0, TMP); os.chdir(TMP)
passed, failed = [], []
def check(n, c, x=""):
    (passed if c else failed).append(n); print(("PASS " if c else "FAIL ") + n + ((" | " + str(x)) if x and not c else ""))
try:
    import app as appmod, eyepatrol_bp as ep
    from datetime import timedelta
    c = appmod.app.test_client(); D = ep.DB
    check("alerts collection default", D["alerts"] == [])
    h = c.get("/eyepatrol/").data.decode()
    check("clock has backup button", "CALL BACKUP" in h and "Need help" in h and "Intruder" in h)

    # ---- installable phone app (PWA) ----
    check("manifest linked", 'rel="manifest" href="/static/eyepatrol/manifest.json"' in h and "apple-touch-icon" in h)
    m = c.get("/static/eyepatrol/manifest.json")
    mj = json.loads(m.data)
    check("manifest valid", mj["start_url"] == "/eyepatrol/" and mj["scope"] == "/eyepatrol/" and mj["display"] == "standalone"
          and {i["sizes"] for i in mj["icons"]} == {"192x192", "512x512"})
    for ic in ("icon-192.png", "icon-512.png", "icon-180.png"):
        r = c.get("/static/eyepatrol/" + ic)
        check("icon " + ic, r.status_code == 200 and r.data[:4] == b"\x89PNG")
    r = c.get("/eyepatrol/sw.js")
    check("service worker in scope", r.status_code == 200 and "javascript" in r.mimetype and b"eyepatrol-v" in r.data)
    check("install card + sw register", "install-btn" in h and "Add to Home Screen" in h and "/eyepatrol/sw.js" in h)

    r = c.post("/eyepatrol/api/alert", json={"email": "nobody@x.com"})
    check("unknown w/o name refused", r.status_code == 400)
    r = c.post("/eyepatrol/api/alert", json={"email": "ana@x.com", "reason": "Intruder", "note": "Man at north fence",
                                             "lat": 33.2400, "lng": -111.6000})
    j = r.get_json()
    check("alert sent", j["ok"] and j["alert"]["reason"] == "Intruder" and len(D["alerts"]) == 1)
    check("contacts: others with phone, on-duty first", [g["name"] for g in j["guards"]] == ["Ben Cole"] and j["guards"][0]["on_duty"])
    check("alert ts AZ", D["alerts"][0]["ts"].endswith("-07:00"))
    r = c.post("/eyepatrol/api/alert", json={"email": "ana@x.com", "reason": "Medical", "lat": 33.25, "lng": -111.6})
    check("second tap updates same alert", len(D["alerts"]) == 1 and D["alerts"][0]["reason"] == "Medical" and D["alerts"][0]["lat"] == 33.25)
    c.post("/eyepatrol/api/alert", json={"email": "ana@x.com", "reason": "Intruder", "lat": 33.2400, "lng": -111.6000})

    j = c.get("/eyepatrol/api/alerts?email=ben@x.com").get_json()
    a = j["alerts"][0]
    check("ben sees alert", len(j["alerts"]) == 1 and not a["mine"] and a["name"] == "Ana Ruiz" and a["phone"] == "4805550001")
    check("distance ~111 m", a["dist_m"] is not None and 100 <= a["dist_m"] <= 120, a["dist_m"])
    j = c.get("/eyepatrol/api/alerts?email=ana@x.com").get_json()
    check("ana sees it as mine", j["alerts"][0]["mine"])
    j = c.get("/eyepatrol/api/alerts?email=stranger@x.com").get_json()
    check("stranger gets nothing", j["alerts"] == [] and "guards" not in j)

    aid = D["alerts"][0]["id"]
    j = c.post(f"/eyepatrol/api/alert/{aid}/respond", json={"email": "ben@x.com"}).get_json()
    check("ben coming", j["ok"] and j["alert"]["responders"] == ["Ben Cole"] and j["alert"]["coming"])
    c.post(f"/eyepatrol/api/alert/{aid}/respond", json={"email": "BEN@x.com"})
    check("respond once", len(D["alerts"][0]["responders"]) == 1)
    check("respond unknown refused", c.post(f"/eyepatrol/api/alert/{aid}/respond", json={"email": "z@x.com"}).status_code == 404)
    j = c.get("/eyepatrol/api/alerts?email=ana@x.com").get_json()
    check("caller sees who is coming", j["alerts"][0]["responders"] == ["Ben Cole"])

    # admin
    with c.session_transaction() as s: s["eyepatrol_admin"] = True
    for u in ("/eyepatrol/admin/rounds", "/eyepatrol/admin/guards", "/eyepatrol/admin/timecards", "/eyepatrol/admin"):
        h = c.get(u).data.decode()
        check("admin banner " + u, "BACKUP NEEDED — Ana Ruiz" in h and "Coming: Ben Cole" in h)
    check("admin ids", c.get("/eyepatrol/admin/alerts/ids").get_json()["ids"] == [aid])

    r = c.post(f"/eyepatrol/api/alert/{aid}/resolve", json={"email": "ben@x.com"})
    check("only caller closes", r.status_code == 403 and D["alerts"][0]["status"] == "open")
    r = c.post(f"/eyepatrol/api/alert/{aid}/resolve", json={"email": "ana@x.com"})
    check("caller closes", r.get_json()["ok"] and D["alerts"][0]["status"] == "resolved")
    check("closed gone", c.get("/eyepatrol/api/alerts?email=ben@x.com").get_json()["alerts"] == [])
    check("history kept", len(D["alerts"]) == 1)

    # new alert, admin resolves
    c.post("/eyepatrol/api/alert", json={"email": "ben@x.com", "reason": "Fire / smoke"})
    a2 = D["alerts"][-1]
    check("new alert after close", len(D["alerts"]) == 2 and a2.get("lat") is None)
    r = c.post(f"/eyepatrol/admin/alerts/{a2['id']}/resolve", data={"back": "/eyepatrol/admin/rounds"})
    check("admin resolve", a2["status"] == "resolved" and a2["resolved_by"] == "admin" and r.headers["Location"].endswith("/eyepatrol/admin/rounds"))
    c.post("/eyepatrol/api/alert", json={"email": "ana@x.com", "reason": "Need help"})
    D["alerts"][-1]["ts"] = (ep.local_now() - timedelta(minutes=61)).isoformat()
    check("expires after 60 min", ep.open_alerts() == [])
    with c.session_transaction() as s: s.clear()
    check("admin resolve needs login", c.post(f"/eyepatrol/admin/alerts/{a2['id']}/resolve").status_code in (302, 303))
    with open(os.path.join(TMP, "data_eyepatrol.json")) as f:
        check("persisted", len(json.load(f)["alerts"]) == 3)
except Exception:
    import traceback; traceback.print_exc(); failed.append("exception")
finally:
    shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{len(passed)} passed, {len(failed)} failed"); sys.exit(1 if failed else 0)
