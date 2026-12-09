---
name: agentkit-setup
description: Install and use agentkit with Claude Code, GitHub Copilot CLI and pi. Use when someone asks to install agentkit or one of its plugins, link its skills, add their own skill, add a private overlay pack, set secrets, run ak doctor or ak update, or fix a skill that does not show up in their agent.
---

# Objective

Role: leaf

Get a working agentkit install and explain it in the user's terms. There are two routes. Pick one first; they use
different commands, and only route B installs the `ak` tool.

# Workflow

```mermaid
flowchart LR
  A[Pick route] --> B[Install] --> C[Verify] --> D[Start agent]
```

1. Ask which harness they use (Claude Code, Copilot CLI, pi) and whether they want a few plugins (route A) or the whole
   kit with `ak` (route B). pi has no plugin marketplace, so pi users take route B.
2. Install by that route only. Do not run `ak` commands on route A: `ak` does not exist there.
3. Verify with that route's check, fix every problem it shows, then show how to start the agent.

# Rules and checklists

Required:
- Never put a secret in the repo, a skill or a command line. Secrets live in `~/.config/secrets/*.env`, mode 600.
- On route B, preview with `ak link DRY=1` before changing a machine the user did not ask you to change.
- Do not edit files under `~/.agents/skills` or `~/.claude/skills`: they are links into the clone.
- Say before you run an installer that downloads code (`install.sh` can fetch uv and task).

## Route A: marketplace (single plugins, agent commands, no `ak`)

Catalogue plugins: `bx`, `kabu`, `agentkit-setup`. The harness installs and updates them.

Claude Code, typed inside a session:

```text
/plugin marketplace add ai-agentics/agentkit
/plugin install bx@agentkit
```

The same from a terminal: `claude plugin marketplace add ai-agentics/agentkit`, then `claude plugin install bx@agentkit`.

Copilot CLI, in a terminal:

```bash
copilot plugin marketplace add ai-agentics/agentkit
copilot plugin install bx@agentkit
```

Verify: `claude plugin list` or `copilot plugin list` shows the plugin enabled. Start a new session and ask the agent to
use the skill. The plugin's tools are used through the skill; they are not put on your shell PATH (route B does that).

## Route B: full kit (all packs, `ak`, launch shims; Claude Code, Copilot CLI and pi)

```bash
git clone https://github.com/ai-agentics/agentkit ~/agentkit
~/agentkit/install.sh
```

`install.sh` needs `git`. If `uv` or `task` is missing it installs them with Homebrew when present, otherwise it
downloads the official installers (unpinned; read them first or install both yourself; `AK_NO_DOWNLOAD=1` installs nothing and stops if either is missing).
Then it runs `ak install` and puts `~/.local/bin` on PATH in your shell's startup file (zsh: `~/.zshrc`; bash:
`~/.bashrc`, plus `~/.bash_profile` on macOS), and prints the export line to run in the current shell.
Exit 0 means installed and healthy, 10 means installed with `ak doctor` warnings, 5 means some paths were skipped
(not from agentkit), anything else means not installed (including a uv or Python failure).

On Windows use `install.ps1` in PowerShell. It is not tested on real Windows yet. `ak link` needs symlinks there
(Developer Mode) and refuses before writing anything without them: it never copies.

Verify: `ak doctor` exits 0, `ls ~/.agents/skills` lists the skills, `command -v bx kabu` finds the tools.

## Where skills land (route B)

`ak link` links every pack's skills, commands and `bin/` tools. It only changes links it made (recorded in
`~/.config/agentkit/links.json`). Anything already there that is not from agentkit is skipped and reported.

| Harness | Skills | Notes |
|---|---|---|
| pi, Copilot CLI | `~/.agents/skills` | always created |
| Copilot CLI | `$COPILOT_HOME/skills`, default `~/.copilot/skills` | linked to the shared dir |
| Claude Code | `~/.claude/skills` | only if `~/.claude` exists, so run Claude Code once first |
| Claude Code commands | `~/.claude/commands` | only if `~/.claude` exists |
| pi prompts | `~/.pi/agent/prompts` | only if `~/.pi/agent` exists |
| CLI tools | `~/.local/bin` (`bx`, `kabu`) | skipped if the same name is already on PATH |

Re-run `ak link` after adding or removing a skill. `ak link DRY=1` shows the same decisions without writing. Exit 5
(also through the `ak` command) means some paths were skipped because they are not from agentkit: move them, then link again.
Linking with a different `COPILOT_HOME` leaves the other home's links alone.

