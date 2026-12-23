#!/usr/bin/env python3
"""COA chat rooms + attachments: create room, add/remove members (access
ends immediately), group messages, image/video upload validation.
Run: python3 test_coa_chat_rooms.py"""
import io
import json
import os
import shutil
import sys
import tempfile
import types

SRC = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="coa_rooms_test_")
shutil.copy(os.path.join(SRC, "coa_bp.py"), TMP)
shutil.copytree(os.path.join(SRC, "templates"), os.path.join(TMP, "templates"))
sys.modules["drive_backup"] = types.SimpleNamespace(
    restore=lambda: None, backup_one_async=lambda *a: None,
    backup_now=lambda: (True, ""))

with open(os.path.join(TMP, "data_coa.json"), "w") as f:
    json.dump({"sites": [], "timecards": [], "confirmations": [],
               "messages": [{"id": "m0", "seq": 1, "worker_id": "w1",
                             "sender": "worker", "text": "old 1:1",
                             "at": "2026-12-20T08:00:00",
                             "read_by_admin": True, "read_by_worker": True}],
               "workers": [
                   {"id": "w1", "name": "Ana", "email": "ana@x.com",
                    "status": "active"},
                   {"id": "w2", "name": "Ben", "email": "ben@x.com",
                    "status": "active"},
                   {"id": "w3", "name": "Cat", "email": "cat@x.com",
                    "status": "active"}]}, f)

os.environ["PORTAL_PASSWORD"] = "pw-test"
os.environ["COA_CHAT_UPLOAD_DIR"] = os.path.join(TMP, "chat_uploads")
os.environ.pop("CM_SHEETS_URL", None)
sys.path.insert(0, TMP)
os.chdir(TMP)

passed, failed = [], []


def check(name, cond, extra=""):
    (passed if cond else failed).append(name)
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)) if extra and not cond else ""))


from flask import Flask  # noqa: E402
import coa_bp as cb  # noqa: E402

app = Flask(__name__, template_folder=os.path.join(TMP, "templates"))
app.secret_key = "test"
app.register_blueprint(cb.bp)
c = app.test_client()

# device tokens for the three workers
toks = {}
for w in cb.DB["workers"]:
    toks[w["id"]] = cb._issue_device_token(w)
cb.save_db()


def hdr(wid):
    return {"X-COA-Worker": wid, "X-COA-Token": toks[wid]}


# admin login
r = c.post("/coa/chat/login", data={"password": "pw-test"})
check("admin login", r.status_code in (200, 302))

# create room with two members at once
r = c.post("/coa/chat/rooms",
           data={"name": "Night crew", "member_ids": ["w1", "w2"]})
check("create room redirects to room", r.status_code == 302, r.status_code)
room = cb.DB["chat_rooms"][0]
rid = room["id"]
check("room members w1+w2", room["member_ids"] == ["w1", "w2"])

# inbox lists room, old 1:1 preserved
r = c.get("/coa/chat")
check("inbox shows room + old thread",
      b"Night crew" in r.data and b"old 1:1" in r.data)

# member sees room, non-member does not
r = c.get("/coa/api/chat/rooms", headers=hdr("w1"))
check("member lists room", len(r.get_json()["rooms"]) == 1)
r = c.get("/coa/api/chat/rooms", headers=hdr("w3"))
check("non-member lists no rooms", r.get_json()["rooms"] == [])
r = c.get(f"/coa/api/chat/rooms/{rid}", headers=hdr("w3"))
check("non-member blocked 403", r.status_code == 403)

# admin group message + worker reply
r = c.post(f"/coa/chat/room/{rid}/send", json={"text": "Hi both"})
check("admin room message", r.get_json()["ok"])
r = c.post(f"/coa/api/chat/rooms/{rid}", headers=hdr("w1"),
           json={"text": "Hi from Ana"})
check("worker room message", r.get_json()["ok"])
r = c.get(f"/coa/api/chat/rooms/{rid}", headers=hdr("w2"))
msgs = r.get_json()["messages"]
check("other member reads both, sender named",
      [m["text"] for m in msgs] == ["Hi both", "Hi from Ana"]
      and msgs[1]["sender_name"] == "Ana", msgs)

# image upload by worker, served to member + admin, not to outsider
png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
r = c.post(f"/coa/api/chat/rooms/{rid}", headers=hdr("w2"),
           data={"text": "site photo",
                 "file": (io.BytesIO(png), "site.png")},
           content_type="multipart/form-data")
