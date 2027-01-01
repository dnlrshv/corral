# Managed execution

Managed execution is an optional part of Corral. A controller runs coding agents
as tasks, checks each candidate with a verifier, and records the result. A maintained
service schedules tasks and waves of tasks. Clients submit and steer work over a local
or SSH channel.

You do not need any of this to use quota routing, briefs or the improvement loop.
Use isolated repositories while you try it: some paths are not contained yet (see
[Limits](#limits)).

Related pages: [executor briefs](executor-brief.md), [rules](rules.md),
[execution scoping](execution-scoping.md), [host policy](host-policy.md) and
[upgrading](upgrading.md).

## Executor briefs and rules

Native coding tasks can carry a [versioned executor brief](executor-brief.md) with
goal, sources, command-linked acceptance criteria, reasoned constraints and scope.
`corral-agent submit --brief task.json` derives the objective from the goal.
`corral executor-brief check` and `render` validate and preview it.

Generic, repository and external personal [rules](rules.md) merge into the brief's
constraints. The verifier still decides acceptance. The structured executor report is
assessed for coverage and recorded with prompt and rule digests.

## Demos

`python -m corral.execution.demo /tmp/corral-example` runs one synthetic worker
through explicit profile resolution, durable observation, and an exact-candidate
verifier.

`python -m corral.execution.pr_demo /tmp/corral-pr-example` exercises a fake GitHub
lifecycle with a process-backed repair and guarded merge receipt.

No provider calls, service installation, or GitHub writes occur in these demos.

## Clients and capacity

`corral-execution-client --config private-client.json --request request.json` (or
`python -m corral.execution.client`) supports local and authenticated SSH channels.
Requests use `submit`, `steer`, `status`, `dispatch`, `dispatch-wave`, `continue`,
`cancel`, `snapshot`, and `transfer`. Worker execution is detached from the client.

Host capacity, enabled routes, profiles and controller paths are private config.

The controller store is the only capacity authority. The service reserves capacity
when it claims an event, and the dispatch adopts that reservation. A refused dispatch
acquires no ownership or capacity.

## Route scoping

Native routes may declare `allowed_repositories` (service repository profile names)
and `allowed_workdirs` (absolute normalized checkout roots). Corral checks both at
admission and before launch, using resolved paths.

Inspection routes may set `max_packet_bytes` in the route or review policy. The
default is 4 MiB, and oversized packets are refused.

Native seats receive credential-shaped environment variables only when they are listed
in that route's `credential_env`.

The executor endpoint has its own `allowed_repositories`, which restricts requests to
that executor. It does not replace a native route's scope. See
[execution scoping](execution-scoping.md).

## Manifests and verifiers

Input and result manifests bind the Git base and explicitly selected file digests.
Changed destinations fail closed.

Verifiers run in their own process group under a wall-clock bound
(`verifier_timeout_seconds` per host, default 3600 s). A verifier that exceeds it is
killed and receipted as timed out with exit code 124.

Native test verifiers get no network, loopback included. Their Seatbelt profile denies
`network*`, and the launch probe must see a loopback connect fail with a permission
error before any candidate test runs. A host whose candidate tests need network opts
in with `verifier_network: true`. Native coding workers keep network egress, so a
harness can reach its provider.

The controller's provider secret file (`secret_env`) is denied inside the native worker
and native test verifier boundaries, wherever it is kept.

A verifier that `reconcile` re-runs after an interrupted native attempt gets the same
test verifier boundary. Reconciliation refuses to run it where that boundary is
unavailable. An inspection-only task never executes candidate code, so its
reconciliation never re-runs a verifier.

## Limits

Other paths are not contained yet:

- Deterministic (non-native) verifiers, including their `reconcile` re-runs, run
  without a boundary, with the service user's full file and network access.
- The deterministic `use_sandbox` boundary re-opens the command's TMPDIR and workspace
  after its denials. A protected path kept inside either stays readable to that
  command.

Use isolated repositories for development.

## Continuing a task

`continue` is the only post-terminal action. It checkpoints a task's terminal attempt
and schedules exactly one later generation under the same task id. That generation has
its own objective, verifier policy, candidate declaration, artifact directory, worker
session and usage attribution.

It rebinds nothing else. Host, endpoint, workspace, profile/model/route, role,
resources, dependencies, command and credentials stay bound to the immutable submitted
request. A payload naming any of them is refused rather than merged.

`continue` never dispatches, retries or caps on its own. A repeated continuation id
deduplicates. An active, unresolved or cancelled attempt must be reconciled first.

`status` then reports the current result together with the immutable per-generation
history and lineage. An accepted earlier artifact stays addressable, and its receipt is
never re-derived or overwritten.

## Waves

Finite waves run through the maintained service.

### Admitting a wave

The service endpoint's `wave-plan` action admits a named plan from the service
configuration (`wave_plans`). Every task's repository, host, workspace (a
`workspace_key` into the repository's `wave_workspaces`), role and defaults come from
registered profiles. A plan may allow an objective or host override only if it says
so. A plan task's resources (`cpu`, `memory_mb`) and `command` always come from its
repository's `task_defaults`; a plan cannot set them per task.

`wave-advanced` admits caller-supplied controller task specifications.

Both refuse:

- a wave whose tasks span more than one execution host;
- a task whose `cpu` is not a positive integer or whose `memory_mb` is not a
  non-negative integer (the same resource check service admission applies).

`wave` is kept as an alias of `wave-advanced`. It used to start a detached wave runner
through the controller. Now, like `wave-advanced`, it only admits the wave
(idempotently by wave id) and returns its record.

### How the service advances waves

The service tick advances admitted waves alongside interactive events, alternating
lanes when both have work, and launches each ready wave task as a detached worker.

Every wave lane tick steps every running wave. The tick's dispatch budget
(`max_dispatch_per_tick`) is offered to the waves in rotating order, so a wave whose
tasks wait (paused, or held back by capacity) never holds back another. A wave whose
step fails is blocked with the reason instead of failing the tick. A wave that the
controller's own `run-wave` runner owns is left to that runner.

### Capacity and dispatch records

A wave task reserves its capacity in the controller store in the same transaction as
its dispatch claim, behind the same workspace fence as service admission. The
controller dispatch adopts that reservation. A refusal writes nothing and leaves the
task ready.

Dispatch records are bound to the task generation their launcher will claim, and they
are reconciled on every tick:

- A launcher proven dead before claiming returns its reservation.
- A dispatch that cannot be observed stays `uncertain` and blocks the wave until it is
  reconciled.
- A task that can never be admitted (an invalid resource request, one larger than its
  whole host, or a route its host does not serve) blocks instead of waiting forever.

### Artifact handoffs

- A handoff whose consumer workspace is held by another owner waits for it.
- A handoff refused before it wrote anything (for example, unrelated staged changes in
  the consumer workspace) blocks its consumer with the reason and leaves the workspace
  unlocked.
- A handoff that failed after it started writing blocks its consumer and keeps the
  workspace `uncertain` until it is reconciled. It is never retried on its own.

The consumer checkout's `.git` is worker-writable, so the binding commit is built with
Git plumbing from the verified bytes, authored as `Corral <corral@localhost>`. None of
that repository's hooks, filters, fsmonitor or signing programs run, and system and
global Git config are not read.

Every Git call goes to the checkout's own repository: its real `.git` directory, or the
linked-worktree directory of a repository that registered the checkout as its worktree.
The handoff is refused if a `.git` gitfile, symlink or `commondir` points at another
repository, or if there is a symlink among its refs, reflogs or object store.

### Status, resume and recovery

`wave-status` returns a wave's record, state (each task's status and blocker) and
dispatch records. `wave-resume` returns a blocked wave to the wave lane once its cause
is dealt with; a cause that persists blocks it again. Both are service endpoint actions
and `corral-agent` commands.

A wave dispatch whose launcher died before claiming its generation stays `uncertain`.
Since no worker can have started, recover it by dispatching that task through the
controller (`dispatch`). Reconciliation then settles the wave dispatch from the task's
result and reopens the wave.

The controller's own `run-wave` runner records its birth identity, so `reconcile-wave`
never mistakes a reused PID for a live runner. Process birth identities read `ps` start
times in a fixed locale and time zone, so an identity recorded in one environment is
recognized in another.

## Installed clients and the executor endpoint

Clients run the installed package in isolated mode (`python -I`). Local clients start it
from `/`. SSH clients use the remote login directory. A source checkout requires
`development_mode: true`.

`python -m corral.execution.executor_endpoint --config endpoint.json` is the
forced-command boundary for a remote executor (for example an SSH `command=` key). It
accepts a submission only with a controller request identity, a logical authority
binding and a registered host, repository and workspace. Every other action must name a
task that this executor admitted within that same scope, so a caller cannot reach
another repository's task.

## Observation, routes and evidence

The execution package defaults to observation: soft thresholds are recorded without
budget admission caps. Model/effort, harness, billing identities and observations
remain separate. Unknown telemetry stays unknown.

Native provider routes require explicit controller-owned executable, model, effort,
account and capability declarations. A route's executable runs by its declared path, so
a virtual-environment interpreter (a symlink to its base interpreter) keeps its
environment. The route is refused when the file it resolves to, or any symlink on the
way, lies in the worker's workspace, the controller's state or artifacts, or the
route's own writable grants.

A same-user process is not an OS security boundary.

Adapter errors, warnings and diagnostic tails are redacted before they are persisted.
The raw `harness.stdout` and `harness.stderr` streams and the worker's narrative and
structured output are kept verbatim as task-local evidence. Treat a task directory as
sensitive.

Validate installed routes and effective permissions before admitting real work.
Fixture verdicts do not establish native isolation.

## Workspaces, cancellation and reconciliation

Checkout workspaces require readable Git metadata of their own before inference. Corral
reads it with hardened Git, which runs none of the repository's hooks or configured
programs, and refuses a `.git` that redirects to another repository. An immutable
snapshot instead declares its source revisions and export digest. The controller checks
its candidate bytes without inventing Git history.

Cancelling a running attempt stops its worker's process group and leaves the attempt
fenced as `uncertain`, with its workspace and capacity held. It does not run the
verifier or record a result. That attempt, like any whose finalization was interrupted,
is settled through the authenticated client's `reconcile`.

The same applies to an attempt whose dispatching process (a service launcher or a
client dispatch) died before recording an outcome, for example killed or lost in a
reboot. Once that process's recorded birth identity is proven dead and its worker's
process group is gone (or it died before marking a worker launch, so none can exist),
`cancel` and then `reconcile` settle it as cancelled. This releases its workspace and
capacity with the result in one transaction.

Reconciliation refuses while the dispatcher lives, or when its identity cannot be
observed on this host. It also refuses for a dispatcher that died between marking the
launch and recording the worker's identity. The launch mark is a compare-and-swap on
the attempt's ownership and state, so a dispatcher settled while it still runs (its
liveness misread) starts no worker.

Reconciliation collects process, artifact and delivery observations. A cancelled
attempt without a completed adapter result reports its artifacts as unavailable.
Reconciliation retains the original failure and usage, and releases only the matching
ownership epoch and allocation. An unresolved external effect prevents settlement.

## GitHub advisory publication

GitHub advisory publication is a separate trusted transport with candidate-bound
authorization, ownership fencing, authenticated receipt readback and duplicate
prevention.

A POST with an unknown outcome stays unresolved until readback finds the review, or
proves it absent after a quiet period and repeated consistent readbacks of the
unchanged candidate. Only then is the same intent sent again. The quiet period is what
excludes a delayed write; the back-to-back readbacks only exclude an inconsistent
listing.

`reconcile` exits 0 once the review is delivered, 3 once it is proven absent, and 2
while it is unresolved.

Repository policy sources and runner declarations are explicit `policy_inputs`. The
core has no repository-specific filename or host defaults for policy capture. Advisory
comments confer no merge authority.

Optional blackout windows, process priority, seat caps and GitHub publication modes are
described in [host policy](host-policy.md).
