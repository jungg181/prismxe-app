#!/usr/bin/env python3
"""Tests: invoice Due Date (1-4 weeks from the invoice issue date,
default 2). PDF header DUE DATE replaces SHIPPED VIA; preview
selector; saved invoice stores issue_date/due_weeks/due_date and
re-download keeps the original due date; old saved invoices without
due fields count from the day they were first saved.
Run with staging venv python."""
import json, os, shutil, subprocess, sys, tempfile
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
PASS = []
def check(name, cond):
    PASS.append(cond)
    print(("PASS " if cond else "FAIL ") + name)

app_dir = tempfile.mkdtemp()
for f in ("payroll_bp.py", "payroll_calc.py", "payroll_import_app.py"):
    shutil.copy(os.path.join(HERE, f), app_dir)
shutil.copytree(os.path.join(HERE, "templates"),
                os.path.join(app_dir, "templates"))

def co(name, slug, prefix):
    return {"name": name, "slug": slug, "prefix": prefix, "active": True,
            "vendor": "Hanseong USA", "category": "LG Alpha Hanseong Arizona",
            "ship_to": "Queen Creek AZ"}

# Period 2026-11-30 .. 2026-12-13 (user screenshot HS12302026 period)
days = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03",
        "2026-12-04"]
entries = [{"id": f"d{i}", "company": "Hanseong", "employee": "Helper Guy",
            "date": d, "payroll_hours": 10.0} for i, d in enumerate(days)]
db = {
  "companies": [co("Hanseong", "hanseong", "HS")],
  "rates": [{"id": "r1", "name": "Helper Guy", "company": "Hanseong",
             "staffing": 25, "billing": 35, "billing_night": 39}],
  "entries": entries, "expenses": [], "settings": {}, "aliases": [],
  "invoices": [],
}
json.dump(db, open(os.path.join(app_dir, "data_payroll.json"), "w"))
sys.path.insert(0, app_dir)
from flask import Flask
import payroll_bp
app = Flask(__name__, template_folder=os.path.join(app_dir, "templates"))
app.secret_key = "test"
app.register_blueprint(payroll_bp.bp, url_prefix="/payroll")
client = app.test_client()
hs = payroll_bp.find_company("hanseong")
start, end = date(2026, 11, 30), date(2026, 12, 13)

# Date math: issue 12/30/2026 + 1/2/3/4 weeks (NOT period end 12/13)
issue = date(2026, 12, 30)
expected = {1: "01/06/2027", 2: "01/13/2027",
            3: "01/20/2027", 4: "01/27/2027"}
for w, disp in expected.items():
    check(f"due math {w}w from issue",
          payroll_bp._due_display(payroll_bp._due_date(issue, w)) == disp
          and payroll_bp._issue_and_due(issue, w) == (issue, issue + timedelta(weeks=w)))
# Stored due wins; issue backed out when only due was stored
check("stored due wins + issue backed out",
      payroll_bp._issue_and_due(None, 2, "2026-12-15")
      == (date(2026, 12, 1), date(2026, 12, 15)))
today = datetime.now(payroll_bp.PHOENIX).date()
def fmt(d): return d.strftime("%m/%d/%Y")
check("default 2 weeks", payroll_bp.DUE_WEEKS_DEFAULT == 2
      and payroll_bp._due_weeks(None) == 2
      and payroll_bp._due_weeks("3") == 3
      and payroll_bp._due_weeks("9") == 2
      and payroll_bp._due_weeks("junk") == 2)

inv, _ = payroll_bp._invoice_data(hs, start, end)
bank = payroll_bp._company_bank(hs)

def pdf_text(**kw):
    kw.setdefault("issue_date", issue)
    pdf = payroll_bp._invoice_pdf_bytes(hs, start, end, "HS12302026",
                                        inv, bank, fit_one_page=True, **kw)
    path = os.path.join(app_dir, "inv.pdf")
    open(path, "wb").write(pdf)
    return subprocess.run(["pdftotext", "-layout", path, "-"],
                          capture_output=True, text=True).stdout

for w, disp in expected.items():
    txt = pdf_text(due_weeks=w)
    check(f"PDF DUE DATE {w}w {disp}",
          "DUE DATE" in txt and disp in txt and "SHIPPED VIA" not in txt)
