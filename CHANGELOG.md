# Changelog

All notable changes to Corral are recorded here, following Keep a Changelog.
Every release section must include a `### Consumer action` subsection, even when no action is required.

## [Unreleased]

### Added

- Menu-bar app: a setting to show only the icon in the menu bar. By default it still shows the most urgent pool.

### Consumer action

- None.

## [0.3.1] - 2027-01-01

The first version on PyPI. The upload of 0.3.0 failed; the code is the same.

### Consumer action

- See 0.3.0.

## [0.3.0] - 2027-01-01

### Added

- `corral quota init` finds the Claude Code, Codex and Antigravity logins on this machine and writes a working `corral.yaml` and `quota.yaml`. It never changes an existing file; `--dry-run` only prints.
- [Security model](docs/SECURITY.md) and `AGENTS.md` with the principles for changing Corral. [Rules](docs/rules.md) says which layer a principle belongs in.
- `corral quota run --model NAME` restricts routing to pools that list the model in `launch.models`. Each pool uses its configured default for ordinary jobs.
- Mapping entries `{pattern, constraint}` in `launch.refusal_patterns`: when an early refusal matches, the pool-local cooldown lasts until that constraint's `resets_at` from the newest stored reading that has one (including stale readings), bounded to the window length and never shorter than `cooldown_minutes`.
- Menu-bar quota app core support in `corral.quota`: `GET /v1/quota/display` and `display:` (`order`, `labels`) config in `quota.yaml`, `corral.quota.display` row formatting with `pool`/`diagnostic`/`exhausts_at` (with `examples/quota-display/relay.py` refactored to proxy `/v1/quota/display`), `corral quota check --json` credential status and CLI `login` metadata, `corral quota collect --force` to bypass `POLL_STATE` cooldowns, and `keychain_service` credential support for `metered-balance` and `command` collectors.
- macOS menu-bar app under `apps/macos` (Swift, macOS 14+): the most urgent pool in the menu bar, all pools in a popover, and a list of the logins that quota collection depends on. It signs in through the provider’s own command in Terminal, renews idle Claude logins once they have expired (can be turned off), and stores API keys in the login keychain. Build it with `apps/macos/build-app.sh`.
- Rows of `GET /v1/quota/display` carry `usable`, which is `false` when a pool is blocked, 100% used or out of balance.
- `poll_minutes` on `claude-oauth-usage` collectors sets the minimum time between usage reads (5 to 240 minutes, default 5), for logins whose checks get rate limited.
- Scoped banked quota resets plan around partial refills such as Claude's Fable reset. The Claude collector exposes model-scoped weekly limits and their share of overall weekly usage, which advice can count as a potential give-back without treating the whole week as reset.
- Reset-aware quota planning uses banked credit expiries and expected ad-hoc resets to steer work before quota goes unused. Codex credits are collected automatically, and `corral quota bank` and `corral quota expect-reset` manage manual planning inputs. Advice shows early horizons and redemption nudges without changing provider blocks or redeeming credits.
- Opt-in quota collection with a validated snapshot format, local observation and refusal history, provider collectors, and the `corral quota` CLI. Snapshots report reading age and confidence without changing routing.
- Quota engine and advice: `corral quota advise` ranks eligible pools by how far each is from using its quota exactly at reset (pace controller with reset-proximity bias, secondary-account borrowing and metered overflow), `corral quota assign` records routed work, snapshots include derived burn and pace fields, and `templates/quota-advice-hook.py` injects fresh advice into Claude Code sessions.
- Optional `corral quota serve` and `collect --push` for sharing quota observations and refusals across hosts, with pool-scoped writer tokens, authenticated reads, and a collector freshness endpoint.
- Opt-in pooled mode (`mode: pooled`, per-repository exceptions) and `corral quota run`, which delegates one task to the pool the engine picks: launch commands from trusted user configuration only, atomic per-host reservations, a per-worktree lock, pool-local cooldowns after early quota refusals, and retries only with `--replay-safe`.
- Local run records for `corral quota run`: one content-free record per attempt, `corral quota outcome` to record whether the work was any good, and `corral quota runs` to summarise them. Optional `launch` labels `harness`, `tier`, `requested_model` and `requested_effort`, and `run --task-key`, describe the runs.
- Opt-in personal and repository rules for `corral quota run`, with `--no-rules`, `--preview-prompt` and rule IDs in `--dry-run`.
- Read-only jobs for `corral quota run`: `--read-only` runs only a pool's declared `launch.read_only` command, with a minimal environment, no repository rules and no worktree lock, and records `read_only`. Also `--exclude POOL`, `--result-file` for the final attempt's record, and `launch.max_prompt_bytes` for harnesses that cut long prompts.
- Opt-in `launch.output_format` records measured usage for fresh sessions. Add the tool's JSON flag to `argv` to replace streaming stdout with the final answer. Quota refusals reported inside that JSON are recognised.
- `qwen-json-v1` extracts the answer, measured usage, and model from Qwen Code 0.24.x JSON output.
- `preflight.effort` config key and `corral preflight --effort`. `null` omits the parameter for models that reject it.
- Seat status `incomplete` for refusals and output-limit stops; per-seat `options.max_tokens`.
- Optional structured outputs for `anthropic-sdk` seats (`options.structured_output`), plus `options.effort`; replies are rendered back into the existing text contracts.
- `corral instructions lint`: deterministic checks for agent instruction files (caps emphasis without a reason, repeated exclamation emphasis, retired model IDs, thinking scaffolds, numeric word caps, history narratives, migration-relative phrasing, grader vocabulary, dead paths, dead make/package-script targets, skill trigger-description bloat), with suppression comments, JSON output and the `instructions-lint` pre-commit hook.
- `corral instructions sync`: repo-scope managed pointer blocks, digest-based edit protection, check/dry-run reports, and byte-preserving atomic writes. The command is opt-in.
- Repo instruction sync mirrors skills byte for byte with executable bits, provenance-based drift protection, optional relative symlinks, and explicit pruning of owned extras and orphans.
- Typed, versioned executor briefs (`corral-executor-brief-v1`) with goal, sources, numbered acceptance criteria mapped to verification commands, reasoned constraints, scope and a structured result contract; submitted as `brief` through the client, service and `corral-agent submit --brief`.
- A rules layer (`corral.rules`): packaged generic defaults, a repository rules file declared by `executor_brief.rules_file` in `corral.yaml`, and a personal overlay outside any repository (`CORRAL_OVERLAY_FILE`, default `~/.config/corral/overlay.yaml`), merged in that order and rendered as constraints.
- `corral rules show`, `corral executor-brief check` and `corral executor-brief render`.
- Profile `tier` (`small`, `standard`, `frontier`) controlling the prompt budget and rule applicability.
- `brief.json` and `result.brief` records: brief and rules digests, prompt digest, and a per-criterion assessment of the executor's structured result.
- Executor-brief and rules documentation covering the contract, rendering, policy, overlay setup and migration.

