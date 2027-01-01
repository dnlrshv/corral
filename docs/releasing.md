# Releasing Corral

Release tags are annotated `vX.Y.Z` tags on the merge commit. The tag and GitHub release are created only after that merge has passed required CI.

## Versioning rules

`corral/protocol.py` defines the execution protocol and SQLite store schema versions. Follow its protocol-break definition when changing requests, responses, supported commands, or execution configuration. Additive optional fields do not require a protocol bump. Bump `STORE_SCHEMA_VERSION` for a store schema change that needs a new runtime. Within 0.x, bump the package minor version when either integer changes or an intentional consumer-facing behavior change requires config migration; otherwise bump the patch version. Keep the versions in `pyproject.toml` and `corral/__init__.py` equal. The 0.2.0 route-scoping changes keep both integers at 1, but credential environment scrubbing requires consumers that inherited credentials to declare them, so they are staged as a minor release. The orchestrator updates package version files during release preparation.

## Checklist

1. Prepare a `CHANGELOG.md` section with Added, Changed, Fixed, and **Consumer action**. State exact compatibility and pickup work, including when no consumer changes are required.
2. Refresh `corral/instructions/data/model_ids.yaml` against the provider deprecation data and update `as_of`, because every model finding reports the snapshot date. Bump the package version in both files, and bump protocol or store schema versions when their contracts change. Run the version commands and tests.
3. Merge only after required CI is green. Record the exact merge commit SHA.
4. Create an annotated tag `vX.Y.Z` on that merge commit and publish it. Create a GitHub release for the tag with the corresponding CHANGELOG section as its body.
5. Publishing the GitHub release starts `.github/workflows/publish.yml`, which checks that the tag matches the package version and uploads `corral-ai` to PyPI through trusted publishing, so there is no token to store (PyPI trusts this repository, `publish.yml` and the `pypi` environment). Check the result with `uvx --from corral-ai==X.Y.Z corral version`. PyPI never accepts the same version twice: fix a bad release with a new version.
6. Notify consumers by opening a pickup issue in each registered consumer repository. Include the tag, SHA, protocol minimum, Consumer action, and a link to [the upgrade procedure](upgrading.md).

Never tag a pre-merge candidate or advertise a release before the tag and release exist.
