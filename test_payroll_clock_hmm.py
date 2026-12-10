#!/usr/bin/env python3
"""Open work 8a: payroll clock times are stored and shown as H:MM.

- Legacy bare-hour values ("7", "19", "3") display as "7:00" in the Days
  list and the employee / history tables; nothing is rewritten on render.
- Saving a bare hour from the Days list stores "H:MM" (edit + new day).
- Non-bare values ("6:30 AM", "7:02") are never changed.
- Hours are unchanged by the format change.
- normalize_payroll_clock_times.py: dry run writes nothing; --apply backs
  up and rewrites only bare-hour values.

Runs against a throwaway copy of the repo in a temp dir. Run:
    python3 test_payroll_clock_hmm.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="payroll_hmm_test_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith("data_"):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)

SEED = {
    "companies": [{"name": "M-Solution", "slug": "m-solution", "prefix": "MS",
                   "vendor": "M", "ship_to": "AZ", "category": "Staffing"}],
    "rates": [{"id": "r1", "name": "Pat Doe", "company": "M-Solution",
               "staffing": 30.0, "billing": 40.0}],
    "entries": [
        {"id": "e1", "company": "M-Solution", "employee": "Pat Doe",
         "date": "2026-10-20", "payroll_hours": 8.0, "clock_in": "9",
         "clock_out": "18", "clock_out_date": None, "gross_hours": None,
         "site": "", "notes": ""},
        {"id": "e2", "company": "M-Solution", "employee": "Pat Doe",
         "date": "2026-10-21", "payroll_hours": 7.0, "clock_in": "19",
         "clock_out": "3", "clock_out_date": "2026-10-22", "gross_hours": None,
         "site": "", "notes": ""},
        {"id": "e3", "company": "M-Solution", "employee": "Pat Doe",
         "date": "2026-10-22", "payroll_hours": 8.0, "clock_in": "6:30 AM",
         "clock_out": "3:00 PM", "clock_out_date": None, "gross_hours": None,
         "site": "", "notes": ""},
    ],
    "expenses": [], "settings": {}, "aliases": {}, "variances": {},
    "jobsites": [], "jobsite_costs": [],
}
DATA = os.path.join(TMP, "data_payroll.json")
with open(DATA, "w") as f:
    json.dump(SEED, f)
for k in ("CM_SHEETS_URL",):
    os.environ.pop(k, None)
sys.path.insert(0, TMP)
os.chdir(TMP)

passed, failed = [], []


def check(name, cond, extra=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)) if extra and not cond else ""))


try:
    import payroll_bp as pb

    # ---- helper ----
    n = pb._norm_clock
    check("7 -> 7:00", n("7") == "7:00")
    check("19 -> 19:00", n("19") == "19:00")
    check("' 3 ' -> 3:00", n(" 3 ") == "3:00")
    check("7 pm -> 7:00 PM", n("7 pm") == "7:00 PM")
    check("7:02 unchanged", n("7:02") == "7:02")
    check("6:30 AM unchanged", n("6:30 AM") == "6:30 AM")
    check("blank unchanged", n("") == "" and n(None) == "")
    check("24 unchanged (not an hour)", n("24") == "24")
    check("calendar parser reads normalized value", pb._parse_time12(n("19")) == 19 * 60)

    from flask import Flask
    app = Flask(__name__, template_folder=os.path.join(TMP, "templates"))
    app.secret_key = "t"
    app.register_blueprint(pb.bp, url_prefix="/payroll")
    c = app.test_client()

    # ---- display: legacy values show as H:MM, stored values untouched ----
    t = c.get("/payroll/m-solution?from=2026-10-19&to=2026-10-25").get_data(as_text=True)
    check("Days list shows 9:00", 'value="9:00"' in t)
    check("Days list shows 18:00", 'value="18:00"' in t)
    check("Days list shows 19:00 / 3:00", 'value="19:00"' in t and 'value="3:00"' in t)
    check("no bare value=\"9\" left", 'value="9"' not in t and 'value="19"' not in t)
    check("6:30 AM still shown as is", 'value="6:30 AM"' in t)
    check("render does not rewrite storage",
          pb.DB["entries"][0]["clock_in"] == "9" and pb.DB["entries"][1]["clock_out"] == "3")

    # ---- save: edit an existing day with bare hours ----
    r = c.post("/payroll/m-solution/entries/e1/hours?from=2026-10-19&to=2026-10-25",
               data={"payroll_hours": "8", "clock_in": "7", "clock_out": "16"},
               follow_redirects=True)
    e1 = next(e for e in pb.DB["entries"] if e["id"] == "e1")
    check("edit saves 7:00 / 16:00", (e1["clock_in"], e1["clock_out"]) == ("7:00", "16:00"),
          (e1["clock_in"], e1["clock_out"]))
    check("edit keeps hours", e1["payroll_hours"] == 8.0, e1["payroll_hours"])

    # ---- save: unchanged legacy value re-saved -> normalized, out date kept ----
    r = c.post("/payroll/m-solution/entries/e2/hours?from=2026-10-19&to=2026-10-25",
               data={"payroll_hours": "7", "clock_in": "19", "clock_out": "3"},
               follow_redirects=True)
    e2 = next(e for e in pb.DB["entries"] if e["id"] == "e2")
    check("legacy re-save -> 19:00 / 3:00", (e2["clock_in"], e2["clock_out"]) == ("19:00", "3:00"),
          (e2["clock_in"], e2["clock_out"]))
    check("overnight clock_out_date kept", e2["clock_out_date"] == "2026-10-22", e2["clock_out_date"])
    check("overnight hours kept", e2["payroll_hours"] == 7.0)

    # ---- save: new day from the Days list ----
    r = c.post("/payroll/m-solution/entries/add-day-hours?from=2026-10-19&to=2026-10-25",
               data={"employee": "Pat Doe", "date": "2026-10-23", "payroll_hours": "8",
                     "clock_in": "8", "clock_out": "17"}, follow_redirects=True)
    e4 = next((e for e in pb.DB["entries"] if e["date"] == "2026-10-23"), None)
    check("new day saves 8:00 / 17:00",
          e4 is not None and (e4["clock_in"], e4["clock_out"]) == ("8:00", "17:00"),
          e4 and (e4["clock_in"], e4["clock_out"]))

    # ---- non-bare value never changed on save ----
    r = c.post("/payroll/m-solution/entries/e3/hours?from=2026-10-19&to=2026-10-25",
               data={"payroll_hours": "8", "clock_in": "6:30 AM", "clock_out": "3:00 PM"},
               follow_redirects=True)
    e3 = next(e for e in pb.DB["entries"] if e["id"] == "e3")
    check("6:30 AM / 3:00 PM kept", (e3["clock_in"], e3["clock_out"]) == ("6:30 AM", "3:00 PM"))

    # ---- one-time cleanup script ----
    script = os.path.join(TMP, "normalize_payroll_clock_times.py")
    f2 = os.path.join(TMP, "copy_payroll.json")
    with open(f2, "w") as f:
        json.dump(SEED, f)
    before = open(f2).read()
    out = subprocess.run([sys.executable, "-I", script, "--file", f2],
                         capture_output=True, text=True).stdout
    check("dry run lists 4 values", "4 bare-hour clock values" in out, out)
    check("dry run writes nothing", open(f2).read() == before)
    out = subprocess.run([sys.executable, "-I", script, "--file", f2, "--apply"],
                         capture_output=True, text=True).stdout
    with open(f2) as f:
        after = json.load(f)
    vals = [(e["clock_in"], e["clock_out"]) for e in after["entries"]]
    check("apply normalizes only bare values",
          vals == [("9:00", "18:00"), ("19:00", "3:00"), ("6:30 AM", "3:00 PM")], vals)
    check("apply keeps hours and dates",
          [e["payroll_hours"] for e in after["entries"]] == [8.0, 7.0, 8.0]
          and after["entries"][1]["clock_out_date"] == "2026-10-22")
    baks = [x for x in os.listdir(TMP) if x.startswith("copy_payroll.json.bak-8a-")]
    check("apply made a backup", len(baks) == 1, os.listdir(TMP))
    if baks:
        check("backup is the original", open(os.path.join(TMP, baks[0])).read() == before)
    out = subprocess.run([sys.executable, "-I", script, "--file", f2],
                         capture_output=True, text=True).stdout
    check("second run: nothing to do", "Nothing to do." in out, out)
finally:
    os.chdir(SRC)
    shutil.rmtree(TMP, ignore_errors=True)

print("\n%d passed, %d failed" % (len(passed), len(failed)))
if failed:
    print("FAILED:", failed)
    sys.exit(1)
