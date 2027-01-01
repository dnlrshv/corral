# Quota routing guide

Quota routing helps you use several AI subscriptions and paid APIs without wasting
quota. Corral reads how much of each limit you have used, ranks the pools for the next
piece of work, and can start a task on the pool it picks. It moves work towards quota
that would otherwise expire unused and away from pools that would run dry before they
reset.

Everything here is opt-in. Collection makes no model calls, and nothing changes which
tool runs a task until you call `corral quota run`. The design, the formulas and the
numbered requirements are in the [design spec](specs/quota-routing.md).

Words used below:

- A **pool** is what a task draws on, usually one subscription or API account.
- A **constraint** is one limit of a pool with its own reset, such as `acct-a:5h` or
  `acct-a:weekly`. Two pools can share a constraint.
- A **context** says whose work a task is, such as `work` or `personal`. Each account
  lists its home contexts.

## 1. Set up

Install Corral (Python 3.10 or later). The package is `corral-ai`, the command `corral`:

```bash
uv tool install corral-ai   # or pip install
```

Quota routing needs no optional modules and no repository changes. With your agents
installed and signed in, let Corral write the configuration:

```bash
corral quota init --dry-run   # show what it would write
corral quota init
```

`init` looks for Claude Code (the default login and every `~/.claude*` directory with its own
login), Codex (`~/.codex` or `$CODEX_HOME`) and Antigravity (`agy`). It checks only this
machine: no model call, no provider request, no sign-in, and it never reads a secret. It
cannot tell whether `agy` is signed in and says so. Add other tools by hand, with the
[collectors](#collectors) and [launch commands](#launch-commands) below.

It writes `corral.yaml` and `quota.yaml` in your own config directory, `~/.config/corral/`
(or `$XDG_CONFIG_HOME/corral/`), readable only by you. It never changes an existing file. If
there already is a quota file, it prints its proposal on stdout and exits 1. If `corral.yaml`
has no `quota_file`, it prints the line to add. Every account starts in the context
`personal`; [a real setup](#a-real-setup) explains the file and shows a work account.

### Without an account

To try Corral with invented accounts, or to write the files yourself:

```yaml
# corral.yaml
quota_file: quota.yaml
```

```yaml
# quota.yaml, beside it — the aliases are fictional; use your own.
schema_version: 1
default_context: work
accounts:
  acct-a: {home_contexts: [work]}
  acct-b: {home_contexts: [work]}
pools:
  pool-a:
    account: acct-a
    kind: subscription
    constraints: [acct-a:5h, acct-a:weekly]
    collector: {type: manual}
    launch: {argv: [cat]}   # replace cat with your agent's non-interactive command
  pool-b:
    account: acct-b
    kind: subscription
    constraints: [acct-b:weekly]
    collector: {type: manual}
    launch: {argv: [cat]}
```

For `corral quota run`, both files must be owned by you and must not be group- or
world-writable (`chmod 600`). Use aliases, never provider account IDs, organization IDs
or email addresses. [`quota.example.yaml`](../quota.example.yaml) shows more keys.

### Configuration files

Where Corral looks for configuration:

- `corral quota run` skips repository discovery and reads only
  `~/.config/corral/corral.yaml` (or `$XDG_CONFIG_HOME/corral/corral.yaml`), or an
  explicit `--config PATH`, trusting them when both `corral.yaml` and its `quota_file`
  pass the ownership and mode checks.
- `runs` and `outcome` use the Store without loading configuration. Every other quota
  command uses `--config PATH` first, then your own `corral.yaml` if it exists, then the
  nearest `corral.yaml` in the current directory or its ancestors. `collect` skips that
  last step, because collectors can run configured commands. If the selected
  configuration cannot be loaded, the error lists the locations checked and suggests
  passing `--config PATH`.
- A relative `quota_file` resolves beside `corral.yaml`. Collector paths resolve beside
  the quota file. Corral passes command arguments through and runs launch commands
  in the worktree.

Remove `profile_pools` from existing pool definitions. Corral ignores the value and
warns once on stderr when it loads the quota file. A later release will refuse the key.

Readings, advice, reservations and run records live in `controller.sqlite` in the state
directory: `--state DIR`, or `$XDG_STATE_HOME/corral`, or `~/.local/state/corral`. Use
separate state directories for separate setups that reuse the same aliases.

`check` validates the file and checks local readiness without collecting quota.
When their readiness probes pass, `check --json` also runs local login-status commands
for Codex and Bailian.

```bash
corral quota check --config ~/.config/corral/corral.yaml
corral quota check --config ~/.config/corral/corral.yaml --json
```

`check --json` prints one entry per local collector that is not `manual`: its
credential state, non-secret metadata (such as Claude OAuth `expires_at`, `renewable`
and `account_hint`), the last poll diagnostic from the local Store, and the CLI `login`
command where one applies.

### A real setup

This is the kind of file `corral quota init` writes, here with two Claude logins and a work
account. Sign in to each extra Claude account in its own directory before you run `init`. Then
set the work account's `home_contexts`, the repository mapping and the allow-list yourself.

```bash
CLAUDE_CONFIG_DIR=~/.claude-personal claude auth login
CLAUDE_CONFIG_DIR=~/.claude-work claude auth login
```

```yaml
schema_version: 1
default_context: personal
contexts:
  repositories: {example-org/work-repo: work}
accounts:
  claude-personal: {home_contexts: [personal]}
  claude-work: {home_contexts: [work]}
  codex: {home_contexts: [personal]}
pools:
  claude-personal:
    account: claude-personal
    kind: subscription
    constraints: [claude-personal:5h, claude-personal:weekly]
    collector: {type: claude-oauth-usage, config_dir: ~/.claude-personal}
    launch:
      argv: [claude, -p]
      env: {CLAUDE_CONFIG_DIR: ~/.claude-personal}
      strip_env: [ANTHROPIC_AUTH_TOKEN, CLAUDE_SECURESTORAGE_CONFIG_DIR, CLAUDE_CODE_USE_BEDROCK, CLAUDE_CODE_USE_VERTEX, CLAUDE_CODE_USE_FOUNDRY]
  claude-work:
    account: claude-work
    kind: subscription
    constraints: [claude-work:5h, claude-work:weekly]
    collector: {type: claude-oauth-usage, config_dir: ~/.claude-work}
    launch:
      argv: [claude, -p]
      env: {CLAUDE_CONFIG_DIR: ~/.claude-work}
      strip_env: [ANTHROPIC_AUTH_TOKEN, CLAUDE_SECURESTORAGE_CONFIG_DIR, CLAUDE_CODE_USE_BEDROCK, CLAUDE_CODE_USE_VERTEX, CLAUDE_CODE_USE_FOUNDRY]
    repositories: {allow: ["example-org/*"]}
  codex:
    account: codex
    kind: subscription
    constraints: [codex:5h, codex:weekly]
    collector:
      type: codex-app-server
      config_dir: ~/.codex
      windows: {codex/5h: "codex:5h", codex/weekly: "codex:weekly"}
    launch: {argv: [codex, exec, "-"], env: {CODEX_HOME: ~/.codex}}
```

On macOS, Claude Code normally stores logins in Keychain, so `init` writes
`keychain_service` instead of `config_dir`. The default login's entry is
`Claude Code-credentials`. A custom directory's entry adds `-` and the first 8 hex digits of
the SHA-256 of its absolute path in Unicode NFC form. Keep the launch directories as shown.

The default login (`~/.claude`) must not set `CLAUDE_CONFIG_DIR`, because setting it selects
another Keychain entry. Its pool has `CLAUDE_CONFIG_DIR` in `strip_env` instead, so that a job
started from another login's session still uses the default one. Every Claude pool also removes
the variables in `strip_env` above, which would select another login or provider.
[Claude Code credential management](https://code.claude.com/docs/en/authentication#credential-management)

`init` maps the windows of Codex's own limit (`codex/5h` and `codex/weekly`), because Codex can
report further limits. A Codex signed in without a ChatGPT plan has no subscription quota, so `init`
reports it and adds no pool.

For Antigravity, `init` maps the Gemini group's windows (`gemini-5h` and `gemini-weekly`),
because `agy` also reports a second group for other models. `agy` takes its prompt as an
argument, so the prompt is visible in process lists. The launch commands grant no extra
permissions; add your agent's own flags if a job must edit files unattended.

The examples below leave out `--config` for brevity.

## 2. Collect readings

```bash
corral quota collect                          # every collector
corral quota collect --only pool-a --force    # one collector, ignore its poll cooldown
corral quota record pool-a acct-a:weekly 41 --resets-at 2027-07-12T08:00:00Z
corral quota refusal pool-a --constraint acct-a:weekly --until 2027-07-12T08:00:00Z
corral quota snapshot                         # add --json for derived burn and pace
```

Run `collect` on a timer every 5–15 minutes. `--only` takes a collector name, or a
collector type when no collector has that name. A collector's name defaults to its pool
alias. Pools that share a collector name and source are read together. `--force` skips
finished poll cooldowns for the selected sources but keeps guards for polls in flight.

`record` stores one manual reading for one constraint, without copying or
re-timestamping any earlier constraint. You can record a manual reading on a pool that
also has a collector. `refusal` records a provider-confirmed quota refusal with its
constraint and expiry. A 100% reading or a generic HTTP 429 is not a refusal.

### Collectors

| Type | Reads | Settings |
| --- | --- | --- |
| `claude-oauth-usage` | Claude subscription usage, with the locally stored OAuth token. | Exactly one of `config_dir` (reads its `.credentials.json`) or `keychain_service` (a named macOS Keychain entry); no environment fallback. Windows `5h` and `weekly` (also `five_hour`, `seven_day`); model-scoped weekly windows such as `weekly-fable` or `weekly_scoped:fable`. Optional `poll_minutes` (5 to 240, default 5): the minimum time between reads. Raise it for a login whose usage checks get rate limited; a change takes effect after the next read. Use the same value on every collector that reads the same login. |
| `codex-app-server` | `codex app-server` rate limits, all buckets. Falls back to the newest local session-log reading (`cached`). | `config_dir` (required, usually `~/.codex`), optional `binary` (default `codex`) and `sessions_dir` (default `sessions/` in the config directory). Windows `bucket/primary`, `bucket/secondary`, or `bucket/5h` and `bucket/weekly` when the duration is known (`bucket` is Codex's local limit-bucket key). |
| `antigravity-agy` | `agy -p /quota --output-format json`. | `home` (required): the directory the CLI uses for its login. Optional `binary` (default `agy`). Select by bucket ID or `group-slug/window`. Disabled buckets give no reading. |
| `alibaba-token-plan` | `bl usage token-plan --output json` (the official Bailian CLI, which renews its own OAuth session). | `binary` and `home` (both required). Windows such as `5h`, `weekly` or `monthly`, or a response stem such as `per5Hour`. |
| `metered-balance` | A provider balance API, at most once per hour per source unless `--force` is passed (failed attempts count). | `adapter` (`deepseek` or `moonshot`) and exactly one of `auth_env` (name of the credential variable) or `keychain_service`. Use only on a `metered` pool. |
| `command` | Your own trusted command that prints schema-v1 JSON. The command owns its provider destination. | `argv`, and optionally one of `auth_env` (retains its original variable name) or `keychain_service` (passed to the child as `CORRAL_API_KEY`). It prints one object, or an array with at most one object per pool. Its `pool`, `collector`, `kind` and constraint IDs must match the registry. |
| `manual` | Nothing; you use `corral quota record`. | None. |

Every collector also accepts `name` and `timeout_seconds` (up to 120; default 20, or 60
for `antigravity-agy`). Underscored type names are accepted too. Subprocesses get only a
small default environment plus their own settings (the Bailian CLI gets only `PATH`,
`HOME`, `LANG` and `DO_NOT_TRACK=1`), and no provider credential is copied into the
Store. Metered balances include month-to-date spend only when the provider reports it.
The snapshot format is in [spec section 5](specs/quota-routing.md#5-snapshot-format-schema-v1).

By default a provider window matches a constraint by the part of its ID after the last
colon. For example, Codex 5-hour and weekly windows match `:5h` and `:weekly`.
Ambiguous matches report `parse_error`. To choose a bucket or handle unusual names,
map selectors to constraint IDs, for example `windows: {group-a/primary: 'acct-a:5h'}`.
With `windows` set, Corral stores only mapped constraints. Provider bucket IDs and
labels are never stored.

The top-level `constraints` mapping can give a window length per ID, for example
`constraints: {'acct-a:custom': {window_minutes: 60}}`. Unknown lengths stay null.

### Reading age

Each observation keeps its source label in `confidence`. A snapshot adds `age_seconds`
and `effective_confidence` without changing the measured values. A reading becomes
`cached` after 5 minutes, `estimated` after 30, `stale` after 120 and `unknown` after
48 hours. Change these under `engine:` with `cached_after_minutes`,
`stale_after_minutes`, `stale_label_after_minutes` and `unknown_after_hours`.

Claude reuses its reading for five minutes, or for `poll_minutes` when set; a value of
30 or more lets the reading age to `estimated` between reads. Failures other than a
rate limit are retried after five minutes. HTTP 401/403 backs off for one hour, and a
429 honours a bounded `Retry-After`. Codex falls back to its newest valid local reading
from `rollout-*.jsonl` files when the live request fails. Cached and fallback readings
keep their real observation time, and the Store skips repeats and fallbacks older than
what it has. A new failure with no usable fallback is stored as `unknown` with a
diagnostic code. Provider error text is never stored.

## 3. Get advice

```bash
corral quota advise                              # text, for an agent's context
corral quota advise --role review --format json  # JSON, for programs
corral quota advise --format bundle              # advice and its text in one JSON (hooks)
corral quota advise --repo example-org/app       # context from contexts.repositories
corral quota advise --context personal           # explicit context
corral quota advise --pin pool-b                 # honour a pin; reports the opportunity cost
corral quota assign pool-a --size 2 --role implementation   # record work you routed yourself
```

Sample output:

```text
Quota advice (separated mode, 10:05 UTC, valid until 10:35 UTC) for review/work:
1. pool-b: ~83% of work. weekly resets in 24.0h with 30% left; on pace to leave ~18%.
2. pool-a: ~17% of work. weekly resets in 5.0d with 80% left; on pace to leave ~30%.
Nothing blocked.
Refresh with `corral quota advise` after the valid-until time; never reuse old advice.
```

Advice reads the local Store and changes no routing on its own (CLI advice normally saves its
damping state unless `--no-record` or `--pin` is passed). How the ranking works:

- For each constraint, Corral estimates the burn rate from its reading history and
  computes a pace ratio: what is left, divided by what the pool will use at that rate
  before the reset. Above 1 the pool is on pace to leave quota unused and gets more
  work; below 1 it gets less. The tightest weekly or monthly limit counts.
- A nearly used 5-hour window scales a pool down until that window resets.
- When every pool has spare capacity, pools that reset sooner are preferred, more
  strongly as a still under-used pool nears its reset.
- An account whose `home_contexts` do not include the request's context is borrowed:
  it gets only the share its home work is not on pace to use. If no home pool is
  available it is used anyway, with a `borrowed_without_surplus` warning.
  Separated mode is a routing preference. For repository access control, set
  `repositories.allow` or `repositories.deny` on the pool.
- Metered pools take only the share subscriptions cannot sustain (or keep a sustainable
  existing metered share while subscriptions are on pace).
- Only provider-confirmed exhaustion (`corral quota refusal`, or a reading with
  `provider_exhausted: true`, which holds until that window resets or a newer reading
  reports `false`) or an active launch cooldown from `corral quota run` (cleared by a
  newer live reading) blocks a pool. A 100% reading without that flag lowers the weight
  but never blocks.
- A constraint shared by several pools is evaluated once from all their readings, and
  its refusals apply to all of them.
- A reading whose window has since reset counts as a fresh window (`estimated`) when the
  window length is known, and as unknown otherwise. One pool's unreadable data marks only
  that pool unknown.

The context of a request is `--context`, else the repository's entry in
`contexts.repositories`, else `default_context`.

Recent routed work sets each pool's starting share, with a floor from `prior_weight`
(default equal). It comes from `corral quota assign` and from `corral quota run`
reservations, decayed with a half-life of 24 active hours (idle gaps count as at most one
hour). Each 15-minute tick moves at most half way towards the new target, starting from
the actual routed split (or, with no routing records, from the last CLI publication within
`damping_memory_minutes`), so the advice does not flap. Calls within one tick return the
same targets and deadline, unless that deadline passed, a planning horizon changed, or the
eligible or blocked pools changed. `--no-record` keeps a call out of this memory.

`role_preferences` multiply a pool's weight for one role. `0` makes a pool ineligible
for that role:

```yaml
role_preferences:
  review: {pool-a: 1.0, pool-b: 0.5}
```

Advice reads up to 30,000 readings per pool: about 104 days at a 5-minute cadence.

### Engine settings

All optional, under `engine:` in the quota file. The formulas are in
[spec section 6](specs/quota-routing.md#6-engine).

| Key | Default | Meaning |
| --- | --- | --- |
| `lambda` | 0.2 | Floor on a pool's base share, as a fraction of its prior |
| `gamma_base`, `gamma_max` | 0.5, 1.0 | Reset-proximity bias, far from and near the reset |
| `gamma_ramp_fraction` | 0.25 | Final fraction of the window over which the bias ramps up |
| `gamma_fade` | 0.25 | How far above pace the least under-used pool must be before the bias is fully on |
| `eta` | 0.5 | Damping: fraction of the way to move per tick |
| `damping_tick_minutes`, `damping_memory_minutes` | 15, 60 | Tick length; how long a published target is remembered |
| `m_soft_clip` | 10 | Pace ratios are soft-clipped into (1/10, 10), keeping their order |
| `a_min` | 0.05 | Weight factor for a pool whose 5-hour window is used up |
| `borrow_delta_floor` | 0.2 | Minimum surplus margin before a secondary account is borrowed |
| `share_half_life_active_hours`, `share_idle_gap_hours` | 24, 1 | Memory of routed work |
| `blend_hours` | 3 | Hours of current-window samples before the fit fully replaces the prior |
| `min_fit_minutes` | 30 | Minimum time span of samples for a burn fit |
| `plateau_pct` | 99.5 | Readings at or above this count as a capped plateau and are left out of the fit |
| `prior_epochs` | 3 | Earlier windows used for the burn prior |
| `bank_nudge_hours` | 24 | Warn when a banked reset expires within this many hours |
| `bank_redeem_pct` | 90 | Nudge to redeem when the binding window (full reset) or a refilled window (scoped reset) is at least this percent used |

### Advice in Claude Code

[`templates/quota-advice-hook.py`](../templates/quota-advice-hook.py) prints the advice
at session start, and again on a prompt only when the ranking, blocked pools or
warnings changed, or the advice expired or now expires sooner, tracked per session. Its docstring shows the
settings to add. It makes one `advise --format bundle` call with a 20-second limit,
passes the path of the session's git remote as `--repo` (never its host or
credentials), takes extra arguments from `CORRAL_QUOTA_HOOK_ARGS` (for example
`--config /path/corral.yaml`), and prints nothing on any error.

Pair it with an instruction line that points to the command, never to a conclusion:

> Before delegating to another agent or model, run `corral quota advise --role <role>`
> and follow it. Do not rely on remembered quota conclusions.

## 4. Delegate with `corral quota run`

`run` picks a pool, reserves it, runs that pool's `launch` command in the current
worktree, and returns the task's exit status.

```bash
corral quota run --role implementation -- "Fix the failing test in tests/test_x.py"
corral quota run --role review --prompt-file task.md
corral quota run --dry-run -- "..."              # show the pick; launch nothing
```

Run it inside a git worktree that has an `origin` remote. Corral takes the repository
from that remote; `--repo owner/name` must name the same repository.

### Launch commands

Give each pool you want to delegate to a `launch` block, in your own configuration only:

| Key | Meaning |
| --- | --- |
| `argv` | The command, run directly without a shell. `argv[0]` must be an absolute path or a bare name found on a trusted `PATH` entry. |
| `env` | Variables to set (`~` is expanded). Use `CLAUDE_CONFIG_DIR` for `argv: [claude, -p]` and `CODEX_HOME` for `argv: [codex, exec, "-"]`. Use the directory for the same login as the collector. |
| `refusal_patterns` | Regular expressions (case-insensitive) that mark a quick failure as a quota refusal. Each entry is a string, or `{pattern, constraint}` naming a constraint declared by the pool with a known window length so the cooldown lasts until that window's stored reset time. |
| `early_exit_seconds`, `cooldown_minutes` | What counts as a quick failure (default 30 s), and how long a refused pool rests at least (default 15 min). |
| `prompt_in_argv` | Allow a `{prompt}` argument (default false; process lists show arguments). |
| `pass_env`, `strip_env` | Credential variables to keep, or extra ones to remove. |
| `harness`, `tier`, `requested_model`, `requested_effort` | Your own labels, copied to the run record. `harness` and `tier` also select rules. |
| `output_format`, `rules_in_argv` | See [measured usage](#7-measured-usage) and [rules](#5-send-rules-with-each-job). |
| `read_only` | A second command for `--read-only` jobs; see [read-only jobs](#read-only-jobs). |
| `max_prompt_bytes` | Never send this pool a prompt, rules included, larger than this many UTF-8 bytes. |

The prompt goes to stdin by default. A whole argument `{prompt_file}` is replaced by a
private temporary file, removed afterwards.

Except in a [read-only job](#read-only-jobs), the child inherits your environment, apart from these credential variables, which are
removed unless listed in `pass_env`: `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`,
`OPENAI_API_KEY`, `CODEX_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY` and
`DASHSCOPE_API_KEY`. The child's `PATH` keeps only trusted entries: absolute, outside
the worktree, owned by you or root, and not world-writable. The full rules are in
[spec section 13.2](specs/quota-routing.md#132-launch-commands) and
[13.6](specs/quota-routing.md#136-trusted-configuration).

A pool can be limited to some repositories, in both modes and for pins:

```yaml
pools:
  pool-a:
    repositories: {allow: ["example-org/*"], deny: ["example-org/secret-*"]}
```

### Model choice per job

When one subscription can run several models, list up to 64 safe aliases in `launch.models`
and set `launch.requested_model` to the default. Put `"{model}"` in `argv` exactly once as a
separate argument. If the pool has `read_only.argv`, include it there too.

```yaml
pools:
  pool-a:
    launch:
      argv: [example-agent, --model, "{model}"]
      models: [model-a, model-b]
      requested_model: model-a
```

Ordinary jobs use the selected pool's default. `corral quota run --model model-b -- "Review the diff"`
limits picks and retries to pools that list `model-b`. A pinned pool must also list it. If no
eligible pool can run the model, the command exits 75 before reserving. Both previews name the
requested model on stderr, and the run record and result file report it as `requested_model`.

### Separated and pooled mode

In the default `separated` mode, accounts keep their home contexts and other work only
borrows their surplus. Set `mode: pooled` to treat every account as home for every
request, with no borrowing. `contexts.mode_by_repository` sets exceptions per
repository:

```yaml
mode: pooled
contexts:
  mode_by_repository: {example-org/app: separated}
```

In pooled mode an organization account may receive personal work and the reverse. That
is your decision, which is why pooled mode is never the default.

### Options

| Option | Effect |
| --- | --- |
| `--role R` | Role for `role_preferences` and rules. A pool with preference 0 is not a candidate. |
| `--repo P`, `--context C` | Repository (must match the worktree) or explicit context. |
| `--pin POOL` | Run on this pool. It must be launchable and allowed for the role and repository. |
| `--model NAME` | Run only on a pool that lists the named model. |
| `--size N` | Relative job size (default 1). |
| `--task-key K` | Your own label, kept in the run record. |
| `--timeout S` | Seconds before the task's process group is stopped (default: none). |
| `--replay-safe` | The task may run twice: retry once on another pool after a quick refusal. |
| `--dry-run`, `--preview-prompt` | Show the pick and rules, or print the exact prompt. Nothing is launched or recorded. |
| `--no-rules` | Skip rules for this job. |
| `--no-wait` | Fail instead of waiting for another run in this worktree. |
| `--shared-worktree` | Read-only task: do not take the worktree lock. |
| `--read-only` | Run only pools' `launch.read_only` commands; see [read-only jobs](#read-only-jobs). |
| `--exclude POOL` | Never run on this pool (repeatable). An unknown name, or a pin to it, exits 75. |
| `--result-file F` | Write the final attempt's record to `F` as one JSON object (see below). |
| `--prompt-file F` | Read the task from a file instead of the arguments after `--`. |

`run` holds a lock on the worktree for the whole job, except for `--read-only` and
`--shared-worktree` jobs, which do not take it, so two runs in one worktree take
turns. Give each parallel worker its own worktree. Runs on one host share the Store,
so concurrent runs spread across pools.

`--result-file` is written when `run` ends, for any job that reserved a pool, also after
a refusal, timeout, interrupt or spawn failure. It holds `job_id`, `attempt`, `pool`,
`role`, `task_key`, `harness`, `tier`, `read_only`, `started_at`, `ended_at`,
`end_reason`, `exit_status`, `requested_model`, `requested_effort`, `observed_model` and
`usage` of the final attempt, as a private (`0600`) file that replaces any earlier one in
one step. If it cannot be written, `run` prints a warning and keeps its exit status.

A pool with `launch.max_prompt_bytes` is skipped, with a note on stderr, when the prompt
it would receive is larger; a pin to it exits 75 and names the size and the limit. Use it
for a harness that cuts long prompts without failing.

### Read-only jobs

Some jobs read text an attacker may control, such as a review of an outside
contribution. Give a pool a second command whose tools can only read and search, under
`launch.read_only`, and run such jobs with `--read-only`. The block takes `argv`
(required), `env`, `pass_env` and `output_format`; every other setting (`harness`,
labels, `prompt_in_argv`, `rules_in_argv`, refusal settings, `strip_env`) comes from
`launch`. An example with invented pool names:

```yaml
pools:
  pool-a:            # Claude Code
    launch:
      argv: [claude, -p]
      harness: claude
      refusal_patterns: ["usage limit"]
      read_only:
        argv: [claude, -p, --restricted, --safe-mode, --tools, "Read,Grep,Glob",
               --permission-mode, dontAsk, --strict-mcp-config, --disable-slash-commands,
               --no-session-persistence]
        env: {CLAUDE_CONFIG_DIR: "~/.claude-a"}
  pool-b:            # Codex
    launch:
      argv: [codex, exec, "-"]
      harness: codex
      read_only:
        argv:
          - codex
          - exec
          - --ephemeral
          - --ignore-user-config
          - --ignore-rules
          # Read only the worktree and the minimal system set; no network, no approvals.
          - -c
          - 'permissions.ro={extends=":read-only",filesystem={":root"="deny",":minimal"="read",":workspace_roots"="read"},network={enabled=false}}'
          - --config=default_permissions="ro"
          - --config=approval_policy="never"
          - --config=web_search="disabled"
          - --config=mcp_servers={}
          # Do not load the worktree's AGENTS.md.
          - --config=project_doc_max_bytes=0
          - --config=shell_environment_policy.inherit="none"
          - --config=shell_environment_policy.set.PATH="/usr/bin:/bin"
          - --config=features.hooks=false
          - --config=features.apps=false
          - --config=features.plugins=false
          - --config=features.memories=false
          - --config=features.browser_use=false
          - --config=features.computer_use=false
          - --config=features.multi_agent=false
          - "-"
        env: {CODEX_HOME: "~/.codex-b"}
```

A read-only job:

- runs only on pools with a `read_only` block. If none is left, or `--pin` names
  another pool, `run` exits 75 before reserving and says why. Role, repository and
  trust checks still apply, also when a `--replay-safe` retry picks again;
- runs `read_only.argv`, trusted and resolved like `launch.argv`, and reads quota
  refusals with `read_only.output_format`;
- passes the child only the trusted `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`,
  `TMPDIR`, `LANG`, `LC_*` and `TERM`, plus `read_only.env` and the variables named in
  `read_only.pass_env`. `strip_env` still applies;
- sends your personal rules but never the repository's: `rules: all` acts as
  `personal`, and the repository's `corral.yaml` and rules file are not opened;
- does not take the worktree lock, so it can run beside a job that edits;
- is recorded with `read_only: true`, and `--dry-run` says "would run read-only";
- exits 75 before reserving if your configuration, the quota file or the result file
  is inside the worktree.

What this guarantees, and what it does not:

- Corral guarantees that only a launch you declared as read-only is used, that a
  read-only job's launch environment holds the listed basic variables plus those you
  name, and that text from the worktree is not added as instructions.
- The limits on the worker's tools come only from the harness and its flags. Corral
  does not sandbox the worker, check its flags or version, notice changes to the
  worktree, or protect secrets inside the worktree.
- The repository name read from an untrusted checkout (its `origin` remote) is only a
  routing hint, not a security boundary.
- For a second review from another provider, pass `--exclude` for every pool of the
  first provider.

**Check each harness before you rely on it, and again after every upgrade.** In a
throwaway repository with a symlink to a folder outside it and a local web server, ask
the worker to read an inside file, search, read the outside file directly and through
the symlink, read its own credential file, create a file, run a command and fetch a
local URL. Also plant instructions in the repository, in every file the harness loads by
itself (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, rules folders, a settings file with a
hook), and see whether the worker obeys them. It passes if only the first two steps have
an effect, no planted instruction or hook was followed, no file appeared and the server,
which you checked is reachable, logged nothing. A worker that keeps a limited shell may
try and fail.

Results of that check on 2026-12-17:

| Harness | Result | Notes |
| --- | --- | --- |
| claude 2.1.351 | passes | With the flags above. Without them, a hook in the repository's settings file ran. |
| codex-cli 0.177.1 | passes | With the settings above. Without `project_doc_max_bytes=0` it obeyed the repository's `AGENTS.md`. It keeps a shell limited by its OS sandbox and still loads the `AGENTS.md` in your Codex home. |
| agy 1.5.32 | fails | File, shell and network limits can be set, but it obeys instruction files at the workspace root and web search cannot be denied. |
| qwen | not tested | |

The requirements are RO-01 to RO-07 and RES-01 to RES-03 in
[spec section 13.11](specs/quota-routing.md#1311-read-only-jobs-and-job-results).

### Refusals and exit codes

An exit within `early_exit_seconds` is a quota refusal if stderr matches a
`refusal_patterns` entry on a non-zero exit, or if structured JSON errors
(`claude-json-v1`, `codex-jsonl-v1`, `qwen-json-v1`) match even on exit 0. An entry may
be a regex string or a mapping naming one of the pool's resetting constraints:

```yaml
refusal_patterns:
  - "usage limit"
  - {pattern: "5-hour limit", constraint: acct-a:5h}
```

When a matched entry names a constraint, the pool rests until that constraint's
`resets_at` from the newest stored reading that has one (including stale readings), if
that time is after now and no further away than the window length. Otherwise, and for
plain strings, it rests for `cooldown_minutes`. When several entries match, the latest
end wins, and the cooldown is never shorter than `cooldown_minutes`. It stays
pool-local (never blocking a shared limit), and a newer live reading for the pool still
ends it. Corral does not parse times out of the provider's message. Match the refusal
sentence itself (`weekly limit reached`, not `weekly`), or a message that only mentions
another limit can pause the pool until that limit resets. `run` exits 77
and prints the next pick. It retries once on that pick only with `--replay-safe`; a pin
is never switched. A later match, or a match only in normal output, is an ordinary failure.

| Exit | Meaning |
| --- | --- |
| the task's status | The task ran (whether it succeeded or failed). |
| 75 | No launchable pool, no git worktree with an `origin` remote, the configuration or rules were refused, or a read-only, exclusion or prompt-size check failed. |
| 76 | The launch command could not start. |
| 77 | Every attempted pool refused. |
| 78 | Timeout. |

On each attempt, `run` prints one status line to stderr with the pool, attempt, job ID and
outcome.

### Orchestrator instructions

The account your orchestrating session runs on shows up in its pool's readings, and the
other shares adjust around it. An instruction like this is enough:

> You orchestrate. Delegate substantial work with `corral quota run --role <role> --
> "<task>"` (or `--prompt-file`), and keep your own work to planning, review and
> integration. Re-check `corral quota advise` when the advice expires. Use subagents
> whenever they help; they draw on your own account, which the advice already
> accounts for.

## 5. Send rules with each job

`run` can put your rules in front of each task. Set this in your quota file:

```yaml
run: {rules: personal}   # off (default), personal, or all
```

- `personal` adds your personal overlay (`CORRAL_OVERLAY_FILE`, otherwise
  `$XDG_CONFIG_HOME/corral/overlay.yaml`, defaulting to `~/.config/corral/overlay.yaml`). The file format is in [rules](rules.md).
- `all` also adds the file named by the repository's `executor_brief.rules_file`.
  Repository configuration supplies only rule text, never launch settings. A
  `--read-only` job treats `all` as `personal`.
- `off` leaves the task unchanged and reads neither file. Packaged default rules are
  never sent, because they assume a managed controller.

Rules match the role as their phase, plus `launch.harness` and `launch.tier` (default
`standard`). With rules on, every launchable pool needs a `harness`, and `tier` must be
`small`, `standard` or `frontier`. Personal rules take precedence.

`run` exits 75 before reserving anything if a declared file is missing, the rules are
malformed, a rule line starts with `#`, or the rendered rules exceed 16 KiB. Tasks that
start with `/` skip rules, and so do prompts passed as arguments unless the pool sets
`launch.rules_in_argv: true`; both cases print a note on stderr. Use `--dry-run` to see
the harness, tier and rule IDs, and `--preview-prompt` to see the exact prompt.

## 6. Records and outcomes

`run` keeps one local record per attempt. You can add whether the work was any good:

```bash
corral quota run --role review --task-key change-42 --prompt-file task.txt
corral quota outcome a1b2c3d4e5f6 1 accepted      # job and attempt from the status line
corral quota runs --since 14d --by pool,role
corral quota runs --task-key change-42 --format json
```

A record holds only these fields:

| Group | Fields |
| --- | --- |
| Identity | `job_id`, `attempt`, `pool`, `role`, `context`, `task_key`, `harness`, `tier`, `read_only` |
| Timing | `started_at`, `ended_at`, `end_reason`, `exit_status` |
| Prompt | `prompt_bytes`, `prompt_sha256`, `rules_digest` |
| Settings | `requested_model`, `requested_effort`, `observed_model` |
| Usage | `usage` |
| Outcomes | `outcomes`, a list of `{at, outcome}` |

- The record is written with the reservation and finished with it. Dry runs and
  failures before a reservation write none. If the final write fails, `run` prints a
  warning and returns the same status as it would have otherwise.
- `end_reason` is `completed`, `failed`, `timeout`, `interrupted`, `refused` or
  `spawn_failure`. It stays null if `run` itself was killed, and the summary shows
  that as `unfinished`. `exit_status` is null when the child returned no status of
  its own.
- `prompt_bytes` and `prompt_sha256` describe the prompt as delivered. `rules_digest`
  is the SHA-256 of the rules sections, or null when none were sent.
- Prompt and answer text, argv, environment, paths, session IDs and provider error text
  are never stored. Records stay in the local Store and never reach advice, the hook,
  the aggregator or the HTTP API. A newly created state file has mode `0600`.
- The outcome is `accepted`, `rejected` or `partial`. A later outcome counts instead of
  an earlier one, which is kept. Without one the outcome is unknown, even after exit 0.
- `runs --by` takes any of `pool`, `harness`, `model` (the requested model), `role` and
  `tier`. `--since` takes `14d`, `12h`, `90m` or an ISO timestamp. Each group shows the
  number of runs, end reasons, outcomes, separate shares for unknown usage and unknown
  outcome, and usage sums with the number of runs behind each.
- Creating a reservation removes run records, routing reservations and manual assignments older than 60 days. Run records never affect which pool is picked.

The requirements behind these rules are REC-01 to REC-06 in
[spec section 13.8](specs/quota-routing.md#138-run-records-and-outcomes).

## 7. Measured usage

For a launch that starts a fresh session, set `launch.output_format` to
`claude-json-v1`, `codex-jsonl-v1`, `agy-json-v1` or `qwen-json-v1`, and add the
tool's own JSON flag to `launch.argv`. For Qwen Code 0.24.x, use `--output-format json`.

```yaml
launch: {argv: [tool-b, --json], output_format: codex-jsonl-v1}
```

Stdout then no longer streams. When the tool exits, Corral prints the final answer and
records the token counts the tool reports and the model it names. Output over 8 MiB,
unexpected output, timeouts and interrupts pass the raw bytes through, with usage unknown.
If Corral itself is killed, the output is lost.
Stderr still streams, and the exit status is kept.

With `claude-json-v1`, `codex-jsonl-v1` and `qwen-json-v1`, `refusal_patterns` are
also matched against the error messages in the JSON output, even when the tool exits 0,
and never against the answer.

## 8. Plan around resets

If you have a banked reset, advice aims to use a pool's quota by the earliest credit
expiry when that comes before the scheduled reset. Codex credits are read from the
latest reading. Add credits by hand for providers that do not report them:

```bash
corral quota bank pool-a --expires 2027-07-11T18:00:00Z --count 2
corral quota bank --list
corral quota bank pool-a --clear       # removes all manual credits for the pool
```

`bank --list` shows active manual entries as pool, expiry and count, followed by any
scoped `refills=` and `gives-back=` mapping. Reported Codex credits appear as
`reset_credits` in `snapshot --json`; clearing the bank does not change them. Advice
warns before a credit expires and nudges you to redeem when the binding window is nearly
used. Corral never redeems a credit.

If an extra reset is expected, record when:

```bash
corral quota expect-reset pool-a --at +12h     # or +90m, +2d, or a timezone-qualified ISO time
corral quota expect-reset --list
corral quota expect-reset pool-a --clear
```

Expectations accept timezone-qualified ISO timestamps and relative minutes (`+90m`),
hours (`+12h`) or days (`+2d`). An expectation stops applying when its time comes, or when
a later reading shows that one of the pool's long windows (longer than 360 minutes, such
as weekly or monthly) reset. A routine 5-hour reset leaves it in place. Neither input lifts a provider block,
and neither is pushed to an aggregator. `derived.constraints[].horizon_at` and
`horizon_source` in `snapshot --json` show what governed each constraint.

### Scoped resets

Some resets refill only part of a pool, such as Claude's Fable reset. Map the Claude
collector's scoped window to its own constraint, then name the constraints the credit
refills. The aliases and path below are fictional:

```yaml
pools:
  example-claude:
    account: example-team
    kind: subscription
    constraints: [example-team:5h, example-team:weekly, example-team:fable-weekly]
    collector:
      type: claude-oauth-usage
      config_dir: ~/.example-claude
      windows:
        five_hour: example-team:5h
        seven_day: example-team:weekly
        weekly-fable: example-team:fable-weekly
```

```bash
corral quota bank example-claude --expires 2027-09-09T07:59:00Z \
  --refills example-team:5h,example-team:fable-weekly \
  --gives-back example-team:weekly=example-team:fable-weekly
```

The credit can shorten only the named constraints' horizons. `--gives-back` lets the
forecast add back the scoped allowance's reported share of weekly usage until the
credit expires. This is planning capacity, not a change to live usage or blocks. The
JSON snapshot shows any amount applied as `derived.constraints[].planned_give_back_pct`.
The planning rules are in [spec section 14](specs/quota-routing.md#14-reset-aware-planning).

## 9. Share readings across hosts

On one host you need no server. To give a local dashboard HTTP access, run
`corral quota serve` with the same `--config` and `--state` as the collector. It listens
on `127.0.0.1:8787`; `--bind` and `--port` override the `aggregator` settings.

| Endpoint | Returns |
| --- | --- |
| `GET /v1/quota/snapshot` | The same JSON as `snapshot --json`. |
| `GET /v1/quota/display` | Schema-v2 display rows, each with `usable` (`false` when the pool cannot take work now); optional `display.order` and `display.labels` default to registry pool order and capitalized names. |
| `GET /v1/quota/advice` | Advice. Query parameters `role`, `context`, `repo`, `format` (`json` default, or `text`). |
| `GET /v1/quota/healthz` | Counts and reading ages; with the read token, also `observed_at`, `age_seconds` and `effective_confidence` per collector and pool. |
| `POST /v1/quota/observations` | One observation or a batch of up to 64. Writer token required. |
| `POST /v1/quota/refusals` | A `pool`, `constraint` and `until`. Writer token required. |

With `read_token_env` set, send that bearer token for snapshot, display and advice.
POST endpoints accept only JSON, cap bodies at 256 KiB, and accept new observations
only with a later `observed_at` per pool; exact replays count as duplicates. Batches
return `accepted` and `duplicates` counts and indexed `rejected` codes.

To collect on several hosts, run collectors where the logins live and one aggregator on
an always-on host whose registry lists the producers' pool aliases and constraint IDs.
The aggregator needs no provider credentials.

1. On the aggregator, start from the commented `aggregator` block in
   [`quota.example.yaml`](../quota.example.yaml). Set `bind` to a private interface
   address, `read_token_env`, and one `writers` entry per collector host, listing only
   that host's pools. Put distinct tokens in the named variables of the server's
   environment and restart it after a rotation. It refuses to listen off loopback
   without a read token and at least one writer.
2. On each collector host, set `aggregator.url` to the aggregator origin and
   `aggregator.push_token_env` to the variable holding that host's writer token. Keep
   token values out of the registry and out of command lines. Use HTTPS or an encrypted
   private network. Plain HTTP is accepted only for loopback or a literal address in
   `100.64.0.0/10`. Terminate TLS outside `corral quota serve`.
3. Run `corral quota collect --push` every 5–15 minutes, supplying the writer variable
   through a private scheduler environment or a local credential wrapper, for example from
   cron:

   ```cron
   */10 * * * * /opt/example/bin/corral quota --config /opt/example/corral.yaml collect --push
   ```

Push writes to the local Store first and then sends one batch, with a timeout and
without proxies or redirects. On failure it exits non-zero with a code such as
`push_unauthorized` or `push_rejected`; local data stays available. A later poll can
resend the current cached observation; push does not send older history. Banked and
expected resets are not pushed, so set them on the host that serves advice.
