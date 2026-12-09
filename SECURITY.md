# Security

## Report a vulnerability

Report privately through GitHub: open the repository's **Security** tab, then **Report a vulnerability**
(GitHub security advisories). Please do not open a public issue for a security problem.

Include what you found, how to reproduce it, and the version or commit. We aim to reply within a week.

## Scope

- The `ak` tool, the installers and the CI workflows.
- Every pack in `packs/`. The `kabu` pack is a synced copy; we pass reports on to its upstream.

## Rules this repo keeps

- No secrets in git. Credentials live in `~/.config/secrets/*.env` (mode 600) or a tool's own config folder.
- Scripts that write or send need an explicit flag or confirmation. Read access is the default.
- `ak check` scans for emails, Slack ids and private-overlay terms before a change merges.

If you find a secret in the history, report it the same way so it can be rotated and removed.

## Threat model: bx

bx drives real, signed-in Chrome profiles. Know what that means:

- A browser started with remote debugging listens on a loopback port without authentication. Any process running as
  you on the same machine can use a running identity's port to read its cookies and pages. Use dedicated Chrome
  profiles for bx, not your everyday one.
- Run `bx down` when you are done so no identity stays reachable. Nothing stops a browser for you: releasing a lease
  or finishing a task leaves the browser and its port running until `bx down`.
- Identities that hold your own accounts (`personal`, `work`) start on demand by default. That decides when bx
  launches them, not when they stop.
- bx only drives a browser it proved is the configured one: the loopback listener must be the configured app,
  profile directory and instance for that identity. That is proof of the configured browser, not that bx started it,
  and it never closes one that fails the proof.
- Disposable test browsers use a mock keychain; real identities never do.

Reports about weaknesses in these guarantees are in scope.