d = r.get_json()
check("image upload ok", d["ok"] and d["message"]["attachment"]["kind"] == "image", d)
url = d["message"]["attachment"]["url"]
check("member can fetch image",
      c.get(url, headers=hdr("w1")).status_code == 200)
check("admin can fetch image", c.get(url).status_code == 200)
c2 = app.test_client()  # no admin session
check("outsider cannot fetch image",
      c2.get(url, headers=hdr("w3")).status_code == 403)
check("anonymous cannot fetch image", c2.get(url).status_code == 403)

# video upload by admin; bad type + oversize rejected
r = c.post(f"/coa/chat/room/{rid}/send",
           data={"file": (io.BytesIO(b"fake-mp4"), "clip.mp4")},
           content_type="multipart/form-data")
check("video upload ok",
      r.get_json()["message"]["attachment"]["kind"] == "video")
video_url = r.get_json()["message"]["attachment"]["url"]
r = c.post(f"/coa/chat/room/{rid}/send",
           data={"file": (io.BytesIO(b"MZ"), "evil.exe")},
           content_type="multipart/form-data")
check("exe rejected", r.status_code == 400)
big = b"0" * (cb.CHAT_IMAGE_MAX + 1)
r = c.post(f"/coa/chat/room/{rid}/send",
           data={"file": (io.BytesIO(big), "big.jpg")},
           content_type="multipart/form-data")
check("oversize image rejected", r.status_code == 400)

# add member, then force-remove: access ends immediately
c.post(f"/coa/chat/room/{rid}/members", data={"member_ids": ["w3"]})
check("admin adds member", "w3" in cb.DB["chat_rooms"][0]["member_ids"])
check("added member can read",
      c.get(f"/coa/api/chat/rooms/{rid}", headers=hdr("w3")).status_code == 200)
c.post(f"/coa/chat/room/{rid}/members/w3/remove")
check("admin force-removes member",
      "w3" not in cb.DB["chat_rooms"][0]["member_ids"])
check("removed member blocked immediately",
      c.get(f"/coa/api/chat/rooms/{rid}", headers=hdr("w3")).status_code == 403)
check("removed member cannot post",
      c.post(f"/coa/api/chat/rooms/{rid}", headers=hdr("w3"),
             json={"text": "still here?"}).status_code == 403)

# 1:1 still works, incl. attachment
r = c.post("/coa/chat/w1/send",
           data={"file": (io.BytesIO(png), "one.png")},
           content_type="multipart/form-data")
check("1:1 image send", r.get_json()["ok"])
r = c.get("/coa/api/chat", headers=hdr("w1"))
texts = [m["text"] for m in r.get_json()["messages"]]
check("1:1 thread has old + new, no room msgs",
      "old 1:1" in texts and "Hi both" not in texts, texts)

# room page renders members + Remove
r = c.get(f"/coa/chat/room/{rid}")
check("room page has Remove + Add selected",
      b"Remove" in r.data and b"Add selected" in r.data)
check("room page has Delete room", b"Delete room" in r.data)
r = c.get("/coa/chat")
check("inbox room row has Delete", b"Delete" in r.data)

# delete room: admin only; room + messages + attachment files go,
# members lose access immediately, 1:1 untouched
upload_dir = os.path.join(TMP, "chat_uploads")
room_files = [os.path.basename(url), os.path.basename(video_url)]
check("room attachment files on disk",
      all(os.path.isfile(os.path.join(upload_dir, f)) for f in room_files))
r = c2.post(f"/coa/chat/room/{rid}/delete")  # no admin session
check("non-admin cannot delete room",
      r.status_code == 302 and len(cb.DB["chat_rooms"]) == 1)
r = c.post(f"/coa/chat/room/{rid}/delete")
check("admin delete redirects to inbox",
      r.status_code == 302 and r.headers["Location"].endswith("/coa/chat"))
check("room deleted", cb.DB["chat_rooms"] == [])
check("room messages deleted, 1:1 kept",
      all(not m.get("room_id") for m in cb.DB["messages"])
      and any(m["text"] == "old 1:1" for m in cb.DB["messages"]))
check("room attachment files deleted",
      all(not os.path.exists(os.path.join(upload_dir, f))
          for f in room_files))
check("member room list empty after delete",
      c.get("/coa/api/chat/rooms", headers=hdr("w1")).get_json()["rooms"] == [])
check("member room access gone after delete",
      c.get(f"/coa/api/chat/rooms/{rid}", headers=hdr("w1")).status_code == 404)
check("deleted attachment no longer served", c.get(url).status_code == 404)
check("admin room page gone after delete",
      c.get(f"/coa/chat/room/{rid}").status_code == 404)

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
