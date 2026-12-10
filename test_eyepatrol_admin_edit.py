#!/usr/bin/env python3
"""EyePatrol Guards (cards, edit name/phone/email carrying history) and
Timecards (inline in/out edits, add shift, next-day, reopen, overlap guard,
delete, guard day list). Runs on a temp copy.
Run:  python3 test_eyepatrol_admin_edit.py"""
import hashlib
import json
import os
import shutil
import sys
import tempfile

SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="eyepatrol_edit_test_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith(("data_", "secret_")):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)
with open(os.path.join(TMP, "data_eyepatrol.json"), "w") as f:
    json.dump({"workers": [{"id": "g1", "name": "Ana Ruiz", "email": "ana@x.com", "phone": "4805550001"},
                           {"id": "g2", "name": "Ben Cole", "email": "ben@x.com"}],
               "punches": [
                   {"id": "p1", "email": "ana@x.com", "name": "Ana Ruiz", "action": "in", "ts": "2026-12-07T06:00:00-07:00"},
                   {"id": "p2", "email": "ana@x.com", "name": "Ana Ruiz", "action": "out", "ts": "2026-12-07T14:30:00-07:00"},
                   {"id": "p3", "email": "ana@x.com", "name": "Ana Ruiz", "action": "in", "ts": "2026-12-08T22:00:00-07:00"},
                   {"id": "p4", "email": "ana@x.com", "name": "Ana Ruiz", "action": "out", "ts": "2026-12-09T06:00:00-07:00"},
                   {"id": "p5", "email": "ben@x.com", "name": "Ben Cole", "action": "in", "ts": "2026-12-08T07:00:00-07:00"}],
               "checkpoints": [], "scans": [{"id": "s1", "checkpoint_id": "c", "email": "ana@x.com", "name": "Ana Ruiz",
                                             "ts": "2026-12-07T07:00:00-07:00"}],
               "settings": {"round_hours": 2}}, f)
