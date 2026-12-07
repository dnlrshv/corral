# corral

I lead product development at [Qubera](https://qubera.ch), a private-market intelligence
platform for LPs, and most of its code is written by AI coding agents working in parallel on
one repository. I use the same approach on a market-analysis and
signals system of my own, which has run more than 10,000 agent sessions over six months.

The hard part was never getting an agent to write code. It was what any growing team runs
into, at agent speed. Agents loaded half the repository to change one line. They edited risky
code without knowing it was risky. They repeated a mistake another agent had already fixed the
week before. And the instructions grew by accretion until nobody could tell which rule
mattered. On a personal project that is an annoyance; in a product with real customers, every
change has to be safe to ship.

corral is the framework I built to deal with that. It gives every agent a map of the code,
marks the areas where a change needs extra care, hands each task a short brief instead of the
whole repository, remembers past mistakes, and lets the instructions improve only when there is
evidence for a change and a human approves it.

```mermaid
flowchart LR
  T[task] --> P[preflight brief<br/>code map · surfaces · gotchas]
  P --> A[agent works]
  A --> H[surface checks<br/>edit · commit · CI]
  H --> M[merge]
  M --> TL[telemetry]
  TL --> R[weekly retrospective<br/>verified by another model]
  R --> G[proposed instruction change<br/>human review]
  G --> P
```

## How it works

It rests on four mechanisms:

1. **Code map → agents load briefs, not repo dumps.** Deterministic symbol, import, call, SQL, file, configuration, and pipeline-manifest edges form a queryable graph. Impact and lineage queries bound what an agent needs to load for a task.
2. **Surface guardrails → high-risk edits are visible.** A repository-owned `surfaces.yaml` marks sensitive paths and validation obligations. Editor reminders, staged-change hooks, and CI checks flag matching edits at edit, commit, and merge time.
3. **Preflight briefs + gotcha memory → mistakes are made once.** A task brief combines relevant files, surfaces, invariants, tests, and schema-validated gotchas. When model access is unavailable, the command emits a deterministic fallback instead of silently dropping the brief.
4. **Telemetry + retrospective + governance → instructions evolve under an evidence contract.** Weekly telemetry supplies evidence; mining floors and caps bound candidate generation; a provider-distinct verifier challenges drafts; replay checks retrieval behavior; and proposed instruction changes remain human-review-only. During the port, every one of 10 cross-provider adversarial audits found real bugs, 9 classified High. That is the evidence for making multi-model verification part of the retrospective pattern—not an effect-size claim.

## Quickstart

Install the toolkit (PyPI publication is pending; until then install from a
checkout). Add the optional extras when you need graph queries, model-backed
preflight, or JSON Schema validation:

```bash
pip install -e .
# Optional full local toolset:
pip install -e '.[query,preflight,memory]'
```

Create `corral.yaml` at the repository root:

```yaml
codemap:
  output_dir: code_map
  scan_dirs: [src, scripts]
  skip_dirs: [.venv, data, tests/fixtures, .claude/worktrees]

lineage:
  output: code_map/edges.parquet
  pipeline_yaml: config/data_pipeline.yaml
  config_loaders:
    load_app_config: config/app.yaml

hooks:
  surfaces: surfaces.yaml

preflight:
  gotchas: agent_memory/gotchas.json
```

Build and query the map:

```bash
corral codemap build
corral lineage build
corral codemap query impact src/app.py:main
corral preflight --task "Change the retry policy in src/app.py"
```

Declare high-risk surfaces as shown in [`surfaces.example.yaml`](surfaces.example.yaml), then wire the staged checks with pre-commit. Prerequisite: `pip install pre-commit`.

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/dnlrshv/corral
    rev: <pin-a-release-tag-or-commit>
    hooks:
      - id: surface-check
      - id: magic-numbers
      - id: instructions-lint
```

Install and run the hooks:

```bash
pre-commit install
pre-commit run --all-files
```

For Claude Code, merge [`templates/claude-settings.json`](templates/claude-settings.json) into `.claude/settings.json`. Its `PreToolUse` hook runs `corral-surface-reminder` before `Edit` or `Write`, and its `Stop` hook runs fail-soft telemetry capture.

The retrospective loop resolves named model seats from `seats.yaml`. Start with provider-distinct drafter and verifier seats; credentials are named, not embedded:

```yaml
schema_version: 1
seats:
  retro-drafter:
    provider: vendor-a
    model: model-id
    auth_env: CORRAL_DRAFTER_API_KEY
    adapter: anthropic-sdk
  retro-verifier:
    provider: vendor-b
    model: model-id
    auth_env: CORRAL_VERIFIER_API_KEY
    adapter: openai-compatible-endpoint
    options:
      base_url_env: CORRAL_VERIFIER_BASE_URL
      protocol: chat-completions
```

Set `seats_file: seats.yaml`, `retro.drafter_seat`, and `retro.verifier_seats` in `corral.yaml`, then validate availability with `corral retro seats check`. See [`docs/seats.md`](docs/seats.md) for all three adapters and [`docs/retro.md`](docs/retro.md) for the weekly loop.

## Components

| Subpackage | Purpose | CLI |
| --- | --- | --- |
| `corral.codemap` | Build and query symbol/import artifacts and the unified graph. | `corral codemap build`, `corral codemap query …` |
| `corral.lineage` | Extract call, SQL, file, config, and manifest lineage edges. | `corral lineage build` |
| `corral.hooks` | Flag declared surfaces and duplicated configured constants. | `corral hooks surface-check`, `surface-reminder`, `magic-numbers` |
| `corral.preflight` | Render task briefs with a deterministic no-auth fallback. | `corral preflight` |
| `corral.execution.executor_brief` | Validate and preview versioned executor contracts. | `corral executor-brief check`, `render` |
| `corral.rules` | Merge generic, repository and personal executor rules. | `corral rules show` |
| `corral.memory` | Validate durable gotcha and refinement registries. | `corral memory validate` |
| `corral.telemetry` | Capture session records, roll up weekly data, and reconstruct CI outcomes. | `corral telemetry capture`, `rollup`, `ci-outcome` |
| `corral.retro` | Mine evidence, draft candidates, verify them, and render weekly summaries. | `corral retro seats check`, `run`, `revert-refinement` |
| `corral.governance` | Enforce the rule/proposal contract, replay retrieval, lint budgets, and report staleness. | `corral governance check`, `replay`, `build-corpus`, `lint-budget`, `staleness` |
| `corral.instructions` | Sync and lint agent instruction files. | `corral instructions sync`, `corral instructions lint` |
| `corral.protocol` | Define execution protocol and store schema compatibility versions. | `corral version`, `corral-service version` |

## Versioning and upgrades

See the [CHANGELOG](CHANGELOG.md) for release changes and required consumer action, the [release procedure](docs/releasing.md) for tagging rules, and the [upgrade guide](docs/upgrading.md) for pinned consumers and maintained services.

Optional blackout windows, process priority, seat caps, and GitHub publication modes are described in the [host policy guide](docs/host-policy.md).

## GitHub Actions

Ready-to-adapt workflows live in [`examples/github-actions/`](examples/github-actions/): telemetry rollup, weekly retrospective, deterministic retrieval replay, and the instruction-governance gate.

Provider route templates and their configuration notes live in [`examples/routes/`](examples/routes/README.md).

The governance workflow deliberately uses a **trusted-base gate**. Validator code is policy and a pull request's head is untrusted data, so the workflow installs and launches corral from the base ref. The validator then reads the proposed registry, instruction text, diff, and PR-body contract from head without executing head's validator. Keep that topology intact; [`docs/governance.md`](docs/governance.md) explains the launcher and `PYTHONPATH` hardening.

## Adoption path

1. Start with the code map, lineage builder, and surface hooks. This establishes bounded context loading and visible high-risk edits without model credentials.
2. Add preflight and a small gotcha registry. Exercise the deterministic fallback before enabling model-backed briefs.
3. Add fail-soft telemetry capture and weekly rollups. Treat missing path or CI data as unknown, not failure.
4. Add provider-distinct retrospective seats, retrieval replay, staleness reporting, and the trusted-base governance gate. Keep all proposed instruction merges human-reviewed.

The detailed sequence is in [`docs/adoption.md`](docs/adoption.md); the runnable synthetic tour is in [`examples/demo/WALKTHROUGH.md`](examples/demo/WALKTHROUGH.md).

## Status and roadmap

Corral is versioned at `0.1.0`; see the CHANGELOG for release status. The toolkit entered its initial documentation batch with 442 tests and CI on Ubuntu and macOS across Python 3.10 and 3.12.

Near-term roadmap: stabilize configuration and registry schemas, expand portable examples, and harden the adoption path from local hooks through governed weekly retrospectives. The project is designed to improve context discipline and review quality; it does not claim measured token or quality effects.

## License

Apache-2.0. See [`LICENSE`](LICENSE).

### Optional managed execution

Native coding tasks can carry a [versioned executor brief](docs/executor-brief.md)
with goal, sources, command-linked acceptance criteria, reasoned constraints and
scope. `corral-agent submit --brief task.json` derives the objective from the goal;
`corral executor-brief check` and `render` validate and preview it. Generic,
repository and external personal [rules](docs/rules.md) merge into its constraints.
The verifier still decides acceptance; the structured executor report is assessed
for coverage and recorded with prompt and rule digests.

`python -m corral.execution.demo /tmp/corral-example` runs one synthetic worker
through explicit profile resolution, durable observation, and an exact-candidate
verifier. `python -m corral.execution.pr_demo /tmp/corral-pr-example` exercises a
fake GitHub lifecycle with a process-backed repair and guarded merge receipt.
No provider calls, service installation, or GitHub writes occur in these demos.

`corral-execution-client --config private-client.json --request request.json`
(or `python -m corral.execution.client`) supports local and authenticated SSH
channels. Requests use `submit`, `steer`, `status`, `dispatch`, `dispatch-wave`,
`continue`, `cancel`, `snapshot`, and `transfer`; worker execution is detached
from the client. Host capacity, enabled routes, profiles and controller paths
are private config. The controller store is the only capacity authority: the
service reserves capacity when it claims an event, the dispatch adopts that
reservation, and a refused dispatch acquires no ownership or capacity.
Native routes may declare `allowed_repositories` (service repository profile names)
and `allowed_workdirs` (absolute normalized checkout roots). Corral checks both at
admission and before launch using resolved paths. Inspection routes may set
`max_packet_bytes` in the route or review policy; the default is 4 MiB and
oversized packets are refused. Native seats receive credential-shaped environment
variables only when listed in that route's `credential_env`. The executor endpoint's
separate `allowed_repositories` restricts requests to that executor; it does not
replace a native route's scope. See [execution scoping](docs/execution-scoping.md).
Input/result manifests bind the Git base and explicitly selected file digests;
changed destinations fail closed. Verifiers run in their own process group under
a wall-clock bound (`verifier_timeout_seconds` per host, default 3600 s); one
that exceeds it is killed and receipted as timed out with exit code 124. Native
test verifiers get no network, loopback included: their Seatbelt profile denies
`network*`, and the launch probe must see a loopback connect fail with a
permission error before any candidate test runs. A host whose candidate tests
need network opts in with `verifier_network: true`. Native coding workers keep
network egress so a harness can reach its provider. The controller's provider
secret file (`secret_env`) is denied inside the native worker and native test
verifier boundaries, wherever it is kept. A verifier that `reconcile` re-runs
after an interrupted native attempt gets the same test verifier boundary, and
reconciliation refuses to run it where that boundary is unavailable; an
inspection-only task never executes candidate code, so its reconciliation never
re-runs a verifier. Other paths are not contained yet: deterministic
(non-native) verifiers, including their `reconcile` re-runs, run without a
boundary, with the service user's full file and network access; and the
deterministic `use_sandbox` boundary re-opens the command's TMPDIR and
workspace after its denials, so a protected path kept inside either stays
readable to that command. Use isolated repositories for development.

`continue` is the only post-terminal action. It checkpoints a task's terminal
attempt and schedules exactly one later generation under the same task id, with
its own objective, verifier policy, candidate declaration, artifact directory,
worker session and usage attribution. It rebinds nothing else: host, endpoint,
workspace, profile/model/route, role, resources, dependencies, command and
credentials stay bound to the immutable submitted request, and a payload naming
any of them is refused rather than merged. It never dispatches, retries or caps
on its own, a repeated continuation id deduplicates, and an active, unresolved
or cancelled attempt must be reconciled first. `status` then reports the
current result together with the immutable per-generation history and lineage,
so an accepted earlier artifact stays addressable and its receipt is never
re-derived or overwritten.

Finite waves run through the maintained service. The service endpoint's
`wave-plan` action admits a named plan from the service configuration
(`wave_plans`): every task's repository, host, workspace (a `workspace_key`
into the repository's `wave_workspaces`), role and defaults come from
registered profiles, and a plan may allow an objective or host override only
if it says so. A plan task's resources (`cpu`, `memory_mb`) and `command`
always come from its repository's `task_defaults`; a plan cannot set them per
task. `wave-advanced` admits caller-supplied controller task
specifications. Both refuse a wave whose tasks span more than one execution
host, and a task whose `cpu` is not a positive integer or whose `memory_mb` is
not a non-negative integer, the same resource check service admission applies.
`wave` is kept as an alias of `wave-advanced`: it used to
start a detached wave runner through the controller, and now, like
`wave-advanced`, only admits the wave (idempotently by wave id) and returns
its record. The service tick then advances admitted waves alongside
interactive events, alternating lanes when both have work, and launches each
ready wave task as a detached worker. Every wave lane tick steps every running
wave, and the tick's dispatch budget (`max_dispatch_per_tick`) is offered to
the waves in rotating order, so a wave whose tasks wait (paused, or held back by
capacity) never holds back another. A wave whose step fails is blocked with the
reason instead of failing the tick. A wave the controller's own `run-wave`
runner owns is left to that runner. A wave task reserves its capacity in the
controller store in the same transaction as its dispatch claim, behind the
same workspace fence as service admission; the controller dispatch adopts that
reservation, and a refusal writes nothing and leaves the task ready. Dispatch
records are bound to the task generation their launcher will claim and are
reconciled on every tick: a launcher proven dead before claiming returns its
reservation, and a dispatch that cannot be observed stays `uncertain` and
blocks the wave until it is reconciled. A task that can never be admitted (an
invalid resource request, one larger than its whole host, or a route its host
does not serve) blocks instead of waiting forever. An artifact handoff whose
consumer workspace is held by another owner waits for it; one refused before
it wrote anything (for example, unrelated staged changes in the consumer
workspace) blocks its consumer with the reason and leaves the workspace
unlocked; one that failed after it started writing blocks its consumer and
keeps the workspace `uncertain` until it is reconciled, and is never retried
on its own. The consumer checkout's `.git` is worker-writable, so the binding
commit is built with Git plumbing from the verified bytes, authored as
`Corral <corral@localhost>`: none of that repository's hooks, filters,
fsmonitor or signing programs run, and system and global Git config are not
read. Every Git call goes to the checkout's own repository: its real `.git`
directory, or the linked-worktree directory of a repository that registered the
checkout as its worktree. A `.git` gitfile, symlink or `commondir` that points
at another repository, or a symlink among its refs, reflogs or object store,
refuses the handoff.

`wave-status` returns a wave's record, state (each task's status and blocker)
and dispatch records; `wave-resume` returns a blocked wave to the wave lane
once its cause is dealt with, and a cause that persists blocks it again. Both
are service endpoint actions and `corral-agent` commands. A wave dispatch whose
launcher died before claiming its generation stays `uncertain`; since no worker
can have started, recover it by dispatching that task through the controller
(`dispatch`), after which reconciliation settles the wave dispatch from the
task's result and reopens the wave. The controller's own `run-wave` runner
records its birth identity, so `reconcile-wave` never mistakes a reused PID
for a live runner. Process birth identities read `ps` start times in a fixed
locale and time zone, so an identity recorded in one environment is recognized
in another.

Clients run the installed package in isolated mode (`python -I`) from `/`; a
source checkout is used only with an explicit `development_mode: true`.
`python -m corral.execution.executor_endpoint --config endpoint.json` is the
forced-command boundary for a remote executor (for example an SSH
`command=` key). It accepts a submission only with a controller request
identity, a logical authority binding and a registered host, repository and
workspace; every other action must name a task that this executor admitted
within that same scope, so a caller cannot reach another repository's task.

The execution package defaults to observation, with soft thresholds recorded
without budget admission caps. Model/effort, harness, billing identities and
observations remain separate; unknown telemetry stays unknown. Native provider
routes require explicit controller-owned executable, model, effort, account and
capability declarations. A route's executable runs by its declared path, so a
virtual-environment interpreter (a symlink to its base interpreter) keeps its
environment; the route is refused when the file it resolves to, or any symlink
on the way, lies in the worker's workspace, the controller's state or artifacts,
or the route's own writable grants. A same-user process is not an OS security
boundary.
Adapter errors, warnings and diagnostic tails are redacted before they are
persisted, but the raw `harness.stdout`/`harness.stderr` streams and the
worker's narrative and structured output are kept verbatim as task-local
evidence; treat a task directory as sensitive.
Validate installed routes and effective permissions before admitting real work;
fixture verdicts do not establish native isolation.

Checkout workspaces require readable Git metadata of their own before
inference. Corral reads it with hardened Git, which runs none of the
repository's hooks or configured programs, and refuses a `.git` that redirects
to another repository. An immutable snapshot instead declares its source
revisions and export digest; the controller checks its candidate bytes without
inventing Git history. Cancelling a running
attempt stops its worker's process group and leaves the attempt fenced as
`uncertain`, with its workspace and capacity held, without running the verifier
or recording a result. That attempt, like any whose finalization was
interrupted, is settled through the authenticated client's `reconcile`. So is
an attempt whose dispatching process (a service launcher or a client dispatch)
died before recording an outcome, for example killed or lost in a reboot: once
that process's recorded birth identity is proven dead and its worker's process
group is gone (or it died before marking a worker launch, so none can exist),
`cancel` and then `reconcile` settle it as cancelled, releasing its workspace
and capacity with the result in one transaction. While the dispatcher lives,
or its identity cannot be observed on this host, reconciliation refuses, as it
does for a dispatcher that died between marking the launch and recording the
worker's identity. The launch mark is a compare-and-swap on the attempt's
ownership and state, so a dispatcher settled while it still runs (its liveness
misread) starts no worker.
Reconciliation collects process, artifact and delivery observations (a cancelled
attempt without a completed adapter result reports its artifacts as
unavailable), retains the original failure and usage, and releases only the
matching ownership epoch and allocation. An unresolved external effect prevents
settlement.

GitHub advisory publication is a separate trusted transport with candidate-bound
authorization, ownership fencing, authenticated receipt readback and duplicate
prevention. A POST with an unknown outcome stays unresolved until readback
finds the review, or proves it absent after a quiet period and repeated
consistent readbacks of the unchanged candidate; only then is the same intent
sent again. The quiet period is what excludes a delayed write; the back-to-back
readbacks only exclude an inconsistent listing. `reconcile` exits 0 once the
review is delivered, 3 once it is proven absent, and 2 while it is unresolved.
Repository policy sources and runner declarations are explicit `policy_inputs`;
the core has no repository-specific filename or host defaults for policy
capture. Advisory comments confer no merge authority.
