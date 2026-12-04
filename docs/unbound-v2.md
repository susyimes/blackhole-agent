# Unbound v2

`blackhole-unbound` is the single-agent, long-horizon evolution runtime. It is a
separate path from `github_growth`; trend digests, capability-theme pass counts,
skill-route pipelines, and the legacy self-model are not injected into Unbound
turns.

The one exception is the soul layer: the one-pager section of the repo-root
`soul.md` (plus a pointer to the full text) is injected near the top of every
regular turn prompt when the file exists in the mission workspace or the
controller checkout. It is desire, not procedure: it grants no permissions and
cannot override the milestone, selection, or promotion gates below.

## Runtime Contract

One mission owns:

- one persistent goal and outcome-level `done_when`
- one branch and long-lived sibling Git worktree
- one Codex, Grok, Kimi, or Cursor Agent session resumed between turns
- one durable `state.json` and append-only `events.jsonl`
- zero child agents, delegated workers, or parallel task schedulers

The goal may be supplied by the operator. If it is omitted, the first turn is a
genesis turn: the agent inspects the repository, selects a high-impact mission,
and writes both the goal and its completion contract into durable state.
Harvested operational failures (failed supervisor passes, rejected milestones,
kernel errors) are injected as candidate missions. When a pattern-register
class has recurred `N` times, genesis is skipped and the next mission is
forced onto that class.

State lives under:

```text
.blackhole-agent/unbound/
  latest-mission.json
  missions/<mission-id>/
    state.json
    events.jsonl
    turns/<number>/
      prompt.md
      final-message.md
      turn.json
      kernel/
```

The working repository lives in a sibling directory rather than inside the
state tree. This lets incomplete work survive process restarts without leaving
the controller checkout dirty.

When a provider rejects a task because it needs authentication, missions use
the next available kernel during its cooldown. Once the cooldown expires, a
single dispatcher can send that provider a task. Other missions continue on
their fallback route. A valid decision restores normal routing, and a repeated
refusal renews the cooldown. If the dispatcher exits mid-trial, the OS releases
its per-provider lock so the next mission can try.

## Turn Contract

`tick` and `run` return exit code `75` when another process owns the
mission turn. The owner keeps an OS lock on `turn.lock.guard` through checkpoint publication.
A competing call leaves the checkpoint and journal intact. Other missions
can run, and the continuous loop retries the busy mission at its next wake.
If the worker exits during milestone validation, the next tick reuses the provider's
decision for the same mission, branch, parent commit, and candidate tree. It reruns
acceptance and every validation command before committing. Changed work requires a
fresh provider decision. An interruption after approval resumes publication from the
journal checkpoint.

For older numeric PID markers, the controller checks whether the process
exited or started after the marker was written before reclaiming the turn.
A blank legacy PID file or an inaccessible process keeps the turn busy.

Every turn receives only the durable mission, current Git state, recent compact
turn summaries, and pointers to local state. Repository details are inspected
on demand. The legacy generated pipeline is never copied into the prompt.

The single agent returns one JSON decision:

- `continue`: retain unfinished work and run another turn without a controller commit
- `milestone`: record a demonstrated, reusable capability increment
- `complete`: record the final milestone and close the mission because `done_when` is met
- `blocked`: preserve all work and stop until the mission is explicitly resumed

An accepted milestone requires all of:

- at least one repository change since the previous milestone
- at least one changed behavior path outside docs, tests, artifacts, and controller state
- a non-empty description of the capability delta
- concrete outcome evidence
- an exact validation command with exit code `0`
- controller replay: each validation command reported with exit code `0` is
  re-executed by the controller inside the mission workspace before acceptance;
  a claim that does not reproduce (non-zero exit, error, or timeout) rejects
  the milestone. Replay is bounded (5 commands, 300 seconds each), so agents
  should report fast targeted commands rather than full suites
- `done_when_met=true` when the requested status is `complete`

If any condition is missing, the requested milestone is downgraded to
`continue`. The work remains in the mission worktree; no artificial checkpoint
commit is created.

## Authority

Unbound runs the selected CLI kernel in its full-access mode. The agent may:

- rewrite or delete existing code and generated architecture
- add or replace dependencies
- use network research and installed tools
- run local services and end-to-end experiments
- change Git history on its mission branch or use configured remotes
- modify its own prompt, planner, evaluator, and Unbound implementation

