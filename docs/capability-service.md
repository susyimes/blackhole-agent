# Capability service API

- `GET /capabilities` lists every *invocable* capability — proved
  (`last_proof_exit_code == 0`) absorbed entries whose vendored manifest is
  present — with the declared `requires`/`provides` contract and a digest
  of the listing, so a client can verify it is looking at the same ledger.
- `POST /invoke` executes one absorbed capability end-to-end: the request
  input is validated strictly against the manifest's `requires` keys
  (missing or extra keys are refused before anything runs), the vendored
  command runs as a real subprocess against the vendored tree, and the
  declared `provides` fragment is returned with a response digest binding
  capability id, input, and output.
- `POST /invoke` with `Idempotency-Key` durably reserves that key before
  execution and persists the HTTP response before sending it. Identical
  retries replay the saved response across restarts; conflicting payloads
  and unresolved executions return 409 without executing again. `POST
  /solve` honors the same header, binding the key to initial state plus
  goal so a dropped declarative solve is safe to retry without running the
  planned program twice. MCP `tools/call` (including `solve_goal`)
  honors `_meta.idempotencyKey` through the same receipt store.
  `GET /invocations/{key}` retrieves the response or the in-progress/unknown
  outcome. Receipts do not expire: a crash may occur after a side effect but
  before a response is recorded, so unknown outcomes require reconciliation.
- `POST /contract` machine-evaluates a semicolon-separated done_when outcome
  contract against the served ledger: `program_passes` steps execute for real
  as governed command trees (bounded memory and process count — a runaway
  proof command fails its step instead of harming the host), and the verdict
  carries per-predicate results, the skill-route attestation, and a contract
  digest binding the done_when text to the evaluated predicates and verdict.
- `POST /solve` takes initial state and goal keys. It executes the highest-ranked
  shortest tool sequence and returns the requested outputs, step digests, and
  the evidence used to choose the sequence. `dry_run: true` or
  `Prefer: solve=preview` returns the plan before any tool runs. The console
  exposes this option and `GET /health` reports `solve_plan_preview`.
  The idempotency receipt includes the preview flag in the request digest.
