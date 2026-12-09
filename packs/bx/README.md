# bx

Browser control for coding agents. Status: preview 0.1, macOS only.

## What it is

`bx` gives an agent a browser that is already signed in. Each email identity (for example `personal` or `work`) has its own Chrome profile and debug port. The agent asks for what it needs and gets a short, typed answer.

- Sticky signed-in profiles, one per email identity.
- Typed, low-token page reads: `bx read personal URL --row "Order 1042"` returns `OK ...`, `NO_MATCH`, `AUTH_REQUIRED` and so on, never a guess.
- Safe ownership checks: bx only acts on a browser it proved belongs to the identity. It never kills a browser; `bx down` closes a verified one gracefully, and only when you ask.
- Sign-in handoff: when a page needs a login, bx notifies the human and waits.
- Lighthouse scores and DevTools traces on the same profile.
- Compact driving of [agent-browser](https://github.com/vercel-labs/agent-browser) for clicks and fills (`bx ab`).

## Why

Agents that launch a fresh browser lose logins, leave stray windows, and burn tokens on whole snapshots. They also kill or reuse the wrong browser. bx keeps one verified browser per identity and keeps output small. See [docs/evals.md](docs/evals.md) for measured results.

## Requirements

- macOS 13 or later.
- Google Chrome, Chrome Canary or Chromium.
- [uv](https://docs.astral.sh/uv/) (runs bx with Python 3.12 and `websockets`; uv fetches both).
- Node 22.19 or later (22 LTS or 24) and bun, needed for `bx lh`, `bx trace` and `bx ab`. Native `bx read`, `open`, `handoff` and the identity commands need neither. agent-browser 0.45.0 is fetched through `bunx`. Lighthouse dependencies are cached on the first `bx lh`.

Run `bx doctor` to check.

## Install

**Claude Code or Copilot CLI (plugin).** Type these in the agent, not in a shell:

```text
/plugin marketplace add ai-agentics/agentkit
/plugin install bx@agentkit
```

The agent can then run `bx`: Claude Code puts the plugin's `bin/` on the agent's PATH, and in Copilot CLI the skill calls `<skill base>/../../bin/bx`. This does not put `bx` on your own terminal PATH.

**Terminal, pi and other harnesses.** Clone the repo and run `./install.sh` first. It installs uv and Task and the `ak` tool. Then run `ak link`, which links `bx` to `~/.local/bin/bx` (make sure that dir is on your PATH) and the skill into your harness. Plugin (marketplace) users do not need `ak` at all.

Check with `bx doctor`.

## Quick start

The email and URLs below are placeholders. Use your own.

```sh
bx add personal --email you@example.com --default   # register an identity (once)
bx open personal https://example.com/orders         # starts the browser invisibly, opens your lease tab
# if it prints AUTH_REQUIRED, ask the human to sign in on that tab:
bx handoff personal --reason "sign in to example.com"
bx read personal --row "Order 1042"                 # typed read on your lease tab
bx release personal
bx down personal                                    # close the browser when you are done (see Safety model)
```

Notes:

- `bx up personal` only starts the browser (invisibly, with one background window). It creates no lease tab, so use `bx open` or `bx read URL` first; `handoff` waits on a lease.
- `bx handoff` notifies you with `kabu send` by default. Set `BX_NOTIFY_CMD` to another command (bx appends a title and a message). If the notifier fails, the handoff reports an error.
- `bx add` picks the first free port in 9222-9299 and a fresh private profile dir at `~/Library/Application Support/bx/profiles/<slug>` (override the root with `BX_PROFILES`). It refuses a dir that already holds a browser profile unless `--adopt`, and Chrome's own default data dir, which Chrome 136+ blocks for remote debugging. Other options: `--app chrome|canary|chromium|/abs/App.app`, `--port N`, `--profile-dir DIR`, `--cls personal|work|ai`, `--alias A`.
- Remove an identity later with `bx rm SLUG`. It refuses while that browser runs unless `--force`; it never kills the browser and keeps the profile.
- The registry is `~/.config/bx/identities.json` (mode 600) and state is `~/.local/state/bx`; override with `BX_CONFIG` and `BX_STATE`.
- Each agent or terminal session gets its own lease automatically: bx keys it on a harness session id when the harness exports one, else on the terminal session (session id plus tty), else on the agent process. If none can be found, bx stops with `USAGE` and asks you to set `BX_RUN=name`. Set `BX_RUN` also to share one lease between sessions on purpose.

## Commands

| Command | Does |
|---|---|
| `bx add SLUG --email E` / `bx rm SLUG` | Register or remove an identity. |
| `bx ids` / `bx status [SEL]` | List identities, or show one browser's facts. |
| `bx doctor` | Check registry, dependencies and overlap. |
| `bx up SEL` / `bx down SEL` | Ensure the browser runs / close a verified browser. |
| `bx open SEL URL` | Navigate your lease tab. |
| `bx read SEL [URL]` | Typed read: `--row`, `--grep`, `--record`, `--value-after`, `--account`, `--expect`, `--within`. |
| `bx ab SEL -- CMD` | Run agent-browser on your lease tab (compact output, `--observe`). |
| `bx handoff SEL` | Ask the human to sign in, then wait. |
| `bx focus SEL` / `bx release SEL` | Bring the window forward / drop the lease. |
| `bx lh SEL URL` / `bx trace SEL URL` | Lighthouse score / trace insights. |

`SEL` is a slug, email or alias. Add `--json` for one JSON object.

## Output and status codes

Branch on the exit code: 0 is success. For `open`, `read`, `handoff`, `release`, `up`, `down`, `lh` and `trace`, the first word of the output is a status code (below). `--json` prints one JSON object. Two groups differ: `bx ids` and `bx status` print one record per line starting with the slug (exit 0), and `bx ab` prints compact page lines, values or `OK` straight from agent-browser, with only failures carrying a status code.

| Code | Meaning |
|---|---|
| `OK` | Done. |
| `NO_MATCH`, `AMBIGUOUS` | Nothing matched, or several rows did. bx does not guess. |
| `NOT_READY` | The page or `--expect` did not finish; retry with a larger `--wait-ms`. |
| `AUTH_REQUIRED`, `WRONG_ACCOUNT` | Signed out, or another account is shown. Run `bx handoff`. |
| `WRONG_IDENTITY`, `PORT_CONFLICT`, `RUNNING_NO_CDP` | The browser on that port is not the identity's. Stop and report. |
| `LEASE_GONE` | The tab or browser restarted. Run `bx open` again. |
| `POLICY_DENIED`, `LOCKED` | A policy or another bx command blocks it. |
| `DEP_MISSING`, `UNKNOWN_IDENTITY`, `AMBIGUOUS_IDENTITY`, `USAGE`, `ERROR` | A dependency is absent, the selector is wrong, bad arguments, or another failure. |

## Safety model

- bx never kills, quits or relaunches a browser it did not start in that command, and never acts by app name. `bx down` closes a browser gracefully (CDP `Browser.close`) only after proving it is the identity's, including one started by an earlier command. It refuses a foreign one.
- It checks the listener's executable and exact `--user-data-dir` before every action. Unknown facts mean no action. Cleanup of perf baseline profiles never signals a process; a profile still in use is skipped.
- Launch is invisible (`open -g`). Windows come forward only for `bx focus` or `bx handoff --focus`.
- A run uses only the tabs bx created for it (leases), never one picked by URL or title. Sessions do not share leases by default.
- Work identities need `--confirm` to start. Handoff notifications strip a URL's query and fragment.
- Real identities use the real macOS keychain. Only disposable test and fixture browsers use `--use-mock-keychain`.
- Tests use disposable profiles on ports 9500-9599.

### Threat model: local processes

An identity's browser listens for the Chrome DevTools Protocol on `127.0.0.1:<port>` with no password. While it runs, any process of your user, including a malicious package or script, can connect and read cookies or drive signed-in pages. bx binds the port to loopback and verifies ownership, but it cannot authenticate other local clients. So:

- `bx add` sets `personal` and `work` identities to `cdp_policy=on-demand`. That only lets `bx down` close them without `--force`; nothing shuts the browser down by itself, and `bx release` drops only the lease. Run `bx down SEL` when you finish, so the port closes. An `ai` identity (a dedicated agent account with little to lose) defaults to `always`, and `bx down` then needs `--force`.
- Do not sign a high-value account into an identity you leave running.
- Treat the profile directory like a password store: it holds signed-in sessions (mode 700).

Full contract: [docs/spec.md](docs/spec.md) and [docs/spec-compact.md](docs/spec-compact.md).

## Notifications

`bx handoff` runs `kabu send TITLE MESSAGE` by default. Set `BX_NOTIFY_CMD` to another command; bx appends the title and message as two arguments.

## Evals

A scrubbed summary of results is in [docs/evals.md](docs/evals.md). The eval harness is not part of 0.1.0; it will be published later.

## Limits

- macOS only. Reads work on light-DOM pages; shadow DOM returns `AMBIGUOUS` (use `bx ab`).
- Chrome 136+ blocks remote debugging on its default profile dir, so each identity needs its own profile and its own sign-in.
- Eval results come from small studies on synthetic pages, and the agent-in-the-loop figures are historical (see the evals summary).

## Troubleshooting

- `bx ids` says `no registry`: run `bx add`.
- `DEP_MISSING`: run `bx doctor` and install what it names (uv, bun, node).
- `PORT_CONFLICT` or `RUNNING_NO_CDP`: another process holds the port or profile. Close it yourself; bx will not.
- `AUTH_REQUIRED` again after sign-in: pass `--success` or `--account` to `bx handoff` for stronger proof.
- `bx rm` refuses: the browser is running. Close it, or use `--force` to drop the entry only.

## Tests

```sh
packs/bx/tests/run.sh
```

Needs uv, Node 22.19+, bun and an installed Chrome, Canary or Chromium (`BX_TEST_APP` picks one; it applies to the perf fixtures too). Takes about 9 minutes. Run one suite at a time. Test browsers run headless with a mock keychain and a disposable profile; no signed-in profile is needed.

License: MIT.
