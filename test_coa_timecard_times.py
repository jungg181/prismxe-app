#!/usr/bin/env python3
"""COA timecard times: punches in Arizona time (not server UTC), inline time
edits from the Timecards list (overnight, reopen, validation, re-approval,
edit history), offline punches converted from UTC, night shift on the full
edit page. Runs on a temp copy. Run:  python3 test_coa_timecard_times.py"""
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone

SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="coa_times_test_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith(("data_", "secret_")):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)
with open(os.path.join(TMP, "data_coa.json"), "w") as f:
    json.dump({"sites": [{"id": "s1", "name": "LGES - Arizona", "status": "active"}],
               "workers": [{"id": "w1", "name": "Ana", "email": "a@x.com", "status": "active"},
                           {"id": "w2", "name": "Ben", "email": "b@x.com", "status": "active"}],
               "timecards": [
                   {"id": "t1", "worker_id": "w1", "site_id": "s1", "clock_in": "2026-12-09T07:00:00",
                    "clock_out": "2026-12-09T15:30:00", "hours": 7.5, "status": "approved"},
                   {"id": "t2", "worker_id": "w2", "site_id": "s1", "clock_in": "2026-12-10T06:00:00",
                    "clock_out": None, "hours": 0.0, "status": "clocked_in"}],
               "confirmations": [], "messages": []}, f)
os.environ["PORTAL_PASSWORD"] = ""
os.environ.pop("CM_SHEETS_URL", None)
os.environ.pop("COA_TZ", None)
sys.path.insert(0, TMP)
os.chdir(TMP)

passed, failed = [], []


def check(name, cond, extra=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra and not cond else ""))


try:
    import app as appmod
    import coa_bp as cb
    c = appmod.app.test_client()

    # ---- Arizona clock ----
    az = (datetime.now(timezone.utc) - timedelta(hours=7)).replace(tzinfo=None)
    check("local_now is Arizona time", abs((cb.local_now() - az).total_seconds()) < 120, (cb.local_now(), az))
    check("now_iso has no offset", "+" not in cb.now_iso() and not cb.now_iso().endswith("Z"))

    T = "/coa/timecards/{}/times"

    def post(tid, **kw):
        r = c.post(T.format(tid), json=kw)
        return r.status_code, r.get_json()

    # ---- normal edit of an approved card -> back to clocked out ----
    st, d = post("t1", date="2026-12-09", clock_in="06:30", clock_out="15:30")
    t1 = cb.find("timecards", "t1")
    check("edit ok", st == 200 and d["ok"], d)
    check("times saved", (t1["clock_in"], t1["clock_out"]) == ("2026-12-09T06:30:00", "2026-12-09T15:30:00"))
    check("hours recalculated (9h - 1h meal)", t1["hours"] == 8.0, t1["hours"])
    check("approved -> clocked_out for re-approval", t1["status"] == "clocked_out")
    check("edit history kept", len(t1["edits"]) == 1 and t1["edits"][0]["before"]["status"] == "approved")

    # ---- no change -> no new history row ----
    post("t1", date="2026-12-09", clock_in="06:30", clock_out="15:30")
    check("unchanged save adds no history", len(cb.find("timecards", "t1")["edits"]) == 1)

    # ---- overnight ----
    st, d = post("t1", date="2026-12-09", clock_in="19:00", clock_out="03:00")
    t1 = cb.find("timecards", "t1")
    check("overnight -> next day", t1["clock_out"] == "2026-12-10T03:00:00" and d["clock_out_next_day"], t1["clock_out"])
    check("overnight hours", t1["hours"] == 7.0, t1["hours"])

    # ---- close an open shift ----
    st, d = post("t2", date="2026-12-10", clock_in="06:00", clock_out="14:00")
    t2 = cb.find("timecards", "t2")
    check("open shift closed", t2["status"] == "clocked_out" and t2["hours"] == 7.0, (t2["status"], t2["hours"]))

    # ---- blank out reopens ----
    st, d = post("t2", date="2026-12-10", clock_in="06:00", clock_out="")
    t2 = cb.find("timecards", "t2")
    check("blank out -> on shift again", t2["status"] == "clocked_in" and t2["clock_out"] is None and t2["hours"] == 0.0)
    st, d = post("t1", date="2026-12-09", clock_in="07:00", clock_out="")
    check("second open shift for same worker refused? (different worker ok)", st == 200, d)
    # w2 already has t2 open -> a second card for w2 can't be reopened
    cb.DB["timecards"].append({"id": "t3", "worker_id": "w2", "site_id": "s1", "clock_in": "2026-12-08T07:00:00",
                               "clock_out": "2026-12-08T15:00:00", "hours": 7.0, "status": "clocked_out"})
    st, d = post("t3", date="2026-12-08", clock_in="07:00", clock_out="")
    check("can't open a 2nd shift for a worker", st == 400 and "another open shift" in d["error"], d)

    # ---- validation ----
    check("bad date", post("t3", date="12/08", clock_in="07:00", clock_out="15:00")[0] == 400)
    check("bad time", post("t3", date="2026-12-08", clock_in="7am", clock_out="15:00")[0] == 400)
    check("missing in", post("t3", date="2026-12-08", clock_in="", clock_out="15:00")[0] == 400)
    st, d = post("t3", date="2026-12-08", clock_in="07:00", clock_out="06:00")
    check("23h shift refused", st == 400 and "20 hours" in d["error"], d)
    check("unknown card 404", post("nope", date="2026-12-08", clock_in="07:00")[0] == 404)
    t3 = cb.find("timecards", "t3")
    check("failed edits change nothing", (t3["clock_in"], t3["clock_out"]) == ("2026-12-08T07:00:00", "2026-12-08T15:00:00"))

    # ---- persisted ----
    saved = json.load(open(os.path.join(TMP, "data_coa.json")))
    check("saved to data_coa.json", next(t for t in saved["timecards"] if t["id"] == "t1")["edits"])

    # ---- list page renders inline inputs ----
    t = c.get("/coa/timecards").get_data(as_text=True)
    check("list has inline date/in/out inputs", t.count('name="clock_in"') >= 3 and 'type="date"' in t)
    check("list shows next-day note", "next day" in t)
    check("list shows edited badge", "edited ×" in t)

    # ---- offline punch sent in UTC -> stored as Arizona time ----
    cb.DB["timecards"] = [x for x in cb.DB["timecards"] if x["worker_id"] != "w1"]
    r = c.post("/coa/api/sync-clock", json={"site_id": "s1", "worker_id": "w1", "action": "clock_in",
                                            "client_at": "2026-12-10T14:05:00.000Z"})
    tw = next(x for x in cb.DB["timecards"] if x["worker_id"] == "w1" and x["status"] == "clocked_in")
    check("offline UTC punch -> 07:05 Arizona", tw["clock_in"] == "2026-12-10T07:05:00", tw["clock_in"])

    # ---- full edit page: night shift ----
    c.post("/coa/timecards/t3/edit", data={"date": "2026-12-08", "clock_in": "20:00", "clock_out": "04:00",
                                            "worker_id": "w2", "site_id": "s1"})
    t3 = cb.find("timecards", "t3")
    check("edit page night shift -> next day", t3["clock_out"] == "2026-12-09T04:00:00" and t3["hours"] == 7.0,
          (t3["clock_out"], t3["hours"]))
finally:
    os.chdir(SRC)
    shutil.rmtree(TMP, ignore_errors=True)

print("\n%d passed, %d failed" % (len(passed), len(failed)))
if failed:
    print("FAILED:", failed)
    sys.exit(1)
