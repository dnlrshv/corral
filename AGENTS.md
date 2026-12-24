# Working on Corral

Instructions for AI agents and people changing this repository. Projects that use Corral
have their own.

## Principles

1. **General.** Corral works for any repository, provider and machine. Project names,
   sensitive paths, model choices and house rules belong in the user's configuration or the
   using repository, never in code, defaults, tests or docs.
2. **Lean.** Prefer extending what exists to adding a command, a file or a setting. Delete
   what is replaced. Handle what really happens; skip the case nobody will meet.
3. **Each group stands alone.** Route, Brief, Improve and Managed execution do not need each
   other ([overview](README.md#parts)).
4. **Say what is known.** A stale, estimated or missing reading is shown as such. Do not
   guess a value or hide a failure.
5. **Spec first.** Change the spec or doc, then the code. Tests check the spec.

## Security

Read [docs/SECURITY.md](docs/SECURITY.md) before touching launching, credentials, the HTTP
API or anything that reads a repository. It also says what is *not* a threat here: do not
add protection against those cases, and do not report them in a review.

## Public repository

Everything here is public, including history. Never commit tokens, account or session ids,
host names, home paths, email addresses or names of private projects. Use invented names in
examples and tests.

## Checks

```bash
ruff check .
python -m pytest -q
cd apps/macos && swift build && swift test   # macOS app only
```

A user-visible change gets a line in `CHANGELOG.md`.
