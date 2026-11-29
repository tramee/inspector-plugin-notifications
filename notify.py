"""Channels (webhooks pasted by a user or a team lead), the events that
become messages, the outbox and its delivery.

What a message says (privacy rule, docs/plugins.md): the event, @handles, the
document name and a link to the review. Never comment text (mention
excerpts), checklist answers, marks or anything read from the files.
"""

import json
import re
import time

CTX = None

# event keys a channel can subscribe to -> label (UI)
PERSONAL = {
    "mention": "Someone mentions me",
    "assigned": "A file is assigned to me",
    "version": "New version of a file I uploaded or review",
    "completed": "Review of my file, or one I requested, completed",
    "reopened": "Review of my file, or one I requested, reopened",
    "released": "My file released",
    "shared": "A file is shared with me or my team",
}
TEAM = {
    "uploaded": "A member uploads a new file",
    "version": "New version of a member's file",
    "completed": "Review of a member's file completed",
    "released": "A member's file released",
    "shared": "A file is shared with the team or a member",
}
MAX_TAGS = 20                           # people tagged in one message (Teams)
MAX_CHANNELS = 5
MAX_LABEL = 60
BACKOFF_S = (60, 300, 1800, 7200)       # after attempt 1, 2, 3, 4; then give up
MAX_ATTEMPTS = 5
DISABLE_AFTER = 5                       # consecutive failures
BATCH = 30                              # messages per delivery round
KEEP_S = 7 * 86400                      # sent / failed messages kept
ACTIVITY_KEEP_DAYS = 14


def init(ctx):
    global CTX
    CTX = ctx


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def today(t=None):
    return time.strftime("%Y-%m-%d", time.localtime(t))


MIGRATIONS = [
    """CREATE TABLE p_notifications_channel (
           id          INTEGER PRIMARY KEY,
           owner_kind  TEXT NOT NULL CHECK (owner_kind IN ('user', 'team')),
           owner_id    INTEGER NOT NULL,
           kind        TEXT NOT NULL,
           url         TEXT NOT NULL,
           label       TEXT NOT NULL DEFAULT '',
           events      TEXT NOT NULL,
           digest      INTEGER NOT NULL DEFAULT 0,
           created_by  INTEGER,
           created_at  TEXT NOT NULL,
           last_ok_at  TEXT,
           last_error  TEXT,
           fails       INTEGER NOT NULL DEFAULT 0,
           disabled    INTEGER NOT NULL DEFAULT 0);
       CREATE INDEX p_notifications_channel_owner ON p_notifications_channel(owner_kind, owner_id);
       CREATE TABLE p_notifications_outbox (
           id          INTEGER PRIMARY KEY,
           channel_id  INTEGER NOT NULL,
           message     TEXT NOT NULL,
           created_at  REAL NOT NULL,
           attempts    INTEGER NOT NULL DEFAULT 0,
           next_at     REAL NOT NULL,
           sent_at     REAL,
           failed_at   REAL,
           error       TEXT);
       CREATE INDEX p_notifications_outbox_due ON p_notifications_outbox(next_at)
           WHERE sent_at IS NULL AND failed_at IS NULL;
       CREATE TABLE p_notifications_mention (
           user_id      INTEGER NOT NULL,
           document_id  TEXT NOT NULL,
           actors       TEXT NOT NULL,
           mention_ids  TEXT NOT NULL,
           first_at     REAL NOT NULL,
           PRIMARY KEY (user_id, document_id));
       CREATE TABLE p_notifications_activity (
           id           INTEGER PRIMARY KEY,
           day          TEXT NOT NULL,
           kind         TEXT NOT NULL,
           document_id  TEXT NOT NULL,
           series_id    TEXT,
           actor        INTEGER,
           at           REAL NOT NULL);
       CREATE INDEX p_notifications_activity_day ON p_notifications_activity(day);
       CREATE TABLE p_notifications_digest (
           user_id  INTEGER NOT NULL,
           day      TEXT NOT NULL,
           items    INTEGER NOT NULL DEFAULT 0,
           PRIMARY KEY (user_id, day))""",
    # 2: the "shared" event, on for every existing channel (as for a new one)
    """UPDATE p_notifications_channel SET events = json_insert(events, '$[#]', 'shared')
       WHERE NOT EXISTS (SELECT 1 FROM json_each(events) WHERE value = 'shared')""",
]


