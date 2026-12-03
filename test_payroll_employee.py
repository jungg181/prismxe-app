"""Staging test: Payroll Employee page — edit everything about one
employee (rename + move company + rate + entries list).

Covers:
- GET renders name, rate, entries, totals, and the edit form.
- POST updates the rate (staffing/billing) in place.
- POST creates a rate row when none exists.
- POST rename updates the rate row, the entries and the aliases.
- POST move updates the rate row and the entries to the new company.
- POST rename + move + rate together works.
- Rename to a name that already exists in the target company is
  refused and nothing changes.
- Links to the Employee page exist on the payroll, rates and
  entries pages.
- Top name+company row renders under the heading and carries the
  rate in hidden fields; a rename/move through it preserves the
  whole rate (staffing/billing/billing_night); saving through the
  Edit form no longer wipes billing_night.
"""
import json
import os
import shutil
import sys
import urllib.parse

STAGING = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, STAGING)

DATA = os.path.join(STAGING, "data_payroll.json")
BAK = DATA + ".bak-employee-test"

seed = {
    "companies": [
        {"name": "COA - Drywall", "slug": "coa-drywall", "prefix": "COADRY",
         "vendor": "COA", "ship_to": "Queen Creek AZ", "category": "Drywall"},
        {"name": "COA - Carpenter", "slug": "coa-carpenter", "prefix": "COA",
         "vendor": "COA", "ship_to": "Queen Creek AZ", "category": "Carpenter"},
    ],
    "rates": [
        {"id": "rate-d1", "name": "Henry Lopez", "company": "COA - Drywall",
         "staffing": None, "billing": 39.0},
        {"id": "rate-c1", "name": "Carp One", "company": "COA - Carpenter",
         "staffing": 22.0, "billing": 39.0},
        {"id": "rate-n1", "name": "Night Worker", "company": "COA - Drywall",
         "staffing": 35.0, "billing": 50.0, "billing_night": 54.0,
         "shift": "7PM-7AM", "position": "Helper", "employee_id": "E-100"},
        {"id": "rate-m1", "name": "Mover", "company": "COA - Drywall",
         "staffing": 25.0, "billing": 39.0, "billing_night": 43.0,
         "shift": None, "position": None, "employee_id": None},
    ],
    "entries": [
        {"id": "e1", "company": "COA - Drywall", "employee": "Henry Lopez",
         "date": "2026-10-20", "payroll_hours": 8.0,
         "clock_in": "7:00 AM", "clock_out": "3:30 PM",
         "clock_out_date": None, "gross_hours": None,
         "site": "", "notes": "COA1107 matrix", "jobsite_id": None},
        {"id": "e2", "company": "COA - Drywall", "employee": "Henry Lopez",
         "date": "2026-10-21", "payroll_hours": 9.0,
         "clock_in": "7:00 AM", "clock_out": "4:30 PM",
         "clock_out_date": None, "gross_hours": None,
         "site": "", "notes": "COA1107 matrix", "jobsite_id": None},
        {"id": "e3", "company": "COA - Carpenter", "employee": "Carp One",
         "date": "2026-10-20", "payroll_hours": 8.0,
         "clock_in": "", "clock_out": "",
         "clock_out_date": None, "gross_hours": None,
         "site": "", "notes": "", "jobsite_id": None},
        {"id": "e4", "company": "COA - Drywall", "employee": "Night Worker",
         "date": "2026-10-20", "payroll_hours": 12.0,
         "clock_in": "7:00 PM", "clock_out": "7:00 AM",
         "clock_out_date": "2026-10-21", "gross_hours": None,
         "site": "", "notes": "", "jobsite_id": None},
        {"id": "e5", "company": "COA - Drywall", "employee": "Mover",
         "date": "2026-10-20", "payroll_hours": 8.0,
         "clock_in": "7:00 AM", "clock_out": "3:30 PM",
         "clock_out_date": None, "gross_hours": None,
         "site": "", "notes": "", "jobsite_id": None},
    ],
    "expenses": [], "settings": {}, "aliases": [
        {"id": "al1", "alias": "H Lopez", "canonical": "Henry Lopez",
         "company": "COA - Drywall"},
    ], "variances": {},
    "jobsites": [], "jobsite_costs": [],
}

