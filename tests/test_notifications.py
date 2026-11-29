"""Notifications plugin: channels, messages for core events, mention grouping,
delivery (retry, 429, disable), the daily digest and the privacy rule.
Run: pytest plugins/notifications"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from webapp import config, db
from webapp.plugins import events
from webapp.plugins.testing import H

SECRET = "TOLERANCE-SECRET-42"          # comment text: must never leave the service


class Receiver:
    """A local webhook. Bodies are kept per path; replies with status (+ headers)."""

    def __init__(self):
        self.got = []
        self.status = 200
        self.headers = {}
        recv = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                recv.got.append((self.path, json.loads(self.rfile.read(n))))
                self.send_response(recv.status)
                for k, v in recv.headers.items():
                    self.send_header(k, v)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def texts(self, path=None):
        """Title text of every message received (Slack format: "text")."""
        return [b.get("text") or b["embeds"][0]["title"] for p, b in self.got
                if path is None or p == path]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def recv(plugin, monkeypatch):
    r = Receiver()
    monkeypatch.setenv("INSPECTOR_OUTBOUND_ALLOW", r.base)
    monkeypatch.setattr(config, "PUBLIC_URL", "https://insp.example")
    yield r
    r.close()


@pytest.fixture
def mod(plugin):
    """The plugin's modules (notify, digest) and a clean slate."""
    import importlib
    notify = importlib.import_module("inspector_plugins.notifications.notify")
    digest = importlib.import_module("inspector_plugins.notifications.digest")
    with db.session() as conn:
        for t in ("outbox", "channel", "mention", "activity", "digest"):
            conn.execute(f"DELETE FROM p_notifications_{t}")
        conn.execute("DELETE FROM plugin_activation WHERE plugin_id = 'notifications'")
    return type("M", (), {"notify": notify, "digest": digest})


def deliver(mod, now=None):
    events.drain()
    return mod.notify.deliver(now=now)


