"""Staging test: Timecard Sync button — on-demand sync of tracker Job
Names into the Days-list Payroll-Link picker, replacing the 10-minute
automatic sync.

Covers:
- The company page renders a "Timecard Sync" button in the
  always-visible toolbar (never the words "Sync Job Names"); it
  posts to the request endpoint. It renders whether or not the
  selected period has time entries — the Days-list card only
  renders when there are entries, so the button must not live in it.
- POSTing the endpoint creates the flag file and redirects back to
  the company page with sync=requested; it changes no payroll data.
- The company page with ?sync=requested shows the "Sync requested"
  status, on a period with entries and on an empty period.
- The sync itself (the step the 1-minute cron performs when it sees
  the flag) POSTs the full name list to /payroll/api/job-names and
  the new names become pickable in the Days-list datalist.
- Unknown company -> 404, no flag.
"""
import json
import os
import shutil
import sys

STAGING = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, STAGING)

DATA = os.path.join(STAGING, "data_payroll.json")
BAK = DATA + ".bak-timecard-sync-test"

TOKEN = "test-job-names-token"
OLD_TOKEN = os.environ.get("PAYROLL_JOB_NAMES_TOKEN")

seed = {
    "companies": [
        {"name": "COA - Drywall", "slug": "coa-drywall", "prefix": "COADRY",
         "vendor": "PRISM", "ship_to": "Mesa AZ", "category": ""},
    ],
    "rates": [
        {"id": "rate-c1", "name": "Cristobal Alvarez Garcia",
         "company": "COA - Drywall", "staffing": 32.0, "billing": 39.0,
         "billing_night": None, "employee_id": None,
         "shift": "7AM-7PM", "position": ""},
    ],
    "entries": [
        {"id": "e1", "company": "COA - Drywall",
         "employee": "Cristobal Alvarez Garcia",
         "date": "2026-11-14", "payroll_hours": 8.5,
         "clock_in": "06:13 AM", "clock_out": "03:35 PM",
         "clock_out_date": None, "gross_hours": None,
         "site": "LGES", "notes": "", "jobsite_id": None,
         "meal_break": False, "payroll_link": "StoredName"},
    ],
    "expenses": [], "settings": {}, "aliases": [], "variances": {},
    "jobsites": [
        {"id": "job-1", "code": "LGES", "name": "LGES",
         "company": "COA - Drywall", "site": "", "status": "active",
         "parent_id": None},
    ],
    "jobsite_costs": [], "paid_markers": [],
    "job_names": [],
}

shutil.copy(DATA, BAK)
os.environ["PAYROLL_JOB_NAMES_TOKEN"] = TOKEN
try:
    with open(DATA, "w") as f:
        json.dump(seed, f)

    from flask import Flask
    import payroll_bp as pb

    app = Flask(__name__, template_folder=os.path.join(STAGING, "templates"))
    app.secret_key = "test-secret"
    app.register_blueprint(pb.bp, url_prefix="/payroll")
    c = app.test_client()

    passed, failed = [], []

    def check(name, cond, extra=""):
        (passed if cond else failed).append(name)
        print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra and not cond else ""))

    PAGE = "/payroll/coa-drywall?from=2026-11-09&to=2026-11-15"
    REQ = "/payroll/coa-drywall/request-job-names-sync?from=2026-11-09&to=2026-11-15"

    # The flag must not pre-exist; a stale one would fake the result.
    if os.path.exists(pb.FLAG_PATH):
        os.remove(pb.FLAG_PATH)

    # 1. The button renders on the company page, in the always-visible
    #    toolbar above the Days-list card.
    t = c.get(PAGE).get_data(as_text=True)
    check("company page 200", "Cristobal Alvarez Garcia" in t)
    check("Timecard Sync button renders", "Timecard Sync" in t)
    check("button is never called Sync Job Names",
          "Sync Job Names" not in t)
    check("button posts to the request endpoint",
          'request-job-names-sync' in t)
    check("button sits in the toolbar, above the Days-list card",
          t.index("Timecard Sync") < t.index("Pay Period"))
    check("no sync status before pressing",
          "Sync requested" not in t)

    # 1b. The button also renders on an empty period (no entries),
    #     where the Days-list card does not render at all.
    EMPTY = "/payroll/coa-drywall?from=2026-11-30&to=2026-12-06"
    te = c.get(EMPTY).get_data(as_text=True)
    check("empty period page shows no entries",
          "No time entries for COA - Drywall in this period." in te)
    check("Timecard Sync button renders on an empty period",
          "Timecard Sync" in te)
    check("button posts to the request endpoint on an empty period",
          'request-job-names-sync' in te)
    check("no sync status on empty period before pressing",
          "Sync requested" not in te)
    te2 = c.get(EMPTY + "&sync=requested").get_data(as_text=True)
    check("sync requested status shows on an empty period",
          "Sync requested" in te2)

    # 2. POSTing the endpoint creates the flag and redirects back.
    before = json.dumps(pb.DB, sort_keys=True)
    r = c.post(REQ)
    check("request endpoint redirects", r.status_code == 302,
          r.status_code)
    loc = r.headers.get("Location", "")
    check("redirect back with sync=requested",
          "sync=requested" in loc, loc)
    check("flag file created", os.path.exists(pb.FLAG_PATH))
    check("request changes no payroll data",
          json.dumps(pb.DB, sort_keys=True) == before)

    # 3. The company page shows the status after the redirect.
    t = c.get(PAGE + "&sync=requested").get_data(as_text=True)
    check("sync requested status shows", "Sync requested" in t)
    check("status names no Job Names label",
          "Sync requested" in t and "Sync Job Names" not in t)

    # 4. The sync step the cron performs when it sees the flag:
    #    POST the full tracker list; the new names become pickable.
    r = c.post("/payroll/api/job-names",
               json={"names": ["test", "New Project"]},
               headers={"X-Payroll-Token": TOKEN})
    check("cron sync post ok",
          r.status_code == 200 and r.get_json().get("ok"), r.status_code)
    check("job_names replaced",
          pb.DB.get("job_names") == ["test", "New Project"],
          pb.DB.get("job_names"))
    t = c.get(PAGE).get_data(as_text=True)
    check("new name is pickable in the datalist",
          'value="New Project"' in t)
    check("stored payroll_link still offered",
          'value="StoredName"' in t)

    # 5. Unknown company -> 404, no flag.
    os.remove(pb.FLAG_PATH)
    r = c.post("/payroll/nope/request-job-names-sync")
    check("unknown company 404", r.status_code == 404, r.status_code)
    check("no flag for unknown company",
          not os.path.exists(pb.FLAG_PATH))

    print()
    print("passed %d/%d" % (len(passed), len(passed) + len(failed)))
    if failed:
        print("FAILED:", failed)
        sys.exit(1)
finally:
    if os.path.exists(os.path.join(STAGING, ".job_names_sync_requested")):
        os.remove(os.path.join(STAGING, ".job_names_sync_requested"))
    if OLD_TOKEN is None:
        os.environ.pop("PAYROLL_JOB_NAMES_TOKEN", None)
    else:
        os.environ["PAYROLL_JOB_NAMES_TOKEN"] = OLD_TOKEN
    shutil.copy(BAK, DATA)
    os.remove(BAK)