# ---------- channels ----------

class Forbidden(Exception):
    pass


def _row(r):
    return {"id": r["id"], "owner": r["owner_kind"], "kind": r["kind"],
            "kind_label": CTX.outbound.LABELS.get(r["kind"], r["kind"]),
            "label": r["label"], "masked": CTX.outbound.check_url(r["url"])["masked"]
            if _allowed(r["url"]) else "(no longer allowed)",
            "events": json.loads(r["events"]), "digest": bool(r["digest"]),
            "disabled": bool(r["disabled"]), "last_error": r["last_error"],
            "last_ok_at": r["last_ok_at"], "fails": r["fails"]}


def _allowed(url):
    try:
        CTX.outbound.check_url(url)
        return True
    except CTX.docs.InvalidInput:
        return False


def list_channels(owner_kind, owner_id):
    with CTX.db() as conn:
        rows = conn.execute("SELECT * FROM p_notifications_channel WHERE owner_kind = ? "
                            "AND owner_id = ? ORDER BY id", (owner_kind, owner_id)).fetchall()
    return [_row(r) for r in rows]


def _events(owner_kind, value):
    allowed = PERSONAL if owner_kind == "user" else TEAM
    if value is None:
        return list(allowed)
    if not isinstance(value, list) or not all(isinstance(e, str) for e in value):
        raise CTX.docs.InvalidInput("events: a list of event names.")
    bad = [e for e in value if e not in allowed]
    if bad:
        raise CTX.docs.InvalidInput(f"Unknown event: {', '.join(bad)}.")
    return [e for e in allowed if e in value]        # stable order, no duplicates


def _label(value, default=""):
    if value is None:
        return default
    if not isinstance(value, str) or len(value.strip()) > MAX_LABEL:
        raise CTX.docs.InvalidInput(f"Name: at most {MAX_LABEL} characters.")
    return value.strip()


