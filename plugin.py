"""Chat notifications (Slack, Discord, Microsoft Teams Workflows): personal
and team channels, instant messages for core events, a daily digest.

Everything leaves the service through ctx.outbound only. Messages carry an
event, @handles, document names and review links: no comments, no results,
nothing read from the files (docs/plugins.md, "Privacy").
"""

from fastapi import Depends, HTTPException

from . import digest, notify


def setup(ctx):
    notify.init(ctx)
    ctx.migrations(notify.MIGRATIONS)

    def owned(cid, user):
        ch = notify.get_channel(cid, raw=True)
        try:
            notify.check_owner(user, ch)
        except notify.Forbidden as exc:
            raise HTTPException(403, str(exc)) from None
        return ch

    # personal channels (any user who has the plugin)
    @ctx.router.get("/channels")
    def my_channels(user=Depends(ctx.user)):
        return {"channels": notify.list_channels("user", user["id"]), "events": notify.PERSONAL,
                "digest_time": ctx.settings.get("digest_time"),
                "digest_weekends": ctx.settings.get("digest_weekends"),
                "links": ctx.docs.link("0" * 32) is not None}

    @ctx.router.post("/channels", status_code=201)
    def add_mine(body: dict, user=Depends(ctx.user)):
        return notify.add_channel("user", user["id"], user["id"], body)

    # team channels (the team's leads and admins)
    @ctx.router.get("/teams/{team_id}/channels")
    def team_channels(team_id: int, user=Depends(ctx.lead)):
        return {"channels": notify.list_channels("team", team_id), "events": notify.TEAM,
                "on": ctx.team_enabled(team_id),
                "links": ctx.docs.link("0" * 32) is not None}

    @ctx.router.post("/teams/{team_id}/channels", status_code=201)
    def add_team(team_id: int, body: dict, user=Depends(ctx.lead)):
        if ctx.users.team(team_id) is None:
            raise ctx.docs.NotFound("Team not found.")
        return notify.add_channel("team", team_id, user["id"], body)

    # one channel
    @ctx.router.patch("/channels/{cid}")
    def update(cid: int, body: dict, user=Depends(ctx.user)):
        owned(cid, user)
        return notify.update_channel(cid, body)

    @ctx.router.delete("/channels/{cid}")
    def remove(cid: int, user=Depends(ctx.user)):
        owned(cid, user)
        notify.delete_channel(cid)
        return {"ok": True}

    @ctx.router.post("/channels/{cid}/test")
    def test(cid: int, user=Depends(ctx.user)):
        owned(cid, user)
        return notify.test_channel(cid, user)

    for event in notify.EVENTS:
        ctx.on(event, notify.on_event)
    ctx.hook("document.purge", notify.purge)
    ctx.every(15, notify.deliver, name="deliver")
    ctx.every(60, digest.run, name="digest")
