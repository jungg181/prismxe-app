#!/usr/bin/env python3
"""EyePatrol checkpoints: admin bulk create / rename / turn off / delete
(retire when scanned) / new QR, guard scan page + /api/scan (identity, GPS,
double-scan guard, round progress), rounds board, round length setting,
/patrol-coa/ pages redirect to EyePatrol, existing data kept.
Runs on a temp copy. Run:  python3 test_eyepatrol_checkpoints.py"""
import hashlib
import json
import os
import shutil
import sys
import tempfile

SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="eyepatrol_cp_test_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith(("data_", "secret_")):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)
# Old-format EyePatrol file (no checkpoints keys) must load and keep its rows.
with open(os.path.join(TMP, "data_eyepatrol.json"), "w") as f:
    json.dump({"workers": [{"id": "g1", "name": "Old Guard", "email": "old@x.com"}],
               "punches": [{"id": "p1", "email": "old@x.com", "name": "Old Guard", "type": "in",
                            "ts": "2026-12-01T06:00:00-07:00"}]}, f)
os.environ["ADMIN_PASSWORD_HASH"] = hashlib.sha256(b"testpw").hexdigest()
os.environ.pop("EYEPATROL_SHEETS_URL", None)
sys.path.insert(0, TMP)
os.chdir(TMP)

passed, failed = [], []


def check(name, cond, extra=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra and not cond else ""))