This authority is not converted into mandatory activity. A turn may continue
without committing, and a mission may use one turn or many. Passing tests and
adding documentation are supporting evidence, not capability growth by
themselves.

Grok is configured with memory enabled, web search enabled, full workspace
access, and `--no-subagents`. Codex runs with a durable JSON session and full
access. Kimi runs through native non-interactive `--prompt` mode, whose
permission behavior is already fully automatic; Kimi 0.29 rejects a redundant
`--auto` flag in that mode. The controller captures the native session ID and
passes it through `--session` on later turns. All three session types are
resumed between turns.

## Capability Compounder

Accepted milestones can become durable, invocable capabilities stored in
`capabilities/ledger.json`. The ledger is independent of the legacy
`skill_route_discovery` pipeline. Operators and the Unbound agent can:

```bash
uv run blackhole-unbound capability seed
uv run blackhole-unbound capability list
uv run blackhole-unbound capability prove repo.import-health
uv run blackhole-unbound capability compose repo.import-health,unbound.milestone-gate,capability.ledger-inventory
uv run blackhole-unbound capability demo
uv run blackhole-unbound capability scout
uv run blackhole-unbound capability absorb domain.local-memory
uv run blackhole-unbound capability promote repo.import-health,capability.ledger-inventory,unbound.milestone-gate
uv run blackhole-unbound capability grow
```

Each capability has an `entry` (command or `module:function`), a
`proof_command`, optional dependencies, and behavior-path provenance. Turn
prompts inject a compact ledger summary so later turns can compound rather than
re-derive the same ability. Milestone acceptance best-effort registers a
capability when a successful validation command is present.

### Growth loop (scout → absorb/promote → prove)

The compounder can grow beyond bootstrap seeds without skill-route discovery:

- `capability scout` ranks ready multi-capability recipes, absorbable domain
  package surfaces (memory, tool routing, harness activation), and unproved ids.
- `capability absorb` registers a catalogued domain module surface as a durable
  invocable capability (filesystem-present, not skill-route derived).
- `capability promote` materializes a member set as one durable python capability
  whose entry re-composes its dependencies (`BLACKHOLE_CAPABILITY_ID`).
- `capability grow` runs the closed loop once: scout a ready composition or
  domain surface, absorb/promote it, prove and run the new capability, and
  persist the larger ledger.

When meta health compositions are exhausted, growth continues by absorbing
domain surfaces and promoting multi-domain compositions (e.g.
`capability.composed-domain-core`, then operational surfaces such as
`domain.issue-triage`, `domain.ci-security`, `domain.proposal-eval` and
`capability.composed-domain-ops`).

After catalogued recipes and domain absorbs are promoted, scout synthesizes
**dynamic multi-domain compositions** from absorbed domain leaves so growth
does not plateau on re-prove-only. Multiple deterministic frontiers are ranked;
promoting one dynamic unit does not exhaust the scout. Synthesized capabilities
are tagged `dynamic` in addition to `composed`/`promoted`.

When leaf and dynamic frontiers still leave room, scout promotes **hierarchical
stacks**: compositions of already-promoted compositions (catalog pillars such as
`capability.composed-stack-platform`, plus synthesized pillar pairs). These are
tagged `hierarchical` and keep `capability grow` expanding past the domain-ops
re-prove plateau without skill-route machinery.

When first-order hierarchical stacks still leave room, scout promotes
**meta-hierarchical** stack-of-stacks (tagged `meta`), then **third-order
superstacks** pairing meta units (`capability.composed-super-*`, tagged
`superstack`) so growth does not die on re-prove after meta recipes exhaust.

Operators can also:

```bash
uv run blackhole-unbound capability grow --budget 8
uv run blackhole-unbound capability integrity
uv run blackhole-unbound capability integrity --limit 16
```

- `capability grow --budget N` runs adaptive multi-step growth until the budget
  is exhausted or no ready frontier remains (domain absorb, dynamic, hierarchical,
  meta, superstack). Scout ranks **novel primitive coverage** ahead of combinatorial
  superstacks that re-package the same leaves.
- `capability integrity` batch-proves the ledger DAG in topological order and
  reports an integrity score (`capability.ledger-integrity`).
- `capability novelty` ranks ready frontiers by primitive-coverage novelty
  (`capability.frontier-novelty`).
- `capability distill` collapses redundant identical-coverage stacks (soft-tag or
  `--remove`; `capability.distill-ledger`).
