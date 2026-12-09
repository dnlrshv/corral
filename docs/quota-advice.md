# Quota advice (M2)

`corral quota advise` turns the stored quota readings into a ranked share of work per pool, as
designed in [quota-routing.md](quota-routing.md) section 6. It reads the local Store written by
`corral quota collect` and changes nothing on its own: chat orchestrators read the advice, and
automatic dispatch (M4) will use the same engine.

```sh
corral quota advise                              # text, for an agent's context
corral quota advise --role review --format json  # JSON, for programs
corral quota advise --format bundle              # JSON with the advice and its text (hooks)
corral quota advise --repo example-org/app       # context from contexts.repositories
corral quota advise --context ctx-2              # explicit context
corral quota advise --pin pool-d                 # honour a pin; reports the opportunity cost
corral quota assign pool-a --size 2 --role implementation   # record routed work
corral quota snapshot --json                     # readings plus derived burn/pace per constraint
```

## How the ranking is computed

For every eligible pool the engine estimates the burn of each constraint from its reading history
(current reset epoch, capped plateaus excluded, blended with earlier epochs or the window average),
then computes the pace ratio `m = remaining / (burn × hours to reset)`.

- A pool above 1 is on pace to leave quota unused and gets more work; below 1 it is running out
  early and gets less. The tightest weekly or monthly constraint binds.
- A nearly used 5-hour window scales the pool down until it resets.
- When every pool has spare capacity, pools that reset sooner are preferred, more strongly as a
  still-under-used pool nears its reset.
- An account whose `home_contexts` exclude the request's context is *borrowed*: it only receives
  the share its home work is not on pace to use. If no home pool is available it is used anyway,
  with a `borrowed_without_surplus` note.
- Metered pools receive only the share that subscriptions cannot sustain.
- Only a provider-confirmed refusal blocks a pool: `corral quota refusal`, or a
  `provider_exhausted: true` reading, which holds until that window resets or a newer reading
  explicitly reports `false`. A 100% reading without that flag lowers the weight but never blocks.
- A constraint shared by several pools (for example an account-wide weekly limit) is evaluated
  once from every pool's readings, and its refusals and exhaustion apply to all of them.
- A reading whose window has since reset counts as a fresh window (estimated) when the window
  length is known, and as unknown otherwise. One pool's unreadable stored data marks only that
  pool unknown.

Base shares come from `corral quota assign` records, decayed with a 24-active-hour half-life
(idle gaps count as at most one hour). Without assignments every pool starts from its prior
(`prior_weight`, default equal). Each 15-minute tick moves at most half way towards the new
target, starting from the actual routed split (or, with no routing records, from the last
published advice), so the advice does not flap. Calls within one tick return the same targets
with the same deadline, unless that deadline passed, a non-scheduled horizon changed, or the
eligible or blocked pools changed.

`role_preferences` multiply a pool's weight for one role; `0` makes a pool ineligible for that role.

Advice reads up to 30,000 readings per pool: about 104 days at a 5-minute collection cadence,
enough for burn priors from three earlier monthly windows.

## Plan around an early reset

If you have a banked reset, advice aims to use the pool's quota by its earliest credit expiry
when that comes before a scheduled reset. Codex credits are read automatically from the most
recent observation. Add credits manually for providers that do not report them:

```sh
corral quota bank pool-a --expires 2026-12-08T18:00:00Z --count 2
corral quota bank --list
corral quota bank pool-a --clear
```

`bank --list` shows active manual entries as pool, expiry, and count, followed by any scoped
refills and give-back mapping. To see reported Codex
credits, look at `reset_credits` in `snapshot --json`. Clearing the bank does not change what
Codex reported. Advice nudges you to use remaining quota before a credit expires and to redeem
when the binding window is nearly used up. Corral never redeems a credit for you.

For a partial reset such as Claude's Fable reset, name only the constraints that refill.
Map the Claude collector's `weekly-fable` window to your scoped weekly constraint first.
For a fictional pool named `example-claude`:

```sh
corral quota bank example-claude --expires 2027-03-09T07:59:00Z \
  --refills example-team:5h,example-team:fable-weekly \
  --gives-back example-team:weekly=example-team:fable-weekly
```

