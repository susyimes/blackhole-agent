# blackhole-agent

[![Python](https://img.shields.io/badge/python-3.10%2B-111827?style=for-the-badge&logo=python)](https://www.python.org/)
[![Runtime](https://img.shields.io/badge/runtime-uv-111827?style=for-the-badge)](https://github.com/astral-sh/uv)
[![Kernel](https://img.shields.io/badge/kernel-Codex_Grok_or_Kimi_CLI-111827?style=for-the-badge)](#system-map)
[![Mode](https://img.shields.io/badge/mode-autonomous_local_evolution-111827?style=for-the-badge)](#autonomy-model)

> A GitHub trend-eating growth agent with an optional long-horizon Unbound runtime.
> It distills public signals or pursues one durable capability mission, then
> gates its own evolution so it cannot rewrite its judges, ignore a recurring
> failure class, invent work when operational failures are waiting, or grow the
> measured tree without an operator.

<p align="center">
  <img src="docs/assets/blackhole-agent-hero.svg" alt="blackhole-agent control loop" width="100%" />
</p>

## What It Is

`blackhole-agent` is a small controller for a larger idea:

- scan public GitHub trends on a schedule
- convert noisy repository activity into compact learning digests
- select useful patterns that could improve this agent
- create autonomous self-evolution tasks
- run a selected local Codex, Grok, or Kimi CLI kernel when explicitly requested
- preserve a rollback point before source mutation
- refuse automatic promotion or lineage publication that rewrites the judges
- force the next mission onto a failure class after `N` recurrences
- harvest failed wakes, rejected milestones, and kernel errors as genesis fuel
- keep measured repository size shrink-only
- keep every material action traceable through artifacts

It borrows the deliberately small controller style of `susyimes/mini-swe-agent`, but this repository is its own bounded growth loop.

The newer `blackhole-unbound` entry point is intentionally separate from that
legacy proposal loop. It gives one agent a persistent mission worktree, durable
session, compact context, broad local authority, and outcome-level milestones.
It does not create child agents.

The [HTTP capability service](docs/capability-service.md) supports [durable invocation retries](docs/durable-invocation.md):
clients can recover saved results by request key across restarts without
repeating a tool's side effects. Declarative goal solving is self-healing:
when the only program for a goal runs through quarantined capabilities,
`POST /solve` re-proves the blockers under governed re-execution of their
frozen cases, replans, and answers in one request — with a healing trace,
and an honest `solved: false` when a blocker's cases genuinely fail.

Node tool acquisition caches npm tarballs by scope under
`artifacts/capability-foraging/downloads/npm/`. A consumer can import
scoped packages and an unscoped package with the same short name in one
invocation. During acquisition, a consumer reuses a compatible dependency
visible to it. If it needs another release, the forager selects the highest
compatible cached version or queries the registry when the cache has no match.
Consumers with incompatible requirements get separate copies in the installed
tool. Acquisition fails if a required release is unavailable. Resolving ranges
requires npm on PATH during acquisition.
Older flat downloads are usable when their package name and version match.
[npm scopes](https://docs.npmjs.com/cli/v11/using-npm/scope/) · [npm range semantics](https://github.com/npm/node-semver#ranges)

If a registry download is interrupted, rerun the fetch with the same download
directory. For a PyPI archive with a SHA-256 digest or an npm tarball with a
registry shasum, the client requests the missing bytes when the URL and digest
still match. A mirror can also return the whole file. Readers keep access to
the previous archive until the replacement passes its checksum and, for npm,
its package name and version checks. [HTTP range requests](https://www.rfc-editor.org/rfc/rfc9110.html#section-14.2)

Goal sessions share execution ownership across servers using the same root.
Clients can follow `GET /sessions/{id}/events` or cancel a running tool with
`DELETE /sessions/{id}` through either server. If the worker process exits,
a surviving server reports the session as `interrupted`. Resume reuses results
saved by the tool worker, including a result saved before the session step
checkpoint. If a dispatched step has no saved result, the session exposes an
`interruption` and a bare `POST /sessions/{id}/resume` returns HTTP 409. Inspect
the tool's effects, then send the `interruption_id` and a `resolution` object.
Use `{"output": {...}}` with every declared output key to continue from the
observed result, or `{"retry": true}` to authorize another attempt. Repeating
the same decision returns the current session. Drain older service replicas
before enabling reconciliation on a shared root.

To resume a session watch, use `Accept: text/event-stream`. Apply the ordered
`transitions` in each snapshot, then save its SSE `id`. Send that value in
`Last-Event-ID` when reconnecting to any server on the same root. After the
terminal snapshot has been consumed, a reconnect returns HTTP 204.

Webhook senders can recover a lost acknowledgment by resending the same signed
bytes to the same hook. While the delivery is retained, HTTP 409 includes the
original `run_id`. Poll `GET /hooks/{run_id}` through any server sharing the
root. If a worker exits before dispatch, a replica with the same hook binding
can start the accepted job. If the worker exited during execution, inspect
the tool's effects. An operator can send `{"output": {...}}` or
`{"error": "..."}` to `POST /hooks/{run_id}/reconcile` to record the observed
outcome on that delivery. Drain older webhook servers before upgrading a shared root.

[Interval schedules](docs/invocation-schedules.md) share one execution owner
per service root. Other service processes remain available as standbys and
take over scheduling after the owner exits. A fire interrupted by a crash
pauses for reconciliation instead of automatically repeating its effects.

## Control Loop

```text
supervisor wake
  -> startup health check
  -> isolated candidate git worktree
  -> GitHub trend discovery
  -> recent event intake for discovered repos
  -> memory bias from past useful sources
  -> relevance and risk scoring
  -> structured learning digest
  -> candidate improvement proposals
  -> persona-layer task framing
  -> rollback point creation
  -> one-shot selected local CLI kernel run
  -> candidate commit
  -> protected-path gate
  -> health-gated promotion into main (pytest, ruff, size ratchet)
  -> push to origin
  -> restart request / startup rollback guard
```

GitHub does not expose an official Trending REST endpoint, so the controller approximates trends with repository search: recently created public repositories, minimum stars, optional query terms, and sorting by stars, forks, or updated time.

## Quickstart

Install dependencies and inspect the CLI:

```bash
uv run blackhole --help
```

Create a read-only public trend digest:

```bash
uv run blackhole \
  --trend-query "topic:ai" \
  --trend-window-days 7 \
  --trend-min-stars 25 \
  --trend-limit 10 \
  --output-dir .blackhole-agent/github-growth
```

When a public PushEvent omits commit messages, live polling compares its recorded
before and head SHAs. The digest links to that exact range and displays the
head commit's subject when both revisions match. Each poll reads feeds first,
then requests up to eight comparisons. The cursor retains pending pushes across
temporary API failures. Resume polling the same repository with the same API
endpoint and credentials to finish them. Archive imports run offline and can
still link directly to the recorded comparison. [GitHub Compare API](https://docs.github.com/en/rest/commits/commits#compare-two-commits)

To recover missed public events, pass a local hourly file and the same output directory used for live polling. If live polling uses custom `--state` or `--memory` paths, pass those too. Hourly files are available from [GH Archive](https://www.gharchive.org/).

```bash
uv run blackhole --repos vpg/titon.cache --event-archive 2015-01-01-15.json.gz \
  --output-dir .blackhole-agent/github-growth
```

Repeat `--event-archive` to read several plain or gzipped JSON Lines files in one batch. The default import runs offline. It adds unseen events that match the live digest rules and preserves the checkpoint for the next live poll.

To collect issue and pull request activity during a polling outage, set `GITHUB_WEBHOOK_SECRET` in the receiver's environment and start it with the public repositories you want to follow.

```bash
uv run blackhole --repos example/instrument --webhook-port 8787 --output-dir ./growth
```

Forward the repository webhook's HTTPS URL to `http://127.0.0.1:8787/github`. Use the same secret in GitHub, select `application/json`, and subscribe to **Issues** and **Pull requests**. The receiver verifies the signature over the original body and commits the delivery to `growth/github-webhooks.sqlite3` before replying. [GitHub webhook configuration](https://docs.github.com/en/webhooks/creating-webhooks) and [delivery signatures](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries).

Import acknowledged deliveries with the ordinary growth command. Run it once to catch up, or add `--interval-seconds 60` to keep importing while the receiver runs.

```bash
uv run blackhole --repos example/instrument --event-archive ./growth/github-webhooks.sqlite3 --output-dir ./growth
```

Each delivery ID contributes once per growth cursor. A matching redelivery gets HTTP 200, and conflicting content under the same ID gets HTTP 409. The digest uses the issue or pull request's update time. Live polling keeps its own checkpoint and uses GitHub Events API IDs, so the same activity observed through both feeds can appear twice. After an outage at the receiver, request redelivery from GitHub. [GitHub redelivery guidance](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks).

A complete local Git mirror can also supply commit observations during a GitHub outage.

```bash
uv run blackhole --repos example/instrument --git-mirror /mirrors/instrument.git \
  --git-ref refs/heads/main --max-events-per-repo 50 --output-dir ./digests
```

The first poll publishes the current tip. Later polls follow both parents of merges
and publish each observed commit once per repository and cursor. Each digest records
the old and new tip and identifies a rewritten ref. Run the command again while
`source.complete` is false to finish the recorded range. Keep the last published
tip and any unfinished target available in the mirror. If Git has pruned either
commit, restore its history before retrying. An unchanged ref produces no new digest.
Omit `--git-ref` to follow the branch named by the mirror's HEAD.

Independent feeds can use separate `--state` files with the same `--output-dir`
and `--memory`. Their publications take turns and contribute to one learned
history. If a writer exits after preparing a batch, the next poll, import,
or memory rebuild in that directory finishes the batch first. A feed
interrupted during staging can retry with its original cursor.
Each cursor tracks its own event IDs. Keep the cursors and the report
directory in place during recovery. When upgrading, finish any pending
pre-upgrade batch with its original cursor before sharing the directory.

Create an autonomous self-evolution plan without running Codex:

```bash
uv run blackhole \
  --trend-query "agent language:Python" \
  --evolution-mode plan \
  --repo-path .
```

Run the local Codex CLI kernel on a prepared branch:

```bash
uv run blackhole \
  --trend-query "agent language:Python" \
  --evolution-mode codex \
  --model gpt-5.5 \
  --repo-path . \
  --branch-prefix codex/blackhole-evolve
```

Run the same bounded evolution path through Grok Build:

```bash
uv run blackhole \
  --trend-query "agent language:Python" \
  --evolution-mode codex \
  --kernel grok \
  --model grok-4.5 \
  --repo-path . \
  --branch-prefix grok/blackhole-evolve \
  --bypass-approvals-and-sandbox
```

Run it through the native Kimi Code CLI and its configured default model:

```bash
uv run blackhole \
  --trend-query "agent language:Python" \
  --evolution-mode codex \
  --kernel kimi \
  --allow-default-codex-route \
  --repo-path . \
  --branch-prefix kimi/blackhole-evolve
```

Run the native hourly wake loop:

```bash
uv run blackhole-supervisor \
  --repo-path . \
  --interval-seconds 3600
```

Run the fully autonomous local loop used by this workstation:

```bash
uv run blackhole-supervisor \
  --repo-path . \
  --evolution-mode codex \
  --model gpt-5.5 \
  --bypass-approvals-and-sandbox \
  --interval-seconds 1200
```

The supervisor default is now `--evolution-mode digest` (signal-only). Source
mutation happens only when a wake explicitly selects `codex` or `compound`.

This uses the default enhanced proposal mode, `hybrid`, so each wake first asks
the read-only proposal interpretation layer to turn the frozen digest, memory,
and self-model context into candidate growth routes before deterministic review
finalizes the proposals. Use `--proposal-mode heuristic` only when you want the
older deterministic proposal path.

To recover a saved reply that failed JSON parsing, pass its review receipt to the growth CLI.

```bash
uv run blackhole --recover-proposal-review .blackhole-agent/github-growth/latest-llm-proposal-review.json
```

The command reads the matching evidence package and finds the saved reply in
`proposal-synthesis/` by its recorded hash. It applies the current proposal rules offline and
prints proposals with their source URLs, implementation scopes, and validation
gates. A missing match or a rejected reply produces an empty proposal list and
exit code 1. Timestamped review files work the same way.

Manual repository mode remains available for focused experiments:

```bash
uv run blackhole \
  --repos susyimes/mini-swe-agent,susyimes/blackhole-agent \
  --output-dir .blackhole-agent/github-growth
```

## Unbound Single-Agent Runtime

Create a long-horizon mission without starting the execution loop:

```bash
uv run blackhole-unbound start \
  --repo-path . \
  --kernel grok \
  --goal "Replace append-only evolution with a demonstrably stronger runtime capability" \
  --done-when "An end-to-end demo proves the new capability and the legacy complexity is reduced"
```

Compound demonstrated abilities into a durable, invocable ledger (no skill-route labyrinth):

```bash
uv run blackhole-unbound capability demo
uv run blackhole-unbound capability list
uv run blackhole-unbound capability compose \
  repo.import-health,unbound.milestone-gate,capability.ledger-inventory
```

When the ledger is ready, supervisor codex wakes redirect to the compounder by
default (`--prefer-capability-compounder`). Select the plain github_growth
digest/plan surface with `--prefer-legacy-growth` or
`BLACKHOLE_FORCE_SKILL_ROUTE_PIPELINE=1`; the removed skill-route lane pipeline
cannot be revived either way.
Explicit compound mode:

```bash
uv run blackhole-supervisor --repo-path . --evolution-mode compound --max-passes 1
```

Continue the latest mission until it completes or reports a real blocker:

```bash
uv run blackhole-unbound run --repo-path .
```

To let the agent select its own high-impact mission after inspecting the
repository, omit both `--goal` and `--done-when`. Genesis prefers a harvested
operational failure over a freshly invented mission. When a pattern-register
class has recurred `N` times, genesis is skipped and that class becomes the
mission:

```bash
uv run blackhole-unbound start --repo-path . --kernel grok
uv run blackhole-unbound run --repo-path .
```

Autonomous genesis is controller-gated rather than prompt-only. Numeric/depth
variants of a recent mission are normalized and rejected as repetitions;
scalar-only extensions must yield to a materially new behavior or measurable
repair; and a capability family selected at least three times in the last six
missions is temporarily saturated. The gate evidence is written into each turn
record. Three consecutive rejected genesis choices block that mission so the
outer loop can rotate instead of spinning locally.

If the checkout already has pending edits when a selection turn begins, the
controller saves its Git index and the working bytes of Git-visible regular
files eligible for rollback in the turn's local `entry-edits.zip`. When the
mission state lives inside the checkout, Git's administrative directory holds
the archive. A rejected choice restores
partially staged files to their separate index and working versions. The next
selection turn reuses that checkpoint on the same branch and commit. Checkpoints
created by older controllers can recover only the entry commit.

Select `--kernel kimi` instead to run the same mission through Kimi Code CLI.

Cursor Agent CLI is available as `--kernel cursor` (optional `--model`). See
[quality gates and Cursor setup](docs/quality-gates-and-cursor.md) for discovery,
session recovery and the new autonomous before/after acceptance probe contract.

During a provider outage, mission status shows the active kernel and the
`return_kernel` and `return_model` saved for recovery. The fallback finishes
any pending decision in its own session. Once the selected provider can accept
work, it receives the current worktree and task in a fresh session using the
saved model. If that attempt fails, the available fallback can resume its session.

Run continuous single-agent self-evolution on a 30-minute outer cadence:

```bash
uv run blackhole-unbound loop \
  --repo-path . \
  --kernel grok \
  --interval-seconds 1800 \
  --publish-remote origin
```

Mission-internal turns still run back-to-back. When a mission completes, the
loop waits 30 minutes, then creates a new autonomous-genesis mission from the
latest proven milestone commit. This preserves capability growth across
missions instead of restarting from `main`. The first mission starts
immediately by default. Each completed lineage is published as a verified
fast-forward to `origin/main`. Git checks the reviewed tip of each receiving
branch at push time. A concurrent branch change stops that publication. A
protected governance change requires `--allow-protected-path-publish`. A
transport failure remains pending for the next 30-minute interval. Worktree
setup has a dedicated 15-minute timeout. A timeout that produced the expected clean
checkout is recovered in place, while a genuine creation failure is recorded
and retried without stopping the loop.

Each mission receives a persistent `unbound/<mission>` branch and sibling Git
worktree. A turn with `status=continue` leaves its work in place without making
a checkpoint commit. A milestone is committed only when the agent reports a
working capability delta, concrete outcome evidence, an exact successful
validation command, and a changed behavior path outside docs, tests, and
artifacts.

Unbound uses one logical agent only. Grok subagents remain disabled, while the
same Grok, Kimi, or Codex session is resumed between turns. Kimi runs in native
non-interactive prompt mode, which is inherently fully automatic and rejects a
redundant `--auto` flag; later turns use its returned session ID through
`--session`. The runtime enables network, tool, dependency, refactor, deletion,
Git, and self-modification capabilities; the worker is reloaded from the
evolving mission worktree between turns so a milestone can change the
controller used by the following turn.

Completed missions leave their sibling worktrees behind; the loop reclaims
them automatically once their proven milestones are part of the published
lineage (keeping the newest three; `--no-worktree-gc` disables this). The same
policy runs standalone for older backlogs:

```bash
uv run blackhole-unbound worktrees-gc --repo-path . --dry-run
uv run blackhole-unbound worktrees-gc --repo-path .
```

Inspect or pause a mission:

```bash
uv run blackhole-unbound status --repo-path .
uv run blackhole-unbound stop --state-path <state.json>
uv run blackhole-unbound resume --state-path <state.json>
uv run blackhole-unbound loop-status --repo-path .
uv run blackhole-unbound loop-stop --repo-path .
```

See [`docs/unbound-v2.md`](docs/unbound-v2.md) for the state and milestone
contracts.

## System Map

| Layer | Module | Job |
| --- | --- | --- |
| CLI | `blackhole_agent.cli` | Typer entry point |
| Trend controller | `blackhole_agent.github_growth` | Search trends, fetch events, write digests, plan evolution |
| Native supervisor | `blackhole_agent.supervisor` | Hourly wake loop for one-shot autonomous growth passes |
| Unbound runtime | `blackhole_agent.unbound` | One persistent agent pursuing one long-horizon capability mission |
| Protected-path gate | `blackhole_agent.protected_paths` | Refuse automatic promotion or publication that rewrites the judges |
| Pattern register | `blackhole_agent.pattern_register` | Class-level failure ledger; force the next mission after `N` recurrences |
| Experience fuel | `blackhole_agent.experience_fuel` | Harvest failed wakes, rejected milestones, and kernel errors as genesis candidates |
| Size ratchet | `blackhole_agent.size_ratchet` | Shrink-only measured lines under `src/blackhole_agent` and `tests` |
| Synthesis plane | `blackhole_agent.capability_synthesis` | Derives brand-new executable capabilities from frozen goal evidence when no composition of the proved ledger can plan a goal |
| Memory layer | `memory.json` | Repo/topic/lesson statistics that bias future proposal selection |
| Persona layer | `blackhole_agent.persona` | Mission, selection policy, rollback contract, restart boundary |
| Self-model layer | `docs/self-model.md` | Blank, revisable self-description maintained by the agent itself |
| Local memory tool | `blackhole_agent.local_memory` | First-party non-secret memory store for local tool routes |
| Codex kernel | `blackhole_agent.kernels.codex_cli` | Bounded `codex exec` wrapper |
| Grok kernel | `blackhole_agent.kernels.grok_cli` | Bounded headless `grok --prompt-file` wrapper |
| Kimi kernel | `blackhole_agent.kernels.kimi_cli` | Native `kimi --prompt` wrapper with durable session resume |
| Digest schema | `schemas/hourly-digest.schema.json` | Structured output contract |
| Architecture docs | `docs/architecture.md` | Component boundaries and runtime policy |

## Native Wake Supervisor

`blackhole-supervisor` is the repository-native runtime loop. It wakes on a fixed cadence, creates an isolated candidate worktree, launches a fresh one-shot child process there, records the pass, promotes verified commits into `main`, pushes them, writes a restart request, then sleeps until the next wake.

Defaults:

- cadence: `3600` seconds
- mode: `digest` (signal-only; pass `--evolution-mode codex` or `compound` to allow source mutation)
- trend query: `agent language:Python`
- output: `.blackhole-agent/supervisor`
- child growth artifacts: `.blackhole-agent/supervisor/growth`
- candidate workspace: isolated sibling git worktree
- successful Codex source changes: committed in the candidate worktree
- promotion: health-gated fast-forward into `main`, then pushed to `origin`
- restart handoff: `latest-restart-request.json`
- stable activation baseline: `latest-activation.json`

The important detail: `codex` mode remains one-shot inside `blackhole`; the supervisor is the durable loop that re-enters it once per hour. That means the next pass reloads the current checkout instead of keeping an old in-memory controller alive forever.

The supervisor is intentionally a promotion controller, not just a timer:

```text
candidate worktree
  -> blackhole --evolution-mode codex
  -> local commit
  -> rollback artifact gate
  -> protected-path gate
  -> health commands
  -> git switch main
  -> git merge --ff-only <candidate-head>
  -> post-merge health commands
  -> git push origin main
  -> latest-activation.json
  -> latest-restart-request.json
```

Promotion is autonomous but gated. A candidate is promoted only when:

- a candidate commit exists
- the rollback artifact exists
- the target worktree is clean
- the candidate diff does not touch protected governance paths (or an operator passed `--allow-protected-path-promotion`)
- candidate health commands pass
- `main` can merge the candidate with `git merge --ff-only`
- post-merge health commands pass

By default the health commands are:

```text
uv run pytest
uv run ruff check .
uv run python -m blackhole_agent.size_ratchet
```

The four mechanical judges that sit on this path are documented in [Governance Gates](#governance-gates).

After a promotion the supervisor writes a stable activation record and a restart request. Use `--exit-after-promotion` when an outer watchdog, service manager, or Windows Scheduled Task should relaunch the process from the new `main`.

On process start, the supervisor runs the same health commands against the active checkout. If startup health passes, the current HEAD is recorded as `latest-activation.json`, so manual hotfixes can become the new stable baseline after verification. If startup health fails, the supervisor first rolls back through that activation baseline, then falls back to the previous promotion record when no activation record exists.

Provider/token setup is checked before a wake schedules child work. The default `--token-env GITHUB_TOKEN` may be absent for unauthenticated public GitHub reads, but malformed env var names fail immediately. For scheduled runners that must use authenticated GitHub API access, add:

```bash
uv run blackhole-supervisor \
  --repo-path . \
  --require-token-env
```

The preflight records valid env var names and boolean presence; token values are not written to diagnostics or artifacts.
Malformed `--token-env` input is rejected without echoing the raw input into startup diagnostics.

Kernel routes are checked before execution. Codex keeps its explicit model/profile checks; Grok and Kimi require their local executable plus an explicit model when strict routing is enabled. Both support cached login, while environment-key presence is recorded only as metadata. Preflight artifacts never record token values.

For a half-hour local experiment:

```bash
uv run blackhole-supervisor \
  --repo-path . \
  --interval-seconds 1800
```

For a dry pass that writes digest artifacts without mutation:

```bash
uv run blackhole-supervisor \
  --evolution-mode digest \
  --max-passes 1 \
  --no-commit-successful-changes
```

For a local pass that promotes but does not push:

```bash
uv run blackhole-supervisor \
  --max-passes 1 \
  --no-push-promotions
```

For a watchdog-managed loop that exits after each successful promotion:

```bash
uv run blackhole-supervisor \
  --repo-path . \
  --evolution-mode codex \
  --model gpt-5.5 \
  --bypass-approvals-and-sandbox \
  --exit-after-promotion
```

To promote a candidate that deliberately edits a judge file:

```bash
uv run blackhole-supervisor \
  --repo-path . \
  --evolution-mode codex \
  --allow-protected-path-promotion \
  --max-passes 1
```

## Governance Gates

Evolution cannot rewrite its own referee. Four mechanical gates sit on the
write path; JSON manifests can add constraints, but they cannot remove the
in-code floor without also editing a protected module.

### Protected paths

`governance/protected-paths.json` is unioned with an in-code floor that the
running supervisor loads from the *target* checkout, never from the candidate.
A candidate or Unbound lineage that touches any of these paths is refused
automatic promotion and remote publication:

- `supervisor.py`, `persona.py`, `runtime_conformance.py`, `capability_watchdog.py`, `evolution_route.py`
- the four gate modules themselves
- `governance/`, `pyproject.toml`
- the gate test files

An operator acknowledges a deliberate judge edit with
`--allow-protected-path-promotion` on the supervisor, or
`--allow-protected-path-publish` on `blackhole-unbound loop`.

### Pattern register

`.blackhole-agent/pattern-register.json` is a class-level failure ledger
(class, recurrence, root cause, structural fix). After a class recurs `N`
times (default 3), the next Unbound mission and the next self-evolution plan
must target that class. Completing a mission whose goal names the class
clears the force until the class recurs again. A blocked promotion with no
touched paths is recorded as `promotion_refused`, not as a governance
interception.

### Experience fuel

Failed supervisor passes, rejected milestones, and kernel errors are harvested
from artifacts and prepended to genesis prompts and digest proposals. Daily
operation becomes the backlog. A forced pattern-register class outranks
harvested candidates.

### Size ratchet

`governance/size-ratchet.json` is shrink-only. Measured lines under
`src/blackhole_agent` and `tests` may fall or hold; they may not grow.
Grandfathered files have a per-file ceiling. Raising either ceiling is itself
a protected-path change.

```bash
uv run python -m blackhole_agent.size_ratchet
```

## Persona Layer

The self-evolution task is not just a loose prompt. It includes a versioned persona layer from `blackhole_agent.persona`.

That layer defines:

- identity: ecosystem learner, not hidden publisher
- mission: watch GitHub momentum and learn safely
- selection policy: choose locally validated improvements whose scope is justified by evidence and tests
- self-modification protocol: one coherent change set per run, possibly spanning files or behavior paths
- rollback contract: preserve a universal recovery point before mutation
- restart contract: restart only through an external scheduler or supervisor
- autonomy contract: self-apply local changes when rollback-backed and validated

See `docs/persona-layer.md`.

## Self-Model Layer

`docs/self-model.md` is intentionally under-specified. It is not a constitution, taxonomy, or permission source. Each Codex self-evolution task receives the current file as context and may keep, rewrite, contradict, simplify, or leave it blank.

The point is to let the agent form its own provisional self-description over repeated runs instead of filling a human-supplied checklist. Runtime policy, available tools, tests, and rollback rules still live outside the self-model.

## Proposal Modes

By default proposal generation uses the enhanced hybrid route:

```text
signals / digest / memory / self-model
  -> read-only LLM interpretation
  -> candidate growth routes
  -> deterministic evidence and risk review
  -> final proposals
  -> Codex self-evolution task
```

For a conservative deterministic run, pass `--proposal-mode heuristic`:

```text
signals -> heuristic proposals -> Codex self-evolution task
```

The LLM cannot add evidence URLs, remove risk flags, grant permissions, or decide final validation gates. Invalid or unsafe output falls back to heuristic proposals and writes `latest-llm-proposal-review.json`.

When a model provider reports a billing refusal such as HTTP 402, growth remembers it
in the output directory across scheduler wakes and checkouts. The cooldown applies to
the selected kernel, model and Codex profile. GitHub polling, heuristic proposals and
plan generation continue. During cooldown, a mutation request exits with code 75
before branch creation and prints the retry time. A mutation that already started and encountered the
refusal keeps its original failure and rollback evidence. When Codex gives a reset
time such as `try again at 5:12 AM`, growth and Unbound each save that deadline
in UTC using the CLI host's local clock. Unbound can serve work through a peer
until then. A billing refusal without a recognized reset time starts with a
six-hour cooldown and backs off to 24 hours on repeated refusals. At expiry one
caller can try the route. Overlapping growth mutation requests receive code 75.

When billing defers a mutation planned from a clean checkout, the command prints
a deferred plan ID. Keep the growth output directory. A later poll can advance
the cursor and replace the latest plan while the deferred task remains available.
Use the printed ID, the same output directory and the original kernel, model,
profile and permission settings to resume. For example, a Grok run can resume in a replacement
checkout at the saved commit with this command.

```powershell
uv run blackhole --evolution-mode codex --kernel grok --model $model --resume-deferred-plan $id --output-dir $reports --repo-path $checkout
```

Resume uses the saved task and evidence. It skips GitHub polling and proposal generation. The record under
`.provider-billing/plans/<id>.json` identifies the required commit and working
directory within the repository. An open cooldown or a competing resume returns
75. A completed retry prints the original run receipt. If the process stops
during dispatch, the record identifies the checkout, branch and expected run
receipt so the operator can inspect the work before deciding how to proceed.

After a growth kernel times out or exits nonzero, its timestamped run JSON identifies
the saved edits. For disposable checkouts, place `--output-dir` outside the candidate
so the files survive cleanup. The supervisor uses a separate growth output directory.
See [Rollback First](#rollback-first) for the recovery commands.

## Memory Layer

`blackhole-agent` keeps a small file-backed memory next to `state.json`.

The memory layer records:

- repositories that repeatedly produce useful signals
- topics that lead to good proposals
- lessons proposed from previous digests
- lightweight outcome counters such as `validated` and `failed`

When GitHub supplies a repository ID, trend digests and learned rankings follow
the project through renames and ownership transfers. The digest shows the old
name and the star change since the project's last observation. A new repository
that claims the old name starts its own history. Older, name-only observations
can acquire an ID when GitHub next reports the same name.

Deleting `memory.json` clears learned activity and lessons while preserving the event cursor.

To restore learned rankings before the next poll, run the offline rebuild against
the directory that holds the published digests.

```sh
uv run blackhole --rebuild-memory --output-dir .blackhole-agent/github-growth
```

The rebuild shares the report directory's writer lock and accepts any participating
`--state` path. It writes the recovered memory to `--memory`, which defaults to
`<output-dir>/memory.json`. New digests record which publication they learned
from. This preserves lesson order through clock changes and identifies the start
of fresh memory after a reset. Keep the timestamped JSON digests and `latest.json`
together. Digests written before publication links are replayed by their recorded
UTC times. Recovering those older counters requires retaining the full history.
For supervised runs, use the same promotion history directory on rebuild and on
the next poll to restore the health outcomes used to break ranking ties.

During supervised intake, the agent rebuilds `promotion_outcomes` from archived
supervisor passes and plans. Each pass contributes one result when its candidate branch
and checkout match a plan whose proposals all cite the same GitHub repository.
Passing health checks before and after local promotion earns a success. A failed
candidate or post-merge health check earns a failure. These results break ties
in heuristic proposals and in the evidence selected for model interpretation.
The standard `<supervisor>/growth` layout is discovered automatically. With a
custom growth output directory, pass `--promotion-history <supervisor-dir>`.

By default the memory file lives at:

```text
.blackhole-agent/github-growth/memory.json
```

Use `--memory <path>` to point the agent at a different durable memory file.

## Local Memory Tool

The `local_memory` tool stores non-secret notes in a namespace-scoped JSON file
under a caller-provided directory. Use `read`, `write`, and `delete` for individual
notes. Use `list` for a consistent snapshot while other processes are writing.
Its `revision` covers the whole namespace, including when the list is filtered by tag.

Pass that revision to `apply` to change related notes together. Each key maps to
a replacement note or to `null` for deletion.

```json
{"action":"apply","expected_revision":7,"changes":{"pending":null,"owner":{"value":"north","tags":["handoff"]}}}
```

Success returns `{"status":"applied","revision":8}`. On `conflict`, list again
before revising the edit. An invalid note rejects the whole batch. Writes screen
notes for credentials, private keys, email addresses, SSNs, and token assignments.
Existing namespace files start at revision zero. Upgrade concurrent writers together.
The tool uses a permanent guard file and a temporary undo record in the same directory.
After a writer exits mid-update, the next tool read can restore the last committed JSON.

## Rollback First

Before a growth kernel switches branches, the controller records the starting branch, commit,
status and recovery command in `latest-rollback-point.json` and `latest-rollback-point.md`.
For a clean start, the receipt contains an in-place Git reset and clean. Running those commands
discards tracked and untracked work created since that checkpoint.

With `--allow-dirty`, a dirty checkout gets a self-contained Python archive of its index,
staged objects and Git-visible pending files. Run the command in the receipt to recover them
in a new detached worktree at `recovery_workspace`. The staged and working versions of a
partially staged file are recovered independently. An existing destination is refused. To
recover again, change the final argument to another unused directory.

The archive and a second copy of the receipt live in `blackhole-growth-rollback` under
Git's common directory (`git rev-parse --path-format=absolute --git-common-dir`).
Recovery requires the common repository, Git and Python and works after the original linked
worktree and its growth output have been removed. Ignored untracked files stay local.
Pending protected filenames, links and nested repositories stop dispatch before the branch
switch. Older receipts containing only a dirty status and reset commands have no saved file contents.

If a growth kernel fails after starting clean, open `edit_recovery` in its run receipt.
Filenames are relative to the receipt. Recovery captures Git-visible edits made at
`base_head` and excludes ignored untracked files, reserved credential names and run artifacts.

When `conflict_archive` is present, copy that file to a machine with Python, Git and a clone
containing `base_head`. Run the archive to create a new detached worktree. For example,
in PowerShell with the archive path in `$archive` and the clone path in `$repo`, run

```powershell
python -I $archive ./recovered-work $repo
```

The new worktree contains the partial resolution, the other working and staged edits,
and the available ancestor, local and incoming versions. Use `git ls-files -u` there to
inspect the conflict, then resolve and stage it. The destination must be a new directory.

For ordinary edits, use a fresh checkout at `base_head`. Apply `patch` with `git apply <file>`
and `staged_patch` with `git apply --cached <file>` to recover the working and staged versions.
Run each command whose field is present, even if both fields name the same file.
A `partial` receipt lists the available files and explains the gap.

## Autonomy Model

This repo is designed for local autonomous evolution first. The agent should be able to change its own checkout, validate the change, and leave rollback artifacts as the control surface.

The default posture:

- observe, then mutate locally
- store evidence links and summaries, not raw noise
- create rollback before mutation
- self-apply locally validated improvements after validation, sized by evidence and test coverage
- record material filesystem and external actions as artifacts
- let runtime configuration define available capabilities

Standalone `codex` mode applies changes on a prepared evolution branch inside the selected checkout. Under `blackhole-supervisor`, that checkout is an isolated candidate worktree, and only a health-gated fast-forward promotion can reach `main`. Protected paths, the pattern register, experience fuel, and the size ratchet sit on that path so evolution cannot rewrite its judges, ignore a recurring class, invent work while failures wait, or grow the measured tree without an operator.

## Output Artifacts

One run can write:

| Artifact | Meaning |
| --- | --- |
| `latest.json` | latest structured GitHub growth digest |
| `latest.md` | human-readable digest |
| `state.json` | cursor, seen events, trend star snapshots |
| `memory.json` | repo/topic/lesson memory used to bias future proposals |
| `latest-self-evolution-plan.json` | structured self-evolution plan |
| `latest-self-evolution-plan.md` | Codex task with persona layer |
| `latest-self-model-before.json` | self-model snapshot injected into the current Codex task |
| `latest-self-model-after.json` | self-model snapshot after a successful Codex run |
| `latest-self-model.json` | latest post-run self-model snapshot |
| `latest-proposal-evidence-package.json` | frozen evidence package for LLM proposal interpretation |
| `latest-llm-proposal-review.json` | deterministic review of LLM proposal candidates |
| `latest-growth-interpretation.json` | accepted or rejected run interpretation from the proposal layer |
| `latest-self-model-reading.json` | how the proposal layer read the current self-model |
| `latest-rollback-point.json` | machine-readable recovery anchor |
| `latest-rollback-point.md` | human-readable rollback instructions |
| `latest-codex-run.json` | Codex kernel run metadata |
| `latest-grok-run.json` | Grok kernel run metadata |
| `latest-self-evolution-manifest.json` | replay metadata for a Codex self-evolution run, including source digest, branch, target HEAD, evidence URLs, validation gates, task path, timing, proposal controls, and `replayable_validation_report` with pre-adoption risk review, startup/import health checks, runtime capability-change fields, completion requirements, completion status, and a pending adoption decision |
| `latest-supervisor-pass.json` | latest native wake pass record, including start and finish branch/HEAD |
| `latest-supervisor-heartbeat.json` | latest supervisor heartbeat with pass metadata and derived `runner_liveness` for asleep, active child sessions, disconnected, failed, or unavailable runner states |
| `latest-restart-request.json` | restart handoff written after a successful promotion |
| `latest-activation.json` | latest health-verified activation and its previous rollback head |
| `latest-startup-health.json` | startup health record and rollback status |
| `supervisor.log` | append-only native wake loop log |
| `.blackhole-agent/pattern-register.json` | class-level failure ledger and forced-mission state |
| `governance/protected-paths.json` | checked-in protected-path list, unioned with the in-code floor |
| `governance/size-ratchet.json` | shrink-only measured-line baseline and grandfather list |

## Development

To run a tool from an earlier release, export its source and assets into an empty directory.

```bash
uv run python -m blackhole_agent.capability_portability --repo . --revision v1.0 --export ../release-source
```

The JSON receipt identifies the resolved commit and file count. The export contains the
committed bytes under `src`, `tests`, `capabilities`, `schemas` and `pyproject.toml`,
including inputs marked `export-ignore` or `export-subst`. Use `--run` with the same
revision to run the goal-stack portability check. Its sealed report records that commit.

Add `--recurse-submodules` to `--export` or `--run` to include source from
pinned Git submodules. Before going offline, populate their local stores with
`git submodule update --init --recursive` at the releases you need. The exporter
can read those stores after deinitialization and from a linked worktree. It
uses each parent commit's `.gitmodules` and records the resolved mount paths
and commits in the receipt's `submodules` map. If a pinned dependency is
unavailable, the export stops before publishing the directory. Older submodules
with embedded Git directories can be prepared with `git submodule absorbgitdirs`.
[Git submodule storage](https://git-scm.com/docs/gitsubmodules)

Add `--materialize-lfs` to `--export` or `--run` when the release needs binary
assets. This also applies inside exported submodules. The exporter reads each
selected commit's `filter=lfs` attributes and
copies the objects from local LFS storage, including a configured `lfs.storage`.
It checks the byte length and SHA-256 before publishing the directory. The
export receipt counts materialized files in `lfs_files`. A missing object, damaged
object or pointer requiring an extension stops the export. [Git LFS pointer format](https://github.com/git-lfs/git-lfs/blob/main/docs/spec.md)

Run tests:

```bash
uv run pytest
```

To keep independent tests running when a serial pytest worker hangs, set deadlines for collection and test execution in seconds.

```bash
uv run python -m blackhole_agent.suite_shards --repo . --shards 8 --shard-timeout 900 --collection-timeout 30 --case-timeout 60
```

If a worker exits during file or class collection, `collection_interruptions` names the
module and its exit code, including zero. A collection deadline records `timed_out` for
that module. The next worker omits it and can re-import surviving modules. During test
execution, `crashed_cases` and `timed_out_cases` identify the case and phase.
Assertion failures appear in `failed_cases`.

Each restart cleans up the worker's child processes, honors `--maxfail` and the original
shard deadline, and runs only unentered cases. Session fixtures run again. An interrupted
shard exits nonzero and runs again on the next invocation. At the shard deadline,
`active_at_shard_timeout` identifies the active case or module when available. Scheduled
callers can set `BLACKHOLE_PYTEST_COLLECTION_TIMEOUT` and `BLACKHOLE_PYTEST_CASE_TIMEOUT`.

The shard runner asks the selected pytest interpreter to discover files from the
project root. It honors configured test roots, filename patterns and collection
exclusions. Workers import the assigned files under the project's pytest
configuration. A discovery error makes the command exit nonzero. [Pytest discovery settings](https://docs.pytest.org/en/stable/example/pythoncollection.html)

On resume, each shard checks the project-relative paths of the test files it read,
including imports from other shards. Two packages can have a test module with the
same name. A worker that starts a subprocess checks every discovered test file on
its next run. The first run after upgrading refreshes older top-level-only passes.

Overlapping suite runs on the same checkout and ledger can work on different
shards. Each caller receives the results in its planned order. The ledger keeps
the final 400 characters of pytest output for unsuccessful shards. A shard result
published during the run has `shared: true` when both callers used the same
ordered group, inputs and deadlines. A later run retries failures, and
`--no-resume` executes every shard. If a caller exits before publishing its
result, a surviving caller can take over and execute that shard again.

### Running a locked validation build offline

Before disconnecting from the package index, capture the dependencies used by a full dev build. Run these commands with a Python interpreter that has Blackhole installed.

```bash
python -m blackhole_agent.validation_env . --export-bundle ../validation-deps
```

Copy the bundle directory to a machine with compatible Python, uv and platform. Preserve its file permissions and internal links. The receiving checkout supplies its source, matching `pyproject.toml` and `uv.lock`, and any project-local dependencies. Run a health check there with its original arguments.

```bash
python -m blackhole_agent.validation_env . --from-bundle ../validation-deps --run pytest -q
```

The command returns pytest's exit code. Omitting `--run` prepares the checkout's `.venv`. Set `BLACKHOLE_VALIDATION_BUNDLE` to the bundle's absolute path to use it for Unbound validation replay. The receiver verifies a private copy before invoking uv offline. The bundle includes registry packages used in isolated builds, including dependencies requested by the build backend. A new checkout builds its own editable packages. [uv dependency caching](https://docs.astral.sh/uv/concepts/cache/)

### Replaying a rejected promotion

To investigate a rejected promotion after its worktree has been removed, replay its failed health check.

```bash
uv run --extra dev python -m blackhole_agent.suite_shards --repo . --replay-promotion path/to/supervisor-pass.json
```

For a post-merge health failure, replay uses the successful pre-merge command list to recover
the checks the supervisor never reached. It runs the sequence in order in two private checkouts,
one at the original target and one at the fast-forward candidate. Each command has its recorded
post-merge result and both replay results, including exit codes and output. Each checkout stops
at its first failure. Replay exits zero when it obtains a target verdict and every candidate check
passes. It reports an error for inconsistent receipts and unsupported commands. Tests that launch
other executables can produce different results depending on the replay host's `PATH`.

For a pre-merge pytest failure, the command reads failed test cases and module collection errors from the summary.
Both Git objects must still be available. Replay checks them out into temporary local clones.
A revision with `uv.lock` uses a private environment synced from that lock with its default
dependency groups and all extras. Setup errors are reported without falling back to installed tools.
Older revisions without a lock use the installed tools. A module-only receipt
uses pytest collection without running test bodies. A mixed receipt also runs the named failed cases.
Each result includes both observations. A passing target and failing candidate yields `introduced`.
Two failures with the same source location and diagnostic yield `inherited`. A difference in either
yields `changed_failure`. A candidate that now passes yields `not_reproduced` when the target
also ran. Collection observations set `phase` to `collection` and compare diagnostics after
normalizing temporary checkout paths. Missing modules or tests, skips, setup errors and timeouts
yield `inconclusive`. The command exits zero when it can classify every entry. `--shard-timeout`
limits each run.

To find which files caused a recorded pytest call failure, append
`--isolate-changes 'tests/test_invoice.py::test_total'` to the replay command.
Replay runs that test on the recorded target and candidate, then tries subsets
of the candidate's file changes in private Git checkouts. On success, `paths`
gives one set that reproduces the same failure. Each entry in `controls`
shows the test passing with one of those paths omitted. A missing test, a
skipped control, or an exhausted `--shard-timeout` budget can leave the cause
unverified. The command then exits nonzero.

The same command accepts a rejected Unbound `turn.json` with a recorded baseline and candidate
tree. For a failed `python -m pytest [-q] FILE...` replay, it runs the original file selection in
order at both snapshots. When the receipt has no usable test summary, replay discovers the
candidate's failing pytest phases and compares those same cases on the baseline. If the candidate
replay yields no named failures, the command reports that and exits nonzero. New receipts
keep both snapshots reachable across Git garbage collection using local
`refs/blackhole-agent/rejected/` refs. The receipt lists the retained refs or records a retention
error. Older receipts can be replayed while their Git objects are still available.

Use `--isolate-pytest-order NODEID` when a test passes on its own. If the
original pytest command also passes alone, replay tries the preceding successful
pytest and Ruff commands in separate processes sharing one temporary checkout
and durable state directory per trial. A `cross_command` result lists the commands
in execution order. The `trials` show the archived phase and message recurring
and the test passing when each prerequisite is omitted. Positions start at one
among the submitted validation commands. An unsupported predecessor or a
different failure leaves the attribution inconclusive.

To investigate a rejected Unbound turn on another machine, export a Git bundle while the
author's repository still has the recorded objects. Copy the bundle to a clone containing
the baseline commit and run the same replay command there.

```bash
uv run --extra dev python -m blackhole_agent.suite_shards --replay-promotion path/to/turn.json --export-replay-bundle invoice.bundle
uv run --extra dev python -m blackhole_agent.suite_shards --replay-promotion invoice.bundle
```

The bundle carries the validation receipts, changes needed to reconstruct the rejected
tree, and any separately retained acceptance probe. Replay uses a temporary object store.
For repair verification, supply the repair commit in the receiving clone with the same
`--verify-pytest-repair` or `--verify-behavior-repair` option used for a JSON receipt.

If a validation batch ended before a check started, recover its result with

```bash
uv run --extra dev python -m blackhole_agent.suite_shards --replay-promotion path/to/turn.json --run-deferred
```

Each check marked `not_run` gets its own entry in `checks`, in receipt order. Recovery runs
standalone pytest file or node selections (including `-k` and `-m`) and Ruff checks with
literal project paths and rule selectors. Each supported check starts in a fresh checkout of
the recorded candidate tree. The report includes its exit code and output tails. Unsupported
commands appear with a null exit code. Recovery exits zero when at least one check was deferred
and every deferred check passes. The archived gate decision remains the record of the original run.

Add `--verify-pytest-repair FULL_COMMIT_ID` to check a proposed repair against every failed
standalone pytest command in a rejected turn. The `checks` array follows receipt order. Each
command runs in its own checkouts with its original selection, even when two commands name
the same test. Exit zero requires every recorded failure or stalled phase to reproduce on the
rejected tree, the selected test files to match, and every shard and affected case to pass on
the repair commit. An unsupported selection or missing failure evidence leaves the batch unverified.

To verify a repair after the acceptance probe itself failed, run

```bash
uv run --extra dev python -m blackhole_agent.suite_shards --replay-promotion path/to/turn.json --verify-behavior-repair FULL_COMMIT_ID
```

The command reruns the original probe on the baseline, the rejected tree and the proposed commit.
It exits zero when the baseline is unmet, the rejected tree repeats its recorded observation or
crash, and the repair meets the contract. A crash must match the original exit code and final
diagnostic line. The repair uses the rejected tree's declared test helpers and fixtures.
New receipts pin the exact probe bytes in Git alongside the two snapshots, including probes that
were ignored by Git. For older receipts with snapshot IDs and input lists, verification can recover
the probe from the rejected tree if its bytes match the recorded SHA-256.

For a failed `ruff check .` or `uv run ruff check .`, replay runs Ruff with each
revision's lint configuration. `lint.findings` reports new diagnostics as `introduced`, a
matching diagnostic on an unchanged source span as `inherited` even if line numbers shifted,
and disappearing diagnostics as `resolved`. Each finding includes the original Ruff diagnostic
on the applicable side. Both commands run with fixes disabled. The report exits nonzero if
Ruff cannot complete either check.

To recover a candidate rejected by Ruff, give the replay command an unused patch filename.

```bash
uv run --extra dev python -m blackhole_agent.suite_shards --replay-promotion supervisor-pass.json --write-ruff-patch repair.patch
```

Replay reproduces the lint failure at the recorded commit and runs Ruff's safe fixes in a private checkout.
Add `--unsafe-fixes` to include suggestions such as removing an unused local or rules the project explicitly
marks safe with `extend-safe-fixes`. Replay applies the resulting Git patch to a second checkout and runs
the recorded pytest and Ruff checks in order. It writes the patch
only when every check passes. To review it, check out the reported `candidate_commit` in a separate worktree
and run `git apply --index /path/to/repair.patch`.

The June 23 repair for `b3383a48` removes one unused assignment and passed all 399 archived tests.
[Review the patch](artifacts/ruff-repairs/20260623T055651Z.patch).

For a scheduled acceptance failure, the daily report records the first failing release under
`regressions[].history.first_bad`. When that release is a merge, `merge_origin.commits` lists
the commits where the check began failing along its merged histories. If every parent passes,
the list contains the merge itself. An untestable parent leaves the list empty and its commit ID
in `merge_origin.unresolved`. A `budget_exhausted` origin can resume on the next clean sweep.
To run the same investigation for one check, call
`blackhole_agent.regression_history.bisect_regression(repo, probe, last_green, failing_release)`
with a repository path, a probe under `tests/acceptance`, and the two Git revisions.

Run lint:

```bash
uv run ruff check .
```

Check the size ratchet:

```bash
uv run python -m blackhole_agent.size_ratchet
```

## Roadmap

- stronger trend scoring beyond stars and recency
- richer signal clustering across repositories and memory lessons
- automatic local validation plans per proposal type
- autonomous application records for PR creation and Linear updates
- external watchdog recipe for restart-on-promotion

## North Star

The agent should feel like a black hole for useful public engineering momentum:

it absorbs signal, compresses it, and emits validated local improvements sized by evidence rather than smallness.

Less permission-slip paperwork. More gravity. More evolution. Still rollback-backed when the singularity bites back.
