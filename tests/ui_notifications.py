"""Browser test of the notifications plugin (not run by pytest): link a webhook
in the account dialog, Send test, a mention reaches the channel (name + link,
not the comment), a lead links a team channel on /team.

A local receiver on 127.0.0.1:8799 plays the chat service. Needs a fresh
server with j.doe, b.second and a.admin, allowed to post to the receiver:
    INSPECTOR_OUTBOUND_ALLOW=http://127.0.0.1:8799 INSPECTOR_PUBLIC_URL=http://localhost:8767 \\
        run_ui.sh plugins/notifications/tests/ui_notifications.py test
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

from playwright.sync_api import expect, sync_playwright

S = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui_out")
os.makedirs(S, exist_ok=True)
SAMPLES = sys.argv[1]
BASE = os.environ.get("INSPECTOR_URL", "http://localhost:8767")
PW = "correct horse battery"
HOOK = "http://127.0.0.1:8799"
SECRET = "radius-R12-is-wrong"
H = {"X-Inspector": "1"}
errors = []
got = []


class Recv(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        got.append((self.path, json.loads(self.rfile.read(n))))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


server = HTTPServer(("127.0.0.1", 8799), Recv)
threading.Thread(target=server.serve_forever, daemon=True).start()


def wait_for(path, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for p, body in got:
            if p == path:
                return body
        time.sleep(0.3)
    raise AssertionError(f"nothing received on {path} (got {[p for p, _ in got]})")


def new_page(browser):
    ctx = browser.new_context(viewport={"width": 1400, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    page.on("console", lambda m: errors.append(f"console {m.type}: {m.text}")
            if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    return page


def login(page, email):
    page.goto(BASE + "/login")
    page.fill("input[name=email]", email)
    page.fill("input[name=password]", PW)
    page.click("button[type=submit]")
    page.wait_for_selector("#part-type button", state="attached")   # app started


with sync_playwright() as p:
    b = p.chromium.launch()

    # admin: mentions are sent at once (no 60 s wait); a team led by j.doe
    ad = new_page(b)
    login(ad, "a.admin@somedomain.lu")
    r = ad.request.put(BASE + "/api/admin/plugins/notifications/settings", headers=H,
                       data={"values": {"mention_delay": 0}})
    assert r.ok, r.text()
    team = ad.request.post(BASE + "/api/admin/teams", headers=H, data={"name": "Mechanics"}).json()
    handles = {u["handle"]: u["id"] for u in ad.request.get(BASE + "/api/users/handles").json()}
    r = ad.request.post(BASE + f"/api/teams/{team['id']}/members", headers=H,
                        data={"user_id": handles["j.doe"], "lead": True})
    assert r.ok, r.text()

    # b.second links a webhook in the account dialog and sends a test
    bs = new_page(b)
    login(bs, "b.second@somedomain.lu")
    bs.click("#user-btn")
    sec = bs.locator(".acct-section", has_text="Chat notifications")
    expect(sec.locator(".nt-add")).to_be_visible()
    sec.locator(".nt-new-url").fill("https://example.com/not-a-webhook")
    sec.locator(".nt-add button[type=submit]").click()
    expect(bs.locator("#toast")).to_contain_text("Not a Slack, Discord or Microsoft Teams")
    sec.locator(".nt-new-url").fill(HOOK + "/services/T1/B1/bsecond")
    sec.locator(".nt-new-label").fill("My DMs")
    sec.locator(".nt-add button[type=submit]").click()
    row = sec.locator(".nt-row")
    expect(row).to_have_count(1)
    expect(row.locator(".nt-kind")).to_have_text("Slack")
    expect(row).to_contain_text("My DMs")
    expect(row.locator(".nt-url")).not_to_contain_text("bsecond")        # masked
    expect(row.locator("input[data-event=mention]")).to_be_checked()
    row.locator(".nt-test").click()
    expect(bs.locator("#toast")).to_have_text("Test message sent.")
    assert wait_for("/services/T1/B1/bsecond", 5)["text"] == "Inspector: test message"
    bs.screenshot(path=f"{S}/notif_account.png")
    bs.keyboard.press("Escape")
    print("account: link + test OK")

    # j.doe mentions b.second in a comment: the message names the file, not the comment
    got.clear()
    jd = new_page(b)
    login(jd, "j.doe@somedomain.lu")
    jd.set_input_files("#file-input", [os.path.join(SAMPLES, "A4_grid_test.pdf")])
    jd.wait_for_function("document.getElementById('page-img').naturalWidth > 0", timeout=60000)
    jd.evaluate("document.activeElement.blur()")
    box = jd.locator("#overlay").bounding_box()
    jd.keyboard.press("c")
    jd.mouse.click(box["x"] + 200, box["y"] + 200)
    jd.fill("#text-dialog-input", f"@b.second {SECRET}")
    jd.keyboard.press("Enter")
    expect(jd.locator("#save-state")).to_have_text("Saved", timeout=15000)
    body = wait_for("/services/T1/B1/bsecond")
    assert body["text"] == "@j.doe mentioned you in A4_grid_test.pdf", body["text"]
    assert "/review/" in json.dumps(body["blocks"])                     # link to the review
    assert SECRET not in json.dumps(body)
    print("mention -> message OK:", body["text"])

    # j.doe (lead of Mechanics) links the team channel on /team
    jd.goto(BASE + "/team")
    card = jd.locator(".plugin-section", has_text="Chat notifications")
    expect(card.locator(".nt-add")).to_be_visible()
    card.locator(".nt-new-url").fill(HOOK + "/api/webhooks/42/team")
    card.locator(".nt-add button[type=submit]").click()
    expect(card.locator(".nt-row .nt-kind")).to_have_text("Discord")
    expect(card.locator(".nt-row input[data-event]")).to_have_count(5)
    expect(card.locator(".nt-digest")).to_have_count(0)                  # no digest for teams
    jd.screenshot(path=f"{S}/notif_team.png")
    card.locator(".nt-test").click()
    expect(jd.locator("#toast")).to_have_text("Test message sent.")
    body = wait_for("/api/webhooks/42/team", 5)
    assert body["embeds"][0]["title"] == "Inspector: test message"
    assert "Mechanics" in body["embeds"][0]["description"]
    print("team channel OK")
    b.close()

server.shutdown()
errors = [e for e in errors if "status of 400" not in e]                 # the refused URL
if errors:
    print("\n".join(errors))
    raise SystemExit(1)
print("ui_notifications: OK")
