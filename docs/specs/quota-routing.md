# Quota-aware routing — design spec

This spec explains why quota routing works the way it does and lists its requirements.
To set it up and use it, read the [quota routing guide](../quota.md). Section 10 says
which parts are implemented. Code and tests cite the section numbers and requirement IDs
(REC, RUL, USE) used here.

## 1. Problem

People and teams that run agents across several AI subscriptions (Claude, ChatGPT/Codex,
Gemini/Antigravity, Qwen token plans, …) and metered APIs (DeepSeek, Kimi, …) waste quota in
two ways:

- **Expiry waste.** A pool that resets soon still has a large share left. The remainder is lost
  at reset.
- **Early exhaustion.** A pool is drawn faster than it can sustain and runs dry days before
  reset. Its work then spills onto other pools or paid APIs.

Routing today runs on static instructions ("use Qwen for reviews") that go stale as soon as a
window resets. Motivating case: one week the weekly Codex pool ran out, so reviews moved to a
Qwen token plan. Codex then reset, but the instruction stayed. Reviews kept drawing on Qwen's
*monthly* pool while the renewed weekly Codex pool went unused.

## 2. Goals and non-goals

Goals:

1. **Use every subscription pool as close to 100% as possible**, each budgeted to run out just
   before its reset.
2. **Relative, not threshold-based.** Work shifts towards pools that are on pace to leave quota
   unused and away from pools on pace to run dry. Every healthy pool keeps a positive share.
   There are no fixed floors, reserves or "never below X%" rules.
3. **Never block the user.** Only a provider-confirmed exhausted window removes a pool, and only
   until that window resets. Everything else is advice and weighting, and a user can always
   override it.
4. **Quality first.** Quota only chooses among profiles already eligible for the task. It never
   widens eligibility or authorizes a route.
5. **Secondary accounts.** An account that belongs to another context (for example an
   organization subscription used for personal work, or the reverse, for any provider) is
   borrowed mainly for capacity that would otherwise expire unused.
6. **One engine, two outputs:** an advisory brief for chat orchestrators and opt-in automatic
   routing for corral's dispatcher.
7. **Provider-neutral and consumer-neutral.** corral owns the snapshot format, collectors, the
   engine and a read endpoint. Dashboards and bots are consumers.

Non-goals: billing, a UI, enforcing organization policy, storing credentials, joint
optimization across a full job queue (v1 is a feedback controller, section 6).

## 3. Concepts

| Term | Meaning |
| --- | --- |
| **Account** | One subscription or API account, labelled in the user's own configuration (e.g. `acct-a`). Never e-mails or provider ids. |
| **Pool** | The routable unit: one way to run a task, with its own limits. Its id is free-form. |
| **Constraint** | One limit with its own reset: `5h`, `weekly`, `monthly` or `credits`. A pool lists every constraint it debits. Two pools can **share** one constraint, for example an account-wide weekly limit debited by two model buckets, so shared headroom is never counted twice. |
| **Pool kind** | `subscription` (resetting constraints), `metered` (pay per use, optional local monthly spend target), `rate_limit_only`. |
| **Source** | How observations arrive: a collector, or `manual`. Kept separate from kind. |
| **Context** | A tag for whose work a task is, e.g. `org` or `personal`. Task tag first, then the repository→context map, then `default_context`. |
| **Home / borrowing** | Each account lists its home contexts. Work from any other context *borrows* the account. |

## 4. Architecture

```
collectors (on hosts that hold logins) ──push──► aggregator  (corral quota serve)
                                                   observation ledger (corral Store)
                                                   engine (pure function)
                                                   GET /v1/quota/snapshot | /advice | /healthz
                                                     ▲            ▲            ▲
                                       corral dispatcher   chat hooks   dashboards, bots
```

- **Collectors run where the logins live.** Subscription logins (OAuth sessions, CLI auth)
  refresh on the user's workstation. Copying them to a server either stops working when the
  token expires or risks invalidating the workstation login. Each such host runs
  `corral quota collect --push` on a timer.
- **The aggregator** is any always-on host. It holds no provider credentials.
- **Single host works with no setup:** `collect` writes the local Store, and `advise` or
  `snapshot` read it directly.
- **Degradation:** observations age `live → cached → estimated → stale → unknown` (6.7).
  Missing data never blocks.

## 5. Snapshot format (schema v1)

One observation per pool per collection run:

```json
{
  "schema_version": 1,
  "observed_at": "2027-07-05T21:00:00Z",
  "collector": "codex-app-server",
  "pool": "pool-b",
  "kind": "subscription",
  "confidence": "live",
  "diagnostic": null,
  "constraints": [
    {"id": "acct-b:5h", "pct_used": 41.0, "resets_at": "2027-07-05T23:10:00Z", "window_minutes": 300},
    {"id": "acct-b:weekly", "pct_used": 12.5, "resets_at": "2027-07-11T08:00:00Z", "window_minutes": 10080,
     "provider_exhausted": false}
  ],
  "balance": null
}
```

- `diagnostic` is a typed code (`auth_expired`, `rate_limited`, `parse_error`, `unavailable`,
  …), never raw provider text. Raw text could leak details into agent prompts and dashboards.
- `provider_exhausted` is set only when the provider itself says so (6.6).
- Optional `reset_credits` carries available banked resets (section 14).
- Optional `used_percent_of_weekly` on a scoped constraint carries its contribution to the
  overall weekly limit for give-back planning (section 14).
