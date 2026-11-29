# Chat notifications: an Inspector plugin

Messages in Slack, Discord or Microsoft Teams when you are mentioned,
assigned or a file is shared with you, and when your files move on, plus a
**daily digest**. Leads can link a
team channel. Messages carry the document name and a link, never its content
or comments.

Requires Inspector with plugin API **1**, with file sharing (event
`document.shared`) and `ctx.outbound` mentions (2026-11-29 or later). Built in: Inspector includes it as a
submodule at `plugins/notifications/`.

## 1. What it does

- **Personal channels:**
  - Open the **account dialog** (@name), then "Chat notifications".
  - Paste an incoming webhook URL. It can come from Slack, Discord, or a
    Microsoft Teams Workflow ("Post to a channel when a webhook request is
    received"). The type is detected from the URL.
  - Pick the events: mentioned, assigned, new version, review completed,
    reopened, released, shared with me (or my team). "Completed" and
    "reopened" reach the uploaders and the person who requested the review
    (who assigned it). You can also turn on the **daily digest**.
  - **Send test** checks the link.
  - Up to 5 channels per owner. The URL is shown masked; to change it, paste a
    new one.
- **Team channels:** on the **Team** page, leads link channels for the teams
  they lead. Events: a member uploads a file or a new version, a member's
  review is completed, a member's file is released, a file is shared with the
  team or a member. A team channel works while
  the plugin is on for that team: on by default for the team, or for all users.
- **Rules:**
  - Every message starts with the file name ("PLATE-220.pdf: review completed
    by @j.doe"). Webhooks can't post in threads, so search or filter the chat
    on a file name to see all its messages.
  - You are never notified of your own action.
  - Mentions wait (60 s by default) and are grouped per person and file. They
    are dropped if the file was opened in the meantime.
  - The same webhook linked by several teams gets a message once.
  - **Tags (Microsoft Teams):** the person a file is shared with, the
    assignee, and the requester of a completed review are tagged
    (`<at>handle</at>`). Teams identifies them by their Inspector email,
    which must be their Microsoft 365 sign-in name. Slack and Discord show
    the @handle as text only.
- **Daily digest** (one message, only when it has something to say, once a
  day), with these sections:
  - **To review**: oldest first, with the age;
  - **Mentions not seen**;
  - **My files today**: what others did to your entries;
  - **for leads**: the team's day and the reviews open too long.
- **Delivery:**
  - Messages wait in an outbox, which a job empties every 15 s.
  - Failures are retried after 1 min, 5 min, 30 min and 2 h (5 attempts in
    all). A `Retry-After` on 429 is honoured.
  - A webhook that is gone (404/410) or keeps failing is turned off. The dialog
    shows this.
  - Sent rows are kept 7 days.
- **Privacy:** a message holds the event, @handles, document names and links
  to the review. It never holds comments, results or anything read from the
  files. Everything leaves through the core's `ctx.outbound`, which enforces
  the webhook host allowlist and formats the Slack / Discord / Teams payload.

API (under `/api/plugins/notifications/`): `GET|POST /channels`,
`GET|POST /teams/{team_id}/channels` (leads), `PATCH|DELETE /channels/{cid}`,
`POST /channels/{cid}/test`.

## 2. Logging

Everything goes to Inspector's event log, with `p` = `notifications`. No
webhook URL or message text is logged.

| Event | Stream | Payload | When |
|---|---|---|---|
| `p.notifications.channel.added` | activity | `owner` (`user`/`team`), `kind` (`slack`/`discord`/`teams`) | a webhook was linked |
| `p.notifications.channel.removed` | activity | `owner` | a webhook was unlinked |
| `p.notifications.channel.disabled` | activity | `why` (`gone`/`failures`), `fails` (int) | a webhook was turned off |
| `p.notifications.test` | activity | `ok` (bool) | Send test |
| `p.notifications.queued` | activity | `event` (str), `n` (int) | messages put in the outbox for a core event |
| `p.notifications.sent` | activity | `ok`, `failed` (int) | a delivery round that sent something |
| `p.notifications.digest` | activity | `channels`, `items` (int) | a daily digest was queued for a user |

The core also logs these for the plugin:
- one `outbound` line per message sent (plugin, host, kind, bytes, status);
- `api` lines for the plugin's routes;
- `err` lines for exceptions;
- `plugin.job` lines for failed or slow `deliver` / `digest` jobs;
- `plugin.loaded` / `plugin.broken`.

Export with `python -m webapp.admin export-log --plugin notifications`.

## 3. Installation and settings

- **Default:** on for all users (`"default": "on"`).
- **Python packages:** none. Sending uses the core's `ctx.outbound`
  (`urllib`, 10 s timeout, no redirects).
- **Environment variables** (Inspector container):

| Variable | Effect |
|---|---|
| `INSPECTOR_PUBLIC_URL` | The address users open. Without it, messages have no links, and the admin sees a warning. |
| `INSPECTOR_OUTBOUND_ALLOW` | Extra webhook prefixes, `scheme://host[:port]`, comma separated: a self-hosted chat, or a local receiver in tests. Slack, Discord and Teams are allowed without it. |
| `TZ` | Time zone of the digest time. |

- **Admin settings** (Admin → Plugins):

| Setting | Type | Default | Effect |
|---|---|---|---|
| `digest_time` | `HH:MM` | `17:30` | when the daily digest is sent (server time zone) |
| `digest_weekends` | bool | false | also send it on Saturday and Sunday |
| `stale_days` | int 1–60 | 5 | leads: open reviews count as late after this many days |
| `mention_delay` | int 0–3600 s | 60 | wait before sending a mention (grouping, dropped if seen) |

- **Per user / per team:** channels (URL, name, events, digest on/off), set in
  the account dialog and on the Team page.
- **Data:** tables `p_notifications_channel`, `_outbox`, `_mention`,
  `_activity` and `_digest`. Rows of deleted documents go through the
  `document.purge` hook.

## 4. Development

Work inside an Inspector checkout (the submodule is at `plugins/notifications`):

```
.venv/bin/pytest plugins/notifications
```

The browser test plays the chat service with a local receiver on
127.0.0.1:8799. It needs a fresh server with j.doe, b.second and a.admin, and
`INSPECTOR_OUTBOUND_ALLOW=http://127.0.0.1:8799
INSPECTOR_PUBLIC_URL=http://localhost:8767`. Then run:
```
.venv/bin/python plugins/notifications/tests/ui_notifications.py test
```
