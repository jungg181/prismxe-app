#!/usr/bin/env python3
"""AI Office CEO directives: settings (token), send directive -> GitHub
issue with labels, thread + reply, needs-ceo -> new on reply, close/reopen,
office sticky notes, staff lines. GitHub is faked in memory (no network).
Runs in a temp copy of the repo. Run:  python3 test_ai_office_directives.py"""
import json
import os
import shutil
import stat
import sys
import tempfile

SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="ai_dir_test_")
for name in os.listdir(SRC):
    if name in ("venv", ".git", "__pycache__") or name.startswith(("data_", "secret_")):
        continue
    s, d = os.path.join(SRC, name), os.path.join(TMP, name)
    (shutil.copytree if os.path.isdir(s) else shutil.copy)(s, d)
os.environ["PORTAL_PASSWORD"] = "pw-test"
os.environ.pop("CM_SHEETS_URL", None)
sys.path.insert(0, TMP)
os.chdir(TMP)

passed, failed = [], []


def check(name, cond, extra=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra and not cond else ""))


class FakeGitHub:
    GOOD = "github_pat_GOOD"
    READONLY = "github_pat_READONLY"

    def __init__(self):
        self.issues, self.comments, self.labels, self.calls = {}, {}, set(), []

    def __call__(self, method, path, body=None, token=None):
        tok = token or ab.get_token()
        self.calls.append((method, path, tok))
        if tok not in (self.GOOD, self.READONLY):
            return 401, {"message": "Bad credentials"}
        repo = "/repos/" + ab.REPO
        p = path.split("?")[0]
        if method == "GET" and p == repo:
            return 200, {"full_name": ab.REPO}
        if method == "POST" and p == repo + "/labels":
            if tok == self.READONLY:
                return 403, {}
            self.labels.add(body["name"])
            return 201, body
        if method == "GET" and p.startswith(repo + "/labels/"):
            return (200, {}) if p.rsplit("/", 1)[1] in self.labels else (404, {})
        if method == "POST" and p == repo + "/issues":
            n = len(self.issues) + 1
            self.issues[n] = {"number": n, "title": body["title"], "body": body["body"], "state": "open",
                              "labels": [{"name": x} for x in body["labels"]], "comments": 0,
                              "created_at": "2026-12-10T09:30:00Z", "updated_at": "2026-12-10T09:30:00Z",
                              "html_url": f"https://github.com/{ab.REPO}/issues/{n}"}
            self.comments[n] = []
            return 201, self.issues[n]
        if method == "GET" and p == repo + "/issues":
            return 200, sorted(self.issues.values(), key=lambda i: -i["number"])
        if p.startswith(repo + "/issues/"):
            rest = p[len(repo + "/issues/"):].split("/")
            n = int(rest[0])
            if n not in self.issues:
                return 404, {}
            i = self.issues[n]
            if len(rest) == 1 and method == "GET":
                return 200, i
            if len(rest) == 1 and method == "PATCH":
                i.update(body)
                return 200, i
            if rest[1] == "labels" and method == "PUT":
                i["labels"] = [{"name": x} for x in body["labels"]]
                return 200, i["labels"]
            if rest[1] == "comments" and method == "GET":
                return 200, self.comments[n]
            if rest[1] == "comments" and method == "POST":
                self.comments[n].append({"body": body["body"], "user": {"login": "jungg181"},
                                         "created_at": "2026-12-10T09:35:00Z"})
                i["comments"] += 1
                return 201, {}
        return 404, {}

    def agent_comment(self, n, text):
        self.comments[n].append({"body": text, "user": {"login": "jungg181"}, "created_at": "2026-12-10T09:40:00Z"})
        self.issues[n]["comments"] += 1

    def set_status(self, n, status):
        i = self.issues[n]
        i["labels"] = [l for l in i["labels"] if not l["name"].startswith("status:")] + [{"name": "status:" + status}]