def add_channel(owner_kind, owner_id, actor_id, body):
    if not isinstance(body, dict):
        raise CTX.docs.InvalidInput("Invalid request.")
    url = body.get("url")
    info = CTX.outbound.check_url(url)              # InvalidInput -> 400
    events = _events(owner_kind, body.get("events"))
    digest = owner_kind == "user" and bool(body.get("digest", True))
    label = _label(body.get("label"), CTX.outbound.LABELS[info["kind"]])
    with CTX.db() as conn:
        rows = conn.execute("SELECT url FROM p_notifications_channel WHERE owner_kind = ? "
                            "AND owner_id = ?", (owner_kind, owner_id)).fetchall()
        if len(rows) >= MAX_CHANNELS:
            raise CTX.docs.InvalidInput(f"At most {MAX_CHANNELS} channels.")
        if any(r["url"] == url.strip() for r in rows):
            raise CTX.docs.InvalidInput("This webhook is already linked.")
        cid = conn.execute(
            """INSERT INTO p_notifications_channel (owner_kind, owner_id, kind, url, label,
               events, digest, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (owner_kind, owner_id, info["kind"], url.strip(), label, json.dumps(events),
             int(digest), actor_id, now_iso())).lastrowid
    CTX.log("channel.added", owner=owner_kind, kind=info["kind"])
    return get_channel(cid)


def get_channel(cid, raw=False):
    with CTX.db() as conn:
        r = conn.execute("SELECT * FROM p_notifications_channel WHERE id = ?", (cid,)).fetchone()
    if not r:
        raise CTX.docs.NotFound("Channel not found.")
    return r if raw else _row(r)


def check_owner(user, ch):
    """Raise Forbidden unless the user may change this channel (row)."""
    if ch["owner_kind"] == "user":
        if ch["owner_id"] != user["id"]:
            raise CTX.docs.NotFound("Channel not found.")
        return
    if user.get("role") == "admin":
        return
    if not any(t["id"] == ch["owner_id"] and t["lead"] for t in CTX.users.teams_of(user["id"])):
        raise Forbidden("Only the team's leads can change its channels.")


def update_channel(cid, body):
    if not isinstance(body, dict):
        raise CTX.docs.InvalidInput("Invalid request.")
    ch = get_channel(cid, raw=True)
    sets, args = [], []
    if "label" in body:
        sets.append("label = ?")
        args.append(_label(body["label"], ch["label"]) or CTX.outbound.LABELS[ch["kind"]])
    if "events" in body:
        sets.append("events = ?")
        args.append(json.dumps(_events(ch["owner_kind"], body["events"])))
    if "digest" in body and ch["owner_kind"] == "user":
        sets.append("digest = ?")
        args.append(int(bool(body["digest"])))
    if body.get("enabled") is True:                 # turn on again after failures
        sets += ["disabled = 0", "fails = 0"]
    if sets:
        with CTX.db() as conn:
            conn.execute(f"UPDATE p_notifications_channel SET {', '.join(sets)} WHERE id = ?",
                         (*args, cid))
    return get_channel(cid)


def delete_channel(cid):
    ch = get_channel(cid, raw=True)
    with CTX.db() as conn:
        conn.execute("DELETE FROM p_notifications_outbox WHERE channel_id = ?", (cid,))
        conn.execute("DELETE FROM p_notifications_channel WHERE id = ?", (cid,))
    CTX.log("channel.removed", owner=ch["owner_kind"])


def test_channel(cid, user):
    """Send a test message now; the result updates the channel's status."""
    ch = get_channel(cid, raw=True)
    where = ("your personal channel" if ch["owner_kind"] == "user"
             else f"the channel of team {(CTX.users.team(ch['owner_id']) or {}).get('name', '?')}")
    res = CTX.outbound.send(ch["url"], "Inspector: test message",
                            [f"@{user['handle']} linked {where}. Notifications will arrive here."],
                            color="info")
    _record_result(ch["id"], res)
    CTX.log("test", ok=res.ok)
    return {"ok": res.ok, "error": None if res.ok else res.error, "channel": get_channel(cid)}


def _record_result(cid, res):
    with CTX.db() as conn:
        if res.ok:
            conn.execute("UPDATE p_notifications_channel SET last_ok_at = ?, last_error = NULL, "
                         "fails = 0 WHERE id = ?", (now_iso(), cid))
            return
        error = res.error or "failed"
        if res.gone:
            error = f"{error}: the webhook no longer exists"
        conn.execute("UPDATE p_notifications_channel SET last_error = ?, fails = fails + 1 "
                     "WHERE id = ?", (f"{now_iso()[:16].replace('T', ' ')} {error}"[:200], cid))
        r = conn.execute("SELECT fails, disabled FROM p_notifications_channel WHERE id = ?",
                         (cid,)).fetchone()
        if r and not r["disabled"] and (res.gone or r["fails"] >= DISABLE_AFTER):
            conn.execute("UPDATE p_notifications_channel SET disabled = 1 WHERE id = ?", (cid,))
            conn.execute("UPDATE p_notifications_outbox SET failed_at = ?, error = 'channel off' "
                         "WHERE channel_id = ? AND sent_at IS NULL AND failed_at IS NULL",
                         (time.time(), cid))
            CTX.log("channel.disabled", why="gone" if res.gone else "failures", fails=r["fails"])


# ---------- events -> messages ----------

NAME_MAX = 90           # of the 150 characters of a title: the event always fits


def _title(name, text):
    """"<file name>: <what happened>". The name comes first, so a chat search
    or filter on it gathers a file's messages (webhooks can't post in threads)."""
    if len(name) > NAME_MAX:
        name = name[:NAME_MAX - 1] + "…"
    return f"{name}: {text}"


def _handle(user_id):
    u = CTX.users.get(user_id) if user_id else None
    return f"@{u['handle']}" if u else "someone"


def _tag(user_id):
    """{"name", "email"} to tag the user (Microsoft Teams: the email is their
    sign-in name), or None."""
    u = CTX.users.get(user_id) if user_id else None
    if not u or not u["active"] or not re.fullmatch(r"[\w.\- ]{1,64}", u["handle"] or ""):
        return None
    return {"name": u["handle"], "email": u["email"]}


def _tags(user_ids):
    return [t for t in (_tag(u) for u in dict.fromkeys(user_ids)) if t][:MAX_TAGS]


def _personal_channels(conn, user_id, event):
    return [r for r in conn.execute(
        "SELECT * FROM p_notifications_channel WHERE owner_kind = 'user' AND owner_id = ? "
        "AND disabled = 0", (user_id,)) if event in json.loads(r["events"])]


def _team_channels(conn, team_id, event):
    return [r for r in conn.execute(
        "SELECT * FROM p_notifications_channel WHERE owner_kind = 'team' AND owner_id = ? "
        "AND disabled = 0", (team_id,)) if event in json.loads(r["events"])]


def _wants(user_id, actor):
    """A user gets personal messages: active, not the actor, plugin on for them."""
    if not user_id or user_id == actor:
        return False
    u = CTX.users.get(user_id)
    return bool(u and u["active"] and CTX.is_enabled(u))


def queue(users=(), teams=(), personal_event=None, team_event=None, actor=None,
          message=None, now=None):
    """Put one message in the outbox of every matching channel: the personal
    channels of `users` (subscribed to personal_event) and the channels of
    `teams` (team_event). A webhook URL linked several times gets it once."""
    now = time.time() if now is None else now
    CTX.outbound.message(**message)                 # checked now, not at delivery
    text = json.dumps(message)
    targets = {}                                    # url -> channel id
    with CTX.db() as conn:
        if personal_event:
            for uid in dict.fromkeys(users):
                if _wants(uid, actor):
                    for ch in _personal_channels(conn, uid, personal_event):
                        targets.setdefault(ch["url"], ch["id"])
        if team_event:
            for tid in dict.fromkeys(teams):
                if CTX.team_enabled(tid, conn=conn):
                    for ch in _team_channels(conn, tid, team_event):
                        targets.setdefault(ch["url"], ch["id"])
        conn.executemany("INSERT INTO p_notifications_outbox (channel_id, message, created_at, "
                         "next_at) VALUES (?, ?, ?, ?)",
                         [(cid, text, now, now) for cid in targets.values()])
    return len(targets)


def _teams_of(user_ids):
    out = []
    for uid in dict.fromkeys(u for u in user_ids if u):
        out += [t["id"] for t in CTX.users.teams_of(uid) if t["id"] not in out]
    return out


def _activity(ev, kind):
    with CTX.db() as conn:
        conn.execute("INSERT INTO p_notifications_activity (day, kind, document_id, series_id, "
                     "actor, at) VALUES (?, ?, ?, ?, ?, ?)",
                     (today(ev["t"]), kind, ev["doc_id"], ev.get("series_id"), ev.get("actor"),
                      ev["t"]))


def on_event(ev):
    """Handler of the core events (worker thread, after commit)."""
    event, doc_id, actor = ev["event"], ev["doc_id"], ev.get("actor")
    if event == "mention.created":
        return _pending_mention(ev)
    doc = CTX.docs.get(doc_id)
    if not doc:
        return
    name, who = doc["name"], _handle(actor)
    people = CTX.docs.people(doc_id)
    owners = people["uploaders"]
    concerned = owners + ([people["assignee"]] if people["assignee"] else [])
    # who asked for the review: the one who assigned it (the requester)
    asked = owners + ([doc["assigned_by"]] if doc.get("assigned_by") else [])
    msg = None
    if event == "assignee.changed":
        if ev.get("assignee"):
            n = queue(users=[ev["assignee"]], personal_event="assigned", actor=actor,
                      message={"title": _title(name, f"{who} assigned it to you"),
                               "doc": doc_id,
                               "mentions": _tags([ev["assignee"]])})
            CTX.log("queued", event="assigned", n=n)
        return
    if event == "document.shared":
        return _shared(ev, doc, who)
    if event == "document.created":
        _activity(ev, "uploaded")
        msg = {"title": _title(name, f"uploaded by {who}"), "doc": doc_id}
        args = dict(teams=_teams_of(owners), team_event="uploaded")
    elif event == "version.created":
        _activity(ev, "version")
        msg = {"title": _title(name, f"version {doc['version']} uploaded by {who}"),
               "doc": doc_id}
        args = dict(users=concerned, personal_event="version",
                    teams=_teams_of(owners), team_event="version")
    elif event == "review.completed":
        _activity(ev, "completed")
        requester = doc.get("assigned_by")
        msg = {"title": _title(name, f"review completed by {who}"), "doc": doc_id,
               "color": "good",
               "mentions": _tags([requester] if requester and requester != actor else [])}
        args = dict(users=asked, personal_event="completed",
                    teams=_teams_of(concerned), team_event="completed")
    elif event == "review.reopened":
        _activity(ev, "reopened")
        msg = {"title": _title(name, f"review reopened by {who}"), "doc": doc_id,
               "color": "warn"}
        args = dict(users=asked, personal_event="reopened")
    elif event == "document.released":
        _activity(ev, "released")
        msg = {"title": _title(name, f"released by {who}"), "doc": doc_id, "color": "good"}
        args = dict(users=owners, personal_event="released",
                    teams=_teams_of(concerned), team_event="released")
    else:
        return
    n = queue(actor=actor, message=msg, **args)
    CTX.log("queued", event=event, n=n)


def _shared(ev, doc, who):
    """document.shared: the people it was shared with and the members of the
    teams (personal "shared"); the channels of those teams and of the people's
    teams (team "shared"). The people are tagged; a team is named."""
    users = list(ev.get("users") or ())
    teams = [t for t in ev.get("teams") or () if CTX.users.team(t)]
    names = [_handle(u) for u in users] + [f"team {CTX.users.team(t)['name']}" for t in teams]
    members = [m["id"] for t in teams for m in CTX.users.members(t)]
    msg = {"title": _title(doc["name"], f"shared with {', '.join(names) or 'you'} by {who}"),
           "doc": ev["doc_id"], "mentions": _tags(users)}
    n = queue(users=users + members, personal_event="shared",
              teams=teams + _teams_of(users), team_event="shared",
              actor=ev.get("actor"), message=msg)
    CTX.log("queued", event="document.shared", n=n)


EVENTS = ("mention.created", "assignee.changed", "document.created", "version.created",
          "review.completed", "review.reopened", "document.released", "document.shared")


# ---------- mentions: wait, group, drop when seen ----------

def _pending_mention(ev):
    uid, actor = ev.get("mentioned"), ev.get("actor")
    if not uid or uid == actor:
        return
    with CTX.db() as conn:          # one statement: two events may arrive at once
        conn.execute(
            """INSERT INTO p_notifications_mention (user_id, document_id, actors, mention_ids,
                   first_at) VALUES (?1, ?2, json_array(?3), json_array(?4), ?5)
               ON CONFLICT (user_id, document_id) DO UPDATE SET
                   actors = json_insert(actors, '$[#]', ?3),
                   mention_ids = json_insert(mention_ids, '$[#]', ?4)""",
            (uid, ev["doc_id"], actor, ev.get("mention_id"), ev["t"]))


def _mention_title(actors, name):
    names = [_handle(a) for a in dict.fromkeys(actors)]
    who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    times = f" {len(actors)} times" if len(names) == 1 and len(actors) > 1 else ""
    return _title(name, f"{who} mentioned you{times}")


def flush_mentions(now=None):
    """Send the mentions that waited long enough and are still unseen."""
    now = time.time() if now is None else now
    delay = CTX.settings.get("mention_delay", 60)
    with CTX.db() as conn:
        rows = conn.execute("SELECT * FROM p_notifications_mention WHERE first_at <= ?",
                            (now - delay,)).fetchall()
        # unchanged rows only: a mention that came in meanwhile stays for the next round
        conn.executemany("DELETE FROM p_notifications_mention WHERE user_id = ? AND "
                         "document_id = ? AND mention_ids = ?",
                         [(r["user_id"], r["document_id"], r["mention_ids"]) for r in rows])
    sent = 0
    for r in rows:
        ids = [i for i in json.loads(r["mention_ids"]) if i is not None]
        unseen = CTX.docs.unseen_mentions(r["user_id"], ids=ids)
        doc = CTX.docs.get(r["document_id"])
        if not unseen or not doc:
            continue                                # opened in the meantime: no message
        actors = [m["by_user"] for m in unseen]
        sent += queue(users=[r["user_id"]], personal_event="mention", actor=None, now=now,
                      message={"title": _mention_title(actors, doc["name"]),
                               "doc": r["document_id"]})
    return sent


# ---------- delivery ----------

def deliver(now=None):
    """One delivery round: due mentions, then due messages; old rows pruned."""
    now = time.time() if now is None else now
    flush_mentions(now)
    with CTX.db() as conn:
        due = conn.execute(
            """SELECT o.id, o.message, o.attempts, c.id AS cid, c.url FROM p_notifications_outbox o
               JOIN p_notifications_channel c ON c.id = o.channel_id
               WHERE o.sent_at IS NULL AND o.failed_at IS NULL AND o.next_at <= ?
                 AND c.disabled = 0
               ORDER BY o.id LIMIT ?""", (now, BATCH)).fetchall()
    ok = failed = 0
    off = set()                                     # channels turned off in this round
    for r in due:
        if r["cid"] in off:
            continue
        try:
            res = CTX.outbound.send(r["url"], **json.loads(r["message"]))
        except CTX.docs.InvalidInput as exc:        # URL no longer allowed, bad message
            res = CTX.outbound.Result(False, None, str(exc))
        attempts = r["attempts"] + 1
        with CTX.db() as conn:
            if res.ok:
                conn.execute("UPDATE p_notifications_outbox SET sent_at = ?, attempts = ? "
                             "WHERE id = ?", (now, attempts, r["id"]))
            elif res.retry_after and attempts < MAX_ATTEMPTS:
                conn.execute("UPDATE p_notifications_outbox SET attempts = ?, next_at = ?, "
                             "error = ? WHERE id = ?",
                             (attempts, now + res.retry_after, res.error, r["id"]))
            elif attempts < MAX_ATTEMPTS and not res.gone and res.status is not None \
                    and 400 <= res.status < 500 and res.status not in (408, 429):
                conn.execute("UPDATE p_notifications_outbox SET attempts = ?, failed_at = ?, "
                             "error = ? WHERE id = ?", (attempts, now, res.error, r["id"]))
            elif attempts < MAX_ATTEMPTS and not res.gone:
                conn.execute("UPDATE p_notifications_outbox SET attempts = ?, next_at = ?, "
                             "error = ? WHERE id = ?",
                             (attempts, now + BACKOFF_S[attempts - 1], res.error, r["id"]))
            else:
                conn.execute("UPDATE p_notifications_outbox SET attempts = ?, failed_at = ?, "
                             "error = ? WHERE id = ?", (attempts, now, res.error, r["id"]))
        _record_result(r["cid"], res)
        if res.ok:
            ok += 1
        else:
            failed += 1
            if get_channel(r["cid"], raw=True)["disabled"]:
                off.add(r["cid"])
    if ok or failed:
        CTX.log("sent", ok=ok, failed=failed)
    prune(now)
    return {"ok": ok, "failed": failed}


def prune(now=None):
    now = time.time() if now is None else now
    with CTX.db() as conn:
        conn.execute("DELETE FROM p_notifications_outbox WHERE COALESCE(sent_at, failed_at) < ?",
                     (now - KEEP_S,))
        conn.execute("DELETE FROM p_notifications_activity WHERE at < ?",
                     (now - ACTIVITY_KEEP_DAYS * 86400,))
        conn.execute("DELETE FROM p_notifications_digest WHERE day < ?",
                     (today(now - ACTIVITY_KEEP_DAYS * 86400),))
        teams = conn.execute("SELECT DISTINCT owner_id FROM p_notifications_channel "
                             "WHERE owner_kind = 'team'").fetchall()
    for (tid,) in teams:
        if CTX.users.team(tid) is None:             # team deleted: its channels go
            with CTX.db() as conn:
                conn.execute("DELETE FROM p_notifications_outbox WHERE channel_id IN (SELECT id "
                             "FROM p_notifications_channel WHERE owner_kind = 'team' AND "
                             "owner_id = ?)", (tid,))
                conn.execute("DELETE FROM p_notifications_channel WHERE owner_kind = 'team' "
                             "AND owner_id = ?", (tid,))


def purge(conn, doc_ids):
    """document.purge hook: forget deleted documents."""
    for d in doc_ids:
        conn.execute("DELETE FROM p_notifications_mention WHERE document_id = ?", (d,))
        conn.execute("DELETE FROM p_notifications_activity WHERE document_id = ?", (d,))
        conn.execute("DELETE FROM p_notifications_outbox WHERE sent_at IS NULL AND "
                     "json_extract(message, '$.doc') = ?", (d,))