The expiry can shorten the 5-hour and Fable horizons, not the whole week's. When the expiry
is earlier than the weekly reset, the forecast provisionally adds back Fable's reported
share of weekly usage until the credit expires. This is planning capacity, not a change to
live usage or blocks. Advice names what the scoped credit refills and nudges you to redeem
only when one of those constraints is nearly used up or blocked. After redeeming your last
manual credit, clear it with `corral quota bank example-claude --clear`. Clear removes all
manual credits for that pool, so re-add any that remain. See the configuration example in
[quota-routing.md](quota-routing.md#scoped-resets).

If an extra reset is expected, record its time so advice can steer work toward quota that would
otherwise go unused:

```sh
corral quota expect-reset pool-a --at +12h
corral quota expect-reset --list
corral quota expect-reset pool-a --clear
```

Expectations accept timezone-qualified ISO timestamps and relative minutes, hours, or days.
An expectation stops applying when its time arrives or a later reading shows that one of
the pool's long windows reset. A long window exceeds 360 minutes, as weekly and monthly
limits do. A routine 5-hour reset leaves the expectation in place. Neither planning input
lifts a provider block. Check `derived.constraints[].horizon_at` and
`horizon_source` in the JSON snapshot to see what governed each constraint.

## Engine settings

All optional, under `engine:` in `quota.yaml`:

| Key | Default | Meaning |
| --- | --- | --- |
| `lambda` | 0.2 | Floor on a pool's base share, as a fraction of its prior |
| `gamma_base`, `gamma_max` | 0.5, 1.0 | Reset-proximity bias strength, far from and near reset |
| `gamma_ramp_fraction` | 0.25 | Final fraction of the window over which the bias ramps up |
| `eta` | 0.5 | Damping: fraction of the way to move per tick |
| `damping_tick_minutes`, `damping_memory_minutes` | 15, 60 | Tick length; how long a published target is remembered |
| `m_soft_clip` | 10 | Pace ratios are soft-clipped into (1/10, 10), keeping their order |
| `a_min` | 0.05 | Weight factor for a pool whose 5-hour window is used up |
| `borrow_delta_floor` | 0.2 | Minimum surplus margin before a secondary account is borrowed |
| `share_half_life_active_hours`, `share_idle_gap_hours` | 24, 1 | Memory of routed work |
| `blend_hours` | 3 | Hours of current-epoch samples before the fit fully replaces the prior |
| `bank_nudge_hours` | 24 | Warn when a banked credit expires within this many hours |
| `bank_redeem_pct` | 90 | Nudge to redeem when the binding window (full reset) or any refilled window (scoped reset) is at least this percent used |

## Claude Code hook

[`templates/quota-advice-hook.py`](../templates/quota-advice-hook.py) prints the advice at
session start and again on a prompt only when the ranking, blocked pools or warnings changed or
the advice expired or now expires sooner, tracked per session. It makes one `advise --format bundle` call with a
20-second limit, maps the path of the session's git remote to `--repo` (never its host or
credentials), takes extra arguments from `CORRAL_QUOTA_HOOK_ARGS` (for example
`--config /path/corral.yaml`), and prints nothing on any error. Pair it with an
instruction line such as:

> Before delegating to another agent or model, run `corral quota advise --role <role>` and
> follow it. Do not rely on remembered quota conclusions.

## Pooled mode and `corral quota run`

Set `mode: pooled` to treat every account as home for every repository (no borrowing). Add
`contexts.mode_by_repository` for exceptions. Give pools a `launch` command (in your own
`~/.config/corral` configuration only) and delegate with:

```sh
corral quota run --role implementation -- "Fix the failing test in tests/test_x.py"
corral quota run --prompt-file task.md
corral quota run --dry-run -- "..."            # show the pick, launch nothing
```

`run` picks the pool with the largest gap between its target and recent routed work, reserves
it atomically, runs the launch command in the current worktree (holding a worktree lock) and
returns the task's exit status. A quick non-zero exit whose stderr matches the pool's
`refusal_patterns` puts that pool on a short cooldown and exits `77`. It retries on the next
pool only with `--replay-safe`. Exit codes: `75` no launchable pool, `76` launch failed, `77`
refused, `78` timeout. See [quota-routing.md](quota-routing.md) section 13.
