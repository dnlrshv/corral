# Corral

**Use all the AI subscriptions you already have, and waste less of their quota.**

Corral picks which of your coding agents should take the next task. It reads how much of
each limit is used and when it resets, for Claude Code, Codex, Antigravity and Alibaba's
token plans. Then it sends work to quota that would otherwise expire, and away from
accounts that would run dry.

A typical case: you have a personal subscription and your company gave you another one.
Each has its own limits, and you end up guessing which one to use. Corral keeps track and
starts the task for you:

```console
$ corral quota advise --role review
Quota advice (separated mode, 10:05 UTC, valid until 10:35 UTC) for review/work:
1. pool-b: ~83% of work. weekly resets in 24.0h with 30% left; on pace to leave ~18%.
2. pool-a: ~17% of work. weekly resets in 5.0d with 80% left; on pace to leave ~30%.
Nothing blocked.

$ corral quota run --role review -- "Review the last commit"
```

Optional modules help agents waste less of that quota: a map of the code, short task
briefs, and instructions that improve on evidence. Everything works across providers, so your
setup is not tied to one of them.

## Why I built it

I lead product development at [Qubera](https://qubera.ch), a private-market intelligence
platform for LPs, and most of its code is written by AI coding agents working in parallel
on one repository. I use the same approach on a market-analysis and signals system of my
own, which has run more than 10,000 agent sessions over six months.

Two things kept getting in the way. One was quota: several subscriptions, each with its own
limits and resets, and no good way to tell which one should take the next task. The other
was what any growing team runs into, at agent speed. Agents loaded half the repository to
change one line, edited risky code without knowing it was risky, and repeated a mistake
another agent had fixed the week before. Corral is what I built to deal with both.

## Modules

Quota routing is the core. The other modules are optional, and none needs another one's
configuration or services.

| Module | What it does | Install | Maturity |
| --- | --- | --- | --- |
| **Route** | Picks the subscription or API for each task and runs it there | `corral` | In daily use |
| **Brief** | Code map, task briefs and warnings before risky edits | `corral[brief]` | Early |
| **Improve** | Session telemetry, a weekly retrospective and checks on instruction files | `corral[improve]` | Early |
| **Managed execution** | A service that runs agents as tasks and verifies the results | included in `corral` | Experimental |

**Route**

- Collection reads configured limits without model calls. Advice ranks the accounts for
  the next task. Run starts the task with your own launch command.
- By default each account serves its own context first, such as `work` or `personal`, and
  lends what it can spare. That is a preference. To keep a repository off an account
  altogether, use that pool's `repositories` allow or deny list.
- Your personal rules can go before each task, whichever provider runs it.
- Records keep one content-free entry per attempt, with optional outcomes and token counts.
- A [macOS menu-bar app](apps/macos/README.md), built from source, shows your quota and
  manages the logins on that Mac.

**Brief**

- The code map and lineage form a queryable graph of symbols, imports, calls, SQL, files,
  config and pipeline manifests.
- Preflight writes a task brief: files, risky areas, invariants, tests and known gotchas.
  Without model access it falls back to a deterministic brief.
- `surfaces.yaml` marks sensitive paths, and editor, commit and CI checks flag edits to them.

**Improve**

- Telemetry captures sessions, rolls them up weekly and records CI outcomes.
- The weekly retro looks for repeated mistakes, drafts a fix, and has a model from another
  provider verify it. A human approves every instruction change.
- Instruction tools sync and lint agent instruction files and report stale rules.

**Managed execution** has a controller, a service and clients that run coding agents as
tasks with verifiers and typed briefs. See [managed execution](docs/managed-execution.md).

## Shared memory with Second Brain

[Second Brain](https://github.com/pcristin/second-brain-mcp) is a good companion: a separate
open-source memory server that keeps your notes and decisions in a local Markdown vault.
Connect it to each agent over MCP, and whichever account Corral picks finds the same memory,
so that it is not tied to one provider either. Corral needs no extra setup, and
[one personal rule](docs/rules.md#shared-memory) tells every job to look there first.

## Accounts and logins

Corral starts each provider's own command-line tool with the login you already have. It does
not create, share or resell accounts. To read usage, the Claude collector uses the login
stored on your machine and sends it only to Anthropic. If you prefer, leave that collector
out and [record readings by hand](docs/quota.md#2-collect-readings). Check that your
provider's terms and your employer's rules fit how you use each account.

## Quickstart

Corral needs Python 3.10 or later and is installed from GitHub (not on PyPI yet). Pick the
modules you want:

```bash
uv tool install "corral @ git+https://github.com/dnlrshv/corral"                  # Route
uv tool install "corral[brief] @ git+https://github.com/dnlrshv/corral"           # Route and Brief
uv tool install "corral[brief,improve] @ git+https://github.com/dnlrshv/corral"   # two modules
uv tool install "corral[all] @ git+https://github.com/dnlrshv/corral"             # everything
```

`pip install` takes the same names.

### Route

With your coding agents installed and signed in:

```bash
corral quota init       # finds your Claude Code, Codex and Antigravity logins
corral quota collect    # reads their limits, without model calls
corral quota advise
corral quota run --dry-run -- "Review the last commit"   # in a git checkout with an origin remote
```

`init` writes `~/.config/corral/quota.yaml` and never replaces an existing one. Use
`corral quota init --dry-run` to see the file first. [A real setup](docs/quota.md#a-real-setup)
explains it and shows how to add a work login.

To try it without an account, save the two sample files from the
[routing guide](docs/quota.md#without-an-account) in an empty directory. They use invented
accounts and `cat` instead of an agent. Then, in that directory:

```bash
chmod 600 corral.yaml quota.yaml
RESET=$(python3 -c "from datetime import *; print((datetime.now(timezone.utc) + timedelta(days=3)).isoformat())")
corral quota record pool-a acct-a:weekly 20 --resets-at "$RESET" --config corral.yaml
corral quota record pool-b acct-b:weekly 70 --resets-at "$RESET" --config corral.yaml
corral quota advise --config corral.yaml
```

### Brief

In the repository, create `corral.yaml` with `codemap: {scan_dirs: [src]}`, and copy
[`surfaces.example.yaml`](surfaces.example.yaml) to `surfaces.yaml` with your own risky
paths. Then, with the `brief` module installed:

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

| Command | Module | What it does |
| --- | --- | --- |
| `corral quota init` | Route | Write a setup for the agents signed in on this machine |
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
