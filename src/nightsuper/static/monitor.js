"use strict";
const el = id => document.getElementById(id);
const words = value => String(value ?? "").replaceAll("_", " ");
const money = value => new Intl.NumberFormat("en-US", {style:"currency", currency:"USD"}).format(value);
const local = value => new Date(value).toLocaleString("en-US", {timeZone:"America/Los_Angeles",
  month:"short", day:"numeric", hour:"2-digit", minute:"2-digit", second:"2-digit", hour12:false});
function node(tag, text, style) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (style) item.className = style;
  return item;
}
function urgencyLine(order) {
  const line = node("p");
  line.append(node("span", words(order.urgency), "tag" + (order.urgency === "emergency" ? " emergency" : "")),
              node("span", words(order.state), "tag state"));
  return line;
}
const hhmm = value => new Date(value).toLocaleTimeString("en-US", {timeZone:"America/Los_Angeles", hour:"2-digit", minute:"2-digit", hour12:false});
const day = value => new Date(value).toLocaleDateString("en-US", {timeZone:"America/Los_Angeles", month:"short", day:"numeric"});
function describe(args) {
  if (!args || typeof args !== "object") return "";
  if (args.slot?.start && args.slot?.end) return `${day(args.slot.start)}, ${hhmm(args.slot.start)}–${hhmm(args.slot.end)}`;
  return Object.entries(args).map(([key, value]) =>
    `${words(key)}: ${typeof value === "object" ? JSON.stringify(value) : words(value)}`).join(" · ");
}
const tone = row => row.step === "invoice_held" || row.step === "engine_policy_mismatch" ||
  (row.step === "workflow_step" && row.mode === "Escalate") ? "alert" :
  row.step === "owner_action_required" ? "owner-entry" :
  row.step === "STOP" || row.step === "RESUME" ? "control" :
  row.step === "run_finished" ? "done" :
  row.step === "workflow_step" && row.mode === "Choose" ? "decision" : "";
let view, paintedAt = 0, pending = new Map(), refreshPending = false;
function simNow() {
  const base = Date.parse(view?.sim_time);
  return base + (view?.mode === "open" && view.status === "running" ? Date.now() - paintedAt : 0);
}
function countdown() {
  if (!view) return;
  el("clock").textContent = local(simNow());
  document.querySelectorAll("[data-release]").forEach(item => {
    const seconds = Math.max(0, Math.ceil((Date.parse(item.dataset.release) - simNow()) / 1000));
    item.textContent = seconds ? `Held · ${seconds}s to release` : "Releasing";
  });
}
async function refresh() {
  refreshPending = false;
  view = await (await fetch("/api/state")).json();
  paintedAt = Date.now();
  document.querySelectorAll("[data-action]").forEach(button => {
    const action = button.dataset.action, running = view?.primary && view.status === "running";
    button.disabled = action === "open" ? running : action === "resume" ?
      !(view?.primary && view.status === "stopped") : !running || (action === "skip" && view.mode !== "open");
  });
  el("compose").querySelector("button").disabled = !(view?.mode === "open" && view.status === "running");
  if (!view) return;
  el("run").textContent = `${view.mode === "open" ? "Open session" : view.scenario + (view.mode === "replay" ? " · Replay" : "")} · ${view.run_id} · ${words(view.status)}`;
  el("cost").textContent = view.budget ? `${money(view.cost)} / ${money(view.budget)}` : money(view.cost);
  el("budget").max = view.budget || 1;
  el("budget").value = view.cost;
  el("orders").replaceChildren(...view.orders.map(order => {
    const card = node("article", null, "card");
    card.append(node("strong", `Unit ${order.unit} · ${words(order.category)}`),
      urgencyLine(order),
      node("p", `Owner actions: ${order.touches}`, "owner"));
    for (const t of order.timers) card.append(node("p", `${words(t.reason)} · ${local(t.due_at)}`, "muted"));
    for (const p of order.payments) {
      card.append(node("p", `Pending approval · ${money(p.amount_cents / 100)}`),
                  node("code", `make approve ID=${p.id}`));
    }
    return card;
  }));
  if (!view.orders.length) el("orders").append(node("p", "No work orders", "card muted"));
  el("outbox").replaceChildren(...view.outbox.map(item => {
    const card = node("article", null, "card");
    const due = node("p", null, "held");
    if (item.status === "in_doubt") due.textContent = "In doubt · check service receipt";
    else due.dataset.release = item.release_at;
    card.append(node("strong", words(item.template || item.action)),
                node("p", [item.work_order, item.recipient || "Sandbox service"].filter(Boolean).join(" · "), "muted"), due);
    return card;
  }));
  if (!view.outbox.length) el("outbox").append(node("p", "No items waiting", "card muted"));
  countdown();
}
function scheduleRefresh() {
  if (!refreshPending) {
    refreshPending = true;
    setTimeout(() => refresh().catch(() => {}), 160);
  }
}
const shown = new Set(["workflow_step","engine_policy_mismatch","planner_proposal","triage","reader_output","input_received","state_changed","outbox_held",
  "outbox_in_doubt","outbox_settled",
  "owner_action_required","invoice_held","tenant_slot_reply","duplicate_linked","STOP","RESUME","clock_skipped","run_finished"]);
