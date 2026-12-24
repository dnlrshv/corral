# Security model

What Corral protects, whom it trusts and what it leaves alone. It exists so that people and
AI agents put care where it matters and do not harden against cases that do not apply.

## Setting

Corral runs on a developer's own machines, under their own account, with their own logins.
There is no multi-tenant service. The HTTP API is for a few machines of one owner or team on
a private network.

## What matters

| Protect | Because | How |
| --- | --- | --- |
| Credentials | A leaked login spends money and opens other systems. | Corral keeps them out of its messages, records, command lines and prompts, reads them at the point of use and sends them only to the endpoint they belong to. A child's own output passes through unchanged, so treat it as possibly sensitive. |
| What gets executed | `corral quota run` and command collectors start commands with the user's rights. | `run` and `collect` use only the user's own configuration or a file named with `--config`, never one found in a repository. `run` also refuses files that others can write ([13.6](specs/quota-routing.md#136-trusted-configuration)). Name only files you trust. |
| Task content | Prompts and answers can be private. | Quota run records hold labels, sizes, digests and counts, never content. Session capture for the [retrospective](retro.md) is separate and only runs if you add its hook. |
| The judge | A change must not weaken the check that judges it. | The optional governance gate runs its validator from the base branch and reads the change as data ([governance](governance.md#trusted-base-gate-topology)). |
| Quota readings | Wrong readings send work to the wrong place. | Beyond loopback the API needs a read token and at least one writer, each with its own token and pools. Only the basic health check is open. Use HTTPS or an encrypted private network. |

## Whom Corral trusts

- **Trusted:** the user, their configuration files, the installed Corral, the provider CLIs
  they installed, and other programs running under their account.
- **Not trusted:** the content of repositories, pull requests, model output, provider
  responses and anything a network peer sends. It is data: validate its shape, bound its
  size, never execute it.

A delegated agent has the rights that the user's launch command gives it. Corral does not
sandbox it. [Read-only jobs](quota.md#read-only-jobs) limit its tools, with the limits
described there.

## Not threats here

Do not add code, checks or review findings for:

- an attacker who already runs code as the user, or is root;
- the user deliberately misusing their own configuration;
- a provider lying about its own usage numbers;
- anything whose only consequence is a retry, a delay, a clear error or a slightly wrong
  quota estimate, such as an unlikely race or a hand-edited database.

The test is what is lost. A leaked credential, an unintended command or lost work always
deserves care, also when an ordinary mistake, a corrupt file or a rare race causes it.

## Report a vulnerability

Use **Report a vulnerability** on the repository's Security tab. Please do not open a public
issue.
