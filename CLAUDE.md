# CLAUDE.md: notifications plugin

Chat notifications (Slack, Discord, Teams Workflows) for personal and team
channels: instant messages for core events, plus a daily digest. For users:
README.md.

## Where this runs
- A **git submodule** of Inspector at `plugins/notifications/`. Run every
  command from the **Inspector root** (`../..`).
- API reference: Inspector `docs/plugins.md`. Repository rules (README/CLAUDE.md
  sections, workflow): `docs/plugins.md`, "A plugin's repository".

## Layout
| File | What |
|---|---|
| `plugin.json` | manifest: settings (digest time, weekends, stale days, mention delay), log events |
| `plugin.py` | `setup(ctx)`: routes, event subscriptions, `document.purge`, jobs `deliver` (15 s) and `digest` (60 s) |
| `notify.py` | channels (CRUD, owner checks), event → outbox, mention grouping, delivery with retries, pruning; `MIGRATIONS` |
| `digest.py` | the daily digest: sections, "is it time", once a day per user |
| `static/main.js`, `main.css` | account dialog section + Team page section |
| `tests/test_notifications.py` | pytest; `ui_notifications.py` is Playwright with a fake webhook receiver |

## Commands (from the Inspector root)
- Tests: `.venv/bin/pytest plugins/notifications`
- UI: see README §4. It needs `INSPECTOR_OUTBOUND_ALLOW=http://127.0.0.1:8799`.

## Rules
- **Send only through `ctx.outbound.send`.** Any other socket from plugin code
  is a security alert (`plugin.egress`), and in tests it raises.
- **Message content:** an event, @handles, document names, and links (`doc=`
  ids). Never comments, OK/NOK results, marks or file content. A UI test
  checks that a comment's secret text never reaches the receiver. Tags
  (`mentions`, Teams only) are built by `notify._tags` from user ids, never
  from text.
- `send` blocks for up to 10 s: call it from jobs only, or from the "Send test"
  route.
- The webhook URL is stored, but only ever returned **masked**. Never log it.
- Never notify the actor of their own action. Deduplicate the same URL across
  teams.
- New log event → `plugin.json` **and** the README logging table. Migrations
  are append only (`notify.MIGRATIONS`).
- Bump `version` in `plugin.json` on release. Inspector moves its pin
  separately.

## Gotchas
- The digest is not `ctx.daily`. It is a 60 s `ctx.every` job that checks
  `digest_time` and the weekday, so a time change in the settings applies
  without a restart. `p_notifications_digest(user_id, day)` prevents
  duplicates.
- A team channel is live only while `ctx.team_enabled(team_id)` is true.
- Still open: a per-user digest time, and `webapp.admin plugin-run` to send a
  digest on demand.
