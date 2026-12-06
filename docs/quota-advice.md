# Quota advice (M2)

`corral quota advise` turns the stored quota readings into a ranked share of work per pool, as
designed in [quota-routing.md](quota-routing.md) section 6. It reads the local Store written by
`corral quota collect` and changes nothing on its own: chat orchestrators read the advice, and
automatic dispatch (M4) will use the same engine.

```sh
corral quota advise                              # text, for an agent's context
corral quota advise --role review --format json  # JSON, for programs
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
- Only a provider-confirmed refusal (`corral quota refusal`, or a live `provider_exhausted`
  reading) blocks a pool. A stale 100% reading never does.

Base shares come from `corral quota assign` records, decayed with a 24-active-hour half-life
(idle gaps count as at most one hour). Without assignments every pool starts from its prior
(`prior_weight`, default equal). Successive calls move at most half way per 15-minute tick
towards the new target, so the advice does not flap; calls within one tick return the same
targets.

`role_preferences` multiply a pool's weight for one role; `0` makes a pool ineligible for that role.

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

## Claude Code hook

[`templates/quota-advice-hook.py`](../templates/quota-advice-hook.py) prints the advice at
session start and again on a prompt only when the ranking changed or the advice expired. It
maps the session's git remote to `--repo`, takes extra arguments from `CORRAL_QUOTA_HOOK_ARGS`
(for example `--config /path/corral.yaml`), and prints nothing on any error. Pair it with an
instruction line such as:

> Before delegating to another agent or model, run `corral quota advise --role <role>` and
> follow it. Do not rely on remembered quota conclusions.
