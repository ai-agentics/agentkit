# agentkit

Small, sharp skills and tools for coding agents. Works with Claude Code, GitHub Copilot CLI and pi.

A skill is a short instruction file (`SKILL.md`) plus optional scripts that an agent loads when a task needs it.
agentkit packages skills as plugins, and ships `ak`, a small tool that links them into each harness.

## Packs

| Pack | What you get |
|---|---|
| [bx](packs/bx) | **macOS, preview.** Browser control for agents: signed-in Chrome profiles per identity, typed page reads, human sign-in handoff, performance audits |
| [kabu](packs/kabu) | Reach yourself on your phone from your agent: notifications, approvals, choices, session progress (synced copy of the Kabu plugin) |
| [agentkit-setup](packs/setup) | A skill that installs and explains agentkit: routes, where skills land, shims, secrets, troubleshooting |

## Install

Pick the route that fits.

### Marketplace: single plugins (agent commands, no `ak`)

Claude Code, inside a session:

```text
/plugin marketplace add ai-agentics/agentkit
/plugin install bx@agentkit
```

GitHub Copilot CLI, in a terminal:

```bash
copilot plugin marketplace add ai-agentics/agentkit
copilot plugin install bx@agentkit
```

Replace `bx` with `kabu` or `agentkit-setup`. This route does not install `ak` or put tools on your PATH. pi has no
marketplace: use the full kit.

### Full kit: all packs, `ak` and launch shims (Claude Code, Copilot CLI, pi)

```bash
git clone https://github.com/ai-agentics/agentkit ~/agentkit
~/agentkit/install.sh
```

`install.sh` needs `git`. If `uv` or `task` is missing it installs them with Homebrew when present, otherwise it
downloads the official installers (unpinned: read them first, or install both yourself, or set `AK_NO_DOWNLOAD=1`, which installs nothing and stops if either is missing).
Then it links the skills, runs `ak doctor`, and adds `~/.local/bin` to PATH in your shell's startup file. Exit 0
means healthy, 10 means installed with doctor warnings, 5 means some paths were skipped because they are not
from agentkit, anything else means not installed. On Windows use `install.ps1` (untested; it needs Developer Mode
for symlinks, and `ak link` refuses before writing without it).

Skills land here:

| Harness | Skills |
|---|---|
| pi, Copilot CLI | `~/.agents/skills` |
| Copilot CLI | `$COPILOT_HOME/skills`, default `~/.copilot/skills` |
| Claude Code | `~/.claude/skills` (if `~/.claude` exists) |
| Tools | `~/.local/bin` (`bx`, `kabu`) |

## Quick start

```bash
ak list SCOPE=p        # packs and skills
ak doctor              # check tools, links and secrets
cop-p                  # start Copilot CLI; or cc-p (Claude Code), pi-p (pi)
```

## Layout

```text
packs/<pack>/
  .claude-plugin/plugin.json      the plugin manifest (name = pack)
  skills/<skill>/SKILL.md         for the agent
  skills/<skill>/README.md        for people
  bin/                            CLIs that `ak link` puts on PATH
  commands/                       optional slash commands
tools/                            ak.py, check.py, validate.py, new_skill.py, tests
.claude-plugin/marketplace.json   the catalogue Claude Code and Copilot CLI read
```

## The `ak` command

Run `ak` from anywhere after install. Arguments are `NAME=value`.

| Command | What it does |
|---|---|
| `ak list SCOPE=p` | List packs and skills (`p` kit only; `w`, `a` add overlays) |
| `ak link [DRY=1]` | Link skills, commands and tools; write the launch shims. Only touches links it made |
| `ak doctor` | Check tools, harnesses, links, duplicate skills, secret file modes |
| `ak update` | `git pull --ff-only` the kit and overlays, then install |
| `ak new SKILL=<pack>/<name> DESC="..."` | Scaffold a skill with README and catalogue entry; stops if a similar one exists |
| `ak check [PACK=bx] [RUN=1]` | Lint every skill and scan for personal data |
| `ak overlay NAME=acme URL=<git url>` | Clone and link a private pack repo |
| `ak dirs SCOPE=w` | Plugin dirs for a scope (for scripts and cron) |
| `ak vendor` | Rebuild third-party packs from `vendor.lock.json` (empty by default) |
| `ak test` | Portable tests: ak, check and lint (any OS) |
| `ak test-packs` | Each pack's own suite (the bx suite needs macOS, Chrome, Node 22+, Bun) |

Launch shims: `cop-*` (Copilot CLI), `cc-*` (Claude Code), `pi-*` (pi). The suffix is the scope: `p` loads the kit,
`w` and `a` also load overlays. `cop-w my-pack -- --some-flag` loads a named pack and passes flags to the harness.

## Private packs

Keep private or employer skills in your own repo (an overlay) with an `overlay.json` and `packs/`. `ak overlay`
links it. Nothing private ever needs to enter this repo, and `ak check` can enforce it with a `denylist.txt` in
your overlay.

## Secrets

Never in git. Put keys in `~/.config/secrets/common.env` (`NAME=value`, mode 600). Shim launches pass them to the
agent as environment variables. `ak doctor` flags loose file modes.

## Philosophy

- Small, sharp skills. One job each, a description that says when to use it, under 200 lines.
- Typed outputs. Scripts print JSON and use stable exit codes, so agents can branch on the result.
- Safety first. Read-only by default; writes need an explicit flag or confirmation.
- Evals over claims. A skill earns its place by passing tests or evals, not by sounding good.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md). Report security problems as described in
[SECURITY.md](SECURITY.md).

## License

MIT. See [LICENSE](LICENSE). The `kabu` pack is MIT as shipped by its upstream, see `packs/kabu/LICENSE`.