txt = pdf_text()  # no weeks arg -> default 2 weeks from issue
check("PDF default due 01/13/2027",
      "DUE DATE" in txt and "01/13/2027" in txt)

# Preview page: selector 1-4 weeks, default 2 selected, due shown
r = client.get("/payroll/hanseong/invoice?from=2026-11-30&to=2026-12-13")
html = r.get_data(as_text=True)
check("preview 200 + selector", r.status_code == 200
      and 'name="due_weeks"' in html
      and "1 Week" in html and "2 Weeks" in html
      and "3 Weeks" in html and "4 Weeks" in html)
check("preview default 2 selected + due from issue (today)",
      'value="2" selected' in html
      and fmt(today + timedelta(weeks=2)) in html
      and "issue date" in html and today.isoformat() in html)
r = client.get("/payroll/hanseong/invoice?from=2026-11-30"
               "&to=2026-12-13&due_weeks=3")
html = r.get_data(as_text=True)
check("preview 3 weeks selected + today+3w",
      'value="3" selected' in html
      and fmt(today + timedelta(weeks=3)) in html)

# Download with due_weeks=1 saves due fields; saved view/PDF keep it
r = client.get("/payroll/hanseong/invoice/pdf?from=2026-11-30"
               "&to=2026-12-13&due_weeks=1")
check("download pdf 200", r.status_code == 200
      and r.mimetype == "application/pdf")
saved = json.load(open(os.path.join(app_dir, "data_payroll.json")))
recs = saved.get("invoices") or payroll_bp.DB.get("invoices", [])
rec = recs[-1]
check("saved issue/due_weeks/due_date", rec.get("due_weeks") == 1
      and rec.get("issue_date") == today.isoformat()
      and rec.get("due_date") == (today + timedelta(weeks=1)).isoformat())
r = client.get(f"/payroll/hanseong/invoices/{rec['id']}")
html = r.get_data(as_text=True)
check("saved view due date",
      f"Due Date: {fmt(today + timedelta(weeks=1))}" in html
      and "1 Week" in html and f"Issued {today.isoformat()}" in html)
r = client.get(f"/payroll/hanseong/invoices/{rec['id']}/pdf")
path = os.path.join(app_dir, "saved.pdf")
open(path, "wb").write(r.get_data())
txt = subprocess.run(["pdftotext", "-layout", path, "-"],
                     capture_output=True, text=True).stdout
check("saved PDF keeps due date", "DUE DATE" in txt
      and fmt(today + timedelta(weeks=1)) in txt
      and "SHIPPED VIA" not in txt)

# Old saved invoice without due fields -> 2 weeks from first saved
old = dict(rec)
old.pop("due_weeks", None); old.pop("due_date", None)
old.pop("issue_date", None)
old["id"] = "oldinv123456"; old["number"] = "HSOLD1"
payroll_bp.DB.setdefault("invoices", []).append(old)
r = client.get("/payroll/hanseong/invoices/oldinv123456")
html = r.get_data(as_text=True)
check("old saved view default due",
      f"Due Date: {fmt(today + timedelta(weeks=2))}" in html
      and "2 Weeks" in html)
r = client.get("/payroll/hanseong/invoices/oldinv123456/pdf")
open(path, "wb").write(r.get_data())
txt = subprocess.run(["pdftotext", "-layout", path, "-"],
                     capture_output=True, text=True).stdout
check("old saved PDF default due", "DUE DATE" in txt
      and fmt(today + timedelta(weeks=2)) in txt)

# Saved invoice with an old issue/due pair keeps it on re-download
keep = dict(rec)
keep.update({"id": "keepinv12345", "number": "HSKEEP1",
             "issue_date": "2026-12-01", "due_weeks": 2,
             "due_date": "2026-12-15"})
payroll_bp.DB.setdefault("invoices", []).append(keep)
r = client.get("/payroll/hanseong/invoices/keepinv12345/pdf")
open(path, "wb").write(r.get_data())
txt = subprocess.run(["pdftotext", "-layout", path, "-"],
                     capture_output=True, text=True).stdout
check("re-download keeps original due 12/15/2026",
      "DUE DATE" in txt and "12/15/2026" in txt)

print(f"\n{sum(PASS)}/{len(PASS)} passed")
sys.exit(0 if all(PASS) else 1)