try:
    import app as appmod
    import ai_office_bp as ab
    fake = FakeGitHub()
    ab.gh = fake
    c = appmod.app.test_client()
    c.post("/ai-office/login", data={"password": "pw-test"})

    # ---- not connected ----
    t = c.get("/ai-office/").get_data(as_text=True)
    check("board asks to connect GitHub first", "connect GitHub once" in t and 'name="assignee"' not in t)
    t = c.get("/ai-office/settings").get_data(as_text=True)
    check("settings shows setup steps", "Fine-grained tokens" in t and "Issues: Read and write" in t)

    # ---- settings: bad / read-only / good token ----
    t = c.post("/ai-office/settings", data={"token": "nope"}).get_data(as_text=True)
    check("bad token rejected", "could not open" in t and not os.path.exists(ab.SECRET_PATH))
    t = c.post("/ai-office/settings", data={"token": FakeGitHub.READONLY}).get_data(as_text=True)
    check("read-only token rejected", "cannot create labels" in t and not os.path.exists(ab.SECRET_PATH))
    t = c.post("/ai-office/settings", data={"token": FakeGitHub.GOOD}).get_data(as_text=True)
    check("good token connects", "Connected." in t and ab.get_token() == FakeGitHub.GOOD)
    check("labels created", {"ceo-directive", "to-builder", "to-xe", "status:new", "status:needs-ceo"} <= fake.labels)
    mode = stat.S_IMODE(os.stat(ab.SECRET_PATH).st_mode)
    check("token file is owner-only (600)", mode == 0o600, oct(mode))
    t = c.get("/ai-office/settings").get_data(as_text=True)
    check("token never shown again", FakeGitHub.GOOD not in t)
    import drive_backup
    check("token file not in Drive backups",
          all("secret_ai_office" not in l for l, _ in drive_backup.ALL_BACKUPS))

    # ---- gate ----
    anon = appmod.app.test_client()
    r = anon.post("/ai-office/directive", data={"text": "x"})
    check("directive needs password", r.status_code == 302 and "/login" in r.headers["Location"])
    r = anon.get("/ai-office/settings")
    check("settings needs password", r.status_code == 302)

    # ---- send a directive ----
    r = c.post("/ai-office/directive", data={"text": "Make the COA worker app bright too\nSame palette as admin.",
                                             "assignee": "builder"})
    check("directive -> redirect to its page", r.status_code == 302 and r.headers["Location"].endswith("/ai-office/d/1"))
    i = fake.issues[1]
    names = {l["name"] for l in i["labels"]}
    check("issue labels", names == {"ceo-directive", "to-builder", "status:new"}, names)
    check("issue title from first line", i["title"] == "Make the COA worker app bright too")
    check("issue body says assigned to Builder", "Assigned to: **Builder**" in i["body"])
    r = c.post("/ai-office/directive", data={"text": "Set COA_GOOGLE_CLIENT_ID on the server", "assignee": "xe"})
    check("XE directive labels", {l["name"] for l in fake.issues[2]["labels"]} >= {"to-xe", "status:new"})

    t = c.get("/ai-office/").get_data(as_text=True)
    check("board lists directives", "Make the COA worker app bright too" in t and "Set COA_GOOGLE_CLIENT_ID" in t)
    check("builder staff line shows directive", "1 directive from the CEO" in t)

    # ---- agent asks a question (needs-ceo) ----
    fake.agent_comment(1, "**Builder**: Should the History tab be bright too?")
    fake.set_status(1, "needs-ceo")
    ab._dir_cache["at"] = 0
    t = c.get("/ai-office/d/1").get_data(as_text=True)
    check("thread shows Builder question", "Should the History tab be bright too?" in t and "m-Builder" in t)
    check("needs-answer badge", "Needs your answer" in t)
    t = c.get("/ai-office/").get_data(as_text=True)
    check("CEO staff line: question waiting", "1 question waiting for you" in t)
    t = c.get("/ai-office/office/simple").get_data(as_text=True)
    check("office: pink note on CEO desk", t.count("dirnote") >= 1 and "Make the COA worker app" in t)
    d = c.get("/ai-office/api/office").get_json()
    ceo = next(p for p in d["staff"] if p["id"] == "ceo")
    check("3D office data: question on CEO desk",
          [i["kind"] for i in ceo["items"]] == ["directive"] and ceo["items"][0]["sub"] == "Needs your answer", ceo["items"])

    # ---- CEO replies -> back to new ----
    c.post("/ai-office/d/1/reply", data={"text": "맞아, all tabs"})
    check("reply posted as CEO comment", fake.comments[1][-1]["body"] == "**CEO** (via AI Office): 맞아, all tabs")
    check("reply hands it back (status:new)",
          any(l["name"] == "status:new" for l in fake.issues[1]["labels"])
          and not any(l["name"] == "status:needs-ceo" for l in fake.issues[1]["labels"]))
    t = c.get("/ai-office/d/1").get_data(as_text=True)
    check("CEO reply shown in thread", "맞아, all tabs" in t and "m-CEO" in t)

    # ---- escaping ----
    c.post("/ai-office/d/1/reply", data={"text": "<script>alert(1)</script>"})
    t = c.get("/ai-office/d/1").get_data(as_text=True)
    check("thread escapes text", "<script>alert(1)</script>" not in t)

    # ---- close / reopen ----
    c.post("/ai-office/d/1/close")
    check("mark done closes issue", fake.issues[1]["state"] == "closed"
          and any(l["name"] == "status:done" for l in fake.issues[1]["labels"]))
    c.post("/ai-office/d/1/close", data={"reopen": "1"})
    check("reopen", fake.issues[1]["state"] == "open")

    # ---- non-directive issue is not shown ----
    fake.issues[9] = {"number": 9, "title": "random bug", "body": "", "state": "open", "labels": [], "comments": 0,
                      "created_at": "2026-12-10T09:00:00Z", "updated_at": "2026-12-10T09:00:00Z", "html_url": ""}
    fake.comments[9] = []
    check("plain issue -> 404 on board", c.get("/ai-office/d/9").status_code == 404)

    # ---- GitHub down ----
    ab.gh = lambda *a, **k: (-1, None)
    ab._dir_cache["at"] = 0
    t = c.get("/ai-office/").get_data(as_text=True)
    check("GitHub down: board still renders", "Could not reach GitHub" in t)
    ab.gh = fake

    # ---- deploy request becomes an XE directive when GitHub is connected ----
    ab.order_rows = lambda: [{"commit": "aaa1111", "title": "Old", "pushed_at": "2026-12-10T01:00:00-07:00", "stage": "pushed",
                              "data_steps": "", "deploy_request": None},
                             {"commit": "bbb2222", "title": "New", "pushed_at": "2026-12-10T02:00:00-07:00", "stage": "pushed",
                              "data_steps": "Run X", "deploy_request": None}]
    r = c.post("/ai-office/deploy/bbb2222", json={}, headers={"X-Requested-With": "fetch"})
    d = r.get_json()
    n = d.get("issue")
    check("deploy request opens a to-xe issue", n in fake.issues and {"to-xe", "status:new"} <= {l["name"] for l in fake.issues[n]["labels"]}, d)
    check("deploy up to here covers the older order", d["covers"] == ["aaa1111", "bbb2222"] and "aaa1111 Old" in d["text"])

    # ---- disconnect ----
    c.post("/ai-office/settings", data={"disconnect": "1"})
    check("disconnect removes token", not os.path.exists(ab.SECRET_PATH) and ab.get_token() == "")
finally:
    os.chdir(SRC)
    shutil.rmtree(TMP, ignore_errors=True)

print("\n%d passed, %d failed" % (len(passed), len(failed)))
if failed:
    print("FAILED:", failed)
    sys.exit(1)