- Metered pools use `balance` (`amount`, `currency`, and `mtd_spend` from the provider, never
  derived from corral's partial usage ledger).
- Payloads are bounded and strictly validated: unknown keys are rejected, any value that looks
  like a credential is refused, and `observed_at` must increase monotonically per pool.

The aggregator's snapshot (`GET /v1/quota/snapshot`) returns the latest observation per pool,
plus the derived fields from section 6: `burn_pct_per_h`, `need_pct_per_h`, `pace_ratio`,
`projected_left_at_reset_pct`, `exhausts_at`, `horizon_at`, `horizon_source`,
`blocked_until`, `effective_confidence` and
`age_seconds`, per constraint and per pool.

## 6. Engine

The engine is a pure function `(observations, refusals, dispatch records, reset plans, config, now) →
derived state + weights`. It is deterministic and tested with numeric fixtures (section 11).

### 6.1 Per-constraint quantities

For constraint `c`:

- `R` = remaining fraction (`1 − pct_used/100`).
- `T` = hours until the effective planning horizon (normally `resets_at`, see section 14).
- `b` = burn rate: total pct/hour from **all** usage. Snapshots see interactive chat use too,
  and that is what we want to forecast (6.2).
- `q` = queued work already committed to this constraint, in pct (from the dispatcher's
  estimated job sizes; 0 when unknown).
- **Pace ratio** `m = R / (b·T + q)`: remaining quota over projected use until reset. Above 1,
  the pool is on pace to leave quota unused. Below 1, it is on pace to run dry before reset.
  With `q = 0` this equals `need / b`, where `need = R / T`.
- `projected_left = R − b·T − q`. When it is negative, `exhausts_at` is when `R` reaches 0 at
  burn `b` after the queue.

### 6.2 Burn estimation

- Segment observations by **reset epoch**. Never fit a slope across a reset.
- Within an epoch, `b` is a robust slope of `pct_used` over the epoch's samples. A fit needs at
  least 2 samples over at least 30 minutes.
- **Plateaus** where the constraint (or a constraint it depends on, such as 5h for weekly) was
  exhausted are excluded. A capped period says nothing about demand.
- **Prior:** the median unconstrained burn of the last 3 epochs of the same constraint. It is
  blended with the current-epoch slope by sample weight, so the estimate is sensible right
  after a reset and converges to live data within a few hours.
- No token-based calibration and no cross-provider work units. The controller in 6.3 is
  unit-free: it multiplies each pool's *own* routed share by its *own* pace ratio.
- **Known limit.** Total burn mixes routable work with interactive and pinned use. The
  controller can only move *routed* work, so a pool that interactive use alone drains too fast
  can only be relieved, not fixed. The chat advice (7.3) is how interactive use gets steered.

### 6.3 Pool weights (the pace controller)

For each eligible pool `a`:

1. **Long-term pace.** `m_long = min` over the pool's `weekly` and `monthly` constraints of `m`.
   The tightest constraint binds. It is passed through a **soft log-clip**,
   `m' = exp(L·tanh(ln m / L))` with `L = ln 10`. This bounds `m'` to `(0.1, 10)` while keeping
   the order: a pool at 0.01 still ranks below one at 0.09. A pool with near-zero burn gets
   `m' → 10`.
2. **Short-term availability.** `a_5h = clip(R_5h / (b_5h·T_5h + q_5h), 0, 1)`:
   - It is 1 when `b_5h = 0` and `q_5h = 0`.
   - It is `a_min` (default 0.05) when `R_5h = 0` without a provider-confirmed block.
   - It scales the pool's *current* weight only. `m_long` is untouched, so when the 5h window
     reopens, the pool's full long-term urgency returns at once.
3. **Base share** `s_a` = the pool's share of recently routed work: an exponentially decayed
   average of estimated job size (6.8) with a half-life of 24 **active** hours. Hours in which
   no work is routed anywhere do not count, so a night or a workday away does not erase the
   controller's memory. A focused 6-hour session followed by 20 idle hours resumes with the same
   shares. A reset does not clear shares: a reset changes the pool's pace ratio at once (fresh
   window, lots left, so a high `m`), and that is what moves the work. The share has a **floor
   only**:
   `s_a = max(actual_a, s_floor)`, where `s_floor = λ·prior_a` (`λ` = 0.2; prior is uniform, or
   the pool's `prior_weight`). The floor keeps unused pools from staying at zero, and it
   leaves any pool above the floor untouched. So when every pool is exactly on pace (`m' = 1`),
   the current split is a fixed point.
4. **Reset-proximity bias (continuous).** When every eligible pool has more capacity than
   demand, some waste is unavoidable. It should land on the pools that reset **later**, because
   extra demand can still rescue them. Multiply by `(T_min / T_a)^γ_eff`, where `T_a` is the
   hours to the pool's binding reset and

   `γ_eff = clip((min_a m'_a − 1) / 0.25, 0, 1) · (γ_base + (γ_max − γ_base) · u)`

   - The first factor fades the bias in smoothly as the *least* under-used pool moves from
     on-pace (`m' = 1`) to 25% under-used, so there is no jump when any one pool crosses 1.
   - `u = clip(1 − T_min / (f · W_min), 0, 1)` is how close the soonest-resetting pool is to its
     reset. `W_min` is that constraint's window length and `f` defaults to 0.25: the last ~42 h
     of a weekly window, or the last ~7.5 days of a monthly one. So the drain-first bias tightens
     from `γ_base` = 0.5 to `γ_max` = 1 as a still-under-used pool nears its reset.
   - Example: Gemini and Claude are both on pace to leave 30% of their remaining quota. With
     Gemini 3 days from its weekly reset and Claude 7 days, `γ_eff` = 0.5 and the split is about
     60/40. When Gemini is 12 hours from reset, `γ_eff` ≈ 0.86 and the split is about 91/9.
   - Independently of the bias, an under-used pool's own pace ratio `m = R / (b·T)` already
     climbs as `T` shrinks.
5. **Raw weight:** `w_a = s_a · m'_a · a_5h · bias_a · pref(role, a)`. Raw targets are
   `w_a / Σw`.
6. **Damping:** the published target moves at most a fraction `η` (default 0.5) of the way from
   the current actual share to the raw target per tick (15 min). Together with the smoothed
   burn estimate, this keeps the `s·m` feedback from oscillating, without hysteresis.

Why this meets the goals:

- Each tick moves work towards pools with expiring headroom and away from pools that are
  running dry, in proportion to how far each is from its own pace.
- At equilibrium, every pool sits at the same pace ratio. With the bias, sooner-resetting pools
  drain fully first.
- No healthy pool reaches zero, and none needs a fixed floor on its *target* share.
- Because `s_a` is measured on *actual* routed work, cross-role coupling corrects itself. If UI
  work is pinned or preferred to one pool, that pool's share rises and its pace ratio falls, so
  other roles move elsewhere on later ticks. No joint per-role optimization is needed.
- Role preferences (`pref`) are deliberate multipliers, and they may reverse the quota ranking
  for a role. That is their purpose, and the feedback keeps the overall pace on target.

### 6.4 Secondary accounts (borrowing)

A home request uses the weight from 6.3. A borrowing request sees only the account's
**expected surplus**:

- `m_home` = the 6.1 pace ratio over the account's binding long constraint. `b` is the observed
  total burn, which already includes interactive home use. `q` is queued home work in pct over
  the same horizon.
- Borrowing weight: `w_borrow = S_ref · max(0, m'_home − 1 − δ) · a_5h · pref`, where `S_ref`
  is the mean base share of the request's eligible home pools. It is *not* the borrowed pool's
  own recent share: a secondary account usually has little borrowed history, and multiplying by
  that would make it ramp up far too slowly when a lot of it is about to expire. The uncertainty
  margin `δ` comes from the spread of the burn estimate (default floor 0.2). The borrowed share
  limits itself: as borrowing raises the pool's burn, `m'_home` falls towards `1 + δ` and the
  weight goes to 0.
  - A pool on pace to use everything for home work contributes nothing.
  - A pool that resets in 10 hours with most of its quota left contributes a lot.
- In-flight borrowed work across **all** borrowing contexts counts once, as `q` on the shared
  constraint.
- There is no fixed delay or reset-hour threshold.
- **Never block:** if no home pool is eligible or available for the request (every one is
  blocked, or none is authorized), borrowing pools fall back to their 6.3 home weight. The
  advice and the decision record carry a `borrowed_without_surplus` warning.

### 6.5 Metered pools (one allocation)

Metered pools never take unpinned work while subscriptions can serve it at pace. They join the
same normalization:

- `m̄_sub` = the share-weighted mean of `m'·a_5h` over eligible subscription pools.
- `w_metered = max(actual_metered, (1 − m̄_sub)₊ · Σs_sub) · min(10, 1 / m̄_sub) · price_rank`.
  - When subscriptions are under pace (`m̄_sub > 1`), metered work shrinks towards 0.
  - At `m̄_sub = 1`, metered keeps its current share, so a sustainable split such as 60%
    subscriptions and 40% metered stays put.
  - When subscriptions are over pace (`m̄_sub < 1`), metered work grows from 0, seeded by the
    unsustained fraction.
- When every eligible subscription is blocked, metered pools take the work.
- `price_rank` orders multiple metered pools (cheapest highest). There is no off-peak
  multiplier (section 10).
- `monthly_spend_target_usd` is accepted on metered pools in config, but is unused by the engine
  and advice.
- With no metered pool configured, subscriptions keep their shares, and the advice reports each
  `exhausts_at`.

All shares are normalized together and sum to 1, so demand is never allocated twice.

### 6.6 Blocking and refusals

A pool is **blocked** only by provider-authoritative evidence:

- A collector observation with `provider_exhausted: true` (or the provider's equivalent).
- A classified quota refusal recorded by a harness wrapper or the dispatcher
  (`corral quota refusal <pool> --constraint <id> --until <t>`), with its constraint and expiry.
  Generic 429s, auth failures and outages are diagnostics, not exhaustion.

A blocked pool returns at `blocked_until`. The engine then refreshes, or treats the pool as
`unknown` and allows an attempt. A reading of 100% from an `estimated` or `stale` observation
does not block; it drives `m` and `a_5h` down. On a confirmed refusal, unpinned work that is
safe to retry moves to the next authorized candidate. An exact pin reports the refusal and the
alternatives, and never switches silently.

### 6.7 Staleness

- After `stale_after` (default 30 min), a constraint is extrapolated from its burn estimate
  (`estimated`). It never extrapolates through a reset; past a reset it falls back to the prior.
- After `unknown_after` (default 48 h), the pool becomes `unknown`: `m' = 1`, `a_5h = 1`,
  still eligible, and flagged in every output.

### 6.8 Single-task selection (dispatcher)

Weighted deficit scheduling: pick the eligible candidate with the largest
`target_share − assigned_share`. `assigned_share` counts completed **and in-flight** work by
estimated job size from the moment of assignment, so a burst of 20 launches spreads instead of
piling onto one pool. Completions reconcile the estimate. The deficit is rebased on reset or
eligibility changes. Ties go to the earliest binding reset, then profile id. A zero weight is
not a block: if every candidate is at zero, the dispatcher still picks one (with the 6.4
warning when it borrows). Flapping is handled by the damping in 6.3; the dispatcher keeps no
other hysteresis.

## 7. Outputs

### 7.1 CLI

All of it is under `corral quota`. The commands and their options are documented in the
[guide](../quota.md). Collection, `check` and `advise` make no model calls.

### 7.2 HTTP

- Writes (`POST /v1/quota/observations`, `POST /v1/quota/refusals`) need a writer token.
  Each writer token is scoped to the pool ids configured for it.
- Reads (snapshot, advice, display) are authenticated when a read token is configured.
  The health endpoint without a token reports no pool or collector names.
- Binds to loopback by default. Remote use requires an encrypted, authenticated transport (a
  private overlay network or TLS) and authenticated reads.
- Standard library only.

The endpoint list is in the [guide](../quota.md#9-share-readings-across-hosts).

### 7.3 Advice brief

The brief is JSON (`as_of`, `expires_at`, `context`, `role`, `ranking[]` with `pool`, `share`,
`why`, plus `warnings[]` and `blocked[]`), with a text form meant to go straight into an agent's
context:

```
Quota advice (21:00, valid until 21:30) for review/personal:
1. pool-b (Codex): ~70% of work. Weekly resets in 5.5d with 88% left; on pace to leave ~60%.
2. pool-a (Claude): ~25%. On pace.
3. pool-c (Qwen): ~5%. Monthly resets in 24d and is running ahead of pace.
Nothing blocked. Refresh with `corral quota advise` after the valid-until time; never reuse old advice.
```

`expires_at` is the earliest of the freshness deadline and the next relevant planning
horizon or unblock.
Text advice changes are smoothed for display only; the dispatcher always reads raw targets.

### 7.4 Integration

- **Dispatcher (opt-in quota-routed mode).** The candidate set is built server-side, after host,
  harness, repository, workspace, route and account authorization. Quota then ranks those
  candidates and never adds one. The request distinguishes a *fallback default* (quota may
  override it) from a *pin* (honored as is). Deterministic work is never rerouted. The chosen
  profile, the pool and the snapshot `as_of` are persisted per attempt, and the request identity
  stays stable across retries. This is a new admission step in the service, not just an extra
  argument to `profiles.resolve`.
- **Chat orchestrators.** Both of these, together:
  - A Claude Code hook template (`SessionStart`, plus a `UserPromptSubmit` that injects only
    when the advice changed or expired), so a session never acts on old advice.
  - An instruction line that tells the agent to run `corral quota advise --role <role>`
    before delegating. The command is local, so it costs no model quota.

  Instruction files point to the command, never to a conclusion. This removes stale "use
  provider X" rules. The guide has the hook and the instruction text.
- **Other consumers** read `/v1/quota/snapshot` and keep their own policies on top, such as a
  bot's 95% gate or a review reserve. corral does not embed consumer-specific gates.

## 8. Collectors

A collector plugin provides `probe()` and `collect() → [observation]`. Collectors follow the
seat security model:

- An explicit credential source per collector, and only the configured provider destination.
- A default-deny environment, and argv-only subprocesses.
- Credentials never reach the Store or the push payload. The push token is separate from
  provider credentials.

v1 keeps the set small: one collector per supported provider, a `command` collector for
anything else, and `manual` readings. The list and the settings of each are in the
[guide](../quota.md#collectors). Two source details matter for the design:

- `codex-app-server` uses the JSON-RPC call `account/rateLimits/read` and falls back to the
  newest local session-log record, labelled `cached`.
- `alibaba-token-plan` reads `hasQuotaData`, which tells "no data" apart from zero use. The
  CLI needs a one-time `bl auth login --oauth`; after that it renews its own session.

## 9. Configuration

The generic schema lives in corral (`quota.yaml`, referenced from `corral.yaml`). Everything
named after real accounts, hosts and preferences lives in the user's own configuration.
Checked-in examples use fictional aliases only. `monthly_spend_target_usd` is accepted
on metered pools as an unused config key. For compatibility, a pool may still contain
`profile_pools`. Its value is ignored, and loading a quota file containing the key emits
one warning on stderr that the key will be refused in a later release. JSON output on
stdout is unaffected. The keys are documented in the
[guide](../quota.md) and in [`quota.example.yaml`](../../quota.example.yaml).

Quota commands that load configuration, except `run` (13.6), select `--config` first,
then the user's `corral.yaml` if it exists, then the nearest `corral.yaml` in the
current directory or its ancestors. The user path is `$XDG_CONFIG_HOME/corral/corral.yaml`
when `XDG_CONFIG_HOME` is absolute, and `~/.config/corral/corral.yaml` otherwise. The
selected file supplies `quota_file`, which defaults to `quota.yaml` and is resolved
relative to that file. `collect` never takes a `corral.yaml` found in a directory, because
collectors can run configured commands. Lookup stops at the selected configuration. If the configuration
or quota file cannot be loaded, the error identifies the locations checked and tells
the user to pass `--config`, without including file contents. `runs` and `outcome`
read the Store without loading configuration.

### 9.1 `corral quota init`

`init` writes a first configuration, so that someone with signed-in agents needs no YAML
reference.

- **INIT-01 Detection.** It looks for Claude Code (the default login and every `~/.claude*`
  directory that holds `.claude.json` and has its own login), Codex (`CODEX_HOME`, else
  `~/.codex`) and Antigravity (`agy`). An agent counts only if its command is on `PATH`.
  Checks are local: no model call, no provider request, no login started. `agy` has no local
  login check, so the report says that its sign-in was not checked. The command must be
  one that `run` would trust (section 13.2); the Codex login check uses a `PATH` of trusted
  entries. A Codex login other than a ChatGPT plan (API key, cloud provider) is reported as
  unusable for subscription routing and gets no pool.
- **INIT-02 Claude logins.** On macOS a login is a Keychain entry: `Claude Code-credentials`
  for the default, with `-` and the first 8 hex digits of the SHA-256 of the absolute
  directory path, in Unicode NFC form, for a custom directory. `init` tests that the entry
  exists and never reads the secret. Elsewhere a login is the directory's
  `.credentials.json`, unless that links out of the directory, which the collector refuses. Directories that are the same login by
  symlink count once. The default login's launch never sets `CLAUDE_CONFIG_DIR` and removes an
  inherited one. Every Claude launch removes `ANTHROPIC_AUTH_TOKEN`,
  `CLAUDE_SECURESTORAGE_CONFIG_DIR` and `CLAUDE_CODE_USE_BEDROCK`, `_VERTEX` and `_FOUNDRY`,
  which would select another login or provider.
- **INIT-03 Files.** It writes the user's `corral.yaml` (section 9) if missing and the quota
  file beside it, or where an existing `corral.yaml` points, both with mode `0600`. It never
  changes an existing file. If `corral.yaml` lacks `quota_file`, it prints the line to add. If
  the quota file exists, it prints the proposal to stdout, says so on stderr and exits 1.
  `--dry-run` prints and writes nothing. `--config` is refused.
- **INIT-04 Content.** Pools are named after the login's directory, or numbered when that is
  not a valid alias. The Codex collector maps only the windows of the `codex` bucket, so that
  further buckets cannot make them ambiguous. All accounts get the context `personal`; a
  comment shows how to mark a work account and limit its repositories. The file passes the
  validation of section 9 before anything is written.
- **INIT-05 Report.** One line per agent says what was or was not found, followed by the files
  and the next commands. It contains no email address, account ID or token. If nothing is
  found, it names the supported agents, writes nothing and exits 1.

## 10. Implementation status

| Part | Status |
| --- | --- |
| M1: snapshot format, collectors, Store, `collect`, `record`, `refusal`, `snapshot`, `check` | Implemented |
| M2: engine (section 6), `advise`, the Claude Code hook | Implemented |
| M3: aggregator (`serve`, scoped writers, authenticated reads, freshness) | Implemented |
| Pooled mode and `corral quota run` (section 13) | Implemented |
| Reset-aware planning (section 14) | Implemented |
| M4: dispatcher quota-routed mode (7.4, 6.8) | Not implemented |

Out of scope for v1: off-peak pricing, token-based calibration, hook templates for other
harnesses, joint queue optimization.

## 11. Acceptance fixtures (numeric)

These assume one controller tick before damping, `λ = 0.2`, a uniform prior and `q = 0`, unless
stated otherwise. Values are after the soft clip (`m'` ≈ `m` for `m` near 1).

1. **Stale instruction.**
   - Inputs: Codex weekly, 5% used, `T = 144 h`, `b = 0.20 %/h`, so `m = 3.30` (`m' ≈ 3.0`).
     Qwen monthly, 45% used, `T = 576 h`, `b = 0.15 %/h`, so `m = 0.64` (`m' ≈ 0.64`). Recent
     routed review share: Codex 0.3, Qwen 0.7 (both above the 0.1 floor). No preference.
   - Expected: raw targets ≈ 0.67 / 0.33 for Codex / Qwen. Codex ranks first, and the share
     keeps moving towards Codex on later ticks while its pace ratio stays above Qwen's.
2. **Under-used soon-resetting pool.**
   - Inputs: Gemini 50% used, `T = 72 h`, `b = 0.42 %/h` (on pace to leave ~20%), so
     `m = 1.65`. Codex 40% used, `T = 120 h`, `b = 0.5 %/h`, so `m = 1.0`. Claude 20% used,
     `T = 168 h`, `b = 0.6 %/h`, so `m = 0.79`. Equal shares. Bias off because the least
     under-used pool has `m' < 1`.
   - Expected: raw targets ≈ 0.48 / 0.29 / 0.23 for Gemini / Codex / Claude, from the soft-clip
     values. Claude stays above 0.
3. **Fixed point.** Two pools at exactly `m' = 1` with a 90/10 routed split: the targets stay
   90/10.
4. **No starvation.** A monthly pool has had no routed work for 7 days and has headroom
   (`s = s_floor = 0.1`, `m' ≈ 10`). Its raw target is above 0 on every tick, and its actual
   share rises until its pace ratio meets the weekly pool's.
5. **5h ceiling.**
   - Inputs: weekly `m = 2`, with `R_5h = 2%`, `b_5h = 4 %/h` and `T_5h = 1 h`.
   - Expected: `a_5h = 0.5`, so the weight halves. After the 5h reset, with a full window and
     unchanged burn, `a_5h = 1` and `m_long` is unchanged.
6. **Borrowing.**
   - Inputs: the org account resets in 10 h at 10% used, with home burn `0.5 %/h`, so
     `m_home = 18` (`m' ≈ 7.1`).
   - Expected: borrowing weight `= S_ref·(7.1 − 1.2)·a_5h ≈ 5.9·S_ref`. Against one personal
     home pool at pace (`m' = 1`, share 0.9), the org pool's raw target is ≈ 0.85 on the first
     tick, so most personal work moves there until its pace ratio falls towards 1.2.
   - Two days before reset with 60% left and home burn `0.4 %/h`: `m_home = 3.1` (`m' ≈ 2.9`),
     borrowing weight ≈ `1.7·S_ref`, raw target ≈ 0.63.
   - The same account resetting in 6 days with home burn `0.6 %/h` gives `m_home = 1.04`, so
     the borrowing weight is 0.
   - Queued home work of 20 pct cuts `m_home` before borrowing starts.
7. **Sustainable overflow.**
   - Subscriptions at `m̄_sub = 1` with a 60/40 subscription/metered split: the split stays put.
   - At `m̄_sub = 0.8` with no current metered share: metered is seeded at `0.2·Σs_sub · 1.25`,
     and all shares sum to 1.
   - With no metered pool configured: subscriptions keep their shares, and the advice lists each
     `exhausts_at`.
8. **Refusal.** A classified weekly refusal blocks the pool until `--until`, and unpinned retry
   work moves to the next candidate. A 100% reading from a stale observation does not block.
9. **Burst.** 20 tasks launched within one tick split across pools within ±1 task of the target
   shares (in-flight accounting).
10. **Pin.** A job pinned to the metered pool runs there, and the response states the
    opportunity cost.
11. **Borrow fallback.** A personal request where every eligible pool is a zero-surplus org pool
    still dispatches, with `borrowed_without_surplus`.

## 12. Design choices

1. **Drain-first bias:** `γ` 0.5 normally, rising to 1 as a still-under-used pool nears its
   reset (6.3 step 4).
2. **Share memory:** an exponentially decayed average with a 24-active-hour half-life; idle time
   does not decay it (6.3 step 3).
3. **Chat advice:** both the hook (session start and on change) and a run of `corral quota
   advise` before each delegation (7.4).
4. **Transport:** a private network or TLS, with one write token per collector host scoped to
   its pools and a separate read token (7.2).
5. **Secondary accounts** take a large share when much of them is about to expire unused (6.4).

## 13. Pooled mode and delegation

Separated mode prefers an account's home contexts. It borrows surplus capacity or
borrows without surplus when no eligible home pool is available (6.4). Pooled mode
treats every account as home. Pool repository rules enforce access in both modes (13.2).

### 13.1 Mode

```yaml
mode: pooled                 # separated (default) | pooled
contexts:
  repositories: {example-org/app: ctx-2}
  mode_by_repository:        # optional exceptions to the global mode
    example-org/app: separated
```

- In `pooled` mode every account is home for every request. There is no borrowing, and 6.4
  does not apply. The secondary-account surplus rule is skipped, and every pool is weighted as
  in 6.3.
- Everything else is unchanged:
  - pace ratios, 5-hour availability, the reset bias and damping;
  - refusals and provider-confirmed exhaustion;
  - metered overflow, pins, and role preferences and eligibility.

- `mode_by_repository` overrides the global mode per repository. The request's repository and
  context are resolved as in section 3.
- Advice output reports the effective `mode`.

### 13.2 Launch commands

Each pool may declare how to delegate one task to it. Launch definitions are executable
configuration, so they are trusted only from the user's own configuration (13.6):

```yaml
pools:
  pool-a2:
    launch:
      argv: [claude, -p]                          # the prompt goes to stdin by default
      env: {CLAUDE_CONFIG_DIR: "~/.vendor-a-2"}   # select the second account's login
      refusal_patterns: ["usage limit reached"]
  pool-b:
    launch:
      argv: [codex, exec, "-"]
      refusal_patterns: ["hit your usage limit"]
```

- `argv` is executed directly (no shell). `argv[0]` must be an absolute path, or a bare name
  resolved only through **trusted** `PATH` entries. A trusted entry is absolute and not inside
  the current worktree. It is owned by the user or root and never world-writable; it may be
  group-writable only when the user owns it, as with a Homebrew prefix. The resolved file is
  checked after resolving symlinks, and it and every directory above it must meet the same
  rule. `run` refuses otherwise.
- The child's `PATH` is the caller's `PATH` filtered to trusted entries, so a trusted launcher
  cannot pick up an interpreter or helper from the worktree. `env` may set `PATH` explicitly,
  and the same trust filter applies to it.
- **Repository authorization.** `repositories: {allow: [...], deny: [...]}` (owner/name
  patterns with `*`, matched without regard to case) restricts which repositories a pool may receive work for, for example
  "never send `example-org/*` to a given pool". It applies in both modes, before ranking and to
  pins. Without it, a pool may take work for any repository in pooled mode, and for its home
  contexts (or by borrowing) in separated mode.
- **Prompt delivery** defaults to stdin. `{prompt_file}` substitutes a private `0600`
  temporary file, removed afterwards; it must be a whole argument. A `{prompt}` argument is
  refused unless the pool sets `prompt_in_argv: true`, because arguments are visible in process
  lists.
- **Environment.** The child inherits the caller's environment, since delegation acts as the
  user; a read-only job is the exception (13.11). `env` sets variables, with `~` expanded. Credential variables that would override the
  selected login are removed unless listed in `pass_env`: a default list for the supported
  providers (given in the guide) plus any extra names in `strip_env`.

  No credential value is ever written to configuration, the Store or output.
- **Labels.** The keys `harness`, `tier`, `requested_model` and `requested_effort` describe what
  the command runs and are copied to the run record (13.8). With rules on, `harness` and `tier`
  also select the rules to send (13.9). `requested_model` sets the default if `models` is
  configured (13.12).
- **Advice** (CLI, HTTP and hook) reports only `launchable: true|false` per pool, never argv
  templates or environment.

### 13.3 `corral quota run`

```
corral quota run [--role R] [--repo P | --context C] [--pin POOL] [--model NAME] [--size N]
                 [--task-key K] [--timeout DURATION] [--replay-safe] [--no-rules]
                 [--read-only] [--exclude POOL]... [--result-file F]
                 [--dry-run | --preview-prompt]
                 (--prompt-file F | -- PROMPT...)
```

1. **Scope.** The repository is `--repo`, or else the current worktree's `origin` remote. If
   the current directory is not inside a git worktree whose identity can be established, `run`
   refuses (exit `75`), even with an explicit `--repo` that cannot be verified against origin. The
   effective mode comes from that repository (13.1). `--context` sets the context but can never
   override a repository's mode exception. If `--repo` names a different repository from the
   current worktree, `run` refuses.
2. **Eligibility first.** Only pools with a trusted `launch` command, allowed for the role
   (`role_preferences` above 0) and authorized for the repository (13.2), enter `allocate`. A `--pin` must name a pool in that same
   candidate set; otherwise `run` refuses (exit `75`) rather than bypassing a role exclusion. So
   targets are computed over runnable pools. An unlaunchable pool can neither take share nor
   suppress metered overflow. Dispatch uses raw targets; holding (7.3) affects only the display
   form of `advise`.
3. **Atomic pick and reserve.** In one Store transaction, `run`:
   - reads recent reservations for the same role and context (24-active-hour memory, 6.3);
   - picks the pool with the largest `target − reserved share`;
   - writes a reservation `{job_id, pool, size, role, context, at}`.

   Concurrent `run` calls on one host therefore spread work, because they share the local
   Store. Cross-host coordination is out of scope for v1 (the aggregator receives observations
   and refusals, not reservations). `--dry-run` computes the pick, writes nothing and launches
   nothing.
4. **Worktree lock and launch.** A worker may edit files, so `run` takes an exclusive lock on
   the current worktree (a lock file in its git directory) before reserving and holds it for the
   job's duration. Concurrent
   `run` calls in the same worktree wait, or fail with `--no-wait`. To run workers in parallel,
   give each its own worktree. `--read-only` (13.11) and `--shared-worktree` jobs do not
   take the lock. The
   child runs in the worktree with stdout and stderr streamed through. `--timeout` kills the
   process group (default: none).
5. **Exit codes.**
   - Success, or the task's own failure: the child's exit status.
   - `run`'s own failures use reserved codes: `75` no launchable pool, `76` launch failed to
     spawn, `77` every attempted pool refused, `78` timeout.
   - On exit, `run` prints one status line to stderr: pool, attempt, `job_id`, outcome.
   - A reservation is marked `completed`, `failed`, `cancelled` (spawn failure, which does not
     count towards shares) or `refused`.
6. **Refusal and retry.**
   - **Early refusal:** a non-zero exit within `early_exit_seconds` (default 30) whose stderr
     matches one of the pool's `refusal_patterns`. Each entry is either a regex string or a
     mapping `{pattern: <regex>, constraint: <constraint id>}`; a named constraint must be
     one of the pool's own constraints and must have a known `window_minutes` (built-in or
     configured under top-level `constraints`), otherwise loading the configuration fails.
     With `claude-json-v1`, `codex-jsonl-v1` or `qwen-json-v1`,
     a match in the error field of the JSON output also counts, even with exit 0 (13.10). Only
     these count as a refusal before work began. Other stdout is never matched, because model
     output can contain any text.
   - On an early refusal, `run` writes a **pool-local cooldown**, a new record kind that blocks
     only that pool, never a shared constraint. When a matched entry names a constraint, the
     cooldown lasts until that constraint's `resets_at` from the newest stored reading that has
     one (also when that reading is stale), provided that time is after now and no further away
     than the window's length (`window_minutes`). Otherwise, and for plain string entries, it
     lasts `cooldown_minutes` (default 15). If several entries match, the latest end wins, and
     the cooldown is never shorter than `cooldown_minutes`. This is not a guess: the owner of
     the configuration explicitly names the limit the message is about, and Corral never parses
     times out of the provider's message. The engine still treats it like a refusal for that
     pool alone; a newer live reading for the pool ends it, and the next collection supplies
     the authoritative state. No constraint-level refusal is guessed.
   - **Retry only on request:** an early refusal is never retried automatically,
     because a worker may already have changed files or called out before hitting its limit.
     `run` exits `77`, records the cooldown, and prints the next pick, so the orchestrator
     decides. With `--replay-safe` (the caller asserts the task can run twice), `run` retries
     once on the next pick, with the same `job_id` and a new attempt number. A pin is never
     switched. A later stderr match is an ordinary child failure, with no cooldown or retry.

### 13.4 Orchestrator instructions

The orchestrator's own account is whatever the session started on; its usage shows up in that
pool's readings and the controller adjusts the other shares around it. So the recommended setup
is instructions, not tooling: the orchestrator delegates substantial work with `corral quota
run` and keeps planning, review and integration for itself. The guide has a sample instruction.

The hook (7.4) shows the advice as before, including the effective mode. Pooled mode does not
depend on it.

### 13.5 Data boundary

In pooled mode an organization account may process personal repositories, and the reverse.
This is the user's decision, and it is why pooled mode is opt-in, never inferred.

### 13.6 Trusted configuration

`run` reads launch definitions only from the user's configuration: the file given by `--config`,
or the user path defined in section 9. The ownership and writeability rule below applies both
to that file and to the quota file it references (the one that supplies `launch`). A `corral.yaml` or quota file found by walking up
from a repository never supplies `launch` blocks to `run`, so a cloned
repository cannot make `run` execute its commands. That configuration file must be owned by the
user and must not be group- or world-writable.

### 13.7 Acceptance

1. **Pooled vs separated.** The same readings as fixture 6. In pooled mode, the org pool's
   share for a personal request equals its 6.3 weight and no pool is borrowing. In separated
   mode the result is unchanged.
2. **Per-repository exception.** Global pooled with `example-org/app: separated` gives
   separated results for that repository, also when `--context` is given.
3. **`run` follows targets among runnable pools.**
   - With an unlaunchable pool, targets are computed over the launchable ones only.
   - Ten sequential picks with reservations and targets 0.6 / 0.4 choose 6 / 4 (±1).
     Repeated dry picks against unchanged history do not move the shares.
   - Eight concurrent fake launches spread within ±1 of the targets.
4. **Refusal handling.**
   - An early stderr match writes a pool-local cooldown and exits `77` with the next pick, with
     no retry. With `--replay-safe` it retries once with the same `job_id`.
   - A matched entry that names a constraint pauses the pool until that constraint's known
     reset, never another constraint's; without a usable reading it lasts `cooldown_minutes`.
   - A match after `early_exit_seconds`, or one only in stdout, is returned unchanged with no
     cooldown and no retry.
   - A shared constraint's other pools stay unblocked.
5. **Trust and exposure.**
   - Launch blocks from a repository-discovered config are ignored.
   - A group-writable user config is refused.
   - `{prompt}` without `prompt_in_argv` is refused.
   - An executable found only through a repository-relative or writable `PATH` entry is refused.
   - A pin to a pool excluded for the role, or denied for the repository, is refused; a denied
     pool never receives ordinary allocation either.
   - The child's `PATH` contains no worktree or writable entries.
   - Two `run` calls that take the lock serialise in one worktree; with separate worktrees they run in parallel.
   - Outside a git worktree, `run` refuses.
   - Stripped credential variables are absent in the child.
   - Advice output contains no argv or environment values.
6. **Exit codes** `75`–`78` for `run`'s own failures; otherwise the child's status passes
   through.

### 13.8 Run records and outcomes

`run` keeps one local record per attempt so that a user can compare pools, tools and roles by
outcome and usage. Records describe runs; they never steer them. The field list and the
commands are in the [guide](../quota.md#6-records-and-outcomes).

- **REC-01 One record per attempt.** The record is written in the reservation transaction and
  finished with it. Each attempt, including a `--replay-safe` retry, has its own record. Dry
  runs and failures before a reservation write none.
- **REC-02 Content-free.** A record holds only the listed fields: labels, sizes, digests,
  timing and usage counts. It never holds prompt or answer text, argv, environment, paths,
  session IDs or provider error text. Labels from the configuration pass the same alias check
  as every other alias. Records stay in the local Store and never enter advice, the hook, the
  aggregator or the HTTP API. A newly created state file has mode `0600`.
- **REC-03 Outcomes.** `corral quota outcome` appends a verdict. Earlier verdicts stay and the
  latest counts. An attempt without a verdict is unknown, whatever its exit status.
- **REC-04 Summary.** `corral quota runs` groups records, filters them by time and task key,
  reports the share with unknown usage and unknown outcome, and names the number of runs
  behind every usage sum. No records is an empty summary, not an error.
- **REC-05 Retention.** Records are kept for 60 days, whatever their number. Reservations and
  `assign` records are stored separately and also kept for 60 days. Run records never influence a pick.
- **REC-06 Store failure.** If the final write fails, `run` prints a fixed warning and returns
  the same status as without the failure.

### 13.9 Rules with each job

A delegated task should carry the same personal and repository rules that a native executor
brief carries (see [rules](../rules.md)), without giving a repository any say over what is
launched. The configuration is in the [guide](../quota.md#5-send-rules-with-each-job).

- **RUL-01 Off by default.** `run: {rules: off}` (the default) and `--no-rules` leave the task
  unchanged and read no rule file.
- **RUL-02 Native execution unchanged.** Quota-run rules do not change how executor briefs
  render or their prompt and rules digests.
- **RUL-03 Selection.** Rules match the role as their phase, `launch.harness` and
  `launch.tier` (default `standard`), for each candidate pool separately. With rules on, a
  launchable pool needs a harness and a tier of `small`, `standard` or `frontier`. Personal
  rules take precedence.
- **RUL-04 Text only from the repository.** Repository configuration supplies only rule text.
  The argv and the whole child environment are the same with and without it.
- **RUL-05 Placement.** Each attempt sends the selected personal and repository sections
  before the original task. A retry renders again from the original task for its own pool.
  `--preview-prompt` prints exactly the bytes the child would receive, for stdin,
  `{prompt_file}` and `{prompt}` alike.
- **RUL-06 Refuse before reserving.** A missing declared file, malformed rules, a rule line
  starting with `#`, more than 16 KiB of rendered rules, or a missing harness or invalid tier
  on any candidate causes exit 75 before reservation, even when the pin is valid.
- **RUL-07 Reported skips.** Tasks starting with `/` skip rules. Prompts passed as argv skip
  rules unless the pool sets `launch.rules_in_argv: true`, because other processes can see
  command-line arguments. Both print a note on stderr.
- **RUL-08 Modes and previews.** `personal` adds the personal overlay; `all` also adds the
  repository's `executor_brief.rules_file`, except in a read-only job (RO-04). Packaged rules are never sent. Dry runs and
  previews launch nothing and write no reservation or run record.

### 13.10 Measured usage

Pace control does not need token counts (6.2), but a user comparing tools does. A launch can
opt in to parsing the tool's own JSON output. The configuration is in the
[guide](../quota.md#7-measured-usage).

- **USE-01 Opt-in formats.** `launch.output_format` accepts only `claude-json-v1`,
  `codex-jsonl-v1`, `agy-json-v1` and `qwen-json-v1`. Without it, stdout is inherited
  and streams to the caller before the child exits.
- **USE-02 Output and status.** With a format, stdout goes to a temporary file until the tool
  exits, so that a tool that exits right after printing loses nothing. Output over 8 MiB is
  passed through raw, without usage. Stderr still streams, a quick exit is classified as
  before, and a closed stdout does not change the exit status.
- **USE-03 Answer and model.** Corral prints the last final answer, skipping commentary, and
  records an observed model only when the output identifies one.
- **USE-04 Counts.** Available token counts are recorded and missing ones are null.
  Unexpected output, unexpected statuses, timeouts and interrupts pass the raw bytes through
  once, with usage unknown. If Corral itself is terminated, buffered output is lost.
- **USE-05 Refusals in JSON.** With `claude-json-v1`, `codex-jsonl-v1` and
  `qwen-json-v1`, `refusal_patterns` are also matched against each error message
  in the JSON output, even if the tool exits 0, and never against the answer.

- **QWN-01 Format.** `qwen-json-v1` accepts Qwen Code 0.24.x output from
  `--output-format json`.
- **QWN-02 Events.** The entire stdout must be one JSON array of objects with exactly one
  `type: result` event at the end.
- **QWN-03 Success.** The result event must have `subtype: success` and `is_error: false`.
  Its non-blank `result` string supplies the answer.
- **QWN-04 Usage.** Use the result event's aggregate `usage`. Subtract optional
  `cache_read_input_tokens` from required `input_tokens` for `fresh_input`, using zero
  for the subtraction when cache is absent. The difference must be non-negative.
  Map `cache_read_input_tokens` to `cached_input`, required `output_tokens` to `output`,
  optional `num_turns` to `turns`, and optional `tokens.thoughts` under the sole
  `stats.models` entry to `reasoning`. Counts are non-negative integers. Missing optional
  counts and `cache_writes` are null.
- **QWN-05 Model.** Prefer the `model` from the `type: system`, `subtype: init` event
  if it is a safe alias. Otherwise use the sole key in `stats.models` if it is a safe
  alias. If neither identifies a safe alias, the model is null and valid counts are kept.
- **QWN-06 Fallback and errors.** Unexpected output passes through raw under USE-04.
  In an array meeting QWN-02, expose a string `result` for refusal matching if the
  result event has `is_error: true`.

### 13.11 Read-only jobs and job results

Some jobs read text an attacker may control, such as a review of an outside contribution. A
pool can declare a second command for them, and `--read-only` runs only that command. The
configuration, the guarantees and the harness check are in the
[guide](../quota.md#read-only-jobs).

Corral guarantees that only a launch the user declared as read-only is used, that a
read-only job's launch environment holds the listed basic variables plus those the user
names, and that text from the worktree is not added as instructions. The limits on the
model's tools come from the harness and its flags. A sandbox made by Corral, checking a harness's flags or version, answer
schemas, detecting changes to the worktree and secrets inside the worktree are out of scope.

`launch.read_only` holds `argv` (required), `env`, `pass_env` and `output_format`. Every other
setting comes from `launch`. `launch.argv`, `launch.env`, `launch.pass_env` and
`launch.output_format` are never used for a read-only job.

- **RO-01 Candidates.** With `--read-only`, only pools with a `launch.read_only` block are
  candidates. If none is left, or `--pin` names another pool, `run` exits 75 before reserving
  and says why. Role, repository and trust checks still apply, also to retry picks.
- **RO-02 Command.** A read-only job runs `read_only.argv`, checked and resolved by the same
  trust rules as `launch.argv` (13.2). Quota refusals are recognised from
  `read_only.output_format`.
- **RO-03 Environment.** The child's environment holds only the trusted `PATH`, `HOME`,
  `USER`, `LOGNAME`, `SHELL`, `TMPDIR`, `LANG`, `LC_*`, `TERM`, the entries of
  `read_only.env`, and the variables named in `read_only.pass_env`. `strip_env` still removes
  names. `PATH` entries from `read_only.env` pass the same trust filter.
- **RO-04 No repository rules.** The worktree may be hostile, so `rules: all` acts as
  `personal`, and the repository's `corral.yaml` and rules file are not opened. `off` and
  `--no-rules` work as before.
- **RO-05 No lock.** A read-only job does not take the worktree lock.
- **RO-06 Visible.** The run record holds `read_only: true`, and `--dry-run` shows that the
  job is read-only.
- **RO-07 Own files outside.** A read-only job exits 75 before reserving if the user
  configuration or the quota file resolves to a path inside the worktree, or the result file would be
  written inside it.
- **RES-01 Exclusions.** `--exclude POOL`, repeatable, removes that pool from the candidates
  for any job. An unknown name, or a pin to an excluded pool, exits 75 before reserving.
- **RES-02 Result file.** `--result-file FILE` writes, for any job that reserved a pool, one
  JSON object with `job_id`, `attempt`, `pool`, `role`, `task_key`, `harness`, `tier`,
  `read_only`, `started_at`, `ended_at`, `end_reason`, `exit_status`, `requested_model`,
  `requested_effort`, `observed_model` and `usage` of the final attempt. It is written as a
  private file (`0600`), replacing any existing file in one step, when `run` ends, also after
  a refusal, timeout, interrupt or spawn failure. A failed write prints a warning and does not
  change the exit status.
- **RES-03 Prompt limit.** A pool may declare `launch.max_prompt_bytes`. If the delivered
  prompt, rules included, is larger in UTF-8 bytes, that pool is not a candidate, and a pin to
  it exits 75 before reserving. The message names the size and the limit. Without the key
  nothing changes. Reason: one harness cut a 500 KB prompt at about 190 KB, kept the start,
  and still exited 0, so the task at the end was lost.

### 13.12 Model choice per job

- **MOD-01 Model list.** `launch.models`, when present, contains 1 to 64 distinct safe quota
  aliases. `launch.requested_model` is required and must be in that list. Without a model list,
  `requested_model` continues to describe the fixed command.
- **MOD-02 Placeholder.** With `launch.models`, both `launch.argv` and, if declared,
  `launch.read_only.argv` must contain `{model}` exactly once as a whole argument after the
  executable. Without `launch.models`, both commands refuse `{model}`. The existing prompt
  placeholders still work alongside `{model}`.
- **MOD-03 Candidates.** `corral quota run --model NAME` limits picks, including retries,
  to pools that list that alias and meet the other job eligibility checks. A pinned pool must
  list the alias. If no candidate supports the request, `run` explains why and exits 75 before
  reserving.
- **MOD-04 Launch and records.** In the selected command, Corral replaces `{model}` with
  the explicit choice or the selected pool's default `requested_model`. Omitting `--model`
  leaves normal pool routing in place and uses only each pool's default. Each attempt record
  and the result file report the model requested for that attempt.
- **MOD-05 Previews.** When the pool declares `launch.models`, `--dry-run` and
  `--preview-prompt` name the requested model. `--preview-prompt` reports it on stderr so
  stdout still contains only the prompt.

## 14. Reset-aware planning

For every constraint of a pool, plan through the earliest known time among its scheduled
reset, the pool's earliest unexpired banked reset that refills it, and the pool's current expected ad-hoc
reset. If dates tie, prefer the scheduled reset, then the expected reset. This horizon
replaces `T` in the pace ratio, projected quota left and exhaustion forecast, reset-proximity
bias, and borrowing surplus. It does not change provider timestamps, window rollover, or
refusal/exhaustion blocks. Shared constraints still share the same readings, burn and blocks,
but a planning input applies only to its own pool. Advice and `corral quota run` both use
these horizons without relaxing repository eligibility or pool cooldowns.

- **Banked.** Codex's live rate-limit response yields optional schema-v1
  `reset_credits: {available: int, expires_at: [ISO, ...]}`. Keep only the count of available,
  unexpired Codex rate-limit credits and their earliest 16 expiries (duplicates allowed).
  Absent means unknown. The engine uses the latest observation only, ignores elapsed
  expiries at read time, and adds any manual credits. No provider credit IDs or text are stored.
- **Expected.** A user-supplied date is treated as certain while active. Ignore it at or after
  that date, or when a later reading shows an advanced reset epoch or a usage drop for one of
  the pool's long windows, including shared constraints. Long windows are those above the
  engine's short-window threshold (360 minutes), such as weekly and monthly limits. A 5-hour
  rollover or a reading with unknown window length does not fulfill the expectation.
- **Store.** Manual bank entries and expectations are separate latest-state records keyed by
  pool. Bank adds counts for identical expiries and scopes, expect replaces the previous date, and clear
  deletes the corresponding manual record. List and planning filter expired or fulfilled
  entries at read time. Manual planning records are local to the Store, not pushed.
- **Advice.** Report the non-scheduled horizon in `why` and as `horizon_at` and
  `horizon_source` (`scheduled`, `banked`, `expected`) per derived constraint. Advice JSON
  includes `planning_horizons` when any eligible pool uses an override. Use the earlier
  horizons when setting the advice deadline. Nudge in `warnings` and `why` within
  `bank_nudge_hours` (default 24) of expiry and when the binding window is at or above
  `bank_redeem_pct` (default 90) with a banked reset available. Redemption is always manual.

**Acceptance.** An earlier expiry or expected date increases a pool's pace ratio at unchanged
burn. A credit that expires after the scheduled reset does not shorten it. The earliest active
credit wins, and a confirmed block still holds through its original deadline. An expectation
that expires or is fulfilled by an observed long-window reset no longer affects the ranking.
A routine 5-hour rollover leaves the expectation active.

### Scoped resets

Without `--refills`, a manual bank entry is a full reset, just like Codex's reported credits.
With `--refills`, the expiry can shorten only the named constraints' horizons. An optional
`--gives-back WEEKLY=SCOPED` returns the scoped constraint's contribution to a different
weekly constraint. Both IDs must be declared by the pool, and only the source is refilled.
For a scoped entry, advice nudges you to redeem when any refilled constraint is at least
`bank_redeem_pct` used or is blocked. A block on a different constraint or a pool-only
cooldown does not trigger that nudge. Expiry nudges also name what the credit refills.

Claude's OAuth collector uses the model display name to select model-scoped weekly limits
(for example, `weekly-fable` or `weekly_scoped:fable`). It prefers `percent_precise` for the
scoped allowance and joins `weekly_scoped_shares` by the original index in `limits`. A
constraint reading can carry the optional schema-v1 field `used_percent_of_weekly`, a
number from 0 to 100. It measures percentage points of the overall weekly limit, not
percent of the model allowance. Provider IDs and descriptions are not stored.

If a scoped credit is unexpired and expires before the overall weekly constraint's scheduled
reset, planning assumes the reported give-back is already available. It adds that many
percentage points to the weekly forecast until the credit expires, up to the amount used.
Multiple credits cannot return the same observed usage twice. No share means no extra
capacity. This approximation does not predict a redemption time or assume future usage is
refunded. It leaves observed usage, scheduled resets, and provider blocks unchanged. The
JSON snapshot reports any applied amount as `derived.constraints[].planned_give_back_pct`.

For example, a Fable reset refills the session (5h) and the Fable allowance and restores only
Fable's contribution to the overall weekly limit. The guide shows the configuration and the
`corral quota bank` command for it.
