"""Operator console: a self-contained browser page for the invocation plane.

Every surface of the capability service so far is a machine protocol: JSON
endpoints (``/invoke``, ``/solve``, ``/sessions``) or the MCP stdio server.
An operator with only a browser has no way to see what the plane can do or
to drive it. This module closes that gap with a single self-contained HTML
document served at ``GET /console`` (and ``/``):

- the live invocable catalog is embedded at render time (capability id,
  name, requires/provides contract), so the page shows real ledger data
  even before any script runs. A GET with a scoped bearer embeds that
  token's allowlist and only those catalog rows;
- inline JavaScript can refresh ``GET /capabilities`` with the bearer so
  pasting a scoped token shows the same allowlist without reloading;
- inline JavaScript (no external assets, no CDN, no build step) refreshes
  ``/health``, ``/capabilities`` and ``/sessions``, invokes any selected
  capability through ``POST /invoke`` with a JSON input form, and submits
  declarative goals through ``POST /solve``, rendering the derived plan,
  per-step outputs, and the plan digest. Preview posts ``dry_run: true``
  so the ranked program is returned without executing untrusted tools.
  Live solve posts a ``forage`` list of candidate names when that field is
  filled so an opted-in ``--forage-root`` plane can acquire a missing tool;
  preview never sends forage.
  Invoke sends
  ``Accept: text/event-stream`` so stdout and stderr appear while the
  tool still runs; a plane that only speaks JSON is still rendered.
  When the operator fills the
  bearer-token field, those mutating fetches send
  ``Authorization: Bearer`` so a token-gated plane executes; an empty
  field keeps the historical open-loopback calls. In-flight invoke/solve
  fetches use AbortController; the cancel buttons (and closing the tab)
  hang up the HTTP socket so the plane can terminate the owned tool tree;
- durable goal sessions are created, elicited, resumed, cancelled, and
  watched from the same page: ``POST /sessions`` starts a session,
  ``POST /sessions/{id}/input`` supplies pending external keys,
  ``POST /sessions/{id}/resume`` continues an interrupted session,
  ``DELETE /sessions/{id}`` cancels a running one, and
  ``GET /sessions/{id}/events`` with ``Accept: text/event-stream``
  streams live status transitions so awaiting-input sessions no longer
  stall without a custom HTTP client.

The page talks only to the same origin it was served from; all fetch
targets are literal relative paths so an independent client can replay the
exact calls the page makes.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from blackhole_agent.capability_service import capability_listing
from blackhole_agent.invocation_token_scopes import principal_allowlist_payload

_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>blackhole capability console</title>
<style>
body { font-family: system-ui, sans-serif; margin: 2rem; background: #101418; color: #d7dde3; }
h1, h2 { color: #7fd4ff; }
section { border: 1px solid #2a323b; border-radius: 8px; padding: 1rem; margin-bottom: 1rem; }
table { border-collapse: collapse; width: 100%; font-size: 0.85rem; }
td, th { border: 1px solid #2a323b; padding: 0.25rem 0.5rem; text-align: left; vertical-align: top; }
textarea, input { width: 100%; background: #0b0e11; color: #d7dde3; border: 1px solid #2a323b; border-radius: 4px; font-family: monospace; }
button { background: #1f6feb; color: white; border: 0; border-radius: 4px; padding: 0.4rem 1rem; cursor: pointer; }
pre { background: #0b0e11; padding: 0.75rem; border-radius: 4px; overflow: auto; }
.ok { color: #6fdc8c; } .err { color: #ff8489; }
</style>
</head>
<body>
<h1>blackhole capability console</h1>
<section>
<h2>service health</h2>
<p>POST a signed body to <code>/hooks/{name}</code> when hooks are enabled. If the response is lost, retry the same body at the same hook. A retained delivery returns <code>409 webhook_replayed</code> with its original <code>run_id</code>. Poll <code>/hooks/{run_id}</code> on any server sharing the root. If its status is <code>interrupted</code>, check the tool's effects before starting new work. Older deliveries can return 409 without a run ID.</p>
<pre id="health">loading…</pre>
</section>
<section>
<h2>operator token</h2>
<p>Bearer token sent as <code>Authorization</code> on invoke, solve, session, catalog, and event-stream fetches. Leave empty when the plane is open. A scoped token shows only its allowlist.</p>
<input id="operator-token" type="password" autocomplete="off" placeholder="BLACKHOLE_INVOCATION_TOKEN">
<p><button onclick="refreshCatalog()">refresh catalog</button></p>
</section>
<section>
<h2>token allowlist</h2>
<p>When this page is loaded with a scoped bearer, GET /console embeds that token's allowed tool ids. Refresh after pasting a token to load the same list from GET /capabilities.</p>
<pre id="token-allowlist">__ALLOWLIST__</pre>
</section>
<section>
<h2>invocable catalog (<span id="count">__COUNT__</span>, listing digest <code id="listing-digest">__DIGEST__</code>)</h2>
<table id="catalog">
<thead><tr><th>capability</th><th>name</th><th>requires</th><th>provides</th></tr></thead>
<tbody>
__ROWS__
</tbody>
</table>
</section>
<section>
<h2>invoke a capability</h2>
<p>capability id: <input id="invoke-id" list="cap-ids" placeholder="capability.absorbed-…"><datalist id="cap-ids">__OPTIONS__</datalist></p>
<p>input (JSON object):</p>
<textarea id="invoke-input" rows="3">{}</textarea>
<p>Live stdout/stderr stream while the tool runs; the JSON result follows. Files the tool wrote into TEMP are listed below the JSON and can be downloaded from <code>/artifacts/{id}/{name}</code>.</p>
<p><button onclick="invokeCapability()">invoke</button> <button onclick="cancelInvoke()">cancel</button></p>
<pre id="invoke-result"></pre>
<div id="invoke-artifacts"></div>
</section>
<section>
<h2>solve a declarative goal</h2>
<p>initial state (JSON object):</p>
<textarea id="solve-state" rows="3">{}</textarea>
<p>goal state keys (comma separated): <input id="solve-goal" placeholder="reversed_text"></p>
<p>forage candidates (comma-separated names under --forage-root): <input id="solve-forage" placeholder="shout-lab"></p>
<p><button onclick="solveGoal()">solve</button> <button onclick="previewSolve()">preview</button> <button onclick="cancelSolve()">cancel</button></p>
<pre id="solve-result"></pre>
</section>
<section>
<h2>goal sessions</h2>
<p>initial state (JSON object):</p>
<textarea id="session-state" rows="3">{}</textarea>
<p>goal state keys (comma separated): <input id="session-goal" placeholder="reversed_text"></p>
<p><button onclick="createSession()">create session</button></p>
<pre id="session-create-result"></pre>
<p>session id: <input id="session-id" placeholder="from create or list"></p>
<p>elicited input (JSON object of pending keys):</p>
<textarea id="session-input" rows="3">{}</textarea>
<p><label for="session-resume">Resume request (JSON, use the interruption ID shown in the session)</label></p>
<textarea id="session-resume" rows="3">{}</textarea>
<p>
<button onclick="supplySessionInput()">supply input</button>
<button onclick="resumeSession()">resume</button>
<button onclick="cancelSession()">cancel</button>
<button onclick="watchSessionEvents()">watch events</button>
<button onclick="loadSessions()">refresh list</button>
</p>
<pre id="sessions">loading…</pre>
<pre id="session-events"></pre>
</section>
<script>
let invokeAbort = null;
let solveAbort = null;
let sessionEventAbort = null;
function operatorToken() {
  const node = document.getElementById("operator-token");
  return node ? node.value.trim() : "";
}
function withAuth(headers) {
  const token = operatorToken();
  if (token) headers["Authorization"] = "Bearer " + token;
  return headers;
}
async function postJSON(path, body, controller) {
  const response = await fetch(path, {
    method: "POST",
    headers: withAuth({"Content-Type": "application/json"}),
    body: JSON.stringify(body),
    signal: controller ? controller.signal : undefined
  });
  return response.json();
}
function postInvoke(body, controller) {
  return postJSON("/invoke", body, controller);
}
function show(id, payload) {
  document.getElementById(id).textContent = JSON.stringify(payload, null, 2);
}
function renderInvokeArtifacts(payload) {
  const box = document.getElementById("invoke-artifacts");
  if (!box) return;
  box.innerHTML = "";
  const result = payload && payload.result ? payload.result : payload;
  const files = (result && result.artifacts) || [];
  const invocationId = result && result.invocation_id;
  if (!invocationId || !files.length) return;
  const heading = document.createElement("p");
  heading.textContent = "invocation artifacts";
  box.appendChild(heading);
  const list = document.createElement("ul");
  function addFile(file) {
    const item = document.createElement("li");
    const button = document.createElement("button");
    const name = String(file.name || "");
    button.textContent = "download " + name + " (" + String(file.bytes || 0) + " bytes)";
    button.onclick = () => downloadArtifact(invocationId, name);
    item.appendChild(button);
    list.appendChild(item);
  }
  files.forEach(addFile);
  box.appendChild(list);
  let next = result.artifacts_next;
  if (!next) return;
  const first = "/artifacts/" + encodeURIComponent(invocationId);
  const more = document.createElement("button");
  more.textContent = "Load more files";
  more.onclick = async () => {
    more.disabled = true;
    try {
      const response = await fetch(next, {headers: withAuth({})});
      if (response.status === 409) {
        next = first;
        more.textContent = "Files changed. Reload list";
        return;
      }
      if (!response.ok) throw new Error("Artifact listing unavailable");
      const page = await response.json();
      if (next === first) list.replaceChildren();
      page.files.forEach(addFile);
      next = page.next;
      if (next) more.textContent = "Load more files";
      else more.remove();
    } catch {
      more.textContent = "Retry loading files";
    } finally {
      more.disabled = false;
    }
  };
  box.appendChild(more);
}
async function downloadArtifact(invocationId, name) {
  const encoded = String(name).split("/").map(encodeURIComponent).join("/");
  const response = await fetch("/artifacts/" + encodeURIComponent(invocationId) + "/" + encoded, {
    headers: withAuth({})
  });
  if (!response.ok) return;
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = String(name).split("/").pop() || "artifact";
  link.click();
  URL.revokeObjectURL(url);
}
function parseGoalKeys(raw) {
  return raw.split(",").map(key => key.trim()).filter(key => key.length > 0);
}
function adoptSession(session) {
  if (!session || !session.session_id) return;
  document.getElementById("session-id").value = session.session_id;
  const pending = session.pending_keys || [];
  if (pending.length) {
    const blank = {};
    pending.forEach(key => { blank[key] = ""; });
    document.getElementById("session-input").value = JSON.stringify(blank, null, 2);
  }
}
async function loadHealth() {
  const response = await fetch("/health");
  show("health", await response.json());
}
async function loadSessions() {
  const response = await fetch("/sessions", {headers: withAuth({})});
  show("sessions", await response.json());
}
function escapeHtml(value) {
  return String(value || "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
}
async function refreshCatalog() {
  const response = await fetch("/capabilities", {headers: withAuth({"Accept": "application/json"})});
  const listing = await response.json();
  const node = document.getElementById("token-allowlist");
  if (!listing || listing.ok !== true) {
    node.textContent = JSON.stringify(listing, null, 2);
    return;
  }
  node.textContent = JSON.stringify({
    scoped: listing.token_scoped === true,
    allow: listing.token_allowlist
  }, null, 2);
  document.getElementById("count").textContent = String(listing.count || 0);
  const digestNode = document.getElementById("listing-digest");
  if (digestNode) digestNode.textContent = String(listing.listing_digest || "").slice(0, 16);
  const body = document.querySelector("#catalog tbody");
  const options = document.getElementById("cap-ids");
  body.innerHTML = "";
  options.innerHTML = "";
  (listing.capabilities || []).forEach(item => {
    const tr = document.createElement("tr");
    tr.innerHTML = "<td><code>" + escapeHtml(item.id) + "</code></td><td>" + escapeHtml(item.name)
      + "</td><td>" + escapeHtml((item.requires || []).join(", "))
      + "</td><td>" + escapeHtml((item.provides || []).join(", ")) + "</td>";
    body.appendChild(tr);
    const opt = document.createElement("option");
    opt.value = item.id;
    options.appendChild(opt);
  });
}
function cancelInvoke() {
  if (invokeAbort) invokeAbort.abort();
}
function cancelSolve() {
  if (solveAbort) solveAbort.abort();
}
async function* readEvents(response) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const {value, done} = await reader.read();
      if (done) return;
      buffer += decoder.decode(value, {stream: true});
      let boundary;
      while ((boundary = /\\r?\\n\\r?\\n/.exec(buffer))) {
        const lines = buffer.slice(0, boundary.index).split(/\\r?\\n/);
        buffer = buffer.slice(boundary.index + boundary[0].length);
        let event = "message", id = "";
        const data = [];
        for (const line of lines) {
          if (line.startsWith("event:")) event = line.slice(6).trim();
          if (line.startsWith("id:")) id = line.slice(3).trim();
          if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
        }
        if (!data.length) continue;
        let payload = data.join("\\n");
        try { payload = JSON.parse(payload); } catch {}
        yield {event, id, payload};
      }
    }
  } finally {
    try { await reader.cancel(); } catch {}
    reader.releaseLock();
  }
}
async function invokeCapability() {
  let input;
  try { input = JSON.parse(document.getElementById("invoke-input").value); }
  catch (error) { show("invoke-result", {error: String(error)}); return; }
  cancelInvoke();
  invokeAbort = new AbortController();
  const node = document.getElementById("invoke-result");
  node.textContent = "running…";
  try {
    const invokeUrl = "/invoke";
    const response = await fetch(invokeUrl, {
      method: "POST",
      headers: withAuth({"Content-Type": "application/json", "Accept": "text/event-stream"}),
      body: JSON.stringify({
        capability_id: document.getElementById("invoke-id").value,
        input: input
      }),
      signal: invokeAbort.signal
    });
    const ctype = (response.headers.get("content-type") || "").toLowerCase();
    if (!ctype.includes("text/event-stream")) {
      const payload = await response.json();
      show("invoke-result", payload);
      renderInvokeArtifacts(payload);
      return;
    }
    const live = {output: [], result: null};
    for await (const {event, payload} of readEvents(response)) {
      if (event === "output" && payload) {
        live.output.push(payload);
        node.textContent = JSON.stringify(live, null, 2);
      } else if (event === "result" || event === "error") {
        live.result = payload;
        node.textContent = JSON.stringify(live, null, 2);
        if (event === "result") renderInvokeArtifacts(payload);
      }
    }
  } catch (error) {
    show("invoke-result", {error: String(error), cancelled: error.name === "AbortError"});
  }
}
async function postSolve(dryRun) {
  let state;
  try { state = JSON.parse(document.getElementById("solve-state").value); }
  catch (error) { show("solve-result", {error: String(error)}); return; }
  const goal = parseGoalKeys(document.getElementById("solve-goal").value);
  cancelSolve();
  solveAbort = new AbortController();
  const body = {initial_state: state, goal: goal};
  if (dryRun) body.dry_run = true;
  else {
    const forage = parseGoalKeys(document.getElementById("solve-forage").value);
    if (forage.length) body.forage = forage;
  }
  try {
    const result = await postJSON("/solve", body, solveAbort);
    show("solve-result", result);
  } catch (error) {
    show("solve-result", {error: String(error), cancelled: error.name === "AbortError"});
  }
}
async function solveGoal() {
  await postSolve(false);
}
async function previewSolve() {
  await postSolve(true);
}
async function createSession() {
  let state;
  try { state = JSON.parse(document.getElementById("session-state").value); }
  catch (error) { show("session-create-result", {error: String(error)}); return; }
  const goal = parseGoalKeys(document.getElementById("session-goal").value);
  const result = await postJSON("/sessions", {initial_state: state, goal: goal});
  show("session-create-result", result);
  adoptSession(result.session || {});
  if ((result.session || {}).session_id) watchSessionEvents();
  loadSessions();
}
async function supplySessionInput() {
  let input;
  try { input = JSON.parse(document.getElementById("session-input").value); }
  catch (error) { show("session-create-result", {error: String(error)}); return; }
  const id = document.getElementById("session-id").value.trim();
  const result = await postJSON(`/sessions/${id}/input`, {input: input});
  show("session-create-result", result);
  adoptSession(result.session || {});
  loadSessions();
}
async function resumeSession() {
  let body;
  try { body = JSON.parse(document.getElementById("session-resume").value); }
  catch (error) { show("session-create-result", {error: String(error)}); return; }
  const id = document.getElementById("session-id").value.trim();
  const result = await postJSON(`/sessions/${id}/resume`, body);
  show("session-create-result", result);
  if (result.ok) document.getElementById("session-resume").value = "{}";
  adoptSession(result.session || {});
  loadSessions();
}
async function cancelSession() {
  const id = document.getElementById("session-id").value.trim();
  const response = await fetch(`/sessions/${id}`, {
    method: "DELETE",
    headers: withAuth({})
  });
  const result = await response.json();
  show("session-create-result", result);
  loadSessions();
}
async function watchSessionEvents() {
  const id = document.getElementById("session-id").value.trim();
  if (!id) return;
  if (sessionEventAbort) sessionEventAbort.abort();
  sessionEventAbort = new AbortController();
  const {signal} = sessionEventAbort;
  const history = [];
  let cursor = "", delay = 500;
  document.getElementById("session-events").textContent = "watching…";
  while (!signal.aborted) {
    let detail = "stream closed";
    try {
      const headers = withAuth({"Accept": "text/event-stream"});
      if (cursor) headers["Last-Event-ID"] = cursor;
      const response = await fetch("/sessions/" + encodeURIComponent(id) + "/events", {headers, signal});
      if (response.status === 204) return;
      if (!response.ok) {
        const detail = await response.text();
        if (signal.aborted) return;
        if (response.status < 500 && response.status !== 429) {
          show("session-events", {status: response.status, error: detail, transitions: history});
          return;
        }
        throw new Error("HTTP " + response.status);
      }
      for await (const frame of readEvents(response)) {
        if (signal.aborted) return;
        if (frame.event !== "session") continue;
        const session = frame.payload;
        const batch = session.transitions || (session.transition ? [session.transition] : []);
        for (const row of batch) {
          if (!history.length || row.seq > history[history.length - 1].seq) history.push(row);
        }
        show("session-events", {...session, transitions: history});
        adoptSession(session);
        cursor = frame.id;
        delay = 500;
        if (["solved", "cancelled", "failed", "unsolvable"].includes(session.status)) {
          loadSessions();
          return;
        }
      }
    } catch (error) {
      if (signal.aborted) return;
      detail = String(error);
    }
    if (signal.aborted) return;
    show("session-events", {connection: "reconnecting", detail, transitions: history});
    await new Promise(resolve => setTimeout(resolve, delay));
    delay = Math.min(2 * delay, 8000);
  }
}
loadHealth();
loadSessions();
</script>
</body>
</html>
"""


def console_html(root: Path) -> str:
    """Render the operator console against the live invocable catalog."""

    listing: dict[str, Any] = capability_listing(Path(root).resolve())
    capabilities = listing.get("capabilities") or []
    rows: list[str] = []
    options: list[str] = []
    for item in capabilities:
        capability_id = html.escape(str(item.get("id") or ""))
        name = html.escape(str(item.get("name") or ""))
        requires = html.escape(", ".join(str(key) for key in item.get("requires") or []))
        provides = html.escape(", ".join(str(key) for key in item.get("provides") or []))
        rows.append(
            f"<tr><td><code>{capability_id}</code></td><td>{name}</td>"
            f"<td>{requires}</td><td>{provides}</td></tr>"
        )
        options.append(f'<option value="{capability_id}">')
    allowlist = principal_allowlist_payload()
    page = _PAGE.replace("__COUNT__", str(listing.get("count") or 0))
    page = page.replace("__DIGEST__", html.escape(str(listing.get("listing_digest") or ""))[:16])
    page = page.replace("__ROWS__", "\n".join(rows))
    page = page.replace("__OPTIONS__", "".join(options))
    page = page.replace("__ALLOWLIST__", html.escape(json.dumps(allowlist, sort_keys=True)))
    return page