### Fixed

- `corral quota run` no longer cuts answers off at 64 KB when `launch.output_format` is set and the tool, such as Qwen Code, exits right after printing.
- Missing optional dependencies now point to Brief or Improve by command. Preflight reports when it cannot load PyArrow to read code-map modules.
- The OpenAI-compatible seat adapter no longer follows redirects, which would have sent its bearer token to the new address.
- Preflight reads the model's text blocks by type, so responses that begin with thinking blocks no longer fail.
- The prompt and validator agree on the `surfaces_in_scope` cap (8); both read it from one constant. Over-cap lists are truncated to their cap instead of failing the brief.

### Changed

- The package is published on PyPI as `corral-ai`, because PyPI refuses `corral` as too similar to an existing project. The command, the Python import and the repository are still called `corral`.
- Optional modules are installed by name: `corral-ai[brief]`, `corral-ai[improve]` or `corral-ai[all]`. The base package (quota routing and managed execution) no longer installs `pyarrow`. A command whose module is missing says which one to install. `query`, `preflight` and `memory` still work.
- The README leads with quota routing and describes the other parts as optional modules. Quota collection, advice, aggregation, pooled mode and `run` remain opt-in.
- Run records are kept for 60 days instead of the newest 5,000. Routing reservations and `corral quota assign` records, which were never deleted, are now removed after 60 days too. Finishing a job reads its record faster when there are many.
- `corral quota collect` uses only your own configuration or `--config PATH`, never a `corral.yaml` found in the current directory or its ancestors, because a command collector there could run anything.
- Quota commands that load configuration now use `--config` first, then the user's configuration, then repository discovery. Lookup errors list the locations checked and suggest `--config`. `corral quota run` still uses only the explicit or user configuration.
- Quota configuration ignores `profile_pools` and emits one stderr warning per load. A later release will refuse the key.
- A refused or truncated preflight response falls back to the deterministic brief without a second call, with `fallback_reason` `llm_refused` or `llm_truncated`.
- The default `preflight.max_tokens` is 16000 (was 1500), because thinking counts toward the limit.
- Preflight requests the brief with structured outputs (`output_config.format`, a JSON schema) and writes the same YAML brief file from the parsed result. The prompt no longer dictates YAML formatting, and the one-shot retry that replayed an invalid reply is removed: an invalid response falls back to the deterministic brief after one call.
- Preflight's SDK requires `anthropic>=0.88`, supplied by `corral-ai[brief]`.
- The default preflight model is `claude-haiku-5-5` (was `claude-haiku-4-5-20251001`), sent with `effort: low`.
- Retro prompts ask for one plain rule sentence with its reason and no longer describe scoring; prompts state the configured evidence floor.
- Proposal rule lines render as `- <statement>`; `modality` is kept in the registry only.
- `retro.max_tokens` defaults to 16000 and now also bounds verifier calls (previously fixed at 1000); `retro.verification_timeout_s` and `retro.drafting_timeout_s` default to 900.
- The default executor result schema is `corral-executor-result-v1` (per-criterion status and evidence, commands run with exit codes, files changed, open questions, blockers) instead of an open object. A task's own `result_schema` still overrides it.
- The maintained Codex argv contract passes `--output-schema` alongside `--output-last-message`.
- Native prompts are rendered by the controller into `context.json`; the adapter writes them verbatim.
- Documentation: the README is shorter and groups the parts as Route, Brief, Improve and Managed execution. `docs/quota.md` is the single quota routing guide and replaces `docs/quota-advice.md` and `docs/quota-collection.md`; the design spec moved to `docs/specs/quota-routing.md`; the managed-execution details moved to `docs/managed-execution.md`; `docs/README.md` indexes every page.

