# Retrying capability invocations

Clients can safely repeat a `POST /invoke` by supplying a stable
`Idempotency-Key` for one logical operation. Choose a new key for new work,
and keep the original key when recovering from a connection error.

```http
POST /invoke HTTP/1.1
Content-Type: application/json
Idempotency-Key: report-2026-09-13

{"capability_id":"capability.absorbed-text-reverser","input":{"raw_text":"blackhole"}}
```

The first request executes the existing governed invocation path and saves
its HTTP status and JSON response before sending them. A repeat with the
same capability ID and input replays that response, even after a server
restart or through another server serving the same root. Object key order
does not affect request identity. The response header
`Idempotency-Replayed: true` identifies a saved response; the original has
`false`. Error responses are saved too: a tool can perform a side effect
before returning an error.

Send `Accept: text/event-stream` on a keyed `POST /invoke` to see live tool
output. A connection drop leaves the admitted tool running under the same
execution limits. Reconnect with the same key and input or poll
`GET /invocations/{key}`. A completed SSE retry sends only the saved terminal
event. A JSON retry returns the saved HTTP status and response. SSE responses
use HTTP 200 and carry failures as terminal `error` events with a
`status_code`. Receipt refusals before the stream opens still use their HTTP
status and a JSON body.

`GET /invocations/report-2026-09-13` retrieves the request digest, state,
original `status_code`, and `response`. It requires no resubmission of the
input. A missing key returns 404.

| State or error | Meaning and client action |
| --- | --- |
| `completed` | The saved response is available. A repeat POST replays it. |
| `in_progress` | An HTTP or MCP worker serving this root still owns the invocation. A repeat POST returns 409. Poll the receipt from any replica. |
| `outcome_unknown` | The receipt has a reservation and lacks both a saved response and a live owner. A repeat POST returns 409. Reconcile the external effect before submitting new work. Workers from older releases may still be running without an ownership lock. |
| `idempotency_conflict` | The key belongs to a different capability ID or input. POST returns 409 and performs no work. |
| `receipt_store_unavailable` | Retry with the same key when storage recovers. A lookup or retry on any replica can recover a completed tool's original response, including an error returned after a side effect. |

Keys accept 1–128 ASCII letters, digits, `.`, `_`, `:`, and `-`. Empty,
invalid, or multiple key headers return 400 on supported routes. A solve key binds initial state plus goal,
so a dropped declarative solve can be retried without running the planned
program twice. MCP `tools/call` (including `solve_goal`) uses
`_meta.idempotencyKey` against the same receipt store; a replayed MCP
result includes `_meta.idempotencyReplayed: true`.

A keyed HTTP or MCP solve reserves one execution slot when its first tool
starts and holds it across the remaining steps. If the service is already
full, retry the same key after the HTTP `Retry-After` delay or the number
of seconds in the MCP result's `_meta.admission.retry_after`. Previews,
goals already satisfied by the input, and saved responses consume no slot.

SQLite commits the reservation in `<root>/.blackhole-agent/invocation-receipts.sqlite3`
before execution and releases its lock while the tool runs. When the tool
returns, the worker saves the response in a temporary `invocation-result-*.json`
journal beside the database before committing the response in SQLite.
Keep the result journals with the database when moving or restoring the service
root. They can contain data returned by the tool. Completed receipts persist
for the lifetime of the database.

If the worker exits during that commit, the next lookup or retry for the key
settles the matching attempt and removes its journal. An admission refusal
before dispatch releases the key for a fresh attempt. If the worker exits
before saving any result, the key stays reserved with `outcome_unknown`.
An operator can reconcile the effect before issuing new work.

Acceptance: `uv run python tests/acceptance/test_durable_invocation.py`
starts independent service processes, executes an actual append tool,
drops a response, and kills a service after an append. It checks effects
and HTTP responses without reading the receipt database. The same probe
fails behaviorally against the pre-change implementation.

## Resuming a goal session

After a session worker exits, send an empty JSON object to
`POST /sessions/{id}/resume` to use any already saved result and continue.
If an unfinished step has an uncertain outcome, the server returns HTTP 409
with `session_reconciliation_required`. Read the tool ID, input, declared
output keys, and interruption ID in `interruption` on the response or on
`GET /sessions/{id}`. Goal session event streams expose the same field.

Inspect the tool's effects before deciding how to proceed. If you find the
result, submit it with every declared output key.

```json
{
  "interruption_id": "21bb8f7157514af7b13e2b5c9e856c03",
  "resolution": {"output": {"ticket": "T-42"}}
}
```

To authorize another attempt, submit the same interruption ID with
`"resolution": {"retry": true}`. The service saves the decision before
continuing. Sending the same decision again returns the current session,
including after restart. A different decision for the same interruption
or a stale interruption ID returns HTTP 409.

## Retrying schedule creation

With interval schedules enabled, send a stable `Idempotency-Key` on
`POST /schedules`. The first request returns HTTP 201. An identical retry
returns HTTP 200, the current record for the same schedule ID, and
`Idempotency-Replayed: true`. The key binds the capability ID, input, and
interval. A different definition with the same key returns HTTP 409.

After deletion, retrying the same creation returns HTTP 410 with the
cancelled schedule ID. Use a new key for a new schedule. Schedule keys have
their own namespace and are committed with their schedule in
`<root>/.blackhole-agent/invocation-schedules.sqlite3` so replicas can resolve
retries after a lost response or restart.
