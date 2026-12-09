# bx: identity-aware browser control plane (spec v1)

Status: contract for bx v1. This file and `bxlib/contract.py` define the behaviour. Change them together with the code and tests.

## Decision and evidence

`bx` owns identities, browser lifecycle, tab leases, account-aware reads, human handoff and performance orchestration. `bx` does not implement clicks, fills, snapshots or a DOM ref system.

| Job | Backend (pinned) | Why |
|---|---|
| Interaction (click, fill, snapshot, frames, dialogs, uploads) | `agent-browser@0.45.0` over `--cdp <port> --pin-tab` | Mature engine: OOPIF, shadow DOM, actionability, tab pinning (`tab_gone`, `tab_locked`). |
| Performance score | `lighthouse@13.7.0` Node API on a page that bx owns | The DevTools MCP `lighthouse_audit` excludes the performance category. |
| Traces, insights, heap, network, console | official `chrome-devtools` CLI from `chrome-devtools-mcp` (pin the version you verify) | Trace engine insights; attach-only through `--browserUrl`. |
| Reads (status checks) | bx native: one `Runtime.evaluate` on a leased tab | One call, typed result, no daemon. |

Verified on 2026-12-08 in a disposable Chrome: a raw `backendNodeId` taken on site A resolved to a different button on site B after a cross-site navigation. Raw DOM ids are therefore forbidden as action refs. Lighthouse 13.7 does not clear cookies by default, but it clears the whole HTTP cache and the origin's service workers and Cache Storage, and its CLI can launch a new Chrome when the port is missing.

## Layout (pack `packs/bx`)

```
.claude-plugin/plugin.json
bin/bx                              shim: exec skills/bx/scripts/bx
skills/bx/SKILL.md             lean agent instructions
skills/bx/scripts/bx           Python entrypoint, PEP 723, run by uv
skills/bx/scripts/bxlib/       Python modules
  contract.py                       data records, codes, paths
  cdp.py registry.py lock.py proc.py ensure.py lease.py read.py handoff.py driver.py cli.py onboard.py
  perf/                             lh.py trace.py summary.py
skills/bx/scripts/perf-node/   package.json, bun.lock or package-lock, lh-runner.mjs
tests/                              unit and end-to-end tests; shared fixtures in tests/fixtures/
docs/spec.md                        this contract
docs/evals.md                       summary of evaluation results (the harness is published later)
```

Python: 3.12, standard library first. Allowed third-party Python dependency: `websockets` (declared in the PEP 723 header). Tests use `unittest` and run with `uv run --quiet --no-project --python 3.12 --with websockets python -m unittest discover -s packs/bx/tests`.

## Files and environment

| Item | Default | Override |
|---|---|
| Registry | `~/.config/bx/identities.json` (mode 600) | `BX_CONFIG` |
| State dir | `~/.local/state/bx/` (mode 700) | `BX_STATE` |
| Identity selector | none (error when ambiguous or missing) | `--id SEL` or `BX_ID` |
| Run key (lease owner) | `BX_RUN`, else every explicit harness session id present, combined so that a child session with its own id and an inherited outer id stay distinct (`COPILOT_AGENT_SESSION_ID` for Copilot CLI, `PI_SESSION_ID` for pi, or a generic `AGENT_SESSION_ID`, when set; Claude Code exports none and uses the terminal session), else the terminal session (session id, its start time and the controlling tty device), else the pid and start time of the nearest ancestor that is not a shell or launcher. When none exists the command fails with `USAGE` and asks for `BX_RUN`. | `BX_RUN` |
| New profile root | `~/Library/Application Support/bx/profiles` | `BX_PROFILES` |
| Notify command | `kabu send` | `BX_NOTIFY_CMD` (argv appended: TITLE MESSAGE) |

Registry shape (see `contract.py`): `{"version": 1, "default": "<slug>|null", "identities": [Identity...]}`. Identity fields: `slug`, `cls` (`ai`, `personal`, `work`), `email`, `aliases`, `app` (absolute `.app` path), `user_data_dir` (absolute), `port`, `cdp_policy` (`always`, `on-demand`), `login_patterns` (URL regexes that mean "signed out"), `notes`. A selector matches `slug`, `email` or an alias, case-insensitive. More than one match is `AMBIGUOUS_IDENTITY`. `doctor` rejects duplicate slugs, emails, aliases, ports and data dirs.

State per identity: `<state>/<slug>/lock` (fcntl lock file), `<state>/<slug>/leases/<run>--<lease>.json` (`Lease`), `<state>/<slug>/reports/` (perf output, mode 700).

## Output contract

- Branch on the exit code. `open`, `read`, `handoff`, `release`, `up`, `down`, `lh`, `trace`, `add` and `rm` print compact text whose first token is the status code (`OK ...`, `AUTH_REQUIRED ...`); `--json` prints one JSON object (`Result.to_json()`). `ids` and `status` print one record per line starting with the slug (exit 0). `ab` prints compact agent-browser output (page lines, values, `OK`); only failures carry a status code. Keep default output short.
- Exit codes come from `contract.EXIT` by status. Never print stack traces by default; `BX_DEBUG=1` shows them.
- A command never reports success on a guess. When a read cannot prove its answer, it returns `NO_MATCH`, `AMBIGUOUS`, `NOT_READY`, `AUTH_REQUIRED` or `WRONG_ACCOUNT`.