- `capability autonomic` runs novelty-aware grow → distill → integrity as one
  invocable cycle (`capability.autonomic-cycle`).
- `capability second-wave` absorbs ready second-wave domain primitives (persona,
  proposal synthesis, kernel preflight, …) to expand coverage when superstacks
  plateau (`capability.second-wave-absorb`).
- `capability plan` / `capability program` compile and run multi-step capability
  programs from free-text goals (`capability.goal-plan`, `capability.program-run`).
- `capability mission-plane` is the closed mission plane: second-wave absorb →
  goal plan → program run → novel-only grow (`capability.mission-plane`).
- `capability contract` machine-checks a structured or free-text `done_when`
  against live ledger metrics, proof status, and optional programs
  (`capability.outcome-contract`). Predicate forms include
  `min_capabilities:N`, `min_primitives:N`, `capability_exists:id`,
  `capability_proved:id`, `program_passes:id1,id2`, `no_skill_route`,
  `mission_plane_ok`, `assurance_plane_ok`, `sovereignty_ok`,
  `certificate_valid`, and more.
- `capability contract-plane` is the evidence plane: mission plane then
  outcome-contract evaluation so completion is ledger/program-backed
  (`capability.contract-plane`). Unbound milestone gating also refuses
  `complete` when `done_when` is machine-checkable and predicates fail.
- `capability ablate` falsifies-then-restores proofs (broken proof fails;
  restore passes; broken deps fail dependents) without mutating the live
  ledger (`capability.ablation-proof`).
- `capability transfer` exports a dependency-closed portable package, imports
  it into an empty ledger, and re-proves members (`capability.transfer-plane`).
- `capability adversarial` checks positive done_when must pass and known-false
  contracts must fail (`capability.adversarial-contract`).
- `capability assurance` runs ablation → transfer → adversarial as one
  falsifiable evidence plane past zero-novelty superstack plateaus
  (`capability.assurance-plane`).
- `capability sovereignty` is the self-certifying plane: contract/mission →
  assurance → portable re-verifiable lineage certificate
  (`capability.sovereignty-plane`). Certificates land under
  `artifacts/sovereignty-certificates/` and can be re-checked with
  `--verify-only`. Outcome predicates `assurance_plane_ok`, `sovereignty_ok`,
  and `certificate_valid` gate machine-checkable completion; Unbound refuses
  `complete` when those predicates fail.
- `capability lineage` chains sovereignty certificates into an append-only
  hash log with continuity seals, live drift detection, and adversarial
  tamper falsification (`capability.lineage-plane`). Predicates include
  `lineage_ok`, `chain_valid`, `no_drift`, and `min_lineage_entries:N`.
- `capability reconcile` is the self-healing continuity plane: lineage →
  detect/diagnose drift → re-certify → heal-seal → prove unhealed drift fails
  and healed continuity passes (`capability.reconciliation-plane`). When
  natural drift is absent, a synthetic drift inject proves the heal path.
  Predicates `reconciliation_ok`, `healed_ok`, and `min_heal_entries:N` gate
  machine-checkable completion.
- `capability continuity` is the cold-start resurrection plane: reconciliation
  → export portable continuity bundle (ledger package + lineage + sovereignty
  certificates) → rehydrate into a sterile sandbox with certificate restore →
  re-prove package members → adversarial falsification of tampered/empty
  bundles (`capability.continuity-plane`). Bundles land under
  `artifacts/continuity-bundles/`. Predicates `continuity_ok`, `resurrected_ok`,
  `bundle_valid`, and `min_bundle_certs:N` gate machine-checkable completion.
- `capability benchmark --sweep` closes the measurement gap: every ledger
  capability is invoked through its live registered entry (subprocess-isolated,
  timeout-bounded, never its self-attested proof command) and graded into a
  digest-sealed sweep report under `artifacts/capability-benchmark/`. The
  merged fitness map (core benchmark + sweep, strictest score wins) feeds
  scout ranking, and automatic growth is fitness-gated: measured weakness
  halts new promotions with a live re-invoke of the weakest capability —
  `fitness_recheck_passed` means the sealed map is stale, `repair_needed`
  means repair comes before stacking. Explicit recipe selection bypasses the
  gate so a fix can land.