function project(row) {
  const feed = el("feed");
  const atEnd = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 60;
  if (row.step === "policy_verdict") {
    const previous = pending.get(row.work_order);
    if (!previous) return;
    const verdict = node("p", row.allowed ? "Allowed " : "Denied ", row.allowed ? "allowed" : "denied");
    for (const rule of row.rule_ids || []) verdict.append(" ", node("span", rule, "chip"));
    if (row.explanation) verdict.append(" " + row.explanation);
    previous.append(verdict);
    pending.delete(row.work_order);
  } else if (shown.has(row.step)) {
    const entry = node("article", null, ["entry", tone(row)].filter(Boolean).join(" "));
    const head = node("div", null, "entry-head");
    let label = words(row.action || row.step), detail = row.reason || row.note;
    if (row.step === "workflow_step") {
      label = row.mode + (row.action ? " · " + words(row.action) : "");
      if (row.mode === "Wait") detail = words(row.reason) + " · " + local(row.until);
      if (row.mode === "Escalate") detail = words(row.reason_code);
    }
    if (row.step === "engine_policy_mismatch") detail = "Workflow blocked by " + words(row.denial);
    if (row.step === "reader_output") label = words(row.output.message_kind);
    if (row.step === "triage") detail = [words(row.disposition), ...(row.flags || []).map(words)].join(" · ");
    if (row.step === "owner_action_required") label = "Owner action · " + words(row.action);
    if (row.step === "state_changed") detail = `${words(row.previous)} → ${words(row.state)}`;
    if (row.step === "duplicate_linked") detail = `Unit ${row.unit} linked to ${row.work_order}`;
    if (row.step === "outbox_in_doubt") detail = words(row.reason);
    if (row.step === "outbox_settled") detail = words(row.outcome);
    if (row.step === "outbox_held") detail = `Held until ${local(row.release_at)}`;
    head.append(node("span", new Date(row.sim_time).toLocaleTimeString("en-US",
      {timeZone:"America/Los_Angeles", hour12:false}), "time"),
      node("strong", label, row.step === "owner_action_required" ? "owner" : row.step === "outbox_held" ? "held" : ""));
    entry.append(head);
    if (detail) entry.append(node("p", detail));
    if (row.step === "triage" && row.disposition === "filed") {
      entry.append(node("strong", [row.handle, row.filename].filter(Boolean).join(" · ")));
      if (row.summary) entry.append(node("p", row.summary));
      if (row.findings?.length) {
        const findings = node("ul");
        for (const item of row.findings) {
          findings.append(node("li", `${words(item.kind)} · ${item.location}. ${item.detail}`));
        }
        entry.append(findings);
      }
      for (const record of row.records || []) {
        const usable = record.usable.length ? record.usable.join(", ") : "none";
        const dropped = record.dropped.length ? record.dropped.join(", ") : "none";
        entry.append(node("p", `${record.table}. Usable rows ${usable}. Rows to review ${dropped}.`));
        for (const detail of [...record.verified_sums, ...record.uncertainty]) {
          entry.append(node("p", detail));
        }
      }
      if (row.decision) entry.append(node("p", row.decision));
      for (const draft of row.drafts || []) {
        if (draft.kind === "summary_only") continue;
        entry.append(node("strong", `${words(draft.kind)} · draft, not sent`, "held"));
        if (draft.to) entry.append(node("p", `To ${draft.to}`));
        else if (draft.recipient === "visible_sender") entry.append(node("p", "For the sender shown on the original message"));
        entry.append(node("pre", draft.body));
      }
    }
    if (row.step === "workflow_step" && row.mode === "Choose") {
      entry.append(node("p", row.choice ? "Planner chose " + row.choice : "No selection", "muted"));
      const options = node("ul", null, "options");
      for (const option of row.options || []) {
        const detail = describe(option.arguments);
        const item = node("li", words(option.action) + (detail ? " · " + detail : ""),
                          option.option_id === row.choice ? "chosen" : "");
        item.title = option.option_id;
        options.append(item);
      }
      entry.append(options);
    }
    if (row.step === "planner_proposal") pending.set(row.work_order, entry);
    if (row.step === "input_received") {
      const details = node("details");
      const body = node("pre", "Loading…");
      details.append(node("summary", `Raw input · ${row.source}`), body);
      details.addEventListener("toggle", async () => {
        if (!details.open) return;
        try {
          const result = await fetch(`/api/input/${encodeURIComponent(row.run_id)}/${Number(row.input_id)}`);
          body.textContent = result.ok ? (await result.json()).body : "Input unavailable";
        } catch { body.textContent = "Input unavailable"; }
      }, {once: true});
      entry.append(details);
    }
    feed.append(entry);
  }
  if (atEnd) feed.scrollTop = feed.scrollHeight;
}
const sse = new EventSource("/api/events");
sse.addEventListener("reset", () => {el("feed").replaceChildren(); pending.clear(); scheduleRefresh();});
sse.onmessage = message => {project(JSON.parse(message.data));scheduleRefresh();};
setInterval(countdown, 500);
async function post(path, body) {
  const response = await fetch(path, {method:"POST", headers:{"Content-Type":"application/json","X-NightSuper":"monitor"}, body:JSON.stringify(body || {})});
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "The request was rejected.");
  scheduleRefresh();
  return result;
}
document.querySelector(".controls").addEventListener("click", async event => {
  const action = event.target.dataset.action;
  if (!action) return;
  try {
    const result = await post("/api/control/" + action);
    el("feedback").textContent = action === "skip" && !result.jumped ? "No timer or delivery is scheduled." : `${words(action)} requested.`;
  } catch (error) { el("feedback").textContent = error.message; }
});
el("sender").addEventListener("change", () => {el("other-label").hidden = Boolean(el("sender").value);});
fetch("/api/contacts").then(value => value.json()).then(contacts => {
  for (const contact of contacts) {
    const label = contact.unit ? `Unit ${contact.unit} · ${contact.name}` : contact.name;
    const option = node("option", label);
    option.value = contact.email;
    el("sender").append(option);
  }
});
el("compose").addEventListener("submit", async event => {
  event.preventDefault();
  try {
    await post("/api/send", {sender:el("sender").value || el("other").value, subject:el("subject").value, body:el("body").value});
    el("feedback").textContent = "Mail sent to the sandbox inbox.";
    el("subject").value = el("body").value = "";
  } catch (error) { el("feedback").textContent = error.message; }
});
refresh().catch(() => {});
