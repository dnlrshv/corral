# Corral documentation

Start with the [README](../README.md) for what Corral is and a quickstart.

## Guides

Route (`corral-ai`)

- [Quota routing guide](quota.md): set up collection, get advice, delegate with `corral quota run`, rules, records, measured usage and resets.

Brief (`corral-ai[brief]`)

- [Adoption guide](adoption.md): code map, `surfaces.yaml`, pre-commit hooks and CI for an existing repository.

Improve (`corral-ai[improve]`)

- [Weekly retrospective](retro.md): from telemetry to verified, human-reviewed instruction proposals.
- [Seats reference](seats.md): `seats.yaml`, the three model adapters and their security model.
- [Instruction governance](governance.md): rule registry, proposal contract, trusted-base CI gate, replay and staleness.
- [Instruction tools](instructions.md): `corral instructions lint` and `sync`.

Managed execution (`corral-ai`)

- [Managed execution](managed-execution.md): controller, service, clients, waves, verifiers and their limits.
- [Executor briefs](executor-brief.md): the typed task contract for managed coding agents.
- [Execution scoping](execution-scoping.md): which repositories and directories a route may touch.
- [Host policy](host-policy.md): blackout windows, process priority, seat caps and GitHub write modes.

Shared

- [Rules](rules.md): rule file format, merge order and the personal overlay, used by quota runs and executor briefs.
- [Security model](SECURITY.md): what Corral protects, whom it trusts and what it leaves alone.
- [Upgrading](upgrading.md): picking up a release as a pinned consumer or on a maintained service.
- [Releasing](releasing.md): how maintainers tag a release.

## Design specs

- [Quota-aware routing](specs/quota-routing.md): problem, engine formulas, acceptance fixtures and numbered requirements.
- [Menu-bar app](quota-app.md): a desktop app for quota and login status. The Corral parts and the [app](../apps/macos/README.md) for logins on this Mac (phases 1 to 3) are implemented.

## Examples

- [Demo walkthrough](../examples/demo/WALKTHROUGH.md): code-map, lineage, preflight, hook and governance examples on a small synthetic package.
- [GitHub Actions](../examples/github-actions/): telemetry rollup, weekly retro, replay and the governance gate.
- [Provider routes](../examples/routes/README.md): route templates for managed execution.
