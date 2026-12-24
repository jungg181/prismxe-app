#!/usr/bin/env python3
"""Pay stub PDF + advances deduction."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import payroll_bp
from flask import Flask

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra)
    if not cond: fails.append(name)

app = Flask(__name__, template_folder="templates")
app.secret_key = "t"
app.register_blueprint(payroll_bp.bp)
payroll_bp.DB.clear()
payroll_bp.DB.update({
    "companies": [{"name": "Hanseong", "slug": "hanseong",
                   "prefix": "HS", "active": True}],
    "rates": [
        {"id": "r1", "name": "Rene Guzman", "company": "Hanseong",
         "staffing": 25, "billing": 35, "billing_night": 39,
         "shift": "7AM-7PM", "position": "Helper"},
        {"id": "r2", "name": "Rene Guzman", "company": "Hanseong",
         "staffing": 35, "billing": 50, "billing_night": 54,
         "shift": "7AM-7PM", "position": "Foreman",
         "effective_from": "2026-12-28"},
    ],
    "entries": [{"id": f"e{i}", "company": "Hanseong",
                 "employee": "Rene Guzman", "date": d,
                 "payroll_hours": 12, "clock_in": "07:00",
                 "clock_out": "20:00", "meal_break": True,
                 "gross_hours": 13}
                for i, d in enumerate(
                    ["2026-12-21", "2026-12-22", "2026-12-23",
                     "2026-12-24", "2026-12-28", "2026-12-29",
                     "2026-12-30", "2026-12-31"])],
    "advances": [], "paid_markers": [], "aliases": [],
    "settings": {}, "expenses": [], "variances": [],
})
payroll_bp.save_db = lambda: None
c = app.test_client()
Q = "?from=2026-12-21&to=2027-01-03"

# add advance
r = c.post("/payroll/hanseong/advances" + Q, data={
    "employee": "Rene Guzman", "date": "2026-12-23",
    "amount": "500", "note": "cash"})
check("add advance redirect", r.status_code == 302)
check("advance stored", len(payroll_bp.DB["advances"]) == 1
      and payroll_bp.DB["advances"][0]["amount"] == 500.0)
r = c.post("/payroll/hanseong/advances" + Q, data={
    "employee": "Rene Guzman", "date": "2026-12-30",
    "amount": "200.50", "note": ""})
check("second advance", len(payroll_bp.DB["advances"]) == 2)
# invalid amount rejected
c.post("/payroll/hanseong/advances" + Q, data={
    "employee": "Rene Guzman", "date": "2026-12-30", "amount": "0"})
check("zero advance rejected", len(payroll_bp.DB["advances"]) == 2)
# out-of-period advance not deducted
c.post("/payroll/hanseong/advances" + Q, data={
    "employee": "Rene Guzman", "date": "2026-12-01",
    "amount": "999", "note": "old"})

# company page shows advance + net: gross 3120 - 700.50 = 2419.50
html = c.get("/payroll/hanseong" + Q).get_data(as_text=True)
check("page Pay Stub button", "Pay Stub" in html)
check("page Prepaid button", "Prepaid $700.50" in html)
check("page gross stack 3 lines, no Prepaid/Net lines",
      "money-label prepaid-amount" not in html
      and "money-label net-pay" not in html)
# Paid combines prepaid: 0 paid days + $700.50 prepaid
check("page Paid includes prepaid", 'id="gross-paid-1">$700.50' in html
      and 'id="gross-left-1">$2,419.50' in html)
check("page top card combined", 'id="stat-gross-paid">$700.50' in html
      and 'id="stat-gross-remaining">$2,419.50' in html)
check("page advance list", "Total Prepaid" in html
      and "2026-12-23" in html)
check("page prepaid explanation",
      "already counted inside Paid above" in html
      and "pay period shown on each line below" in html
      and "does not appear when you view a different period" in html
      and "Remaining = Gross Pay" in html)
check("page prepaid period fields default to viewed period",
      'name="period_from" value="2026-12-21"' in html
      and 'name="period_to" value="2027-01-03"' in html
      and "Period from" in html and "Period to" in html)

# stub pdf
r = c.get("/payroll/hanseong/pay-stub/pdf" + Q +
          "&employee=Rene%20Guzman")
check("stub 200 pdf", r.status_code == 200
      and r.data[:4] == b"%PDF", r.status_code)
check("stub filename", "PayStub_Rene_Guzman" in
      r.headers.get("Content-Disposition", ""))
# text check via uncompressed? fpdf compresses; use pypdf if avail
try:
    import io
    from pypdf import PdfReader
    txt = PdfReader(io.BytesIO(r.data)).pages[0].extract_text()
    check("stub NET PAY", "NET PAY" in txt and "2,419.50" in txt, txt[-200:])
    check("stub gross", "3,120.00" in txt)
    check("stub prepaid lines",
          "Less: Prepaid (advance paid Dec 23, 2026) - cash" in txt
          and "Less: Prepaid (advance paid Dec 30, 2026)" in txt
          and "500.00" in txt, txt)
    check("stub no billing", "$35.00" not in txt.replace("$35.00", "", 0)
          or "Billing" not in txt)
    check("stub segments", "Helper" in txt and "Foreman" in txt)
    # daily time detail calendar (Mon-Sun grid)
    check("stub daily detail", "Daily Time Detail" in txt
          and "Mon" in txt and "Sun" in txt and "Week" in txt,
          txt[-400:])
    check("stub daily cell", "07:00-20:00" in txt
          and "12h" in txt and "Meal 1h" in txt)
    check("stub daily total", "Total Hours: 96h" in txt)
except ImportError:
    print("SKIP pypdf text checks")

# many worked days: daily detail flows to page 2
from datetime import date, timedelta
payroll_bp.DB["entries"] += [
    {"id": f"m{i}", "company": "Hanseong",
     "employee": "Rene Guzman",
     "date": (date(2027, 2, 1) + timedelta(days=i)).isoformat(),
     "payroll_hours": 12, "clock_in": "19:00",
     "clock_out": "08:00",
     "clock_out_date": (date(2027, 2, 2)
                        + timedelta(days=i)).isoformat(),
     "meal_break": True}
    for i in range(45)]
r = c.get("/payroll/hanseong/pay-stub/pdf"
          "?from=2027-02-01&to=2027-03-31&employee=Rene%20Guzman")
check("long stub 200 pdf", r.status_code == 200
      and r.data[:4] == b"%PDF", r.status_code)
try:
    import io
    from pypdf import PdfReader
    pages = PdfReader(io.BytesIO(r.data)).pages
    check("long stub paginates", len(pages) >= 2, len(pages))
    all_txt = "\n".join(p.extract_text() or "" for p in pages)
    check("long stub overnight", "(+1d)" in all_txt)
    check("long stub continued header",
          "Daily Time Detail (continued)" in all_txt)
    check("long stub daily total 540",
          "Total Hours: 540h" in all_txt)
except ImportError:
    print("SKIP pypdf pagination checks")

# a full month fits on one page (calendar detail)
import re as _re
payroll_bp.DB["entries"] += [
    {"id": f"jan{i}", "company": "Hanseong",
     "employee": "Rene Guzman",
     "date": (date(2027, 5, 1) + timedelta(days=i)).isoformat(),
     "payroll_hours": 12, "clock_in": "19:00",
     "clock_out": "08:00",
     "clock_out_date": (date(2027, 5, 2)
                        + timedelta(days=i)).isoformat(),
     "meal_break": True}
    for i in range(31)]
r = c.get("/payroll/hanseong/pay-stub/pdf"
          "?from=2027-05-01&to=2027-05-31&employee=Rene%20Guzman")
check("month stub 200 pdf", r.status_code == 200
      and r.data[:4] == b"%PDF", r.status_code)
pages = len(_re.findall(rb"/Type\s*/Page[^s]", r.data))
check("month stub one page", pages == 1, pages)

# all stubs
r = c.get("/payroll/hanseong/pay-stubs/pdf" + Q)
check("all stubs 200", r.status_code == 200 and r.data[:4] == b"%PDF")

# unknown employee 404
r = c.get("/payroll/hanseong/pay-stub/pdf" + Q + "&employee=Nobody")
check("unknown employee 404", r.status_code == 404)

# delete advance
adv_id = payroll_bp.DB["advances"][0]["id"]
r = c.post(f"/payroll/hanseong/advances/{adv_id}/delete" + Q)
check("delete advance", r.status_code == 302
      and all(a["id"] != adv_id for a in payroll_bp.DB["advances"]))
html = c.get("/payroll/hanseong" + Q).get_data(as_text=True)
check("remaining after delete", 'id="gross-left-1">$2,919.50' in html)

# --- prepaid pay period: only in that period, nowhere else ---
# Paid Dec 30 but FOR Dec 21-27: counts in Dec 21-27 (paid date
# outside), excluded from Dec 28-Jan 3 (paid date inside).
r = c.post("/payroll/hanseong/advances" + Q, data={
    "employee": "Rene Guzman", "date": "2026-12-30",
    "amount": "300", "note": "",
    "period_from": "2026-12-21", "period_to": "2026-12-27"})
check("period prepaid stored", r.status_code == 302
      and payroll_bp.DB["advances"][-1].get("period_from")
      == "2026-12-21"
      and payroll_bp.DB["advances"][-1].get("period_to")
      == "2026-12-27")
per_id = payroll_bp.DB["advances"][-1]["id"]
# reversed period rejected, nothing stored
n_adv = len(payroll_bp.DB["advances"])
c.post("/payroll/hanseong/advances" + Q, data={
    "employee": "Rene Guzman", "date": "2026-12-30",
    "amount": "50", "period_from": "2026-12-27",
    "period_to": "2026-12-21"})
check("reversed period rejected",
      len(payroll_bp.DB["advances"]) == n_adv)
# Dec 21-27 view: gross 1300, Paid = 300 period prepaid only
# (legacy Dec 30 / Dec 1 advances are date-outside this view)
html = c.get("/payroll/hanseong?from=2026-12-21&to=2026-12-27"
             ).get_data(as_text=True)
check("period prepaid in its period Paid/Remaining",
      'id="gross-paid-1">$300.00' in html
      and 'id="gross-left-1">$1,000.00' in html)
check("panel shows for period",
      "for period Dec 21 – 27, 2026" in html
      and "2026-12-30" in html)
# Dec 28-Jan 3 view: period prepaid fully excluded, legacy
# Dec 30 $200.50 still counts by paid date; gross 1820
html = c.get("/payroll/hanseong?from=2026-12-28&to=2027-01-03"
             ).get_data(as_text=True)
check("period prepaid excluded from other period",
      'id="gross-paid-1">$200.50' in html
      and 'id="gross-left-1">$1,619.50' in html
      and "for period Dec 21" not in html)
# direct overlap / exclusion / legacy checks
from datetime import date as _date
def _adv_ids(s, e):
    return [a["id"] for a in payroll_bp._advances_for(
        "Hanseong", "Rene Guzman", _date.fromisoformat(s),
        _date.fromisoformat(e))]
check("advances_for exact period", per_id in _adv_ids(
    "2026-12-21", "2026-12-27"))
check("advances_for wider period", per_id in _adv_ids(
    "2026-12-01", "2026-12-31"))
check("advances_for next period excluded", per_id not in _adv_ids(
    "2026-12-28", "2027-01-03"))
check("advances_for prev period excluded", per_id not in _adv_ids(
    "2026-12-14", "2026-12-20"))
# Paid cap still holds with a period prepaid over Gross
c.post("/payroll/hanseong/advances" + Q, data={
    "employee": "Rene Guzman", "date": "2026-12-30",
    "amount": "5000", "period_from": "2026-12-21",
    "period_to": "2026-12-27"})
big_id = payroll_bp.DB["advances"][-1]["id"]
html = c.get("/payroll/hanseong?from=2026-12-21&to=2026-12-27"
             ).get_data(as_text=True)
check("period prepaid Paid capped at Gross",
      'id="gross-paid-1">$1,300.00' in html
      and 'id="gross-left-1">$0.00' in html)
c.post(f"/payroll/hanseong/advances/{big_id}/delete" + Q)
# stub for Dec 21-27 deducts it with the period on the line;
# stub for Dec 28-Jan 3 does not mention it
r = c.get("/payroll/hanseong/pay-stub/pdf"
          "?from=2026-12-21&to=2026-12-27&employee=Rene%20Guzman")
check("period stub 200 pdf", r.status_code == 200
      and r.data[:4] == b"%PDF", r.status_code)
try:
    import io
    from pypdf import PdfReader
    txt = PdfReader(io.BytesIO(r.data)).pages[0].extract_text()
    check("stub prepaid period line",
          "Less: Prepaid (advance paid Dec 30, "
          "for period Dec 21-27)" in txt
          and "1,000.00" in txt, txt)
    r2 = c.get("/payroll/hanseong/pay-stub/pdf"
               "?from=2026-12-28&to=2027-01-03"
               "&employee=Rene%20Guzman")
    txt2 = PdfReader(io.BytesIO(r2.data)).pages[0].extract_text()
    check("other period stub has no period prepaid",
          "for period Dec 21-27" not in txt2
          and "200.50" in txt2, txt2)
except ImportError:
    print("SKIP pypdf period stub checks")

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