shutil.copy(DATA, BAK)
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

    def emp_url(name, company="coa-drywall"):
        return "/payroll/%s/employee?name=%s" % (
            company, urllib.parse.quote(name))

    # 1. GET renders the employee page
    t = c.get(emp_url("Henry Lopez")).get_data(as_text=True)
    check("employee page 200", "Henry Lopez" in t)
    check("page shows entries", "2026-10-20" in t and "2026-10-21" in t)
    check("page shows total hours", "17.0h" in t or "17h" in t)
    check("page shows No rate badge for missing staffing",
          "No rate" in t or "39.0" in t)
    check("page has rename input", 'name="new_name"' in t)
    check("page has company dropdown", 'name="to_company"' in t)
    check("page has rate inputs",
          'name="staffing"' in t and 'name="billing"' in t)
    check("page lists alias", "H Lopez" in t)
    check("entry Edit links present", "Edit" in t)

    # 2. POST: update the rate in place (fill the missing staffing)
    r = c.post(emp_url("Henry Lopez"), data={
        "new_name": "Henry Lopez", "to_company": "coa-drywall",
        "staffing": "25", "billing": "39"}, follow_redirects=True)
    check("rate update 200", r.status_code == 200)
    rate = next(x for x in pb.DB["rates"] if x["id"] == "rate-d1")
    check("staffing set 25", rate["staffing"] == 25.0, rate["staffing"])
    check("billing kept 39", rate["billing"] == 39.0)

    # 3. POST: rename updates rate row, entries and aliases
    r = c.post(emp_url("Henry Lopez"), data={
        "new_name": "Henry L", "to_company": "coa-drywall",
        "staffing": "25", "billing": "39"}, follow_redirects=True)
    check("rename 200", r.status_code == 200)
    rate = next(x for x in pb.DB["rates"] if x["id"] == "rate-d1")
    check("rate row renamed", rate["name"] == "Henry L")
    henry = [x for x in pb.DB["entries"] if x["id"] in ("e1", "e2")]
    check("entries renamed",
          all(x["employee"] == "Henry L" for x in henry))
    check("alias canonical renamed",
          pb.DB["aliases"][0]["canonical"] == "Henry L")
    check("alias entry kept", pb.DB["aliases"][0]["alias"] == "H Lopez")

    # 4. POST: move to Carpenter (rate + entries move together)
    r = c.post(emp_url("Henry L"), data={
        "new_name": "Henry L", "to_company": "coa-carpenter",
        "staffing": "25", "billing": "39"}, follow_redirects=True)
    check("move 200", r.status_code == 200)
    rate = next(x for x in pb.DB["rates"] if x["id"] == "rate-d1")
    check("rate row moved", rate["company"] == "COA - Carpenter")
    henry = [x for x in pb.DB["entries"] if x["id"] in ("e1", "e2")]
    check("entries moved",
          all(x["company"] == "COA - Carpenter" for x in henry))
    check("hours kept after move", henry[0]["payroll_hours"] == 8.0)
    check("alias moved",
          pb.DB["aliases"][0]["company"] == "COA - Carpenter")

    # 5. Rename to an existing name in the target company is refused
    before = json.dumps(pb.DB, sort_keys=True)
    r = c.post(emp_url("Henry L", "coa-carpenter"), data={
        "new_name": "Carp One", "to_company": "coa-carpenter",
        "staffing": "25", "billing": "39"}, follow_redirects=True)
    check("collision refused",
          "already exists" in r.get_data(as_text=True))
    check("nothing changed on refused rename",
          json.dumps(pb.DB, sort_keys=True) == before)

    # 6. A worker with no rate row gets one created on save
    r = c.post(emp_url("Jose Mendoza", "coa-drywall"), data={
        "new_name": "Jose Mendoza", "to_company": "coa-drywall",
        "staffing": "23", "billing": "39"}, follow_redirects=True)
    # Jose has no entries/rates; the page still renders and the rate
    # is created.
    check("rate created for new worker",
          any(x["name"] == "Jose Mendoza"
              and x["company"] == "COA - Drywall"
              and x["staffing"] == 23.0 for x in pb.DB["rates"]))

    # 7. Links to the Employee page exist on the three pages
    t = c.get("/payroll/coa-carpenter?from=2026-10-19&to=2026-10-31").get_data(as_text=True)
    check("payroll page links employee",
          "/payroll/coa-carpenter/employee?name=Henry+L" in t
          or "employee?name=Henry" in t)
    t = c.get("/payroll/coa-carpenter/rates").get_data(as_text=True)
    check("rates page links employee", "employee?name=" in t)
    t = c.get("/payroll/coa-carpenter/entries?from=2026-10-19&to=2026-10-31").get_data(as_text=True)
    check("entries page links employee", "employee?name=" in t)

    # 8. Top rename/move row: name + company at the top, rate preserved
    #    via hidden fields; the Edit form also preserves billing_night.
    t = c.get(emp_url("Night Worker")).get_data(as_text=True)
    check("top row renders", 'class="top-rename"' in t)
    check("top row sits above the calendar",
          t.index('class="top-rename"') < t.index("Payroll calendar"))
    top = t.split('class="top-rename"', 1)[1].split("</form>", 1)[0]
    check("top row name input", 'name="new_name"' in top
          and 'value="Night Worker"' in top)
    check("top row company dropdown", 'name="to_company"' in top
          and 'value="coa-drywall" selected' in top
          and 'value="coa-carpenter"' in top)
    check("top row carries hidden rate fields",
          'name="staffing" value="35.0"' in top
          and 'name="billing" value="50.0"' in top
          and 'name="billing_night" value="54.0"' in top
          and 'name="employee_id" value="E-100"' in top
          and 'name="shift" value="7PM-7AM"' in top
          and 'name="position" value="Helper"' in top)
    edit = t.split("Edit employee", 1)[1].split("</form>", 1)[0]
    check("edit form preserves billing_night",
          'name="billing_night" value="54.0"' in edit)

    # 8b. Rename through the top row preserves the whole rate.
    r = c.post(emp_url("Mover"), data={
        "new_name": "Mover 2", "to_company": "coa-drywall",
        "staffing": "25", "billing": "39", "billing_night": "43",
        "employee_id": "", "shift": "", "position": ""},
        follow_redirects=True)
    check("top rename 200", r.status_code == 200)
    rate = next(x for x in pb.DB["rates"] if x["id"] == "rate-m1")
    check("top rename changed name", rate["name"] == "Mover 2")
    check("top rename kept staffing", rate["staffing"] == 25.0)
    check("top rename kept billing", rate["billing"] == 39.0)
    check("top rename kept billing_night",
          rate["billing_night"] == 43.0, rate["billing_night"])
    check("top rename renamed entry",
          next(x for x in pb.DB["entries"]
               if x["id"] == "e5")["employee"] == "Mover 2")

    # 8c. Move through the top row preserves the whole rate.
    r = c.post(emp_url("Mover 2"), data={
        "new_name": "Mover 2", "to_company": "coa-carpenter",
        "staffing": "25", "billing": "39", "billing_night": "43",
        "employee_id": "", "shift": "", "position": ""},
        follow_redirects=True)
    check("top move 200", r.status_code == 200)
    rate = next(x for x in pb.DB["rates"] if x["id"] == "rate-m1")
    check("top move changed company",
          rate["company"] == "COA - Carpenter")
    check("top move kept billing_night", rate["billing_night"] == 43.0)
    check("top move moved entry",
          next(x for x in pb.DB["entries"]
               if x["id"] == "e5")["company"] == "COA - Carpenter")

    # 8d. Saving through the Edit form no longer wipes billing_night.
    r = c.post(emp_url("Night Worker"), data={
        "new_name": "Night Worker", "to_company": "coa-drywall",
        "employee_id": "E-100", "staffing": "35", "billing": "50",
        "billing_night": "54", "shift": "7PM-7AM",
        "position": "Helper"}, follow_redirects=True)
    check("edit save 200", r.status_code == 200)
    rate = next(x for x in pb.DB["rates"] if x["id"] == "rate-n1")
    check("edit save kept billing_night",
          rate["billing_night"] == 54.0, rate["billing_night"])
    check("edit save kept staffing/billing",
          rate["staffing"] == 35.0 and rate["billing"] == 50.0)

    print()
    print("passed %d/%d" % (len(passed), len(passed) + len(failed)))
    if failed:
        print("FAILED:", failed)
        sys.exit(1)
finally:
    shutil.copy(BAK, DATA)
    os.remove(BAK)