os.environ["ADMIN_PASSWORD_HASH"] = hashlib.sha256(b"pw").hexdigest()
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
    P = lambda pid: ep.find("punches", pid)

    for u in ("/eyepatrol/admin/guards", "/eyepatrol/admin/timecards"):
        check("login required " + u, c.get(u).status_code in (302, 303))
    check("save needs login", c.post("/eyepatrol/admin/timecards/save", json={}).status_code in (302, 303))
    with c.session_transaction() as s:
        s["eyepatrol_admin"] = True

    # ---- guards ----
    r = c.get("/eyepatrol/admin/guards")
    h = r.data.decode()
    check("guards page", r.status_code == 200 and "Ana Ruiz" in h and "Ben Cole" in h and "(480) 555-0001" in h)
    check("ben on duty card", "On duty since" in h)
    check("tabs", "Timecards" in h and "Guards" in h and "Rounds" in h)
    r = c.get("/eyepatrol/admin/guards?q=480")
    check("search phone", "Ana Ruiz" in r.data.decode() and "Ben Cole" not in r.data.decode())
    r = c.post("/eyepatrol/admin/guards/g1/edit", data={"name": "Ana R. Ruiz", "phone": "602 555 9999", "email": "ana.r@x.com"})
    w = ep.find("workers", "g1")
    check("guard edit saved", w["name"] == "Ana R. Ruiz" and w["phone"] == "6025559999" and w["email"] == "ana.r@x.com")
    check("punches follow new email", all(P(x)["email"] == "ana.r@x.com" and P(x)["name"] == "Ana R. Ruiz" for x in ("p1", "p2", "p3", "p4")))
    check("scans follow new email", D["scans"][0]["email"] == "ana.r@x.com")
    check("others untouched", P("p5")["email"] == "ben@x.com")
    r = c.post("/eyepatrol/admin/guards/g2/edit", data={"name": "Ben", "phone": "", "email": "ana.r@x.com"})
    check("duplicate email refused", ep.find("workers", "g2")["email"] == "ben@x.com" and "already+belongs" in r.headers["Location"])
    r = c.post("/eyepatrol/admin/guards/g2/edit", data={"name": "Ben", "phone": "12", "email": "ben@x.com"})
    check("bad phone refused", ep.find("workers", "g2")["name"] == "Ben Cole")
    c.post("/eyepatrol/admin/workers/add", data={"name": "Cara", "phone": "4805551234", "email": "cara@x.com",
                                                 "back": "/eyepatrol/admin/guards"})
    check("add guard w/ phone", ep.worker_by_email("cara@x.com")["phone"] == "4805551234")

    # ---- timecards list ----
    r = c.get("/eyepatrol/admin/timecards?from=2026-12-01&to=2026-12-10")
    h = r.data.decode()
    check("timecards list", r.status_code == 200 and h.count('data-in="') == 3, h.count('data-in="'))
    check("overnight shown next day", "next day" in h)
    check("total", '<td id="total">16.5</td>' in h, h[h.find('id="total"'):h.find('id="total"') + 30])

    # edit times
    r = c.post("/eyepatrol/admin/timecards/save", json={"in_id": "p1", "out_id": "p2", "date": "2026-12-07",
                                                        "clock_in": "05:30", "clock_out": "14:00"})
    j = r.get_json()
    check("edit ok", j["ok"] and j["hours"] == 8.5, j)
    check("ts rewritten AZ", P("p1")["ts"] == "2026-12-07T05:30:00-07:00" and P("p2")["ts"] == "2026-12-07T14:00:00-07:00")
    check("edit history", P("p1")["edits"][0]["ts_before"] == "2026-12-07T06:00:00-07:00")
    # next day
    j = c.post("/eyepatrol/admin/timecards/save", json={"in_id": "p1", "out_id": "p2", "date": "2026-12-07",
                                                        "clock_in": "20:00", "clock_out": "04:00"}).get_json()
    check("out < in = next day", j["ok"] and j["next_day"] and P("p2")["ts"].startswith("2026-12-08T04:00"))
    # overlap with p3/p4 shift (12-08 22:00 .. 12-09 06:00)
    r = c.post("/eyepatrol/admin/timecards/save", json={"in_id": "p1", "out_id": "p2", "date": "2026-12-08",
                                                        "clock_in": "21:00", "clock_out": "23:00"})
    check("overlap refused", r.status_code == 400 and "Overlaps" in r.get_json()["error"])
    check("overlap left data alone", P("p1")["ts"].startswith("2026-12-07T20:00"))
    r = c.post("/eyepatrol/admin/timecards/save", json={"in_id": "p1", "date": "2026-12-07", "clock_in": "", "clock_out": "1"})
    check("no in time refused", r.status_code == 400)
    r = c.post("/eyepatrol/admin/timecards/save", json={"in_id": "nope", "date": "2026-12-07", "clock_in": "08:00"})
    check("missing shift 404", r.status_code == 404)

    # add a shift for Ben on an empty day
    n0 = len(D["punches"])
    j = c.post("/eyepatrol/admin/timecards/save", json={"worker_id": "g2", "date": "2026-12-05",
                                                        "clock_in": "07:00", "clock_out": "15:15"}).get_json()
    check("add shift", j["ok"] and j["hours"] == 8.25 and len(D["punches"]) == n0 + 2)
    newin = ep.find("punches", j["in_id"])
    check("added punches marked admin", newin["source"] == "admin" and newin["email"] == "ben@x.com")
    r = c.post("/eyepatrol/admin/timecards/save", json={"worker_id": "g2", "date": "2026-12-09",
                                                       "clock_in": "08:00", "clock_out": "10:00"})
    check("cannot add after open shift", r.status_code == 400)
    r = c.post("/eyepatrol/admin/timecards/save", json={"worker_id": "zz", "date": "2026-12-05", "clock_in": "07:00"})
    check("unknown guard", r.status_code == 400)

    # close Ben's open shift then reopen
    j = c.post("/eyepatrol/admin/timecards/save", json={"in_id": "p5", "date": "2026-12-08",
                                                        "clock_in": "07:00", "clock_out": "15:00"}).get_json()
    check("close open shift", j["ok"] and j["out_id"] and not j["open"])
    out_id = j["out_id"]
    j = c.post("/eyepatrol/admin/timecards/save", json={"in_id": "p5", "out_id": out_id, "date": "2026-12-08",
                                                        "clock_in": "07:00", "clock_out": ""}).get_json()
    check("reopen removes out", j["ok"] and j["open"] and ep.find("punches", out_id) is None)
    check("reopen logged", any("out removed" in str(e.get("ts_before")) for e in P("p5")["edits"]))

    # guard day list
    r = c.get("/eyepatrol/admin/timecards?guard=g2&from=2026-12-01&to=2026-12-07")
    h = r.data.decode()
    check("day list 7 days", h.count('data-date="') == 7, h.count('data-date="'))
    check("day list has + shift", "+ shift" in h and "Ben Cole" in h)
    check("day list one filled", h.count('data-in="') == 1)
    check("guard day total", '<td id="total">8.25</td>' in h)
    r = c.get("/eyepatrol/admin/timecards?guard=g2")
    check("default this week", r.status_code == 200 and r.data.decode().count('data-date="') >= 7)

    # delete shift
    r = c.post("/eyepatrol/admin/timecards/delete", data={"in_id": j["in_id"], "out_id": "",
                                                         "back": "/eyepatrol/admin/timecards?guard=g2"})
    check("delete shift", P("p5") is None and r.headers["Location"].endswith("/eyepatrol/admin/timecards?guard=g2"))
    r = c.post("/eyepatrol/admin/timecards/delete", data={"in_id": "x", "back": "https://evil.com"})
    check("no open redirect", "evil" not in r.headers["Location"])

    with open(os.path.join(TMP, "data_eyepatrol.json")) as f:
        disk = json.load(f)
    check("persisted", any(p.get("source") == "admin" for p in disk["punches"])
          and disk["workers"][0]["email"] == "ana.r@x.com")
    check("payroll still renders", c.get("/eyepatrol/payroll?start=2026-12-07").status_code == 200)
    check("records page renders", c.get("/eyepatrol/admin").status_code == 200)
except Exception:
    import traceback
    traceback.print_exc()
    failed.append("exception")
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
