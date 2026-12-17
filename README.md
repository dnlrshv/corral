# Corral

Corral is a toolkit for teams whose code is written by many AI coding agents at once. It
picks which AI subscription should take the next task, gives each agent a short brief
instead of the whole repository, and changes agent instructions only on evidence and
with human approval.

## Why I built it

I lead product development at [Qubera](https://qubera.ch), a private-market intelligence
platform for LPs, and most of its code is written by AI coding agents working in parallel
on one repository. I use the same approach on a market-analysis and signals system of my
own, which has run more than 10,000 agent sessions over six months.

The hard part was never getting an agent to write code. It was what any growing team runs
into, at agent speed. Agents loaded half the repository to change one line. They edited
risky code without knowing it was risky. They repeated a mistake another agent had already
fixed the week before. And the instructions grew by accretion until nobody could tell which
rule mattered. In a product with real customers, every change has to be safe to ship.

Corral is the framework I built to deal with that. It gives every agent a map of the code,
marks the areas where a change needs extra care, hands each task a short brief, remembers
past mistakes, and lets the instructions improve only when there is evidence for a change
and a human approves it.

## Parts

Corral has four groups. Each works on its own: none needs another group's configuration or
services, so you can adopt one group and ignore the rest. All four ship in one package.

**Route: quota-aware routing.** Spread work across your AI subscriptions and APIs. It
aims to use quota before it resets and to keep any pool from running dry early.

- Collection reads each limit's usage without model calls. Advice ranks the pools for the
  next task. Run starts the task on the chosen pool with your own launch command.
- Rules: with `run: {rules: personal}`, your personal rules go before each task; `all` also
  adds repository rules.
- Records keep one content-free record per attempt, with optional outcomes and token counts.

**Brief: context for each task.** Bound what an agent loads and make risky edits visible.

- The code map and lineage form a queryable graph of symbols, imports, calls, SQL, files,
  config and pipeline manifests.
- Preflight writes a task brief: files, surfaces, invariants, tests and gotchas. Without
  model access it falls back to a deterministic brief.
- Surfaces and hooks: `surfaces.yaml` marks sensitive paths, and editor, commit and CI
  checks flag edits to them.
- Memory keeps schema-checked registries of gotchas and refinements.

**Improve: instructions that change on evidence.**

- Telemetry captures sessions (fail-soft), rolls them up weekly and records CI outcomes.
- The weekly retro mines that evidence, drafts candidates, and has a model from another
  provider verify them.
- Governance keeps a rule registry and a proposal contract, replays retrieval, checks token
  budgets and reports stale rules. Instruction changes stay human-reviewed.
- Instruction tools sync and lint agent instruction files.

**Managed execution (optional).** A controller, a service and clients run coding agents
as tasks with verifiers and typed executor briefs. Rules: generic, repository and personal
rules merge into each brief's constraints. See [managed execution](docs/managed-execution.md).

## Quickstart

Install from a checkout (PyPI publication is pending). Add extras for graph queries
(`query`), model-backed preflight (`preflight`) and JSON Schema validation (`memory`):

```bash
pip install -e .
pip install -e '.[query,preflight,memory]'   # optional
```

### Route

Put `quota_file: quota.yaml` in `~/.config/corral/corral.yaml` and copy the linked
sample `quota.yaml` verbatim beside it ([full example](docs/quota.md#1-set-up)). Then,
in a git checkout with an `origin` remote:

```bash
C=~/.config/corral/corral.yaml
corral quota check --config "$C"
corral quota record pool-a acct-a:weekly 20 --resets-at 2026-12-22T08:00:00Z --config "$C"
corral quota advise --role review --config "$C"
corral quota run --config "$C" --role review --dry-run -- "Review the last commit"
```

### Brief

In the repository, create `corral.yaml` with `codemap: {scan_dirs: [src]}`, and copy
[`surfaces.example.yaml`](surfaces.example.yaml) to `surfaces.yaml` with your own risky
paths. Then (the `query` extra is needed for `codemap query`):

```bash
corral codemap build
corral lineage build
corral codemap query impact src/app.py:main
corral preflight --task "Change the retry policy in src/app.py"
```

To check staged changes, run `pip install pre-commit` and add `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/dnlrshv/corral
    rev: <pin-a-release-tag-or-commit>
    hooks:
      - id: surface-check
      - id: magic-numbers
      - id: instructions-lint
```

Run `pre-commit install`. For Claude Code, merge
[`templates/claude-settings.json`](templates/claude-settings.json) into `.claude/settings.json`
for a reminder before surface edits and telemetry at session end. The
[adoption guide](docs/adoption.md) continues with CI and the improvement loop.

## Commands

| Command | Group | What it does |
| --- | --- | --- |
| `corral quota collect`, `record`, `snapshot` | Route | Read and show quota usage |
| `corral quota advise` | Route | Rank pools for the next task |
| `corral quota run` | Route | Run a task on the chosen pool |
| `corral quota outcome`, `runs` | Route | Grade runs and summarise them |
| `corral codemap build`, `query`; `corral lineage build` | Brief | Build and query the code map |
| `corral preflight` | Brief | Write a task brief |
| `corral hooks surface-check`, `surface-reminder`, `magic-numbers` | Brief | Flag risky edits and duplicated constants |
| `corral memory validate` | Brief | Check the gotcha and refinement registries |
| `corral telemetry capture`, `rollup`, `ci-outcome` | Improve | Collect evidence |
| `corral retro seats check`, `run`, `revert-refinement` | Improve | Run the weekly retrospective |
| `corral governance check`, `replay`, `staleness`, `lint-budget`, `build-corpus` | Improve | Enforce the instruction contract |
| `corral instructions lint`, `sync` | Improve | Lint and sync instruction files |
| `corral rules show`; `corral executor-brief check`, `render` | Managed execution | Preview rules and executor briefs |
| `corral-agent`, `corral-service`, `corral-execution-client` | Managed execution | Submit, run and steer managed tasks |

## Documentation

The [documentation index](docs/README.md) lists every page. Start with the
[quota routing guide](docs/quota.md), the [adoption guide](docs/adoption.md), the
[weekly retrospective](docs/retro.md) or [managed execution](docs/managed-execution.md).
The [demo walkthrough](examples/demo/WALKTHROUGH.md) runs code-map, lineage, preflight and
hook examples on a small package.

## Status

Version 0.2.1; configuration and registry schemas may still change. Release notes and
consumer actions are in the [CHANGELOG](CHANGELOG.md), and pinned consumers follow the
[upgrade guide](docs/upgrading.md). CI runs the tests on Ubuntu and macOS with Python 3.10,
3.12 and 3.14. Corral records token counts where a tool reports them (quota run records,
managed-execution usage), but it makes no claim about tokens or quality saved.

## License

Apache-2.0. See [`LICENSE`](LICENSE).
