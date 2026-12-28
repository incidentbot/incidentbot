"use strict";

const params = new URLSearchParams(location.search);
const widgetId = params.get("widgetId") || "";
const pageEl = document.getElementById("page");
const messageEl = document.getElementById("message");
let host = null; // the only page allowed to talk to this one
let session = null;
let asked = null;

function say(text, isError) {
  messageEl.textContent = text;
  messageEl.className = isError ? "error" : "";
}

// ── The Matrix client around this page ───────────────────────────────────────

function toHost(message) {
  window.parent.postMessage(message, host);
}

function askWho() {
  if (asked) return;
  asked = "openid-" + crypto.randomUUID();
  toHost({ api: "fromWidget", widgetId, requestId: asked, action: "get_openid", data: {} });
}

function heardWho(answer) {
  if (answer.state === "allowed") signIn(answer);
  else if (answer.state === "blocked") say("Incident Bot needs to know who you are to show anything.", true);
  // "request" means the client is asking the person first.
}

window.addEventListener("message", (event) => {
  if (event.source !== window.parent || event.origin !== host) return;
  const data = event.data || {};
  if (data.api === "fromWidget" && data.requestId === asked && data.response) {
    if (data.response.error) say("Your Matrix client could not say who you are.", true);
    else heardWho(data.response);
    return;
  }
  if (data.api !== "toWidget") return;
  const answers = {
    capabilities: { capabilities: [] },
    supported_api_versions: { supported_versions: ["0.0.1", "0.0.2"] },
  };
  toHost({ ...data, response: answers[data.action] || {} });
  if (data.action === "openid_credentials" && data.data.original_request_id === asked) heardWho(data.data);
});

// ── The bot ──────────────────────────────────────────────────────────────────

async function call(path, options) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(typeof body.detail === "string" ? body.detail : "Something went wrong. Try again.");
  }
  return body;
}

async function signIn(proof) {
  if (session) return;
  try {
    const answer = await call("/widget/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        token: params.get("token"),
        openid_token: proof.access_token,
        server_name: proof.matrix_server_name,
      }),
    });
    session = answer.session;
    await load();
    say("");
  } catch (error) {
    say(error.message, true);
  }
}

async function load() {
  show(await call("/widget/api/state", { headers: { "X-Widget-Session": session } }));
}

async function act(action, fields, key) {
  const answer = await call("/widget/api/action", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Widget-Session": session,
      "Idempotency-Key": key,
    },
    body: JSON.stringify({ action, fields }),
  });
  await load();
  say(answer.message);
}

// ── The page. Text only ever goes in through textContent. ────────────────────

function element(name, text, attributes) {
  const made = document.createElement(name);
  if (text) made.textContent = text;
  return Object.assign(made, attributes);
}

function field(spec) {
  const label = element("label", spec.kind === "yes" ? "" : spec.label);
  let input;
  if (spec.options) {
    input = element("select");
    for (const option of spec.options) input.append(element("option", option.label, { value: option.value }));
    if (spec.value) input.value = spec.value;
  } else if (spec.kind === "yes") {
    input = element("input", "", { type: "checkbox" });
    label.append(input, spec.label);
    input.name = spec.name;
    return [label];
  } else {
    input = element(spec.kind === "long" ? "textarea" : "input", "", { value: spec.value || "" });
  }
  Object.assign(input, { name: spec.name, id: spec.name, required: Boolean(spec.required) });
  label.htmlFor = spec.name;
  return [label, input];
}

function form(action, button, specs, fixed) {
  const made = element("form");
  for (const spec of specs) made.append(...field(spec));
  const submit = element("button", button);
  made.append(submit);
  // The same key until it works, so sending twice cannot do it twice.
  let key = crypto.randomUUID();
  made.addEventListener("input", () => { key = crypto.randomUUID(); });
  made.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;
    const fields = { ...fixed };
    for (const input of made.querySelectorAll("[name]")) {
      const value = input.type === "checkbox" ? input.checked : input.value.trim();
      if (value !== "") fields[input.name] = value;
    }
    try {
      await act(action, fields, key);
    } catch (error) {
      say(error.message, true);
    } finally {
      submit.disabled = false;
    }
  });
  return made;
}

const report = () => form("report", "Send", [
  { name: "description", label: "What is not working?", kind: "long", required: true },
  { name: "impact", label: "Who or what does it affect?", kind: "long" },
]);

function show(state) {
  pageEl.replaceChildren();
  if (state.page === "report") {
    pageEl.append(element("h2", "Report a problem"), report());
    return;
  }
  const { options } = state;
  if (state.page === "open") {
    pageEl.append(element("h2", "Declare an incident"), form("open", "Declare Incident", [
      { name: "description", label: "What is happening?", required: true },
      { name: "severity", label: "Severity", options: options.severities.slice().reverse(), required: true },
      { name: "components", label: "Affected components", required: true },
      { name: "impact", label: "Impact", kind: "long" },
      { name: "is_security_incident", label: "Security incident", kind: "yes" },
      { name: "restricted", label: "Private: only people in the room can see it", kind: "yes" },
    ]));
    return;
  }
  const { incident } = state;
  const about = element("section");
  about.append(
    element("h2", incident.slug),
    element("p", incident.description),
    element("p", "Workaround: " + (incident.workaround || "none recorded")),
  );
  for (const held of incident.roles) {
    const label = options.roles.find((r) => r.value === held.role);
    about.append(element("p", (label ? label.label : held.role) + ": " + held.name));
  }
  pageEl.append(
    about,
    form("status", "Change status", [{ name: "status", label: "Status", options: options.statuses, value: incident.status }]),
    form("severity", "Change severity", [{ name: "severity", label: "Severity", options: options.severities, value: incident.severity }]),
    form("workaround", "Record workaround", [{ name: "text", label: "Workaround", kind: "long", required: true }]),
    form("join", "Take a role", [{ name: "role", label: "Role", options: options.roles }]),
  );
  for (const held of incident.roles.filter((r) => r.me)) {
    pageEl.append(form("leave", "Leave " + held.role.replaceAll("_", " "), [], { role: held.role }));
  }
}

try {
  host = new URL(params.get("parentUrl")).origin;
} catch {
  say("Open this page from a Matrix room.", true);
}
if (host) askWho();