- `capability repair` closes the repair gap the fitness gate can only point at:
  it diagnoses a stale or failed capability proof (stale proof-command
  interpreter, import error, replay failure — never the self-attested stamp),
  executes a bounded deterministic repair (interpreter regeneration, then a
  full dependency-chain re-proof), and verifies the repair by an actual green
  re-proof. Adversarial falsification runs on scratch ledgers: a synthetic
  stale-interpreter break must heal and an always-failing proof must verdict
  `unrepairable` with the recorded stamp left red — no fake healing
  (`capability.repair-plane`). `--id <capability>` repairs one live ledger
  member in place; digest-sealed reports land under
  `artifacts/capability-repair/`. Predicates `repair_plane_ok`, `repaired_ok`,
  and `min_repair_actions:N` gate machine-checkable completion.
- `capability utility` closes the utility gap liveness measurement cannot see:
  outcome-graded composition tasks thread multiple real ledger capabilities
  into multi-step pipelines (triage→memory, security-gate→activation,
  tool-routing→triage, ledger→proposal-record) whose work products are
  compared against frozen oracles; per-capability causal ablation corrupts one
  step at a time and only counts when the pipeline outcome actually breaks, so
  a declared dependency the outcome does not depend on is measured, not
  assumed. Grades are sealed as digest-verifiable reports under
  `artifacts/capability-utility/` with tamper, ablation-fabrication, and
  misgrade falsification (`capability.utility-plane`).
- `capability acquisition` closes the cooperation gap absorption could not
  cross: absorption required an external tool to *ship* an `absorption.json`
  manifest. Acquisition takes an uncooperative third-party package (directory,
  pypi sdist, or npm tarball), stages it, synthesizes a generic
  state-threading adapter for the package's runtime (`python` or `node`),
  and **derives** the frozen case expectations by executing the real package —
  then hands the synthesized tree to the absorption plane's vendoring, digest
  sealing, and honesty scenario unchanged. Specs whose probes fail (missing
  callable, raising input) are refused before any ledger write. The
  stewardship-staged sdists `tomli-2.4.1` and `markdown-3.10.3` and the
  ESM-only npm tarball `marked-18.0.7` are acquired this way
  (`capability.absorbed-tomli-parser`, `capability.absorbed-python-markdown`,
  `capability.absorbed-marked-renderer`); sealed reports land under
  `artifacts/capability-acquisition/` (`capability.acquisition-plane`).
  Vendored tool trees and absorbed-step records are durable-state paths:
  writes route through the durable overlay, so test sessions no longer skew
  the tracked checkout.

Promoted compositions are tagged `composed`/`promoted` and become ordinary
ledger citizens that later turns can list, prove, run, and compose further.

### Evolution surface redirect

When the ledger is ready (≥2 capabilities), growth prefers the compounder:

- Supervisor wakes with `evolution_mode=compound`, or `codex` with
  `--prefer-capability-compounder` (default), launch
  `blackhole-unbound capability demo` instead of the github_growth skill-route
  mutation path.
- Digest attachment of the `evolution_route` surface short-circuits to a
  compact `capability_compounder_redirect` payload that freezes pin/cascade
  packaging and sets `supervisor_next_action=run_capability_compounder_compose_or_demo`.
  When the ledger is not ready the same surface reports `ledger_not_ready`
  with `grow_capability_ledger_first`; skill-route lanes are never emitted.
- `BLACKHOLE_FORCE_SKILL_ROUTE_PIPELINE=1` or `--prefer-legacy-growth` selects
  the plain github_growth digest/plan surface; it cannot revive the removed
  skill-route lane pipeline.

## Self-Reload

The default `run` loop starts each tick in a fresh Python interpreter with
`PYTHONPATH` pointing at the evolving mission worktree. Changes to
`blackhole_agent.unbound` therefore affect the next turn without requiring the
stable outer scheduling process to import mutated modules in place.

When the controller itself has not yet been committed to the selected base
branch, the first tick falls back to the invoking checkout. As soon as the
mission worktree contains `blackhole_agent.unbound`, later ticks load that
evolving copy.

Use `--keep-controller-loaded` only for debugging when this self-reload behavior
is not wanted.

### Conformance gate for self-modification

Because every tick can run a rewritten controller, self-modification needs a
contract proof. `blackhole_agent.runtime_conformance` is that gate:

