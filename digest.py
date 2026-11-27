"""The end-of-day digest: one message per user to their personal channels
with "Daily digest" on, only when it has something to say, once a day.

Sections (document names and links only; no comment text, no results):
    To review           assigned to me, not completed: oldest first, age in days
    Mentions not seen   documents where someone mentioned me and I haven't looked
    My files today      what others did today to the entries I uploaded
    Team <name>         for leads: today's counts and members' late reviews
"""

import json
import time
from datetime import datetime

from . import notify

PER_SECTION = 5
KIND_WORDS = {"completed": "review completed", "reopened": "review reopened",
              "released": "released", "version": "new version", "uploaded": "uploaded"}


def _epoch(iso):
    """Core timestamps are ISO 8601 with a UTC offset."""
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return None


def _days(iso, now):
    t = _epoch(iso)
    return 0 if t is None else max(0, int((now - t) // 86400))


def _today(iso, now):
    t = _epoch(iso)
    return t is not None and notify.today(t) == notify.today(now)


def _section(lines, title, items):
    """Add a heading and up to PER_SECTION items (+N more)."""
    if not items:
        return
    lines.append(f"{title} ({len(items)})")
    lines.extend(items[:PER_SECTION])
    if len(items) > PER_SECTION:
        lines.append(f"  +{len(items) - PER_SECTION} more")


def _open_assigned(ctx, user_id, now):
    """[(age days, row)] of the user's open assignments, oldest first."""
    rows = [r for r in ctx.docs.involved(user_id)
            if r.get("involved", {}).get("assigned") and not r.get("completed")]
    out = [(_days(r.get("assigned_at") or r.get("uploaded_at"), now), r) for r in rows]
    return sorted(out, key=lambda x: -x[0])


def build(user, now=None):
    """(title, lines, item count) of a user's digest; lines empty = nothing to say."""
    ctx = notify.CTX
    now = time.time() if now is None else now
    day = notify.today(now)
    uid = user["id"]
    lines = []
    items = 0

    todo = _open_assigned(ctx, uid, now)
    _section(lines, "To review", [
        {"text": f"• {r['name']} · " + ("new today" if _today(r.get("assigned_at"), now)
                                         else f"{age} day{'s' if age != 1 else ''}"),
         "doc": r["id"]} for age, r in todo])
    items += len(todo)

    by_doc = {}
    for m in ctx.docs.unseen_mentions(uid):
        by_doc.setdefault(m["document_id"], []).append(m)
    mentioned = []
    for doc_id, ms in by_doc.items():
        doc = ctx.docs.get(doc_id)
        if doc:
            who = ", ".join(dict.fromkeys(notify._handle(m["by_user"]) for m in ms))
            mentioned.append({"text": f"• {doc['name']} · by {who}", "doc": doc_id})
    _section(lines, "Mentions not seen", mentioned)
    items += len(mentioned)

    mine = {r["series_id"] for r in ctx.docs.involved(uid) if r.get("involved", {}).get("uploaded")}
    with ctx.db() as conn:
        acts = conn.execute("SELECT * FROM p_notifications_activity WHERE day = ? ORDER BY at",
                            (day,)).fetchall()
    today_mine = []
    seen = set()
    for a in acts:
        if a["series_id"] in mine and a["actor"] != uid and a["kind"] != "uploaded":
            doc = ctx.docs.get(a["document_id"])
            key = (a["document_id"], a["kind"])
            if doc and key not in seen:
                seen.add(key)
                today_mine.append({"text": f"• {doc['name']} · {KIND_WORDS[a['kind']]} by "
                                           f"{notify._handle(a['actor'])}",
                                   "doc": a["document_id"]})
    _section(lines, "My files today", today_mine)
    items += len(today_mine)

    stale = ctx.settings.get("stale_days", 5)
    for team in ctx.users.teams_of(uid):
        if not team["lead"]:
            continue
        members = {m["id"]: m for m in ctx.users.members(team["id"]) if m["active"]}
        counts = {}
        for a in acts:
            if a["actor"] in members:
                counts[a["kind"]] = counts.get(a["kind"], 0) + 1
        late = []
        for mid, m in members.items():
            for age, r in _open_assigned(ctx, mid, now):
                if age >= stale:
                    late.append((age, {"text": f"• {r['name']} · @{m['handle']} · {age} days",
                                       "doc": r["id"]}))
        late.sort(key=lambda x: -x[0])
        if not counts and not late:
            continue
        summary = ", ".join(f"{n} {KIND_WORDS[k]}" for k, n in sorted(counts.items()))
        lines.append(f"Team {team['name']} today: {summary or 'no activity'}")
        _section(lines, f"  Open for {stale}+ days", [x[1] for x in late])
        items += sum(counts.values()) + len(late)

    when = time.strftime("%a %d %b", time.localtime(now))
    return f"Inspector · your day ({when})", _fit(lines), items


def _fit(lines, max_lines=25, max_chars=2300):
    """Cut the digest to what one message may carry (names can be long)."""
    text = lambda x: x["text"] if isinstance(x, dict) else x            # noqa: E731
    out, total = [], 0
    for i, ln in enumerate(lines):
        n = min(len(text(ln)), 200)
        if (len(out) == max_lines - 1 and i < len(lines) - 1) or total + n > max_chars:
            out.append("… (more in Inspector)")
            break
        out.append(ln)
        total += n
    return out


def due_today(now):
    """Is it digest time (setting digest_time, weekdays unless digest_weekends)?"""
    ctx = notify.CTX
    lt = time.localtime(now)
    if lt.tm_wday >= 5 and not ctx.settings.get("digest_weekends", False):
        return False
    hh, mm = (int(x) for x in ctx.settings.get("digest_time", "17:30").split(":"))
    return (lt.tm_hour, lt.tm_min) >= (hh, mm)


def run(now=None, only_user=None, force=False):
    """Send today's digests not sent yet (checked every minute; a run missed
    while the server was down happens at start the same day). force: ignore the
    time and the once-a-day record (admin CLI). Returns {user id: items}."""
    ctx = notify.CTX
    now = time.time() if now is None else now
    if not force and not due_today(now):
        return {}
    day = notify.today(now)
    with ctx.db() as conn:
        rows = conn.execute(
            "SELECT owner_id, url, id FROM p_notifications_channel WHERE owner_kind = 'user' "
            "AND digest = 1 AND disabled = 0 ORDER BY id").fetchall()
        done = {r[0] for r in conn.execute("SELECT user_id FROM p_notifications_digest "
                                           "WHERE day = ?", (day,))}
    users = {}
    for r in rows:
        if only_user is not None and r["owner_id"] != only_user:
            continue
        if force or r["owner_id"] not in done:
            users.setdefault(r["owner_id"], []).append(r)
    out = {}
    for uid, channels in users.items():
        user = ctx.users.get(uid)
        if not user or not user["active"] or not ctx.is_enabled(user):
            continue
        title, lines, items = build(user, now)
        with ctx.db() as conn:
            conn.execute("INSERT OR REPLACE INTO p_notifications_digest (user_id, day, items) "
                         "VALUES (?, ?, ?)", (uid, day, items))
        out[uid] = items
        if not lines:
            continue                                # nothing to say: no message
        msg = json.dumps({"title": title, "lines": lines})
        ctx.outbound.message(title, lines)          # fits (raises otherwise)
        with ctx.db() as conn:
            for url in dict.fromkeys(c["url"] for c in channels):
                cid = next(c["id"] for c in channels if c["url"] == url)
                conn.execute("INSERT INTO p_notifications_outbox (channel_id, message, "
                             "created_at, next_at) VALUES (?, ?, ?, ?)", (cid, msg, now, now))
        ctx.log("digest", channels=len(channels), items=items)
    return out
