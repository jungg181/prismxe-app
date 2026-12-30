#!/usr/bin/env python3
"""Hanseong crew groups: invoice + timesheet order Group 1..4
(Foreman before Helper, vacant slots skipped, ungrouped last
alphabetical), group heading rows in preview/PDF/Excel, and the
Group selector changing the assignment later."""
import json, os, shutil, subprocess, sys, tempfile
from datetime import date
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from payroll_calc import compute_payroll, invoice_lines, employee_group

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra)
    if not cond:
        fails.append(name)

# Default assignment (user 2026-12-30), accent/case tolerant.
check("default G1 foreman", employee_group("Juan Vallejo", "Hanseong") == 1)
check("default G1 helper accent",
      employee_group("José miguel Belisario", "Hanseong") == 1)
check("default G2 helper",
      employee_group("Henyer Yosnel Hernandez Rangel", "Hanseong") == 2)
check("default G3 foreman",
      employee_group("Luis m aguasvivas", "Hanseong") == 3)
check("default G4 foreman", employee_group("Luis Diaz", "Hanseong") == 4)
check("default G4 helper", employee_group("Oswaldo gudino", "Hanseong") == 4)
check("other company no group",
      employee_group("Juan Vallejo", "COA - Carpenter") is None)
check("explicit group wins",
      employee_group("Henyer Yosnel Hernandez Rangel", "Hanseong",
                     {"group": 1}) == 1)
check("explicit none wins",
      employee_group("Luis Diaz", "Hanseong", {"group": None}) is None)

MEMBERS = [  # deliberately shuffled input order
    ("Oswaldo gudino", "Helper", 27, 35),
    ("Luis Diaz", "Foreman", 30, 50),
    ("Zed Ungrouped", "Helper", 25, 35),
    ("Luis m aguasvivas", "Foreman", 35, 50),
    ("Henyer Yosnel Hernandez Rangel", "Helper", 25, 35),
    ("José miguel Belisario", "Helper", 25, 35),
    ("Juan Vallejo", "Foreman", 35, 50),
    ("Aaron Ungrouped", "Helper", 25, 35),
]
EXPECTED = ["Juan Vallejo", "José miguel Belisario",
            "Henyer Yosnel Hernandez Rangel", "Luis m aguasvivas",
            "Luis Diaz", "Oswaldo gudino",
            "Aaron Ungrouped", "Zed Ungrouped"]

def build(members, group_overrides=None):
    rates, entries = [], []
    for i, (name, pos, st, bi) in enumerate(members):
        r = {"id": f"r{i}", "name": name, "company": "Hanseong",
             "staffing": st, "billing": bi, "billing_night": bi + 4,
             "position": pos}
        if group_overrides and name in group_overrides:
            r["group"] = group_overrides[name]
        rates.append(r)
        entries.append({"id": f"e{i}", "company": "Hanseong",
                        "employee": name, "date": "2026-12-14",
                        "payroll_hours": 12.0, "clock_in": "07:00"})
    return rates, entries

rates, entries = build(MEMBERS)
res = compute_payroll(entries, rates, "Hanseong",
                      "2026-12-14", "2026-12-20")
check("timesheet row order",
      [r["employee"] for r in res["rows"]] == EXPECTED,
      str([r["employee"] for r in res["rows"]]))
check("row groups", [r["group"] for r in res["rows"]]
      == [1, 1, 2, 3, 4, 4, None, None])

for r in res["rows"]:
    r["company"] = "Hanseong"
inv = invoice_lines(res["rows"])
seen = []
for line in inv["lines"]:
    if line["employee"] not in seen:
        seen.append(line["employee"])
check("invoice employee order", seen == EXPECTED, str(seen))
check("invoice line groups",
      [next(l["group"] for l in inv["lines"]
            if l["employee"] == n) for n in EXPECTED]
      == [1, 1, 2, 3, 4, 4, None, None])

# Changing the assignment later: Henyer -> Group 1 (helper, so after
# Foreman Juan, alphabetical among helpers), Luis Diaz -> no group.
rates2, entries2 = build(MEMBERS, {
    "Henyer Yosnel Hernandez Rangel": 1, "Luis Diaz": None})
res2 = compute_payroll(entries2, rates2, "Hanseong",
                       "2026-12-14", "2026-12-20")
check("changed group order",
      [r["employee"] for r in res2["rows"]] == [
          "Juan Vallejo", "Henyer Yosnel Hernandez Rangel",
          "José miguel Belisario", "Luis m aguasvivas",
          "Oswaldo gudino", "Aaron Ungrouped", "Luis Diaz",
          "Zed Ungrouped"],
      str([r["employee"] for r in res2["rows"]]))

# Other companies keep alphabetical order.
rates3 = [dict(r, company="COA - Carpenter") for r in rates]
entries3 = [dict(e, company="COA - Carpenter") for e in entries]
res3 = compute_payroll(entries3, rates3, "COA - Carpenter",
                       "2026-12-14", "2026-12-20")
check("other company alphabetical",
      [r["employee"] for r in res3["rows"]]
      == sorted(EXPECTED, key=str.lower))

