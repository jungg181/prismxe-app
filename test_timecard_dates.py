#!/usr/bin/env python3
"""Separate clock-in / clock-out dates on COA + CM Edit Timecard.
Multi-day edit stores both dates, hours recalc across dates (meal rule
unchanged), overnight same-date still rolls to next day, Patrol already
uses datetime-local for both. Run: python3 test_timecard_dates.py"""
import json, os, shutil, sys, tempfile
SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="tc_dates_test_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith(("data_", "secret_")):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)
card = {"id": "t1", "worker_id": "w1", "site_id": "s1",
        "clock_in": "2026-12-10T09:02:00", "clock_out": "2026-12-10T21:16:00",
        "hours": 11.23, "status": "clocked_out", "reported_hours": 1.0}
for fn in ("data_coa.json", "data_cm.json"):
    with open(os.path.join(TMP, fn), "w") as f:
        json.dump({"sites": [{"id": "s1", "name": "LGES - Arizona", "status": "active"}],
                   "workers": [{"id": "w1", "name": "ji won jung", "status": "active"}],
                   "timecards": [dict(card)], "confirmations": [], "messages": []}, f)
os.environ["PORTAL_PASSWORD"] = ""
sys.path.insert(0, TMP); os.chdir(TMP)
passed, failed = [], []
def check(name, cond, extra=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra and not cond else ""))
import types
for _m in ("cv2", "numpy"):
    sys.modules.setdefault(_m, types.ModuleType(_m))
import app as appmod, coa_bp as cb, cm_bp as mb
c = appmod.app.test_client()

for label, mod, url in (("COA", cb, "/coa/timecards/t1/edit"),
                        ("CM", mb, "/staffing/timecards/t1/edit")):
    r = c.get(url)
    html = r.get_data(as_text=True)
    check(f"{label} edit page 200", r.status_code == 200, r.status_code)
    check(f"{label} has clock-in date", 'name="clock_in_date"' in html and "<h2>Clock in</h2>" in html)
    check(f"{label} has clock-out date", 'name="clock_out_date"' in html and "<h2>Clock out</h2>" in html)
    check(f"{label} grouped layout", html.count('class="tc-group"') == 2 and 'class="tc-groups"' in html)
    check(f"{label} no single Date field", 'name="date"' not in html)
    # multi-day: in Dec 10 09:02, out Dec 14 21:16 = 108.23h - 1 meal = 107.23
    r = c.post(url, data={"worker_id": "w1", "site_id": "s1",
                          "clock_in_date": "2026-12-10", "clock_in": "09:02",
                          "clock_out_date": "2026-12-14", "clock_out": "21:16",
                          "reported_hours": "1.0", "notes": ""})
    t = mod.DB["timecards"][0]
    check(f"{label} multi-day clock_in stored", t["clock_in"] == "2026-12-10T09:02:00", t)
    check(f"{label} multi-day clock_out stored", t["clock_out"] == "2026-12-14T21:16:00", t)
    check(f"{label} multi-day hours 107.23", t["hours"] == 107.23, t["hours"])
    # overnight same date: 19:00 -> 07:00 rolls to next day, 12-1=11h
    c.post(url, data={"worker_id": "w1", "site_id": "s1",
                      "clock_in_date": "2026-12-10", "clock_in": "19:00",
                      "clock_out_date": "2026-12-10", "clock_out": "07:00",
                      "reported_hours": "", "notes": ""})
    t = mod.DB["timecards"][0]
    check(f"{label} overnight rolls next day", t["clock_out"] == "2026-12-11T07:00:00", t)
    check(f"{label} overnight hours 11", t["hours"] == 11.0, t["hours"])

patrol = open(os.path.join(SRC, "templates/patrol/timecard.html")).read()
check("Patrol edit already datetime-local both",
      'id="edit-in"' in patrol and patrol.count('type="datetime-local"') >= 2)
print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