try:
    import app as appmod
    import eyepatrol_bp as ep
    c = appmod.app.test_client()
    D = ep.DB

    check("old data kept on load", len(D["workers"]) == 1 and len(D["punches"]) == 1)
    check("new collections default", D["checkpoints"] == [] and D["scans"] == [] and D["settings"]["round_hours"] == 2)

    # ---- admin gate ----
    r = c.get("/eyepatrol/admin/rounds")
    check("rounds needs login", r.status_code in (302, 303))
    r = c.get("/eyepatrol/admin/checkpoints")
    check("checkpoints needs login", r.status_code in (302, 303))
    r = c.post("/eyepatrol/admin/checkpoints/add", data={"count": "30"})
    check("add needs login", r.status_code in (302, 303) and D["checkpoints"] == [])
    with c.session_transaction() as s:
        s["eyepatrol_admin"] = True

    r = c.get("/eyepatrol/admin/rounds")
    check("rounds empty state", r.status_code == 200 and b"No checkpoints yet" in r.data, r.status_code)
    r = c.get("/eyepatrol/admin/checkpoints")
    check("checkpoints page + quick start", r.status_code == 200 and b"Create checkpoints" in r.data)

    # ---- bulk create ----
    r = c.post("/eyepatrol/admin/checkpoints/add", data={"count": "30"})
    check("bulk create 30", len(D["checkpoints"]) == 30 and r.status_code in (302, 303))
    nos = [cp["no"] for cp in D["checkpoints"]]
    check("numbered 1..30", nos == list(range(1, 31)), nos[:5])
    check("codes unique", len({cp["code"] for cp in D["checkpoints"]}) == 30)
    check("named Checkpoint N", D["checkpoints"][0]["name"] == "Checkpoint 1")
    r = c.post("/eyepatrol/admin/checkpoints/add", data={"count": "500"})
    check("bulk capped at 60", len(D["checkpoints"]) == 90)
    # undo extra via delete (no scans yet -> really deleted)
    for cp in list(D["checkpoints"][30:]):
        c.post(f"/eyepatrol/admin/checkpoints/{cp['id']}/delete")
    check("delete unscanned removes", len(D["checkpoints"]) == 30)
    r = c.post("/eyepatrol/admin/checkpoints/add", data={"name": "Gate 3 — North fence"})
    check("add single", D["checkpoints"][-1]["name"] == "Gate 3 — North fence" and D["checkpoints"][-1]["no"] == 31)

    cp1 = D["checkpoints"][0]
    r = c.post(f"/eyepatrol/admin/checkpoints/{cp1['id']}/edit", json={"name": "Main Gate", "location": "front"})
    check("rename via json", r.get_json()["ok"] and cp1["name"] == "Main Gate" and cp1["location"] == "front")
    r = c.post(f"/eyepatrol/admin/checkpoints/{cp1['id']}/edit", json={"name": "   "})
    check("blank name ignored", cp1["name"] == "Main Gate")
    last = D["checkpoints"][-1]
    c.post(f"/eyepatrol/admin/checkpoints/{last['id']}/edit", json={"active": False})
    check("turn off", last["active"] is False and len(ep.active_checkpoints()) == 30)

    r = c.get("/eyepatrol/admin/checkpoints")
    check("list shows names", b"Main Gate" in r.data and b"Print QR stickers" in r.data)
    r = c.get("/eyepatrol/admin/checkpoints/print")
    check("print sheet has 30 active", r.status_code == 200 and r.data.count(b'class="st"') == 30)
    r = c.get(f"/eyepatrol/cp/{cp1['code']}/qr.png")
    check("qr png", r.status_code in (200, 501) and (r.status_code == 501 or r.data[:4] == b"\x89PNG"), r.status_code)

    # ---- guard scan page ----
    r = c.get(f"/eyepatrol/cp/{cp1['code']}")
    check("scan page public", r.status_code == 200 and b"Main Gate" in r.data and b"eyepatrol_identity" in r.data)
    r = c.get("/eyepatrol/cp/nope")
    check("bad code 404", r.status_code == 404 and b"Sticker not active" in r.data)
    r = c.get(f"/eyepatrol/cp/{last['code']}")
    check("turned-off checkpoint 404", r.status_code == 404)

    r = c.post("/eyepatrol/api/scan", json={"code": cp1["code"]})
    check("scan needs identity", r.status_code == 400 and r.get_json()["error"] == "register")
    r = c.post("/eyepatrol/api/scan", json={"code": "zzz", "name": "A", "email": "a@x.com"})
    check("scan bad code", r.status_code == 404)
    r = c.post("/eyepatrol/api/scan", json={"code": last["code"], "name": "A", "email": "a@x.com"})
    check("scan inactive refused", r.status_code == 404 and D["scans"] == [])

    r = c.post("/eyepatrol/api/scan", json={"code": cp1["code"], "name": "Ana Guard", "email": "ana@x.com",
                                           "lat": 33.24, "lng": -111.6})
    j = r.get_json()
    check("scan ok", r.status_code == 200 and j["ok"] and not j["duplicate"], j)
    check("scan stored w/ gps", len(D["scans"]) == 1 and D["scans"][0]["lat"] == 33.24)
    check("scan ts Arizona", D["scans"][0]["ts"].endswith("-07:00"), D["scans"][0]["ts"])
    check("new guard registered", ep.worker_by_email("ana@x.com") is not None)
    check("progress 1/30", j["done"] == 1 and j["total"] == 30 and len(j["remaining"]) == 29)
    check("not clocked in flag", j["clocked_in"] is False)
    r = c.post("/eyepatrol/api/scan", json={"code": cp1["code"], "name": "Ana Guard", "email": "ANA@x.com"})
    check("double scan merged", r.get_json()["duplicate"] and len(D["scans"]) == 1)
    r = c.post("/eyepatrol/api/scan", json={"code": D["checkpoints"][1]["code"], "name": "Ana Guard",
                                           "email": "ana@x.com", "lat": 999, "lng": 5})
    check("bad gps dropped", D["scans"][-1]["lat"] is None and r.get_json()["done"] == 2)

    # all 30 any order -> round complete
    for cp in reversed(ep.active_checkpoints()):
        j = c.post("/eyepatrol/api/scan", json={"code": cp["code"], "name": "Ben", "email": "ben@x.com"}).get_json()
    check("round complete any order", j["done"] == 30 and j["remaining"] == [], (j["done"], j["total"]))

    # ---- rounds board ----
    r = c.get("/eyepatrol/admin/rounds")
    check("rounds board", r.status_code == 200 and b"ROUND COMPLETE" in r.data and b"Main Gate" in r.data)
    check("12 windows at 2h", r.data.count(b'class="win ') == 12)
    r = c.get("/eyepatrol/admin/rounds?day=2026-01-01&w=3")
    check("past day all missed", r.status_code == 200 and b"30 MISSED" in r.data)

    # ---- settings ----
    c.post("/eyepatrol/admin/settings", data={"round_hours": "3"})
    check("round length 3", ep.round_hours() == 3)
    r = c.get("/eyepatrol/admin/rounds")
    check("8 windows at 3h", r.data.count(b'class="win ') == 8)
    c.post("/eyepatrol/admin/settings", data={"round_hours": "0"})
    check("round length clamped", ep.round_hours() == 0.5)
    c.post("/eyepatrol/admin/settings", data={"round_hours": "2"})

    # ---- delete scanned = retire ----
    c.post(f"/eyepatrol/admin/checkpoints/{cp1['id']}/delete")
    check("scanned checkpoint retired not deleted", ep.find("checkpoints", cp1["id"]) is not None
          and cp1["active"] is False)
    check("scans kept", any(sc["checkpoint_id"] == cp1["id"] for sc in D["scans"]))
    old = D["checkpoints"][1]["code"]
    c.post(f"/eyepatrol/admin/checkpoints/{D['checkpoints'][1]['id']}/new-code")
    check("new QR code", D["checkpoints"][1]["code"] != old)
    check("old sticker dead", c.get(f"/eyepatrol/cp/{old}").status_code == 404)

    # ---- persisted ----
    with open(os.path.join(TMP, "data_eyepatrol.json")) as f:
        disk = json.load(f)
    check("persisted to disk", len(disk["checkpoints"]) == 31 and len(disk["scans"]) == len(D["scans"])
          and len(disk["punches"]) == 1)

    # ---- /patrol-coa/ -> EyePatrol ----
    r = c.get("/patrol-coa/")
    check("patrol-coa redirects", r.status_code == 302 and r.headers["Location"].endswith("/eyepatrol/admin/rounds"),
          (r.status_code, r.headers.get("Location")))
    r = c.get("/patrol-coa")
    check("patrol-coa no slash redirects", r.status_code in (301, 302, 308))
    r = c.get("/patrol-coa/clock")
    check("patrol-coa clock -> eyepatrol clock", r.status_code == 302 and r.headers["Location"].endswith("/eyepatrol/"))
    check("patrol_coa blueprint still registered", "patrol_coa" in appmod.app.blueprints)
    r = c.get("/Hanseong/patrol/")
    check("Hanseong patrol untouched", r.status_code != 302 or "eyepatrol" not in r.headers.get("Location", ""))
    bps = sorted(appmod.app.blueprints)
    check("11 blueprints", all(b in bps for b in ["ai_office", "bible", "burner", "checklist", "cm", "coa",
                                                  "eyepatrol", "gauge", "patrol", "patrol_coa", "payroll"]), bps)

    # ---- sign-up: name + phone + email; no admin link on the clock ----
    r = c.post("/eyepatrol/api/register", json={"name": "Cara", "phone": "480-555-0123", "email": "cara@x.com"})
    check("register ok", r.get_json()["ok"] and ep.worker_by_email("cara@x.com")["phone"] == "4805550123")
    r = c.post("/eyepatrol/api/register", json={"name": "Cara", "phone": "12", "email": "c2@x.com"})
    check("register bad phone", r.status_code == 400 and ep.worker_by_email("c2@x.com") is None)
    r = c.post("/eyepatrol/api/register", json={"name": "", "phone": "4805550123", "email": "c3@x.com"})
    check("register no name", r.status_code == 400)
    r = c.post("/eyepatrol/api/register", json={"name": "Cara", "phone": "4805550123", "email": "nope"})
    check("register bad email", r.status_code == 400)
    r = c.post("/eyepatrol/api/register", json={"name": "Old Guard", "phone": "+1 (602) 555-7788", "email": "OLD@x.com"})
    check("existing guard gets phone, no dup", ep.worker_by_email("old@x.com")["phone"] == "6025557788"
          and sum(1 for w in D["workers"] if w["email"].lower() == "old@x.com") == 1)
    html = c.get("/eyepatrol/").data
    check("clock has phone field", b'id="reg-phone"' in html and b'id="reg-email"' in html and b'id="reg-name"' in html)
    check("no switch user", b"Switch user" not in html and b"switch-link" not in html)
    check("clock has no admin/payroll link", b"ADMIN / PAYROLL" not in html and b"/eyepatrol/admin" not in html)
    r = c.get("/eyepatrol/admin")
    check("admin shows phone", b"(480) 555-0123" in r.data and b"tel:4805550123" in r.data)

    # existing pages still render with tabs
    r = c.get("/eyepatrol/admin")
    check("clock records page + tabs", r.status_code == 200 and b"Rounds" in r.data and b"Checkpoints" in r.data)
    r = c.get("/eyepatrol/")
    check("clock page ok", r.status_code == 200)
except Exception:
    import traceback
    traceback.print_exc()
    failed.append("exception")
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