### Removed

- Removed the undocumented `corral-usage` command.

### Consumer action

- Uninstall `corral` before you install `corral-ai`, because both provide the same commands. In requirement lines such as `corral @ git+https://…`, change the name to `corral-ai`.
- Install `corral-ai[brief]` for code maps, lineage and preflight, or `corral-ai[improve]` for telemetry, the retrospective and governance staleness. A plain `corral-ai` install no longer includes `pyarrow`.
- If you ran `corral quota collect` from a directory with its own `corral.yaml`, pass `--config PATH` or move the file to `~/.config/corral/`.
- Repositories that set `preflight.max_tokens` explicitly to a small value should raise it before moving to a thinking model. Telemetry consumers that enumerate `fallback_reason` values should accept `llm_refused` and `llm_truncated`.
- Upgrade the `anthropic` package in environments that use Preflight. A `preflight.model` override must name a model that supports structured outputs. Code that imported the internal preflight retry module or YAML parser must switch to `corral.preflight.contract`.
- To keep Claude Haiku 4.5, set `preflight.model: claude-haiku-4-5-20251001` and `preflight.effort: null`, because that model rejects the effort parameter. Briefs on the new default can end with `fallback_reason: llm_refused` when a safety classifier declines; the brief then falls back as it does when the model is unavailable.
- Existing `- **MUST** ...` lines from earlier proposals stay until edited; rewrite them by hand if wanted. Registry entries need no change.
- Endpoints that cap output below 16000 tokens: set `options.max_tokens` on those seats, or set `retro.max_tokens`.
- Code that switches on `SeatStatus` values must handle `incomplete`.
- None. The command and hook are opt-in; add `- id: instructions-lint` to `.pre-commit-config.yaml` to enable the hook.
- Optional but recommended: submit briefs instead of bare objectives; objective-only native dispatches continue with a recorded warning until a repository sets `executor_brief.legacy_objective: refuse`. Codex routes copied from the template should add `"--output-schema", "{schema_file}"` to their argv to have the harness enforce the result shape; without it the result is requested in the prompt and assessed, not enforced. Set `tier` on configured profiles whose budget should differ from `standard`. Protocol and store schema remain at version 1.

## [0.2.1] - 2026-09-28

### Fixed

- PR inspection exports use the unique merge base through the PR head for changed paths and the diff, excluding unrelated changes on an advanced base branch.
- Pre-launch refusals record a bounded, redacted reason for permission, value, and OS errors.

### Consumer action

None. Inspection packets now contain only the PR's own changes.

## [0.2.0] - 2026-09-28

### Added

