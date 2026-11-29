# Interval schedules

Start the capability service with `--schedule` to enable persisted interval
jobs. Every server using the same local `--root` shares the same schedules.

```sh
python -m blackhole_agent.capability_service serve --root /path/to/repo --port 8765 --schedule
```

Create a schedule using the same capability id and input as `POST /invoke`:

```http
POST /schedules
Content-Type: application/json

{"capability_id":"capability.absorbed-text-reverser","input":{"raw_text":"hello"},"every_seconds":60}
```

The response is HTTP 201 with `schedule_id`. The first fire is due immediately.
`GET /schedules/{schedule_id}` reports the last status, output, invocation id,
and completed attempt count. `DELETE /schedules/{schedule_id}` stops future
fires. A fire already reserved may finish. Creation, reconciliation, and
deletion require the operator identity when authentication is configured.

Only one process owns the scheduler for a root. Other processes continue to
serve HTTP, including schedule creation and deletion, while waiting for the
owner's OS lock. `GET /health` exposes `scheduler_role` as `owner`, `standby`,
or `disabled`. A slow tool cannot overlap another fire of its own schedule.
The owner reserves a governed execution slot before advancing a deadline.
While all slots are occupied, due schedules keep their original deadlines,
run counts, and previous results. They can still be deleted. As capacity
returns, the owner admits them in deadline order, breaking ties by schedule
ID. Different schedules can execute concurrently within the invocation limit.

A graceful stop retains ownership until its active tools finish. A standby
then acquires ownership and continues completed or pending schedules from
their persisted deadlines. Missed deadlines are coalesced into one next fire;
the scheduler does not replay a backlog.

Successful governed invocations commit the output and invocation ID to the
schedule before returning. A successor keeps that result, counts the fire
once, and continues from the saved deadline. If the owner dies before the
result is committed, the successor marks the schedule `interrupted` with
`schedule_outcome_unknown` and leaves it paused. Inspect the tool's effects
and available artifacts before acknowledging the interruption. Send the
`interruption_id` from `GET /schedules/{schedule_id}` in the acknowledgement.

```http
POST /schedules/{schedule_id}/reconcile
Content-Type: application/json

{"interruption_id":"97cc075aa0d64bffa4e483904d06ec90"}
```

HTTP 200 returns the same schedule with `last_status` set to `reconciled`.
The scheduler skips the uncertain fire and any elapsed deadlines, then resumes
at the first future slot on the saved cadence. It retains the previous result,
invocation ID, and run count until the next result is recorded. HTTP 409 means
the acknowledgement was already applied or the interruption has changed.
Other schedules continue normally throughout.

The guard file `.blackhole-agent/invocation-schedules.guard` is permanent.
Its existence does not indicate ownership: the OS lock does. Do not remove it
while services are running, since that could create competing lock files.
