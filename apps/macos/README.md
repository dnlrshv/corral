# Corral for the macOS menu bar

Shows the most urgent quota pool in the menu bar, every pool in a popover, and the
state of the logins that quota collection depends on. It is a viewer: `corral quota
serve` and `corral quota collect` keep doing the work. Signing in, renewing logins and
remote hosts are later phases of the [design spec](../../docs/quota-app.md).

## Build and install

Needs macOS 14 or later and Swift 6 (Xcode or the Command Line Tools).

```sh
apps/macos/build-app.sh            # or: --arch arm64|x86_64, --version X.Y.Z
cp -R apps/macos/dist/Corral.app /Applications/
open /Applications/Corral.app
```

The signature is ad hoc, so the app is meant for the Mac that built it. A copy that was
downloaded or sent is blocked by Gatekeeper until you allow it.

## Settings

| Setting | Meaning |
| --- | --- |
| URL | The aggregator's origin, such as `http://100.64.0.5:8787`. HTTPS, or HTTP to a loopback or tailnet IP address. |
| Read token | The value behind `aggregator.read_token_env`. Stored in the login keychain as `corral:aggregator-read`. |
| Path to corral | Empty: `corral` on your login shell's `PATH`. |
| Path to quota.yaml | Empty: Corral's default. `corral.yaml` beside it works too; other file names do not. |
| Open at login | Registers the app as a login item. |

## Development

In `apps/macos`, run `swift build` and `swift test`. `CorralQuotaKit` holds the logic and
its tests; `CorralApp` holds the views. To look at a view without running the app:

```sh
swift run CorralApp --render popover --display Fixtures/display.json \
  --check Fixtures/check.json --appearance dark --out popover.png
```

`--render` also takes `logins` and `titles`. It reads only those files, and uses neither
the network nor the keychain. The fixtures are invented.