- `run_conformance_suite` drives a candidate controller module (the installed
  `blackhole_agent.unbound`, or a rewritten `unbound.py` loaded from a file
  path) through ten hermetic lifecycle scenarios in throwaway git
  repositories with a scripted kernel: genesis adoption, continue durability,
  milestone gating with validation replay, fabricated-claim and paperwork
  rejection, resume continuity, machine-checkable completion, exact status
  paths, the self-reload boundary (a patched worktree copy must govern the
  next tick; a corrupted copy must fail it), and publication lineage against
  a bare remote.
- `run_mutation_gate` proves the suite's honesty: it seeds distinct
  controller contract violations (permissive gate, replay-blind gate, broken
  decision parser, non-durable state, paperwork-blind classification,
  contract-blind completion, reload short-circuit) and passes only when the
  suite catches every one.
- `builtin_runtime_conformance` is the invocable proof for the registered
  `capability.runtime-conformance` ledger entry; it writes a digest-sealed
  report under `artifacts/runtime-conformance/`.

A rewritten controller that fails any scenario, or a suite that fails to
catch any mutation, must not govern a real mission.

## Continuous Self-Evolution

The outer continuous loop starts a new autonomous-genesis mission after the
previous mission completes or blocks. Mission-internal turns remain
back-to-back; the outer interval applies between missions and retry attempts.
The default interval is 1800 seconds (30 minutes):

```bash
uv run blackhole-unbound loop \
  --repo-path . \
  --kernel grok \
  --interval-seconds 1800
```

Replace `--kernel grok` with `--kernel kimi` to use Kimi Code CLI while keeping
the same serial mission, publication, and 30-minute cadence contracts.

The first mission starts immediately unless `--wait-first` is supplied. After a
mission records accepted milestones, the next mission is based on its latest
proven milestone commit rather than resetting to `main`. An active latest
mission is resumed after a controller restart. This produces one serial
single-agent lineage; it does not introduce child agents or parallel work.

After a mission reaches `complete`, the CLI publishes to `origin/main` by default.
If a collaborator has pushed independent edits, the publisher reads the commit
from the receiving repository, even when the configured fetch mirror is behind.
A clean merge retains the collaborator and mission commits as its two parents.
The publisher pins the source commit and checks that it fast-forwards each
receiving branch. Each Git push carries an explicit lease for the reviewed
branch tip or its observed absence. A verified delivery succeeds even if the
reply was lost. A transport failure keeps `pending_publish_ref` for the next
interval. An observed competing branch change clears that pending publication.
With multiple push URLs, the publisher checks that Git can select each URL
individually before the first push. The saved review holds the exact release
commit under a local Git ref, so garbage collection can run between attempts.
A replacement clone with the same review can recover that commit from a
receiver that already has it, even if its branch has advanced. The publisher
releases its local ref after verifying that every destination contains the
reviewed commit. If the commit is unavailable from both the publisher and the
receivers, publication stops and reports the missing commit ID.