def add(client, url, team=None, **extra):
    path = f"/api/plugins/notifications/teams/{team}/channels" if team else \
        "/api/plugins/notifications/channels"
    r = client.post(path, headers=H, json={"url": url, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def save_review(client, doc_id, comment=None, review_type="part", mark=None):
    """Save a review: an NOK comment on an item, and a comment mark."""
    url = f"/api/documents/{doc_id}/review"
    version = client.get(url).json()["version"]
    statuses = {"prt-002": {"status": "NOK", "comment": comment}} if comment else {}
    marks = [{"id": 0, "page": 0, "type": "comment", "x": 10, "y": 10, "size": 21,
              "text": mark, "link": None}] if mark else []
    r = client.put(url, headers=H, json={"version": version, "review_type": review_type,
                                         "marks_2d": marks, "statuses": statuses})
    assert r.status_code == 200, r.text
    return r.json()["version"]


def test_channels_crud(plugin, mod, recv, as_role, users, team_id):
    rev, other, lead = as_role("reviewer"), as_role("reviewer2"), as_role("lead")
    base = "/api/plugins/notifications"
    # refused URLs
    for bad in ("https://example.com/hook", "http://hooks.slack.com/services/x", "", None):
        r = rev.post(f"{base}/channels", headers=H, json={"url": bad})
        assert r.status_code == 400, bad
    ch = add(rev, recv.base + "/services/T/B/very-secret-token", label="Me")
    assert ch["kind"] == "slack" and ch["label"] == "Me" and ch["digest"] is True
    assert ch["events"] == list(mod.notify.PERSONAL)
    listed = rev.get(f"{base}/channels").json()
    assert [c["id"] for c in listed["channels"]] == [ch["id"]]
    assert "very-secret-token" not in json.dumps(listed)            # URL only masked
    assert listed["links"] is True
    # same URL twice; unknown events
    assert rev.post(f"{base}/channels", headers=H,
                    json={"url": recv.base + "/services/T/B/very-secret-token"}).status_code == 400
    assert rev.post(f"{base}/channels", headers=H, json={
        "url": recv.base + "/services/2", "events": ["nope"]}).status_code == 400
    # edit
    r = rev.patch(f"{base}/channels/{ch['id']}", headers=H,
                  json={"events": ["assigned", "mention"], "digest": False, "label": ""})
    assert r.json()["events"] == ["mention", "assigned"] and r.json()["digest"] is False
    assert r.json()["label"] == "Slack"                              # empty -> the kind
    # someone else's channel: not found
    assert other.patch(f"{base}/channels/{ch['id']}", headers=H, json={}).status_code == 404
    assert other.delete(f"{base}/channels/{ch['id']}", headers=H).status_code == 404
    # team channels: leads only
    assert rev.post(f"{base}/teams/{team_id}/channels", headers=H,
                    json={"url": recv.base + "/api/webhooks/1/2"}).status_code == 403
    tch = add(lead, recv.base + "/api/webhooks/1/2", team=team_id)
    assert tch["kind"] == "discord" and tch["owner"] == "team" and tch["digest"] is False
    assert tch["events"] == list(mod.notify.TEAM)
    got = lead.get(f"{base}/teams/{team_id}/channels").json()
    assert [c["id"] for c in got["channels"]] == [tch["id"]] and got["on"] is True
    assert rev.patch(f"{base}/channels/{tch['id']}", headers=H, json={}).status_code == 403
    assert as_role("admin").patch(f"{base}/channels/{tch['id']}", headers=H,
                                  json={"label": "Team"}).json()["label"] == "Team"
    # limit
    for i in range(4):
        add(rev, recv.base + f"/services/n{i}")
    assert rev.post(f"{base}/channels", headers=H,
                    json={"url": recv.base + "/services/n9"}).status_code == 400
    assert rev.delete(f"{base}/channels/{ch['id']}", headers=H).status_code == 200
    assert len(rev.get(f"{base}/channels").json()["channels"]) == 4


def test_send_test(plugin, mod, recv, as_role):
    rev = as_role("reviewer")
    ch = add(rev, recv.base + "/services/T/B/x")
    r = rev.post(f"/api/plugins/notifications/channels/{ch['id']}/test", headers=H).json()
    assert r["ok"] and r["channel"]["last_ok_at"]
    assert recv.texts() == ["Inspector: test message"]
    recv.status = 404
    r = rev.post(f"/api/plugins/notifications/channels/{ch['id']}/test", headers=H).json()
    assert not r["ok"] and "HTTP 404" in r["error"]
    assert r["channel"]["disabled"] and "no longer exists" in r["channel"]["last_error"]
    recv.status = 200
    again = rev.patch(f"/api/plugins/notifications/channels/{ch['id']}", headers=H,
                      json={"enabled": True}).json()
    assert not again["disabled"] and again["fails"] == 0


def test_messages_for_core_events(plugin, mod, recv, as_role, users, team_id, upload_pdf):
    rev, rev2, lead = as_role("reviewer"), as_role("reviewer2"), as_role("lead")
    add(rev, recv.base + "/services/rev")
    add(rev2, recv.base + "/services/rev2")
    add(lead, recv.base + "/services/team", team=team_id)
    add(lead, recv.base + "/services/lead")
    doc = upload_pdf(rev, "NOTIF-PLATE-1.pdf")
    # assigned by the lead to reviewer2
    r = lead.put(f"/api/documents/{doc['id']}/assignee", headers=H,
                 json={"user_id": users["reviewer2"]["id"]})
    assert r.status_code == 200, r.text
    deliver(mod)
    h = users
    assert recv.texts("/services/rev2") == [
        f"NOTIF-PLATE-1.pdf: @{h['lead']['handle']} assigned it to you"]
    assert recv.texts("/services/team") == [
        f"NOTIF-PLATE-1.pdf: uploaded by @{h['reviewer']['handle']}"]
    assert recv.texts("/services/rev") == []                 # own upload
    # reviewer2 completes: the uploader, the requester (lead) and the team hear it,
    # not reviewer2
    version = save_review(rev2, doc["id"])
    assert rev2.post(f"/api/documents/{doc['id']}/complete", headers=H,
                     json={"version": version}).status_code == 200
    recv.got.clear()
    deliver(mod)
    done = f"NOTIF-PLATE-1.pdf: review completed by @{h['reviewer2']['handle']}"
    assert recv.texts("/services/rev") == [done]
    assert recv.texts("/services/team") == [done]
    assert recv.texts("/services/lead") == [done]
    assert recv.texts("/services/rev2") == []
    # the link is the review's; Slack gets a button
    body = dict(recv.got)["/services/rev"]
    assert body["blocks"][1]["elements"][0]["url"] == f"https://insp.example/review/{doc['id']}"
    # reopened: the uploader and the requester (not the team)
    assert rev2.post(f"/api/documents/{doc['id']}/reopen", headers=H,
                     json={"version": version + 1}).status_code == 200
    recv.got.clear()
    deliver(mod)
    again = f"NOTIF-PLATE-1.pdf: review reopened by @{h['reviewer2']['handle']}"
    assert sorted(recv.got[i][0] for i in range(len(recv.got))) == ["/services/lead",
                                                                    "/services/rev"]
    assert set(recv.texts()) == {again}


def test_team_plugin_off_and_personal_opt_out(plugin, mod, recv, as_role, users, team_id,
                                              upload_pdf, request):
    rev, lead, rev2 = as_role("reviewer"), as_role("lead"), as_role("reviewer2")
    add(lead, recv.base + "/services/team", team=team_id)
    ch2 = add(rev2, recv.base + "/services/rev2")
    # not on by default for all users, and the team has no default: no team message
    admin = as_role("admin")
    assert admin.patch("/api/admin/plugins/notifications", headers=H,
                       json={"default_on": False}).status_code == 200
    request.addfinalizer(lambda: admin.patch("/api/admin/plugins/notifications", headers=H,
                                             json={"default_on": None}))
    # reviewer2 turns it on for themselves
    assert rev2.put("/api/account/plugins/notifications", headers=H,
                    json={"on": True}).status_code == 200
    doc = upload_pdf(rev, "NOTIF-OFF.pdf")
    lead.put(f"/api/documents/{doc['id']}/assignee", headers=H,
             json={"user_id": users["reviewer2"]["id"]})
    deliver(mod)
    assert [p for p, _ in recv.got] == ["/services/rev2"]
    # an event the channel doesn't want
    rev2.patch(f"/api/plugins/notifications/channels/{ch2['id']}", headers=H,
               json={"events": ["mention"]})
    lead.put(f"/api/documents/{doc['id']}/assignee", headers=H, json={"user_id": None})
    lead.put(f"/api/documents/{doc['id']}/assignee", headers=H,
             json={"user_id": users["reviewer2"]["id"]})
    recv.got.clear()
    deliver(mod)
    assert recv.got == []


def test_mentions_grouped_and_dropped_when_seen(plugin, mod, recv, as_role, users, upload_pdf):
    rev, rev2, lead = as_role("reviewer"), as_role("reviewer2"), as_role("lead")
    add(rev2, recv.base + "/services/rev2")
    h2 = users["reviewer2"]["handle"]
    doc = upload_pdf(rev, "NOTIF-MENTION.pdf")
    save_review(rev, doc["id"], f"@{h2} {SECRET} please")
    save_review(lead, doc["id"], f"@{h2} {SECRET} please", mark=f"@{h2} {SECRET} again")
    events.drain()
    now = time.time()
    assert mod.notify.deliver(now=now)["ok"] == 0                 # waits 60 s
    deliver(mod, now=now + 61)
    assert recv.texts() == [f"NOTIF-MENTION.pdf: @{users['reviewer']['handle']} and "
                            f"@{users['lead']['handle']} mentioned you"]
    # seen before the delay: nothing
    doc2 = upload_pdf(rev, "NOTIF-SEEN.pdf")
    save_review(rev, doc2["id"], f"@{h2} {SECRET}")
    events.drain()
    rev2.get(f"/api/documents/{doc2['id']}/review")               # opened: mention seen
    recv.got.clear()
    deliver(mod, now=time.time() + 61)
    assert recv.got == []
    # privacy: the comment text never left the service
    with db.session() as conn:
        sent = [r[0] for r in conn.execute("SELECT message FROM p_notifications_outbox")]
    assert sent and not any(SECRET in m for m in sent)


def test_delivery_retry_429_and_disable(plugin, mod, recv, as_role):
    rev = as_role("reviewer")
    ch = add(rev, recv.base + "/services/flaky")
    n = mod.notify
    assert n.queue(users=[_uid(rev)], personal_event="assigned", actor=None,
                   message={"title": "one"}) == 1
    t = time.time()
    recv.status = 500
    assert n.deliver(now=t) == {"ok": 0, "failed": 1}
    with db.session() as conn:
        row = conn.execute("SELECT attempts, next_at, sent_at FROM p_notifications_outbox").fetchone()
    assert row["attempts"] == 1 and row["next_at"] == pytest.approx(t + 60) and not row["sent_at"]
    assert n.deliver(now=t + 30) == {"ok": 0, "failed": 0}       # not due yet
    recv.status, recv.headers = 429, {"Retry-After": "120"}
    n.deliver(now=t + 61)
    with db.session() as conn:
        row = conn.execute("SELECT attempts, next_at FROM p_notifications_outbox").fetchone()
    assert row["attempts"] == 2 and row["next_at"] == pytest.approx(t + 61 + 120)
    recv.status, recv.headers = 200, {}
    assert n.deliver(now=t + 200)["ok"] == 1
    got = rev.get("/api/plugins/notifications/channels").json()["channels"][0]
    assert got["fails"] == 0 and got["last_ok_at"]
    # 5 failures in a row turn the channel off, and its queue is dropped
    recv.status = 503
    for i in range(6):
        n.queue(users=[_uid(rev)], personal_event="assigned", actor=None,
                message={"title": f"m{i}"})
    clock = t + 300
    for _ in range(6):
        n.deliver(now=clock)
        clock += 8000
    got = rev.get("/api/plugins/notifications/channels").json()["channels"][0]
    assert got["disabled"] and got["fails"] >= n.DISABLE_AFTER and "HTTP 503" in got["last_error"]
    with db.session() as conn:
        left = conn.execute("SELECT COUNT(*) FROM p_notifications_outbox WHERE sent_at IS NULL "
                            "AND failed_at IS NULL").fetchone()[0]
    assert left == 0
    assert ch["id"] == got["id"]


def _uid(client):
    return client.get("/api/me").json()["id"]


def test_digest(plugin, mod, recv, as_role, users, team_id, upload_pdf, monkeypatch):
    rev, rev2, lead = as_role("reviewer"), as_role("reviewer2"), as_role("lead")
    d = mod.digest
    add(rev2, recv.base + "/services/rev2", events=[])
    add(lead, recv.base + "/services/lead", events=[])
    doc = upload_pdf(rev, "NOTIF-DIGEST.pdf")
    lead.put(f"/api/documents/{doc['id']}/assignee", headers=H,
             json={"user_id": users["reviewer2"]["id"]})
    save_review(rev, doc["id"], f"@{users['reviewer2']['handle']} {SECRET}")
    events.drain()
    title, lines, items = d.build(users["reviewer2"])
    text = [x["text"] if isinstance(x, dict) else x for x in lines]
    assert title.startswith("Inspector · your day")
    assert any(x.startswith("To review (") for x in text) and any("NOTIF-DIGEST.pdf · new today" in x for x in text)
    assert any(x.startswith("Mentions not seen (") for x in text)
    assert not any(SECRET in x for x in text)
    # the lead: team activity today + late reviews (stale_days 0 -> everything is late)
    with monkeypatch.context() as mp:
        mp.setattr(plugin.ctx.settings, "get",
                   lambda k, default=None, conn=None: {"stale_days": 0}.get(k, default))
        _t, lead_lines, _n = d.build(users["lead"])
    lead_text = [x["text"] if isinstance(x, dict) else x for x in lead_lines]
    assert any(x.startswith("Team Plugin team today:") and "uploaded" in x for x in lead_text)
    assert any(f"@{users['reviewer2']['handle']}" in x for x in lead_text)
    # run: not before the time; once a day; nothing to say -> no message
    morning = time.mktime(time.strptime(time.strftime("%Y-%m-%d") + " 08:00", "%Y-%m-%d %H:%M"))
    evening = morning + 11 * 3600
    if time.localtime(evening).tm_wday >= 5:
        monkeypatch.setattr(d, "due_today", lambda now: time.localtime(now).tm_hour >= 17)
    assert d.run(now=morning) == {}
    out = d.run(now=evening)
    assert out[users["reviewer2"]["id"]] >= 2
    assert d.run(now=evening + 60) == {}                          # not twice
    deliver(mod, now=evening)
    bodies = dict(recv.got)
    assert bodies["/services/rev2"]["text"].startswith("Inspector · your day")
    assert SECRET not in json.dumps(bodies)
    # someone with nothing to say gets no message (reviewer: nothing assigned, no mention)
    add(rev, recv.base + "/services/rev", events=[])
    recv.got.clear()
    d.run(now=evening + 120, only_user=users["reviewer"]["id"], force=True)
    deliver(mod, now=evening + 120)
    assert "/services/rev" not in dict(recv.got)


def test_purge_forgets_deleted_documents(plugin, mod, recv, as_role, users, upload_pdf):
    rev, rev2 = as_role("reviewer"), as_role("reviewer2")
    add(rev2, recv.base + "/services/rev2")
    doc = upload_pdf(rev, "NOTIF-GONE.pdf")
    save_review(rev, doc["id"], f"@{users['reviewer2']['handle']} look")
    events.drain()
    admin = as_role("admin")
    r = admin.delete(f"/api/documents/{doc['id']}?what=entry", headers=H)
    assert r.status_code == 200, r.text
    events.drain()
    with db.session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM p_notifications_mention").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM p_notifications_activity WHERE document_id = ?",
                            (doc["id"],)).fetchone()[0] == 0


def test_shared_tags_people_in_teams(plugin, mod, recv, as_role, users, team_id, upload_pdf):
    """document.shared: the person (tagged in Microsoft Teams) and their teams'
    channels; a share with a team reaches its members and its channel; never the
    actor. The requester is tagged when a review is completed."""
    rev, viewer, lead, adm = (as_role(r) for r in ("reviewer", "viewer", "lead", "admin"))
    add(viewer, recv.base + "/workflows/viewer")            # Teams format (not /services/)
    add(rev, recv.base + "/workflows/rev")
    add(lead, recv.base + "/workflows/team", team=team_id)
    h = users
    # reviewer shares their file with the viewer (no team): the viewer only
    doc = upload_pdf(rev, "NOTIF-SHARE-1.pdf")
    deliver(mod)
    recv.got.clear()
    r = rev.post(f"/api/documents/{doc['id']}/shares", headers=H,
                 json={"users": [h["viewer"]["id"]]})
    assert r.status_code == 200, r.text
    deliver(mod)
    assert [p for p, _ in recv.got] == ["/workflows/viewer"]
    card = recv.got[0][1]["attachments"][0]["content"]
    title = (f"NOTIF-SHARE-1.pdf: shared with @{h['viewer']['handle']} "
             f"by @{h['reviewer']['handle']}")
    assert card["body"][0]["text"] == title.replace("_", "\\_")
    assert card["msteams"]["entities"] == [{
        "type": "mention", "text": f"<at>{h['viewer']['handle']}</at>",
        "mentioned": {"id": h["viewer"]["email"], "name": h["viewer"]["handle"]}}]
    # the admin (no team) shares a file with the team: members + team channel,
    # nobody tagged; sharing it again sends nothing
    doc2 = upload_pdf(adm, "NOTIF-SHARE-2.pdf")
    deliver(mod)
    recv.got.clear()
    url = f"/api/documents/{doc2['id']}/shares"
    assert adm.post(url, headers=H, json={"teams": [team_id]}).status_code == 200
    assert adm.post(url, headers=H, json={"teams": [team_id]}).json()["added"]["teams"] == []
    deliver(mod)
    assert sorted(p for p, _ in recv.got) == ["/workflows/rev", "/workflows/team"]
    for _, body in recv.got:
        content = body["attachments"][0]["content"]
        assert content["body"][0]["text"].startswith("NOTIF-SHARE-2.pdf: shared with team "
                                                     "Plugin team by @")
        assert "msteams" not in content
    # the lead asks reviewer to review doc2; reviewer completes: the lead is tagged
    assert lead.put(f"/api/documents/{doc2['id']}/assignee", headers=H,
                    json={"user_id": h["reviewer"]["id"]}).status_code == 200
    version = save_review(rev, doc2["id"])
    assert rev.post(f"/api/documents/{doc2['id']}/complete", headers=H,
                    json={"version": version}).status_code == 200
    recv.got.clear()
    deliver(mod)
    team_msg = dict(recv.got)["/workflows/team"]["attachments"][0]["content"]
    assert team_msg["msteams"]["entities"][0]["mentioned"]["id"] == h["lead"]["email"]


def test_migration_adds_shared_to_old_channels(plugin, mod):
    """Migration 2: channels made before "shared" existed get it."""
    with db.session() as conn:
        conn.execute("INSERT INTO p_notifications_channel (owner_kind, owner_id, kind, url, "
                     "events, created_at) VALUES ('user', 1, 'slack', 'https://x', "
                     "'[\"mention\"]', 'n'), ('user', 1, 'slack', 'https://y', "
                     "'[\"mention\", \"shared\"]', 'n')")
        conn.execute(mod.notify.MIGRATIONS[1])
        rows = [json.loads(r[0]) for r in conn.execute(
            "SELECT events FROM p_notifications_channel ORDER BY id")]
        conn.execute("DELETE FROM p_notifications_channel")
    assert rows == [["mention", "shared"], ["mention", "shared"]]


def test_title_starts_with_the_file_name(plugin, mod):
    """A chat search on the file name gathers its messages: the name comes
    first, cut so that the event always fits in the 150-character title."""
    assert mod.notify._title("PLATE.pdf", "released by @a") == "PLATE.pdf: released by @a"
    long = mod.notify._title("N" * 200, "review completed by @someone.long")
    assert long.startswith("N" * 89 + "…: ") and long.endswith("by @someone.long")
    assert len(long) <= 150