## Safety invariants (every change, every test)

1. Never kill or quit a browser, never relaunch one that is running, and never act by application name. The only way bx ends a browser is an explicit `bx down`, which sends CDP `Browser.close` after proving the browser is the identity's configured browser and profile (it may have been started by an earlier command or by the user). A foreign browser is never closed.
2. Ownership verification of a listener: the PID that listens on `127.0.0.1:<port>` (loopback only) has the identity's exact executable and an exact `--user-data-dir` argv value equal to the canonical (realpath) `user_data_dir`. Compare parsed argv, never substrings. Reject `--headless` for registered identities. Re-verify after a launch, not only HTTP readiness.
3. `ensure` is invisible: if the browser runs and verifies, do nothing visible. Launch uses `open -n -g -a <app> --args --user-data-dir=<dir> --remote-debugging-port=<port> --no-first-run --no-default-browser-check` with no URL. Window creation, when no page target exists, uses `Target.createTarget` with `background: true`. Focus only in `bx focus` or `bx handoff --focus`.
4. Leases: a run uses only tabs that bx created for it. Never adopt a tab by URL, title, index or "active". A lease records the browser instance id (the UUID in `/json/version` `webSocketDebuggerUrl`); a different instance invalidates the lease (`LEASE_GONE`, then create a new background tab).
5. Never call `Runtime.enable` or `Network.enable` in the read path. Use `Runtime.evaluate` with `returnByValue`.
6. Never use `--password-store=basic` or `--enable-automation` on a registered identity. `--use-mock-keychain` is required on verified disposable launches: headless test mode, the perf fixture and perf baseline browsers, so macOS shows no Keychain prompt, and forbidden for real identities, which need the real keychain to keep their logins. Tests enforce both branches (`test_core_lifecycle`). Tests never run Chrome under a fake `HOME`.
7. Lighthouse and DevTools CLI runs are attach-only. A missing or unverified endpoint is an error; it never starts another browser. DevTools runs pass usage-statistics and CrUX off.
8. Tests use disposable identities (temporary `BX_CONFIG`, `BX_STATE`, user-data-dir under a temp dir, ports 9500-9599). They never touch your real profiles or their ports. Anything a test fixture attaches to or closes must first pass an ownership proof: the only loopback listener is the child it spawned, with its private `--user-data-dir`. Headless test mode (`BX_TEST_HEADLESS=1`) requires a private `BX_TEST_ROOT` (mode 700) under the macOS user temp dir; registry, state and profile must be distinct descendants of it.
9. Destructive or mutating actions (`down`, tab creation and closing) run on one verified browser connection: exact loopback endpoint, no redirects, the probed instance UUID, and the kernel-reported socket peer PID equal to the verified listener PID. Unknown facts mean no mutation.

## Commands (MVP)

