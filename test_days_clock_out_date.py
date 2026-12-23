#!/usr/bin/env python3
"""Clock-Out Date column in payroll Days list: shown after Clock-Out,
defaults to stored/next-day/same-day, blank with no out; editable,
hours recalc across dates (overnight + multi-day)."""
import json, os, shutil, sys, tempfile, types
SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="days_out_date_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith(("data_", "secret_")):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)
entries = [
    # overnight, no stored out date -> shows next day
    {"id": "e1", "company": "Hanseong", "employee": "Luis Diaz",
     "date": "2026-12-21", "payroll_hours": 12.0, "meal_break": True,
     "clock_in": "18:52", "clock_out": "6:58", "clock_out_date": None,
     "payroll_link": "", "gross_hours": None, "site": "", "notes": ""},
    # same-day -> shows the day itself
    {"id": "e2", "company": "Hanseong", "employee": "Luis Diaz",
     "date": "2026-12-20", "payroll_hours": 11.0, "meal_break": True,
     "clock_in": "7:00", "clock_out": "19:00", "clock_out_date": None,
     "payroll_link": "", "gross_hours": None, "site": "", "notes": ""},
    # stored multi-day out date
    {"id": "e3", "company": "Hanseong", "employee": "Luis Diaz",
     "date": "2026-12-17", "payroll_hours": 12.0, "meal_break": True,
     "clock_in": "19:06", "clock_out": "7:00",
     "clock_out_date": "2026-12-18",
     "payroll_link": "", "gross_hours": None, "site": "", "notes": ""},
]
db = {"companies": [{"name": "Hanseong", "slug": "hanseong", "active": True}],
      "rates": [{"id": "r1", "name": "Luis Diaz", "company": "Hanseong",
                 "staffing": 30, "billing": 50, "billing_night": 54,
                 "position": "Foreman", "shift": "7PM-7AM"}],
      "entries": entries, "expenses": [], "settings": {}, "aliases": {},
      "variances": [], "jobsites": [], "jobsite_costs": [], "invoices": [],
      "payroll_review_tokens": [], "payroll_corrections": [],
      "paid_markers": [], "job_names": [], "advances": [],
      "commissions": [], "employee_status": {}}
with open(os.path.join(TMP, "data_payroll.json"), "w") as f:
    json.dump(db, f)
for fn in ("data_coa.json", "data_cm.json"):
    with open(os.path.join(TMP, fn), "w") as f:
        json.dump({"sites": [], "workers": [], "timecards": [],
                   "confirmations": [], "messages": []}, f)
os.environ["PORTAL_PASSWORD"] = ""
sys.path.insert(0, TMP); os.chdir(TMP)
for _m in ("cv2", "numpy"):
    sys.modules.setdefault(_m, types.ModuleType(_m))
passed, failed = [], []
def check(name, cond, extra=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name +
          ((" | " + str(extra)) if extra and not cond else ""))
import app as appmod, payroll_bp as pb
c = appmod.app.test_client()
Q = "?from=2026-12-14&to=2026-12-27"
r = c.get("/payroll/hanseong" + Q)
html = r.get_data(as_text=True)
check("page 200", r.status_code == 200, r.status_code)
for col in ("Clock-In Date", "Day", "Clock-In", "Clock-Out",
            "Clock-Out Date", "Meal", "Hours", "Paid", "Payroll-Link"):
    check(f"column {col}", f"<th>{col}</th>" in html or
          f'<th class="num">{col}</th>' in html)
check("column order", html.index("Clock-In Date") < html.index("<th>Clock-In</th>")
      < html.index("<th>Clock-Out</th>") < html.index("Clock-Out Date")
      < html.index("<th>Meal</th>"))
check("overnight shows next day",
      'name="clock_out_date" form="hrs-e1" type="date" value="2026-12-22"' in html)
check("same-day shows same day",
      'name="clock_out_date" form="hrs-e2" type="date" value="2026-12-20"' in html)
check("stored date shown",
      'name="clock_out_date" form="hrs-e3" type="date" value="2026-12-18"' in html)
