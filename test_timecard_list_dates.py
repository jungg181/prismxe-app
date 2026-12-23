#!/usr/bin/env python3
"""Clock-out date column on COA Timecards list: both dates inline-editable,
autosave recalculates across dates, night roll + guards kept, CM list
already shows date+time for both. Run with staging venv python."""
import json, os, shutil, sys, tempfile
SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="tc_list_dates_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith(("data_", "secret_")):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)
card = {"id": "t1", "worker_id": "w1", "site_id": "s1",
        "clock_in": "2026-12-10T09:02:00", "clock_out": "2026-12-10T21:16:00",
        "hours": 11.23, "status": "clocked_out", "reported_hours": 1.0,
        "clock_in_lat": 33.2884, "clock_in_lng": -111.5610,
        "clock_out_lat": 33.4208, "clock_out_lng": -111.7088}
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
import app as appmod, coa_bp as cb
c = appmod.app.test_client()

r = c.get("/coa/timecards")
html = r.get_data(as_text=True)
check("COA list 200", r.status_code == 200, r.status_code)
for col in ("Worker", "Jobsite", "Clock-in date", "In", "Clock-out date",
            "Out", "Hours", "Status", "GPS", "Actions"):
    check(f"column {col}", f"<th>{col}</th>" in html)
check("column order", html.index("Clock-in date") < html.index("<th>In</th>")
      < html.index("Clock-out date") < html.index("<th>Out</th>"))
check("in date input value", 'name="clock_in_date" value="2026-12-10"' in html)
check("out date input value", 'name="clock_out_date" value="2026-12-10"' in html)
check("no single Date input", 'name="date"' not in html)

def save(**kw):
    body = {"clock_in_date": "2026-12-10", "clock_in": "09:02",
            "clock_out_date": "2026-12-10", "clock_out": "21:16"}
    body.update(kw)
    return c.post("/coa/timecards/t1/times", json=body)

# multi-day across dates: Dec 10 09:02 -> Dec 14 21:16 = 108.23 - 1 meal
r = save(clock_out_date="2026-12-14"); d = r.get_json()
t = cb.DB["timecards"][0]
check("multi-day ok", d["ok"] and t["clock_out"] == "2026-12-14T21:16:00", d)
check("multi-day hours 107.23", d["hours"] == 107.23, d)
check("multi-day note +4 days", d["clock_out_note"] == "+4 days", d)
check("multi-day out date echoed", d["clock_out_date"] == "2026-12-14", d)
r = c.get("/coa/timecards"); html = r.get_data(as_text=True)
check("list shows out date + note", 'name="clock_out_date" value="2026-12-14"' in html
      and "+4 days" in html)

# night shift same date rolls to next day, out date input follows
r = save(clock_in="19:00", clock_out="07:00"); d = r.get_json()
t = cb.DB["timecards"][0]
check("night rolls", t["clock_out"] == "2026-12-11T07:00:00" and d["hours"] == 11.0, d)
check("night note/echo", d["clock_out_note"] == "next day"
      and d["clock_out_date"] == "2026-12-11", d)

# explicit next-day out date with earlier time is taken as-is
r = save(clock_in="19:00", clock_out_date="2026-12-11", clock_out="07:00")
d = r.get_json(); t = cb.DB["timecards"][0]
check("explicit out date as-is", d["ok"] and t["clock_out"] == "2026-12-11T07:00:00", d)

# guards
r = save(clock_out_date="2026-12-09"); d = r.get_json()
check("out before in refused", r.status_code == 400 and not d["ok"], d)
r = save(clock_in="00:00", clock_out="23:59"); d = r.get_json()
check("same-date >20h refused", r.status_code == 400 and not d["ok"], d)
r = save(clock_out_date="bogus"); d = r.get_json()
check("bad out date refused", r.status_code == 400 and "clock-out date" in d["error"], d)

# blank out = still on shift, out date cleared
r = save(clock_out="", clock_out_date=""); d = r.get_json()
t = cb.DB["timecards"][0]
check("blank out on shift", d["ok"] and t["clock_out"] is None
      and t["status"] == "clocked_in" and d["clock_out_date"] == "", d)

# old payload (worker day list) still works
r = c.post("/coa/timecards/t1/times",
           json={"date": "2026-12-10", "clock_in": "09:02", "clock_out": "21:16"})
d = r.get_json()
check("legacy date payload ok", d["ok"] and d["hours"] == 11.23, d)

# CM list already shows date+time for in and out
r = c.get("/staffing/timecards"); html = r.get_data(as_text=True)
check("CM list 200", r.status_code == 200, r.status_code)
check("CM shows in date+time", "12/10 09:02 AM" in html, html[:200])
check("CM shows out date+time", "12/10 09:16 PM" in html)

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
