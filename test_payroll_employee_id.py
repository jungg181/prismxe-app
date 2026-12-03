"""Employee ID on the employee page: set it, see it, move with it,
refuse a duplicate within the same company, and create a rate row
for an ID-only worker (no staffing/billing yet)."""
import os
import shutil
import sys

STAGING = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, STAGING)

DATA = os.path.join(STAGING, "data_payroll.json")
BAK = DATA + ".bak-empid-test"

# A small live-shaped DB: two companies, one worker each.
SEED = {
    "companies": [
        {"name": "COA - Carpenter", "slug": "coa-carpenter", "prefix": "COA",
         "vendor": "COA", "ship_to": "Queen Creek AZ", "category": "Carpenter"},
        {"name": "COA - Drywall", "slug": "coa-drywall", "prefix": "COADRY",
         "vendor": "COA", "ship_to": "Queen Creek AZ", "category": "Drywall"},
    ],
    "rates": [
        {"id": "rate-aaa", "name": "Andy Vargas", "company": "COA - Carpenter",
         "staffing": 25, "billing": 39},
        {"id": "rate-bbb", "name": "Bryan Rubalcava", "company": "COA - Carpenter",
         "staffing": 25, "billing": 39},
    ],
    "entries": [
        {"id": "e1", "company": "COA - Carpenter", "employee": "Andy Vargas",
         "date": "2026-10-05", "payroll_hours": 8.0, "clock_in": "7:00 AM",
         "clock_out": "4:00 PM", "site": "", "notes": ""},
    ],
    "expenses": [], "aliases": [], "variances": [],
    "jobsites": [], "jobsite_costs": [],
    "settings": {"ot_threshold": 40, "ot_multiplier": 1.5},
}

shutil.copy(DATA, BAK)
try:
    with open(DATA, "w") as f:
        import json
        json.dump(SEED, f)
    import importlib
    import payroll_bp as pb
    importlib.reload(pb)
    from flask import Flask

    app = Flask(__name__, template_folder=os.path.join(STAGING, "templates"))
    app.secret_key = "test-secret"
    app.register_blueprint(pb.bp, url_prefix="/payroll")
    c = app.test_client()

    passed, failed = [], []

    def check(name, cond, extra=""):
        (passed if cond else failed).append(name)
        print(("PASS " if cond else "FAIL ") + name +
              ((" | " + str(extra)) if extra and not cond else ""))

    # 1. The employee page shows an Employee ID field.
    t = c.get("/payroll/coa-carpenter/employee?name=Andy%20Vargas").text
    check("page has Employee ID field",
          'name="employee_id"' in t and "Employee ID" in t)

    # 2. Set an ID for Andy; it saves and shows on the page.
    r = c.post("/payroll/coa-carpenter/employee?name=Andy%20Vargas",
               data={"new_name": "Andy Vargas", "to_company": "coa-carpenter",
                     "staffing": "25", "billing": "39", "employee_id": "E001"},
               follow_redirects=True)
    t = r.text
    rate = next(x for x in pb.DB["rates"] if x["name"] == "Andy Vargas")
    check("ID saved on the rate row", rate.get("employee_id") == "E001")
    check("ID shown in the subtitle", "ID E001" in t)
    check("ID prefilled in the form", 'value="E001"' in t)

    # 3. A duplicate ID for another worker in the same company is refused.
    r = c.post("/payroll/coa-carpenter/employee?name=Bryan%20Rubalcava",
               data={"new_name": "Bryan Rubalcava", "to_company": "coa-carpenter",
                     "staffing": "25", "billing": "39", "employee_id": "E001"},
               follow_redirects=True)
    bryan = next(x for x in pb.DB["rates"] if x["name"] == "Bryan Rubalcava")
    check("duplicate ID refused", bryan.get("employee_id") in (None, ""))
    check("duplicate flash shown", "already used by Andy Vargas" in r.text)

    # 4. The same ID in a DIFFERENT company is allowed.
    r = c.post("/payroll/coa-carpenter/employee?name=Andy%20Vargas",
               data={"new_name": "Andy Vargas", "to_company": "coa-drywall",
                     "staffing": "25", "billing": "39", "employee_id": "E001"},
               follow_redirects=True)
    rate = next(x for x in pb.DB["rates"] if x["name"] == "Andy Vargas")
    check("ID moves with the worker", rate.get("company") == "COA - Drywall"
          and rate.get("employee_id") == "E001")

    # 5. A worker with NO rate row can get an ID (rate row is created).
    r = c.post("/payroll/coa-drywall/employee?name=New%20Worker",
               data={"new_name": "New Worker", "to_company": "coa-drywall",
                     "staffing": "", "billing": "", "employee_id": "E099"},
               follow_redirects=True)
    nw = next((x for x in pb.DB["rates"] if x["name"] == "New Worker"), None)
    check("ID-only worker gets a rate row",
          nw is not None and nw.get("employee_id") == "E099"
          and nw.get("staffing") is None and nw.get("billing") is None)

    # 6. Clearing the ID removes it.
    r = c.post("/payroll/coa-drywall/employee?name=Andy%20Vargas",
               data={"new_name": "Andy Vargas", "to_company": "coa-drywall",
                     "staffing": "25", "billing": "39", "employee_id": ""},
               follow_redirects=True)
    rate = next(x for x in pb.DB["rates"] if x["name"] == "Andy Vargas")
    check("clearing the ID removes it", rate.get("employee_id") in (None, ""))

    # 7. Renaming a worker who HAS an ID now works and keeps the ID.
    #    (The duplicate check used to mistake their own ID for a
    #    duplicate and refuse the rename.)
    r = c.post("/payroll/coa-drywall/employee?name=New%20Worker",
               data={"new_name": "New Worker 2", "to_company": "coa-drywall",
                     "staffing": "", "billing": "", "employee_id": "E099"},
               follow_redirects=True)
    nw = next((x for x in pb.DB["rates"]
               if x.get("employee_id") == "E099"), None)
    check("rename with ID succeeds",
          nw is not None and nw.get("name") == "New Worker 2")
    check("rename with ID keeps the ID",
          nw is not None and nw.get("employee_id") == "E099")
    check("rename with ID not refused", "already used" not in r.text)

    # 8. Using an ID that belongs to a DIFFERENT worker is still
    #    refused, even when renaming.
    r = c.post("/payroll/coa-carpenter/employee?name=Bryan%20Rubalcava",
               data={"new_name": "Bryan R", "to_company": "coa-carpenter",
                     "staffing": "25", "billing": "39", "employee_id": "E099"},
               follow_redirects=True)
    bryan = next(x for x in pb.DB["rates"] if x["name"] == "Bryan Rubalcava")
    check("foreign ID still refused on rename",
          bryan.get("employee_id") in (None, ""))
    check("foreign ID flash shown",
          "already used by New Worker 2" in r.text)
    check("refused rename changes nothing",
          not any(x["name"] == "Bryan R" for x in pb.DB["rates"]))

    print()
    print("passed %d/%d" % (len(passed), len(passed) + len(failed)))
    if failed:
        print("FAILED:", failed)
        sys.exit(1)
finally:
    shutil.copy(BAK, DATA)
    os.remove(BAK)