check("blank row blank date", 'type="date" value=""' in html)
check("uniform date width", html.count('name="clock_out_date"') >= 14
      and 'style="width:150px"' in html)
check("js syncOutDate", "function syncOutDate" in html
      and "dayDiff(inDate, outDate)" in html)

def entry(eid):
    return next(e for e in pb.DB["entries"] if e["id"] == eid)

def save(eid, **kw):
    body = {"payroll_hours": "12.0", "clock_in": "18:52",
            "clock_out": "6:58", "clock_out_date": "2026-12-22",
            "meal_break": "1", "payroll_link": ""}
    body.update(kw)
    return c.post(f"/payroll/hanseong/entries/{eid}/hours" + Q, data=body,
                  headers={"X-Requested-With": "fetch"})

# unchanged save keeps overnight date + hours (no silent recalc)
r = save("e1"); check("unchanged ok", r.get_json()["ok"])
check("unchanged date stored", entry("e1")["clock_out_date"] == "2026-12-22",
      entry("e1"))
check("unchanged hours", entry("e1")["payroll_hours"] == 12.0)

# multi-day: move out date +2 more days -> hours follow span
# Dec 21 18:52 -> Dec 24 06:58 = 60.1h - 1 meal = 59.1
r = save("e1", clock_out_date="2026-12-24")
check("multi-day ok", r.get_json()["ok"])
check("multi-day date", entry("e1")["clock_out_date"] == "2026-12-24")
check("multi-day hours 59.1", entry("e1")["payroll_hours"] == 59.1,
      entry("e1")["payroll_hours"])

# back to next day
r = save("e1", clock_out_date="2026-12-22")
check("back overnight hours 11.1", entry("e1")["payroll_hours"] == 11.1,
      entry("e1")["payroll_hours"])  # 12.1 - 1 meal

# same-day entry: explicit same date stored as None, hours untouched
r = save("e2", payroll_hours="11.0", clock_in="7:00", clock_out="19:00",
         clock_out_date="2026-12-20")
check("same-day stored None", entry("e2")["clock_out_date"] is None,
      entry("e2"))
check("same-day hours kept", entry("e2")["payroll_hours"] == 11.0)

# same-day -> overnight by date edit: Dec20 07:00 -> Dec21 19:00 = 36-1
r = save("e2", payroll_hours="11.0", clock_in="7:00", clock_out="19:00",
         clock_out_date="2026-12-21")
check("date edit hours 35", entry("e2")["payroll_hours"] == 35.0,
      entry("e2")["payroll_hours"])
check("date edit stored", entry("e2")["clock_out_date"] == "2026-12-21")

# out date before clock-in date is ignored (derived instead)
r = save("e2", payroll_hours="35.0", clock_in="7:00", clock_out="19:00",
         clock_out_date="2026-12-19")
check("past date ignored", entry("e2")["clock_out_date"] in (None, "2026-12-21"),
      entry("e2")["clock_out_date"])

# clearing clock-out clears the date
r = save("e3", payroll_hours="12.0", clock_in="19:06", clock_out="",
         clock_out_date="2026-12-18")
check("no out -> no date", entry("e3")["clock_out_date"] is None,
      entry("e3"))

# new day via add-day-hours with explicit out date
r = c.post("/payroll/hanseong/entries/add-day-hours" + Q, data={
    "employee": "Luis Diaz", "date": "2026-12-23",
    "payroll_hours": "0", "clock_in": "19:00", "clock_out": "7:00",
    "clock_out_date": "2026-12-25", "meal_break": "1",
    "payroll_link": ""}, headers={"X-Requested-With": "fetch"})
new = [e for e in pb.DB["entries"] if e["date"] == "2026-12-23"]
check("new multi-day created", len(new) == 1 and
      new[0]["clock_out_date"] == "2026-12-25", new)
check("new multi-day hours 35", new and new[0]["payroll_hours"] == 35.0,
      new and new[0]["payroll_hours"])

# helpers
check("effective blank", pb._effective_out_date("2026-12-21", "18:52", "", None) == "")
check("span overnight", pb._span_hours("2026-12-21", "18:52", "6:58",
                                       "2026-12-22", True) == 11.1)
print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