- Optional service blackout windows, per-host process priority, and host-wide seat caps with status and validation.
- GitHub dry-run Store records for advisory reviews, repair branch pushes, and merges.
- Optional per-route `allowed_repositories`, `allowed_workdirs`, and `max_packet_bytes` controls, with service validation and a bounded inspection packet default.
- Shared hardened Git configuration for inspection, candidate export, and repair object operations.
- Optional route CLI version gates, model denials, repository route allowlists, and service-wide provider concurrency budgets.
- Provider route templates and native output provenance in result records and service status.

### Changed

- GitHub publication now defaults to dry-run. Live advisory COMMENT reviews require `github_post_mode: comment`; repair pushes additionally require `allow_repair_push: true`, and merges require `allow_merge: true` in the coordinator or merge CLI config.
- Seat process environments remove credential-shaped variables (names ending in `_TOKEN`, `_KEY`, `_PAT`, `_PASS`, `_PASSWD` or `_CREDENTIALS`, containing `_SECRET` or `PASSWORD`, `AWS_*`/`ANTHROPIC_*`/`OPENAI_*`, and agent sockets such as `SSH_AUTH_SOCK`) unless the native route declares them in `credential_env`. Deterministic workers and non-native verifiers have no route declaration, so they never receive such variables, including ones passed in a task's `env`.
- Git subprocesses for inspection, candidate export and repair run without inherited credential variables. They keep only the SSH agent and tokens a caller passes explicitly.
- `allowed_repositories` entries must be repository profile names; values containing `/` or `:` (remote slugs) are refused.
- Native CLI version probes run under the demonstrated worker boundary before model launch; over-budget provider work remains queued.

### Fixed

- Packet-only inspection routes can verify HTTPS endpoints: the interpreter's public TLS trust store is now readable inside the boundary. Before this fix, the generic `*.pem` secret denial also blocked the CA bundle, so every inspection request to an HTTPS provider failed certificate verification. Earlier live proofs of the inspection path used synthetic, zero-inference fixtures and did not exercise a real provider call. Transport errors now name the underlying reason class (for example `URLError(SSLCertVerificationError)`). No consumer action is required.
- Route scope is checked at service admission and again before native launch, including resolved checkout paths.

### Consumer action

Declare every credential a native route needs in `credential_env` and provide it through the controller's private credential configuration. Set route scopes before enabling implementation or repair lanes. Consumers that relied on inherited credential variables must update their route declarations. A deterministic worker or non-native verifier that needs a credential must now run through a native route that declares it. A route with `allowed_workdirs` refuses tasks that carry no workspace. The new route, repository, and service fields are optional; set `version_argv` when using `min_cli_version`, and align provider names across profiles and budgets. **Consumers relying on default GitHub publication must set `github_post_mode: comment` explicitly.** To continue repair branch publication, set per-repository `allow_repair_push: true`; to continue merges, set `allow_merge: true` in the coordinator or merge CLI config. For standalone advisory publication, pass `--post-mode comment --allow-network`. Otherwise these writes create dry-run Store records only. Run `corral-service validate` on each execution host before enabling priority tools. Protocol and store schema remain at version 1.

## [0.1.0] - 2026-09-27

### Added

- Initial repository toolkit: code map and lineage, surface hooks, preflight briefs, agent memory, telemetry, governed retrospectives, and instruction governance.
- Optional managed execution with a maintained service, local and authenticated remote clients, durable recovery, owner fencing, explicit profiles, usage observation, and guarded advisory publication (#1).
- Finite waves through the maintained service, including named plans, capacity and workspace fences, generation-aware reconciliation, and artifact handoffs (#3).
- Service repair pipeline with admission checks, candidate-bound publication, durable intents, and authenticated readback (#2).
- Protocol and store schema version 1, machine-readable version commands, request compatibility checks, and a documented release and consumer pickup process.

### Changed

- Wave admission now returns its record while service ticks advance the wave; source-checkout clients require explicit development mode (#3).
- Route binaries execute by their declared path, preserving virtual-environment selection (#4).

### Fixed

- Dead launcher reconciliation settles eligible work without leaving a permanent workspace fence; launch marks use compare-and-swap (#4).
- Native verifier reconciliation applies the verifier boundary; handoff Git operations stay pinned to the registered checkout (#4).

### Consumer action

Pin protocol 1; no config changes are required for this release. Pin the release tag and exact Corral commit, compare the `commit` and `protocol` fields from `corral-service version` at startup, and run the read-only `corral-service validate` before cutover. Follow [the pickup procedure](docs/upgrading.md). If a consumer uses the earlier wave action, account for its admission-only behavior described above.
