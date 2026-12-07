# Provider route templates

These JSONC objects are route declarations to copy into a host's `native_routes`
mapping. Comments are guidance; remove them before loading as JSON. Set each
route id to the file stem, adjust the model, endpoint, account reference, binary,
and launch authorization, then register a matching controller profile. The
examples keep `launch_authorized: false` until the operator checks them.

- `codex`: the argv shape follows `corral.execution.coding_launcher`. The maintained
  template includes `--output-schema {schema_file}` and
  `--output-last-message {result_file}` so the harness enforces the selected
  executor result contract. Add the schema flag to previously copied routes;
  routes without it receive the schema inline in the prompt. Codex uses
  its own auth file. Configure a dedicated `runtime_home` and a narrow
  `runtime_read` grant to that file for this route; never copy its contents into
  a route or a repository. The example intentionally omits a machine-specific
  path. Confirm the minimum CLI version for the installed CLI.
- `agy-review`: API-key mode passes `GEMINI_API_KEY` through `credential_env`.
  Use a profile with only the `review` role. Verify `--plan` against your CLI;
  this flag is the template's proposed read-only review mode.
- Subscription-signed-in agy (the `native-antigravity-agy` route the standard
  profiles name) is not covered by a template. agy 1.2 and later reads its
  sign-in from the macOS login keychain first; its token file is only a
  fallback. The keychain is found through `$HOME/Library/Keychains`. A worker
  starts without `HOME` unless the route sets `runtime_home`, and the boundary
  denies `~/Library/Keychains`. Such a route cannot sign in, and in the owner's
  logged-in GUI session agy shows a "Keychain Not Found — Reset To Defaults"
  dialog (click Cancel, never Reset). Keychain access works only from that GUI
  session, not from a LaunchDaemon or an ssh session. Do not declare this route
  until its runtime home and read grants are verified on the host.
- `deepseek-review`: use an inspection-only profile with `roles: ["review"]`
  and `tools: ["inspect-packet", "report"]`. Replace `SET_HTTPS_ENDPOINT` with
  the configured API endpoint. This route gives the transport a packet, not a
  workspace. The retired-model pattern illustrates `denied_models`.
- `qwen-review`: use a review-only profile and verify its entire argv contract
  against the installed Qwen Code CLI before enabling launch. The parser accepts
  the declared stream schema, but this repository does not pin a Qwen CLI argv.

For every route, list only observed model IDs in `supported_models`. Match each
profile's `provider`, `account_ref`, model and effort to the route. Route scopes
and repository `allowed_routes` can narrow admission further.