## Launch shims (route B)

`ak link` writes `ak` and one launcher per harness and scope into `~/.local/bin`:

- `cop-w`, `cop-p`, `cop-a`: Copilot CLI. `cc-w`, `cc-p`, `cc-a`: Claude Code. `pi-w`, `pi-p`, `pi-a`: pi.
- Scope `p` loads only the kit. `w` and `a` also load linked overlays.
- Name packs to load session or on-demand packs: `cop-w my-pack`. After `--`, arguments go to the harness.

Global packs load without a shim; the shims matter for overlay packs and secrets.

## Your own skill (route B)

```bash
ak new SKILL=mytools/hello-world DESC="Say hello to the user when they ask for a greeting."
```

This creates, inside your clone:

- `packs/mytools/.claude-plugin/plugin.json`, and an entry for it in `.claude-plugin/marketplace.json`,
- `packs/mytools/skills/<name>/SKILL.md` (agent guide) and `README.md` (human guide), both drafts.

Then:

1. Fill every empty list item in `SKILL.md` and every `<fill in>` in `README.md`.
2. `ak check` must report 0 problems. It also checks that the catalogue and the plugin manifest agree.
3. `ak link` to link it into your agents.

`ak new` stops if a similar skill exists; add `FORCE=1` to create it anyway. These files live in your clone and are
yours to commit. Keep a skill private by using an overlay (next section) instead.

## Private packs (overlays, route B)

An overlay is your own repo with an `overlay.json` (`{"name": "acme"}`) and `packs/<pack>/`. Use it for private or
employer-specific skills that must never reach this public repo.

```bash
ak overlay NAME=acme URL=<git url> DIR=~/agentkit-acme
```

Overlay packs load per launch (`cop-w`, `cc-w`, `pi-w`), not globally. Install with the kit in one step:
`~/agentkit/install.sh --overlay acme=<git url>`. Per-skill private notes go in `context/<skill>.md` in the overlay;
`ak link` links them under `references/context/`, which git ignores.

## Secrets

- Put keys in `~/.config/secrets/common.env` (all launches) or `~/.config/secrets/<overlay>.env`. Format: `NAME=value`.
- Set mode 600: `chmod 600 ~/.config/secrets/common.env`. `ak doctor` marks looser files `BAD`.
- Shim launches pass these as environment variables to the agent. Plain `claude` or `copilot` does not.
- Tools keep their own login files under `~/.config/<tool>/`. Never commit any of these.

## Health and updates (route B)

```bash
ak doctor
ak update
```

`ak doctor` checks tools, harnesses, links, duplicate skill names and secret file modes. Exit 0 means healthy.
`ak update` runs `git pull --ff-only` on the kit and overlays, then `ak install`. On route A the harness updates
plugins: `claude plugin update bx@agentkit` or `copilot plugin update bx`.

# Validation

- Route A: the plugin shows as enabled in `claude plugin list` or `copilot plugin list`, and a new session can use the skill.
- Route B: `ak doctor` exits 0, and `command -v ak bx kabu` finds the tools in a new shell.

# Output

Tell the user which route you used, which commands you ran, where skills landed and the verification result.

# How to think

Smallest install that works. Show the command before running anything that writes outside the repo or downloads code.
Quote errors exactly and fix the cause, not the symptom.

# Troubleshooting

- `ak: command not found`: route A does not install `ak`. On route B open a new shell, or run
  `export PATH="$HOME/.local/bin:$PATH"`.
- Skill missing in Claude Code (route B): `mkdir -p ~/.claude`, then `ak link`.
- Skill missing in Copilot (route B): check `echo $COPILOT_HOME`; `ak link` links that home's `skills` dir.
- `skip` in `ak link`, exit 5: a real file or another link of that name is in the way. Move it, then link again.
- `note: <tool> already on PATH`: another copy wins. Remove it, or leave it.
- `install.sh` exits 10: it installed, and `ak doctor` printed what to fix. Any other code: read the last line it printed.
- `BAD ... mode`: `chmod 600` the file.
- `pull ... BAD` in `ak update`: the clone has no upstream or has local edits. Commit or stash, then retry.
- `ak check` names a file and line: fix that line. Matches are not printed, to keep logs safe. Rules are in `AGENTS.md`.