# --- Flask: company page order + selector, invoice preview headings,
#     employee-group endpoint, rates selector, PDF/Excel headings ---
app_dir = tempfile.mkdtemp()
for f in ("payroll_bp.py", "payroll_calc.py", "payroll_import_app.py"):
    shutil.copy(os.path.join(HERE, f), app_dir)
shutil.copytree(os.path.join(HERE, "templates"),
                os.path.join(app_dir, "templates"))
co = {"name": "Hanseong", "slug": "hanseong", "prefix": "HS",
      "active": True, "vendor": "Hanseong USA",
      "category": "LG Alpha Hanseong Arizona",
      "ship_to": "Queen Creek AZ"}
json.dump({"companies": [co], "rates": rates, "entries": entries,
           "expenses": [], "settings": {}, "aliases": [],
           "invoices": [], "paid_markers": []},
          open(os.path.join(app_dir, "data_payroll.json"), "w"))
sys.path.insert(0, app_dir)
from flask import Flask
import payroll_bp
app = Flask(__name__, template_folder=os.path.join(app_dir, "templates"))
app.secret_key = "test"
app.register_blueprint(payroll_bp.bp, url_prefix="/payroll")
client = app.test_client()
Q = "?from=2026-12-14&to=2026-12-20"

r = client.get("/payroll/hanseong" + Q)
h = r.get_data(as_text=True)
check("company page 200", r.status_code == 200)
pos = [h.find(n) for n in EXPECTED]
check("company page group order",
      all(p >= 0 for p in pos) and pos == sorted(pos), str(pos))
check("group selector rendered",
      'class="group-select"' in h and "Group 1" in h
      and "/payroll/hanseong/employee-group" in h)
check("selector shows current group",
      '<option value="1" selected>Group 1</option>' in h
      and '<option value="4" selected>Group 4</option>' in h)

r = client.get("/payroll/hanseong/invoice" + Q)
h = r.get_data(as_text=True)
check("invoice preview 200", r.status_code == 200)
for g in (1, 2, 3, 4):
    check(f"preview Group {g} heading", f">Group {g}</td>" in h)
check("preview No Group heading", ">No Group</td>" in h)
pos = [h.find(n) for n in EXPECTED]
check("preview group order",
      all(p >= 0 for p in pos) and pos == sorted(pos), str(pos))

r = client.get("/payroll/hanseong/rates")
h = r.get_data(as_text=True)
check("rates page 200", r.status_code == 200)
check("rates group selector",
      'name="group_r6"' in h and "has-group" in h
      and '<option value="1" selected>Group 1</option>' in h)

# Change Henyer to Group 3 via the selector endpoint, then re-check.
r = client.post("/payroll/hanseong/employee-group",
                data={"employee": "Henyer Yosnel Hernandez Rangel",
                      "group": "3"},
                headers={"X-Requested-With": "fetch"})
check("employee-group endpoint", r.status_code == 200
      and r.get_json().get("group") == 3, r.get_data(as_text=True))
saved = [x for x in payroll_bp.DB["rates"]
         if x["name"] == "Henyer Yosnel Hernandez Rangel"]
check("group stored on rate", saved and saved[0].get("group") == 3)
r = client.get("/payroll/hanseong" + Q)
h = r.get_data(as_text=True)
# Group 3: Foreman Luis aguasvivas, then Helper Henyer.
check("order after group change",
      h.find("Luis m aguasvivas") < h.find("Henyer Yosnel")
      < h.find("Luis Diaz"))
# Restore default for PDF/Excel checks below.
client.post("/payroll/hanseong/employee-group",
            data={"employee": "Henyer Yosnel Hernandez Rangel",
                  "group": "2"},
            headers={"X-Requested-With": "fetch"})

start, end = date(2026, 12, 14), date(2026, 12, 20)
bank = payroll_bp._company_bank(co)
pdf = payroll_bp._invoice_pdf_bytes(co, start, end, "HS12202026",
                                    inv, bank, fit_one_page=True)
path = os.path.join(app_dir, "inv.pdf")
open(path, "wb").write(pdf)
txt = subprocess.run(["pdftotext", "-layout", path, "-"],
                     capture_output=True, text=True).stdout
for g in (1, 2, 3, 4):
    check(f"pdf Group {g} heading", f"Group {g}" in txt)
check("pdf No Group heading", "No Group" in txt)
check("pdf numbering in order",
      txt.find("A1") < txt.find("Juan Vallejo")
      and txt.find("Group 1") < txt.find("Juan Vallejo")
      < txt.find("Group 2") < txt.find("Henyer")
      < txt.find("Group 4") < txt.find("Luis Diaz"))

from openpyxl import load_workbook
from io import BytesIO
xlsx = payroll_bp._invoice_xlsx_bytes(co, start, end, "HS12202026",
                                      inv, bank)
ws = load_workbook(BytesIO(xlsx)).active
bvals = [str(ws.cell(row=i, column=2).value or "")
         for i in range(1, ws.max_row + 1)]
check("excel group headings",
      all(f"Group {g}" in bvals for g in (1, 2, 3, 4))
      and "No Group" in bvals, str([b for b in bvals if "Group" in b]))
check("excel order",
      bvals.index("Group 1")
      < next(i for i, b in enumerate(bvals) if "Juan Vallejo" in b)
      < bvals.index("Group 2")
      < next(i for i, b in enumerate(bvals) if "Henyer" in b))

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
