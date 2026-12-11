#!/usr/bin/env python3
"""COA positions: admin-managed preset list (add / delete), used by Edit
Worker (dropdown) and the clock sign-up card. Runs on a temp copy.
Run:  python3 test_coa_positions.py"""
import json
import os
import shutil
import sys
import tempfile

SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="coa_pos_test_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith(("data_", "secret_")):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)
with open(os.path.join(TMP, "data_coa.json"), "w") as f:
    json.dump({"sites": [{"id": "s1", "name": "LGES - Arizona", "status": "active"}],
               "workers": [{"id": "w1", "name": "Ana", "email": "a@x.com", "status": "active", "position": "Supervisor"},
                           {"id": "w2", "name": "Ben", "email": "b@x.com", "status": "active", "position": "Old Title"}],
               "timecards": [], "confirmations": [], "messages": []}, f)
os.environ["PORTAL_PASSWORD"] = ""
os.environ.pop("CM_SHEETS_URL", None)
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

    check("default list = built-in", cb.position_list() == cb.POSITION_LIST)
    check("no positions key written until changed", "positions" not in cb.DB)
    h = c.get("/coa/workers/w1/edit").get_data(as_text=True)
    check("edit worker uses a dropdown", '<select name="position">' in h and 'list="positions"' not in h)
    check("current position selected", '<option value="Supervisor" selected>' in h)
    h = c.get("/coa/workers/w2/edit").get_data(as_text=True)
    check("off-list position kept", 'value="Old Title" selected' in h and "not in list" in h)

    p = c.get("/coa/workers/positions")
    check("positions page loads", p.status_code == 200 and "Supervisor" in p.get_data(as_text=True))
    c.post("/coa/workers/positions", data={"action": "add", "name": "  Painter  "})
    check("add trims + saves", cb.DB["positions"][-1] == "Painter")
    r = c.post("/coa/workers/positions", data={"action": "add", "name": "painter"}).get_data(as_text=True)
    check("duplicate refused", cb.DB["positions"].count("Painter") == 1 and "already in the list" in r)
    c.post("/coa/workers/positions", data={"action": "delete", "name": "Supervisor"})
    check("delete removes from list", "Supervisor" not in cb.DB["positions"])
    check("delete keeps worker's position", cb.find("workers", "w1")["position"] == "Supervisor")
    with open("data_coa.json") as f:
        check("persisted to data_coa.json", "Painter" in json.load(f).get("positions", []))

    h = c.get("/coa/workers/w1/edit").get_data(as_text=True)
    check("edit shows new list", '<option value="Painter"' in h and "Supervisor (not in list)" in h)
    c.post("/coa/workers/w1/edit", data={"name": "Ana", "email": "a@x.com", "phone": "", "position": "Painter"})
    check("worker saved with picked position", cb.find("workers", "w1")["position"] == "Painter")
    h = c.get("/coa/clock?site=s1").get_data(as_text=True)
    check("clock sign-up uses list", "<option>Painter</option>" in h and "<option>Supervisor</option>" not in h)
    h = c.get("/coa/workers").get_data(as_text=True)
    check("workers page links positions", "/coa/workers/positions" in h)

    cb.PORTAL_PASSWORD = "pw"
    r = appmod.app.test_client().get("/coa/workers/positions")
    check("positions page needs admin login", r.status_code == 302 and "/coa/chat/login" in r.headers["Location"])
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