| Command | Contract |
|---|---|
| `bx add SLUG --email E [--app chrome\|canary\|chromium\|/abs/App.app] [--port N] [--profile-dir DIR] [--cls personal\|work\|ai] [--alias A ...] [--default] [--adopt]` | Register an identity. Default port: first free in 9222-9299. Default profile: a fresh dir `<BX_PROFILES>/<slug>` (mode 700, with an identity marker). Refuses: Chrome's default user data dirs and anything inside or containing them, an existing non-empty dir unless its marker matches slug and email or `--adopt`, a clash of slug, email, alias (selectors are unique across all three), port or dir, malformed or blank inputs, an explicit port that is busy or whose occupancy is unknown. `personal` and `work` get `cdp_policy=on-demand`, `ai` gets `always`. Takes the registry lock only (it launches nothing); atomic write; a refused add leaves the registry bytes unchanged. `--adopt` rewrites the profile's `.bx-identity.json` marker to the new identity, atomically, and restores the old marker if the registry write fails. Before it touches the marker it persists `.bx-adoption-incomplete.json`; if the restore also fails the indicator stays, and every later add (old or new identity, with or without `--adopt`) is refused until the user reconciles the marker and deletes the indicator. |
| `bx rm SLUG [--force]` | Unregister. Takes the identity lock, then the registry lock. Refuses while that browser runs unless `--force`, which removes the entry only; never kills the browser or deletes the profile. `up` re-checks the entry under the identity lock before it launches, so a removed identity never starts. |
| `bx ids` | One line per identity: `slug cls email port state`. |
| `bx status [SEL] [--json]` | PID, exact executable, data dir match, loopback listener, instance id, Local State `user_name` (diagnostic only), leases. |
| `bx doctor` | Registry checks, dependency versions, channel overlap warning (identity app also runs a non-bx profile), CDP policy warnings. |
| `bx up SEL [--confirm]` | Ensure under the identity lock; under that lock it re-reads and validates the registry and requires the entry to equal the one it resolved (every field) before any policy check or launch. States: `ready`, `launched`, `PORT_CONFLICT`, `RUNNING_NO_CDP`, `WRONG_IDENTITY`. `work` class needs `--confirm`. Patch `Default/Preferences` `session.restore_on_startup = 1` only when no process owns the data dir. |
| `bx focus SEL` | Activate that browser instance by PID (macOS: `osascript -l JavaScript` with `NSRunningApplication.runningApplicationWithProcessIdentifier`, no Accessibility permission needed) and `Target.activateTarget` of the lease tab. |
| `bx down SEL [--force]` | `Browser.close` after ownership verification, including a browser started earlier. `always` policy needs `--force`. `release` only drops the lease: the browser and its debug port stay up until `bx down`. |
| `bx open SEL URL [--lease NAME]` | Get or create the run's lease tab (background), navigate, wait for load. Prints `OK lease=.. target=<8> url=.. title=..`. |
| `bx read SEL [URL] [--lease] [--row RE] [--value-after LABEL_RE] [--account RE] [--account-grace-ms N] [--grep RE] [--within CSS] [--expect RE] [--max-bytes N] [--wait-ms N]` | Ensure, lease, optional navigation; guards and extraction come from one synchronous page sample. A sign-in URL (identity `login_patterns` plus common sign-in paths, tested on the full URL) gives `AUTH_REQUIRED`; `--account` not visibly rendered gives `WRONG_ACCOUNT` before any value. `--row`: the record containing the match (structural row or repeated sibling; never a wrapper spanning several records); 0 is `NO_MATCH`, several records are `AMBIGUOUS` with short candidates. `--value-after`: the value after a label inside that record only (same line remainder, else next line). `--grep` cannot be combined with `--row`/`--value-after`. Without a URL the read needs a valid existing lease (`LEASE_GONE` otherwise). Default cap 2000 bytes, bounded in every status and format. |
| `bx ab SEL [--lease NAME] -- <agent-browser args>` | Run agent-browser on the verified websocket URL with `--pin-tab`, bound to the lease target. Fail-closed allowlist of tab-local commands; session, connection, tab-management and cross-site data commands are `USAGE`. |
| `bx handoff SEL [--reason TEXT] [--success RE] [--account RE] [--wait SEC] [--focus]` | Notify once (title `bx: sign-in needed`; slug, email and a sanitized URL: scheme, host, path only); a failed notifier is an error. Do not focus unless `--focus`. Poll under a short per-poll lease lock. Success needs positive evidence: the same lease generation left a sign-in URL for an http(s) non-sign-in page, plus `--success`/`--account` when given. Lease replaced or released gives `LEASE_GONE`; timeout gives `NOT_READY`. |
| `bx release SEL [--lease NAME] [--close]` | Remove the lease; `--close` closes the lease tab but never the last page target. |
| `bx lh SEL URL [--mode retained\|baseline] [--preset mobile\|desktop] [--runs N] [--with-cookies]` | perf | See Performance. |
| `bx trace SEL URL [--reload] [--ab "<agent-browser args>"]` | See Performance. |

`cli.py` owns argument parsing and dispatch. The perf package exposes `perf.lh.run(args, ctx) -> Result` and `perf.trace.run(args, ctx) -> Result`; the CLI wires them as subcommands and passes a context with the verified browser websocket URL, identity and state paths.

## Performance

- `retained` mode (default when SEL is given): authenticated, cold network, non-destructive. Python creates a background audit tab in the identity; the Node runner attaches by the verified websocket URL, disables the HTTP cache and bypasses service workers on that target only (no cache wipe), runs Lighthouse with `disableStorageReset: true` and simulate throttling, writes reports (mode 600, unique names) and Python closes the tab on every path including signals. `--warm` opts into a warm-cache run. The summary states `mode=retained cache=bypassed|warm throttling=simulate`. A sign-in final URL discards the score (`AUTH_REQUIRED`); a Lighthouse runtime error or null score is an error, never `OK`.
- `baseline` mode: a disposable headless Chrome from the same app binary over `--remote-debugging-pipe` (no TCP port), temp profile under `<state>/<slug>/tmp/` (mode 700, owner record and lock; reaped only when its owner is gone), fixed preset, `--runs N` with the median of valid runs. `--with-cookies` copies only the cookies the identity would send to the URL (`Network.getCookies(urls=[url])`), passes them to the runner off the command line, and states that in the output.
- Summary (at most 30 lines): performance score, FCP, LCP, TBT, CLS, Speed Index, top 5 opportunities by estimated savings, failed `*-insight` audits, report path.
- `bx trace`: a fresh DevTools CLI session id, attach-only to the verified endpoint, its own background audit tab, a navigation or reload trace (or the `--ab` interaction), insights projected to a compact summary (LCP breakdown, render-blocking, layout shift culprits, interaction latency when present), then stop that session and close the audit tab. Verify that no new browser process started.
- Prove in tests: a cookie sentinel and a localStorage sentinel survive both modes; a planted slow LCP image, a layout shift and a long task show up in the summaries.

## Evals

Results of the comparison studies are summarised in [evals.md](evals.md). The harness that produced them is not part of 0.1.0 and will be published later.