- `POST /sessions` upgrades one-shot solves into durable, interactive goal
  sessions (`blackhole_agent.capability_sessions`): when the goal needs
  state keys the client must supply, the session returns `awaiting_input`.
  It lists the minimum set of missing keys and the step that needs each one.
  `POST /sessions/{id}/input` accepts all pending keys in an `input` object.
  To answer in stages, send `{"partial":true,"input":{"city":"Oslo"}}`.
  Each accepted answer is visible to other operators and survives a restart.
  The response lists the remaining `pending_keys`. The final answer starts
  execution. Repeating a partial submission returns the current session.
  A conflicting partial answer returns HTTP 409 with the affected keys. The service
  applies each submission atomically.
  One server holds each running session's execution lock. Peers can cancel
  its tool tree with `DELETE /sessions/{id}`. After an owner exits,
  [reconcile the interrupted step](durable-invocation.md#resuming-a-goal-session)
  before continuing if its result is uncertain. Set `resume_on_restart: true`
  when creating a session to resume after worker loss against the same durable
  state. Startup and status reads recover sessions whose next step was never
  dispatched or whose result was saved. An unconfirmed tool call still
  requires reconciliation. Pending cancellation requests keep the session
  paused. Sessions default to manual resumption.
- The plane is fail-closed: unknown, unproved, or non-absorbed capability
  ids, malformed bodies, missing/extra input keys, empty or
  non-machine-checkable done_when texts, and malformed solve requests all
  return a non-2xx JSON error and never spawn a subprocess.
- `GET /console` (also `/`) serves the operator console
  (`blackhole_agent.capability_console`): one self-contained HTML
  page with the live catalog embedded and inline JavaScript driving
  `/health`, `/capabilities`, `/sessions`, `/invoke` and
  `/solve` — a browser with zero client installation can inspect the
  plane and execute real capabilities and goals. The same page creates
  durable goal sessions, answers elicitation for missing external keys,
  resumes interrupted sessions, cancels running ones, and watches
  `GET /sessions/{id}/events`. Invoke from the page uses
  `Accept: text/event-stream` so live stdout/stderr appear before the
  JSON result. In-flight `/invoke`
  and `/solve` fetches carry an AbortController; cancelling them (or
  closing the tab) hangs up the HTTP socket so the plane can reap the
  tool tree.
- `GET /sessions/{id}/events` serves a current snapshot and its ordered
  `transitions` over SSE. Each event ID acknowledges a batch through its
  last transition. Reconnect with `Last-Event-ID` to read the remaining
  history from any server on the same root. The terminal snapshot ends the
  stream. A client that already consumed it receives HTTP 204.
- `POST /sessions` may include `notify_url` and `notify_secret`.
  When the session reaches a terminal status the plane POSTs a
  GitHub-style HMAC-signed JSON body (`X-Hub-Signature-256`) to that
  URL so a disconnected operator still receives the outcome. Only
  loopback http(s) URLs are accepted. A 429, 5xx or transport failure
  can retry up to three times. The session saves the receiver's
  Retry-After deadline and the attempt count across service restarts.
  A sender that exits during a POST leaves its attempt marked `response_unconfirmed`.
  HTTP responses redact the secret. The callback sender disables redirects.
- Dropped HTTP clients do not leak tool processes: `POST /invoke` and
  `POST /solve` watch the request socket while the owned command tree
  runs. A hang-up, reset, or aborted curl sets the same cancel event
  goal sessions and the MCP server already thread into
  `run_captured_process`, so the Windows job / POSIX process group
  is terminated instead of running out the wall-clock timeout. The
  aborted request answers `499` with `cancelled: true` when the
  client is still writable; a follow-up invoke on the same server still
  works.
- The same process serves Streamable HTTP MCP at `POST /mcp`: an HTTP-only
  MCP host completes `initialize`, lists invocable absorbed tools, and
  `tools/call` executes them through the governed plane (sandbox, resource
  bounds, disconnect-cancel). Clients identify their session with `Mcp-Session-Id`
  and end it with `DELETE /mcp`. At the 1,024-session limit, a new
  `initialize` reclaims the least recently used idle session. Each open
  event stream or pending POST keeps its session active. When every session
  is active, `initialize` returns HTTP 503 with error `mcp_session_capacity`.
  Retry initialization after the delay in the `Retry-After` header.
  Clients can open `GET /mcp` with their session and `Accept: text/event-stream`
  to receive progress notifications for a `tools/call` with a `progressToken`.
  A concurrent `POST /mcp` of `notifications/cancelled` reaps the
  in-flight tool tree so the original POST answers JSON-RPC `-32800`.
  A ledger mutation that changes the invocable tool set publishes
  `notifications/tools/list_changed` (and `resources/list_changed`)
  so a connected host re-lists without a new session. `resources/subscribe`
  watches one catalog URI; quarantine or reinstatement of that document
  publishes `notifications/resources/updated` on the same GET stream
  so the host re-reads without polling. `initialize` advertises
  `tools.listChanged`, `resources.listChanged`, `resources.subscribe`,
  and `completions`. `completion/complete` prefix-matches the prepare
  prompt's `capability_id` and the capability URI template against the
  live catalog without executing a tool. GET without a session is 404;
  GET that does not accept the event stream is 406. REST `POST /invoke`
  is unchanged. The same catalog also exposes MCP resources (public
  contracts and tool schemas) and a `prepare_capability_call` prompt
  with an embedded live contract; retrieving metadata never executes a
  capability. `GET /health` reports `mcp_completions`,
  `mcp_resource_subscribe`, and `mcp_logging`. `logging/setLevel`
  stores a session severity floor; live `tools/call` stderr is
  published as `notifications/message` on the GET reverse channel
  (stdout at debug) while the owned tree still runs. GET SSE events
  include a session-scoped `id`. A host that reconnects with
  `Last-Event-ID` is replayed missed progress, logging, and catalog
  notifications that were published while the GET was down. A GET
  without that header stays live-from-connect. `GET /health` reports
  `mcp_sse_resume`.
- Hosted stdio MCP plugins are opt-in. `--mcp-plugin` (JSON argv or a
  shell command; repeatable) or `BLACKHOLE_MCP_PLUGIN` starts those
  servers at listen time, lists each tool as
  `capability.mcp-plugin-{name}` on `GET /capabilities` and MCP
  `tools/list`, and `POST /invoke` (plus MCP `tools/call`) executes
  the plugin's `tools/call`. A plane without a plugin does not list or
  execute those ids (HTTP 404). Sibling absorbed tools keep serving.
  Hosted plugin processes start under a scrubbed environment, an isolated
  scratch cwd, a resource job, and the OS filesystem sandbox (AppContainer
  on Windows, Landlock on Linux) so they cannot inherit operator secrets,
  write the repository, read host files by absolute path, or open TCP
  sockets to exfiltrate tool arguments. `GET /health` reports
  `mcp_plugin_invoke`, `mcp_plugin_count`, `mcp_plugin_sandbox`,
  and `mcp_plugin_os_sandbox`.
- Operator authentication is fail-closed when a token is configured
  (`--token` or `BLACKHOLE_INVOCATION_TOKEN`): catalog and session
  reads, every mutating route, invocation-receipt lookups, and `/mcp`
  require `Authorization: Bearer`. A missing or malformed header answers
  `401` with `WWW-Authenticate` and never spawns a subprocess; a
  wrong token answers `403` the same way. `GET /health` and the
  operator console document stay reachable without a token so liveness
  probes and the page itself still load; the console attaches the
  operator token to the invoke/solve/session fetches it already makes.
  An unset token keeps the historical open loopback plane. A non-loopback
  bind (`--host 0.0.0.0`, `::`, a LAN address, or a non-localhost
  name) is refused unless a token is configured: the process prints
  `{"ok": false, "error": "bind_requires_token"}` and exits without
  listening, so the LAN cannot execute untrusted tools on an accidentally
  open plane. The same bind with a token still serves; unauthenticated
  invokes remain 401. `GET /health` reports
  `non_loopback_requires_token`.
- The listen socket can be wrapped in TLS so bearer tokens and invoke
  payloads do not travel as cleartext HTTP. `--tls-cert` and
  `--tls-key` (or `BLACKHOLE_TLS_CERT` / `BLACKHOLE_TLS_KEY`) load a
  PEM pair, wrap the already-bound socket, and serve HTTPS. An incomplete
  pair, a missing file, or a cert Python's `ssl` cannot load prints
  `{"ok": false, "error": "tls_requires_cert_and_key"|"tls_cert_unreadable"|"tls_key_unreadable"|"tls_cert_invalid"}`
  and exits without serving. Omitting both files keeps the historical
  HTTP plane. `GET /health` and the readiness line report `tls`.
  The operator console uses same-origin relative fetches, so an HTTPS
  load of `/console` keeps working. REST `POST /invoke` over HTTPS
  still executes governed tools.
- DNS rebinding and browser CSRF cannot drive the open loopback plane.
  Every request, including `GET /health` and `POST /mcp`, requires a
  `Host` that is loopback, the configured bind identity, or the
  connection's local address, with a matching port when one is present.
  A present `Origin` must use the served scheme and that same host and
  listen port. `Host: evil.example` answers `400 host_not_allowed`;
  `Origin: http://evil.example` answers `403 origin_not_allowed`.
  Neither spawns a tool. Curl without `Origin` and a same-origin
  console `Origin` still invoke. `GET /health` and the readiness
  line report `loopback_host_origin`.
- Executed tools are untrusted third-party code: every subprocess runs with
  a scrubbed allowlist environment
  (`blackhole_agent.capability_absorption.TOOL_ENV_PASSTHROUGH`), so
  operator credentials in the plane's own process environment are never
  visible to vendored tools; anything a tool legitimately needs must arrive
  through its declared `requires` input keys.
- Tool execution is resource-governed, not just scrubbed: each invocation
  runs as an owned process tree under hard bounds (256 MiB committed memory
  for the whole tree, 32 active processes, 25 CPU-seconds, plus the
  wall-clock timeout). A tool that exceeds the memory or CPU limit is
  attributed deterministically — via job peak-memory and user-time/termination
  accounting, with a visible MemoryError as fallback — is answered with a
  distinct `resource_limit` violation verdict, and is durably quarantined
  in the ledger: later invocations are refused with a
  `resource_quarantined` verdict before any subprocess is spawned, while
  unaffected capabilities keep serving.
- Replicas serving one root share the tool budget (`BLACKHOLE_MAX_INFLIGHT`,
  default 8). `GET /health` reports occupancy. A full budget returns
  `429 admission_limited` and `Retry-After` before execution. Clients can
  retry a refused invoke with its original idempotency key when a slot becomes available.
- Before stopping replicas for maintenance, send `{"action":"drain"}` to
  `POST /admission` using the operator identity. Already admitted work can
  finish, including saving keyed results. Poll `GET /health` until
  `admission_state` changes from `draining` to `drained` and `inflight`
  is zero. An idle root reports `drained`
  immediately. New JSON invocations receive HTTP 429 with `admission_draining`.
  Completed keys can still replay their results. Accepted webhooks and due
  schedules wait for a slot.
  The drain persists across process restarts. Send `{"action":"resume"}` to
  the same endpoint to reopen admission, deliver queued work, and retry
  refused requests with their original keys. Every replica serving the root
  must support the drain before using it for maintenance.
- Captured tool stdout and stderr are size-capped, not just the child's
  job RAM: `POST /invoke` (and solve/session/MCP `tools/call`) never
  loads more than `BLACKHOLE_MAX_OUTPUT_BYTES` (default 1 MiB) of either
  stream into the trusted process. A tool that prints a large JSON blob is
  reaped and answered `502` with `violation: output_limited`; the HTTP
  body does not echo the oversized blob. `GET /health` reports
  `max_output_bytes`. Kernel and git subprocesses omit the cap.
- Per-invocation scratch (`TEMP`/`TMP`/`TMPDIR`) is size-capped the
  same way: `POST /invoke` never lets an untrusted tree write more than
  `BLACKHOLE_MAX_SCRATCH_BYTES` (default 64 MiB) of child-created files
  into that directory. A tool that dumps a large blob to TEMP is reaped
  and answered `502` with `violation: scratch_limited`; the oversized
  file is deleted with the scratch directory and never echoed. Child-created
  files at or under the cap are harvested before TEMP is deleted.
  `POST /invoke` returns `invocation_id` and up to 256 entries in `artifacts`.
  Follow `artifacts_next`, when present, to retrieve the next page. You can
  also start at `GET /artifacts/{id}`. Each listing returns `files` and a
  `next` URL when more files remain. Page links work after a service restart.
  If a file name or listed size changes, a continuation returns HTTP 409.
  Start again at the invocation's listing to read the current inventory.
  File GETs support byte ranges and a strong
  ETag for resuming with `If-Range`. `GET
  /health` reports `max_scratch_bytes` and `invocation_artifacts`. A
  small scratch write still succeeds. Kernel and git subprocesses omit the cap.
- The same per-invocation artifact directory is a host-visible effect
  directory. `POST /invoke` exports it to the tool as
  `BLACKHOLE_EFFECT_DIR` and grants it as the only writable root besides
  scratch, so an operator can read files the tool creates while that
  process is still running. The vendored tree stays read/execute only; a
  write there is still `PermissionError`. A nonzero exit reports the
  exception line from stderr, so the operator sees `PermissionError`
  rather than only `Traceback (most recent call last):`. `GET /health`
  reports `invocation_effect_dir`.
- HTTP occupancy is bounded independently of untrusted-tool admission.
  Every accepted socket has a request timeout
  (`BLACKHOLE_HTTP_REQUEST_TIMEOUT`, default 15s) so a client that
  never finishes headers or a body is dropped instead of occupying a
  worker forever. Concurrent HTTP connections are capped
  (`BLACKHOLE_MAX_HTTP_CONNECTIONS`, default 256); excess sockets are
  answered `503` with `violation: connection_limited` on the accept
  thread and never start a handler or a tool. `GET /health` reports
  `http_connection_limits`, `http_request_timeout_seconds`,
  `max_http_connections`, and live `http_connections`. A complete
  `POST /invoke` still executes. Long SSE reverse channels keep
  working: the timeout only fires on blocking socket I/O.
- `POST /invoke` with `Accept: text/event-stream` (and without
  `application/json`) streams captured stdout and stderr as SSE
  `output` events while the owned tree is still running, then a
  terminal `result` or `error` event. The operator console uses
  that Accept header so a browser watches a running tool instead of
  waiting for the JSON blob. A keyed stream saves its terminal response
  for replay and continues if the client disconnects.
  `GET /health` reports `live_invoke_stream`.
- `POST /solve` with a `forage` list acquires a missing covering
  tool when the operator has opted in with `--forage-root` (or
  `BLACKHOLE_FORAGE_ROOT`). Names resolve as subdirectories of that
  root; the foraging plane infers, absorbs, proves, and the solver
  executes the declared output. Registry fetches and paths that escape
  the root are refused. A plane without a forage root stays fail-closed:
  `GET /health` reports `solve_forage` false and a nonempty
  `forage` list is `400 forage_disabled`. Preview (`dry_run`)
  refuses forage. The operator console posts the forage names. A
  follow-up solve without forage uses the grown ledger.
- `POST /bundles` imports a capability bundle into the served workspace
  when the operator opts in with `--bundle-import` (or
  `BLACKHOLE_BUNDLE_IMPORT`). The posted JSON is verified, every frozen
  case is re-proved under the same governed bounds used by CLI import,
  and the capability becomes invocable through `GET /capabilities` and
  `POST /invoke`. A tampered or malformed payload is `400` and writes
  nothing. Imports can prove concurrently across servers sharing a root.
  A bare bundle creates a new id and returns `409 duplicate` for an existing id.
  To replace an installed bundle, read its `bundle_digest` from `GET /capabilities`
  or the install receipt. Send `{"bundle": <new bundle>, "expected_bundle_digest": "<current digest>"}`.
  The CLI accepts the same condition with `import --expected-bundle-digest DIGEST`.
  If another release wins during proof, the service returns `409 bundle_version_conflict`.
  A failed proof returns `400 reproof_failed` and the current release keeps serving.
  Upgrade all servers sharing a root before the first versioned install. Earlier
  releases stay on disk so running calls can finish reading their files. To roll
  back, post the earlier bundle with the current digest. With import disabled,
  `GET /health` reports `bundle_import` false and `POST /bundles` returns `400 bundle_disabled`.
- Bearer authorization is no longer all-or-nothing. `--token-scope
  TOKEN=id[,id...]` (repeatable; or `BLACKHOLE_TOKEN_SCOPE`) registers
  additional bearers that may `POST /invoke` only the listed tool ids.
  A disallowed id is `403 tool_not_allowed` and never spawns.
  `GET /capabilities` for that bearer lists only the allowed ids and
  includes `token_scoped` / `token_allowlist`. `GET /console` with
  the same bearer embeds that allowlist in the page. A disallowed MCP
  `tools/call` name is JSON-RPC `-32602` and never spawns.
  `POST /solve` plans only over those ids. Bundles, contract, reproof,
  and sessions stay operator-token-only. The operator `--token` still
  runs every tool. A plane without `--token-scope` keeps historical
  all-allow bearer behavior. `GET /health` reports `token_scopes`.
- A token-gated plane is an RFC 9728 OAuth 2.1 protected resource. 401
  `WWW-Authenticate` includes `resource_metadata`; unauthenticated
  `GET /.well-known/oauth-protected-resource` and
  `GET /.well-known/oauth-authorization-server` advertise the resource
  and a loopback authorization server; `POST /oauth/register` issues a
  public client for loopback redirect URIs; `GET /oauth/authorize` with
  S256 PKCE and the operator bearer 302s a one-time code; a browser GET
  without that header serves an HTML consent page and
  `POST /oauth/authorize` with the operator token in the form body
  issues the same code;
  `POST /oauth/token` exchanges that code (or operator
  `client_credentials`) for an access token that authorizes `POST /mcp`
  and `POST /invoke`. A plane without `--token` stays historically
  open: those paths 404 and `GET /health` reports
  `oauth_protected_resource` false. Loopback browser Origins (any port)
  may CORS-call OAuth and `/mcp` so an MCP Inspector on another loopback
  port can complete the flow; `POST /invoke` keeps the same-origin CSRF
  guard.
- `--webhook-secret` and `--webhook-hook NAME=id` enable signed
  `POST /hooks/{name}` jobs. HTTP 202 reserves a run ID. If all tool slots
  are busy, the job stays accepted until a replica with the same hook binding
  has capacity. Poll `GET /hooks/{run_id}` for its result or interruption.
  Each replica applies `BLACKHOLE_WEBHOOK_DELIVERY_LIMIT` (default 4096)
  to the shared index of delivery fingerprints.
  Queued and executing jobs keep their fingerprints. As new jobs arrive,
  the service forgets the oldest finished fingerprints. Their results remain available by run ID.
  If outstanding work fills the window, a new body receives HTTP 429
  with `Retry-After`. Resend the same signed bytes after that delay.
  A retained duplicate returns HTTP 409 with the original run ID when the hook
  and tool match the reservation. If intake stopped after saving the reservation
  but before saving the job, that signed retry also queues the job under the same ID.
  If the run is `interrupted`, inspect the tool's effects. On a replica with
  webhooks and `--token` configured, send the operator bearer to
  `POST /hooks/{run_id}/reconcile` with `{"output": {"receipt": "R-42"}}`
  for an observed success or `{"error": "Receipt was voided"}` for an observed
  failure. The error message accepts 1–400 characters. HTTP 200 returns the
  original run with `reconciled: true` and status `completed` or `failed`.
  Anyone with the run ID can read that outcome through the existing GET endpoint.
  This records the operator's finding without invoking the tool. Repeating the
  same decision returns the saved run. A different decision, a live job, or
  a result already recorded by the worker returns HTTP 409.
- Interval schedules are opt-in. `--schedule` (or `BLACKHOLE_SCHEDULE`)
  enables `POST /schedules`: the body names one invocable tool, its
  `input`, and `every_seconds`. The plane persists the cadence in
  SQLite under the service root, fires the same governed invoke path from
  a background worker after the creating client hangs up, and keeps firing
  after a process restart that reuses that root. `GET /schedules/{id}`
  reports last-run status and output; `DELETE /schedules/{id}` cancels
  further fires. A plane without the flag stays fail-closed: `GET
  /health` reports `schedules` false and `POST /schedules` is
  `400 schedules_disabled`. REST `POST /invoke` is unchanged.
- Consecutive nonzero tool exits open a failure circuit. After three
  completed nonzero exits of the same capability, `POST /invoke` of that
  id returns HTTP 409 `capability_circuit_open` and does not spawn. A
  wall-clock timeout and a zero exit whose stdout is not a JSON object
  containing the declared provides keys count toward that same streak, so
  a tool that never returns its contract cannot be relaunched forever.
  The streak and the open flag persist in SQLite under the service root,
  including across a process restart. One successful exit before the third
  failure clears the streak. A different capability still runs. `GET
  /circuits/{id}` reports the streak; `POST /circuits/{id}` with
  `{"action": "close"}` clears it so the next invoke spawns again.
  `GET /health` reports `failure_circuit`,
  `failure_circuit_counts_timeout`, and
  `failure_circuit_counts_undeclared_output`. Resource-limit quarantine,
  admission limits, and operator cancellation do not count.
- Tool execution is filesystem-sandboxed: the owned tree runs inside an
  OS-enforced allowlist (Windows AppContainer, Linux Landlock) of the
  vendored tool tree, a per-invocation scratch directory, and the
  interpreter prefix. The served checkout is host-owned: a tool that
  opens ledger.json, source, or a workspace canary outside its vendored
  tree receives `PermissionError`, and writes there do not land.
  The vendored tool tree itself is read/execute only: a `POST /invoke`
  cannot overwrite `tool.py` or plant a sidecar beside the absorbed
  source, so a later invoke of the same capability still runs the
  original program. Only the per-invocation scratch directory
  (`TEMP`/`TMP`/`TMPDIR`) is writable. `GET /health` reports
  `vendored_tree_readonly`. Declared stdin/stdout behavior still runs.
- Quarantine lifts only through supervised re-proof: `POST /reproof`
  re-executes the quarantined capability's own frozen absorption cases for
  real under the same enforced memory/process limits; all cases passing
  reinstates the capability (recorded as `resource_reproof` on the ledger
  entry, with a digest-bound verdict), while any failure or renewed
  violation keeps the quarantine in force with a refreshed reason.
  Non-quarantined capabilities are refused — re-proof is never a general
  proof shortcut.
- Resource policy is per-capability and evidence-based: a ledger entry may
  declare `resource_limits` (`memory_bytes`/`max_processes`) which the
  plane enforces in place of the defaults for both live invocations and
  re-proofs (sanity-bounded to a host-safety envelope), and every successful
  re-proof records a `resource_profile` — the peak committed memory the
  frozen cases actually needed under the enforced limit — so policies are
  set from observation, not guesswork.

Listing and response digests exclude timing data. Tool selection also depends
on the workspace's execution history. Plan digests bind the route and its results.