Before creating a mission branch, the storage budget resolves the target commit
and prices the files Git will check out, including line-ending, encoding, and
ident conversions. If the controller uses a sparse checkout, `blackhole-unbound start`
inherits its selection. The creator checks the new worktree's own rules before
writing files. After an interruption, it can rebuild a missing index from those
rules and charge only for files still missing. [Git sparse checkout](https://git-scm.com/docs/git-sparse-checkout)

The storage receipt records the commit in `expansion.checkout_commit`
and its payload in `expansion.additional_bytes`. Existing controller caches count
once in measured usage. Git metadata and subsequent environment setup fall outside
the tracked-file estimate. Link entries are charged at their literal length.
When pricing requires an external checkout filter or a blob is unavailable, the
creator records the diagnostic and refuses the checkout.
A Git pricing timeout triggers one retry against the same commit, with a shared
two-minute deadline across the retry's Git commands. The receipt records it in
`expansion.pricing_retried`. A second timeout refuses the checkout.

When Git objects are missing, run the receipt's `expansion.repair_command`.
To repair a known commit directly, use

```bash
blackhole-unbound repair-checkout <checkout_commit> --repo-path .
```

`unavailable_trees` lists the directory object IDs Git needs before it can
enumerate the files. The command reads staged paths, file modes and object IDs
from registered local worktrees into temporary indexes. Git rebuilds candidate
trees offline. Only exact directory IDs reachable from the requested commit enter
the repository. The JSON result lists them under `recovered_trees`.
If every donor has a different staged directory, the required ID stays in
`unavailable_trees` and admission stays closed.

Once it can read the directories, the command also recovers missing blobs from
tracked working files, including renamed files and Git's built-in line-ending
and `ident` conversions. The command disables external filters and supports the
`repair-checkout-blobs` alias. Exit code 1 leaves verified objects available for
a retry and reports outstanding tree IDs or blob paths. After exit code 0,
retry mission creation at the same commit.

To recover a release and its ancestry from a local backup, give the full commit
ID and the path to a Git repository. A bare mirror or a working clone can serve
as the backup.

```bash
blackhole-unbound repair-history <full-commit-id> --from-repo /backups/project.git --repo-path .
```

The command follows every merge parent and restores the missing commits, trees
and file versions as one verified pack. An incomplete backup returns exit 1
before installation. Repeating a completed repair reports `restored_objects: 0`. A shared
clone also receives local copies of the objects it borrowed for this history.
The operator's refs, index and working files stay in place. The backup can then
be disconnected. The pack receives Git's strict object and link checks.
[Git pack verification](https://git-scm.com/docs/git-index-pack)

Worktree creation uses a dedicated 15-minute setup timeout. If Git reports a
timeout after leaving the expected branch, commit, and clean tracked checkout,
the mission continues from that verified worktree. Any genuine creation failure
is recorded as `continuous_loop.mission_create_failed`, waits for the outer
interval, and retries instead of terminating the continuous loop.

Use another configured remote with `--publish-remote <name>`. Pass an empty
value only when a deliberately local-only loop is wanted.

Before pushing, the publisher checks the proposed change against each receiving
branch. A content conflict or an unacknowledged protected-path change stops
publication of that commit. An operator can acknowledge protected changes with
`--allow-protected-path-publish`.

### Worktree reclamation

Every mission owns a sibling worktree, so an unattended loop accumulates one
checkout per mission forever. The loop now reclaims them: after each successful
lineage publication (or, for local-only loops, after each completed mission),
`reclaim_mission_worktrees` removes mission worktrees that are safe to lose and
records a `continuous_loop.worktree_gc` event.

A worktree is reclaimed only when all of the following hold:

- its mission state parses and reports `status=complete`;
- its `last_milestone_head` is an ancestor of the target branch, the
  remote-tracking lineage, or the current lineage tip — every proven milestone
  survives outside the worktree; and
- it is not among the `--worktree-gc-keep` newest reclaimable missions
  (default 3).

Active and blocked missions are never touched, unparsable state files are
skipped and reported, and mission branches are kept by default so milestone
commits stay referenced. Worktree directories that already vanished are
cleaned from git's registry with `git worktree prune`. Reclamation failures
are recorded in loop state (`last_worktree_gc_error`) and never interrupt the
loop. Disable with `--no-worktree-gc`.

When the only local work is ignored evidence under `.blackhole-agent/`, the
collector parks the registered checkout under `.<repo>-retiring-worktrees/`
beside the managed worktrees on the same volume. It transfers the original evidence to
`missions/<id>/worktree-evidence/batch-*/.blackhole-agent/`, preserving relative
paths and file contents. The collection report and storage receipt give the
archive location in `evidence_path`. After an interruption, rerunning the
collector resumes the parked checkout. Removing it leaves later writes at
the old checkout address alone. A draft, an unrelated ignored file,
or evidence on another volume keeps the original worktree in place.

The same policy is invocable directly, including for backlogs that predate the
loop integration:

```bash
uv run blackhole-unbound worktrees-gc --repo-path . --dry-run
uv run blackhole-unbound worktrees-gc --repo-path . --keep-recent 3
uv run blackhole-unbound worktrees-gc --repo-path . --delete-branches
```

Loop state and events are durable:

```text
.blackhole-agent/unbound/
  continuous-loop.json
  continuous-loop-events.jsonl
  continuous-loop.lock
```

`continuous-loop.json` records `mission_create_attempt_count`,
`mission_create_failure_count`, `last_mission_create_error`,
`publish_attempt_count`, `publish_count`, `pending_publish_ref`,
`last_published_ref`, and `last_publish_error` so mission creation and remote
delivery are observable independently.

Inspect the scheduler or request a cooperative stop:

```bash
uv run blackhole-unbound loop-status --repo-path .
uv run blackhole-unbound loop-stop --repo-path .
```

The stop request wakes a sleeping loop immediately. If a mission is currently
running, the loop stops after that mission returns.
