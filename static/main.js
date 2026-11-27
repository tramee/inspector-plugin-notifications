// Chat notifications: a section in the account dialog (my channels) and one on
// /team (the team's channels, for leads). Host API v1 (docs/plugins.md).

function h(tag, attrs = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "class") e.className = v;
    else if (v === true) e.setAttribute(k, "");
    else e.setAttribute(k, v);
  }
  e.append(...children.filter((c) => c !== null && c !== undefined && c !== false));
  return e;
}

const HINT = "Paste an incoming webhook URL: Slack (Incoming Webhooks app), Discord " +
  "(channel settings → Integrations → Webhooks) or Microsoft Teams (Workflows → " +
  "\"Post to a channel when a webhook request is received\").";

/**
 * Render the channel list + add form into el.
 * base: "channels" (mine) or "teams/<id>/channels"; team: true for a team.
 */
async function render(host, el, base, team) {
  let data;
  try { data = await host.api(base); } catch (err) {
    el.replaceChildren(h("p", { class: "muted" }, err.message));
    return;
  }
  const again = () => render(host, el, base, team);
  const call = async (path, opts, done) => {
    try {
      const r = await host.api(path, opts);
      if (done) done(r);
      again();
    } catch (err) { host.toast(err.message, true); }
  };

  const rows = data.channels.map((c) => {
    const boxes = Object.entries(data.events).map(([key, label]) => {
      const box = h("input", { type: "checkbox", checked: c.events.includes(key),
                               "data-event": key });
      box.addEventListener("change", () => {
        const events = [...row.querySelectorAll("input[data-event]")]
          .filter((b) => b.checked).map((b) => b.dataset.event);
        call(`channels/${c.id}`, { method: "PATCH", json: { events } });
      });
      return h("label", { class: "nt-box" }, box, ` ${label}`);
    });
    if (!team) {
      const box = h("input", { type: "checkbox", checked: c.digest, class: "nt-digest" });
      box.addEventListener("change", () =>
        call(`channels/${c.id}`, { method: "PATCH", json: { digest: box.checked } }));
      boxes.push(h("label", { class: "nt-box" }, box,
        ` Daily digest (${data.digest_time}${data.digest_weekends ? "" : ", Mon–Fri"})`));
    }
    const status = c.disabled
      ? h("p", { class: "nt-status nt-off" }, `Turned off: ${c.last_error || "too many errors"}. `,
          h("button", { type: "button", class: "link-btn", onclick: () =>
            call(`channels/${c.id}`, { method: "PATCH", json: { enabled: true } }) }, "Turn on again"))
      : c.last_error && c.fails
        ? h("p", { class: "nt-status nt-err" }, `Last error: ${c.last_error}`)
        : null;
    const row = h("div", { class: "nt-row", "data-channel": c.id },
      h("div", { class: "nt-head" },
        h("span", { class: `nt-kind nt-${c.kind}` }, c.kind_label),
        h("b", {}, c.label),
        h("span", { class: "muted nt-url" }, c.masked),
        h("span", { class: "nt-spacer" }),
        h("button", { type: "button", class: "nt-test", onclick: (ev) => {
          ev.target.disabled = true;
          call(`channels/${c.id}/test`, { method: "POST" }, (r) =>
            host.toast(r.ok ? "Test message sent." : `Test failed: ${r.error}`, !r.ok));
        } }, "Send test"),
        h("button", { type: "button", class: "link-btn danger nt-del", onclick: () => {
          if (confirm(`Unlink "${c.label}"?`)) call(`channels/${c.id}`, { method: "DELETE" });
        } }, "Remove")),
      h("div", { class: "nt-boxes" }, ...boxes),
      status);
    return row;
  });

  const url = h("input", { type: "url", class: "nt-new-url", placeholder: "https://hooks.slack.com/services/…",
                           "aria-label": "Webhook URL" });
  const label = h("input", { type: "text", class: "nt-new-label", maxlength: 60,
                             placeholder: team ? "Name (e.g. #mech-reviews)" : "Name (optional)",
                             "aria-label": "Name" });
  const add = h("form", { class: "nt-add", onsubmit: (ev) => {
    ev.preventDefault();
    if (!url.value.trim()) return;
    call(base, { method: "POST", json: { url: url.value.trim(), label: label.value } },
      () => host.toast("Linked. Use \"Send test\" to check it."));
  } }, url, label, h("button", { type: "submit", class: "primary" }, "Add"));

  el.replaceChildren(...[
    h("p", { class: "muted small" }, team
      ? "Messages for this team's files go to these channels. " +
        "They carry the event, the file name and a link, never comments or results."
      : "Get a message when someone mentions you or assigns you a file, when your files " +
        "move on, and a daily digest. Messages carry the file name and a link, never comments or results."),
    team && !data.on ? h("p", { class: "nt-status nt-err" },
      "The plugin is off for this team: nothing is sent to these channels.") : null,
    !data.links ? h("p", { class: "nt-status nt-err" },
      "Messages have no links yet: the server address is not set (ask your administrator).") : null,
    ...rows,
    rows.length < 5 ? add : null,
    rows.length < 5 ? h("p", { class: "muted small" }, HINT) : null].filter(Boolean));
}

export function register(host) {
  host.addAccountSection("Chat notifications", (el) => render(host, el, "channels", false));
  host.addTeamSection("Chat notifications", (el, team) =>
    render(host, el, `teams/${team.id}/channels`, true));
}
