# agentkit-setup

Human guide to installing and using agentkit. The agent version is [SKILL.md](SKILL.md).

There are two routes. Pick one; they use different commands.

| | Route A: marketplace | Route B: full kit |
|---|---|---|
| For | A few plugins in Claude Code or Copilot CLI | Everything, plus pi |
| You get | The plugins you pick | All packs, the `ak` command, tools on PATH, launch shims |
| Needs | Claude Code or Copilot CLI | `git` (and `uv`, `task`, which the installer can fetch) |
| Updates | The harness | `ak update` |

pi has no plugin marketplace: use route B.

## Route A: marketplace

In Claude Code (inside a session):

```text
/plugin marketplace add ai-agentics/agentkit
/plugin install bx@agentkit
```

Or from a terminal, for either harness:

```bash
claude plugin marketplace add ai-agentics/agentkit
claude plugin install bx@agentkit

copilot plugin marketplace add ai-agentics/agentkit
copilot plugin install bx@agentkit
```

Check with `claude plugin list` or `copilot plugin list`, then start a new session and ask the agent to use the
skill. Replace `bx` with `kabu` or `agentkit-setup`. The `ak` command and shell tools are not installed on this route.

## Route B: full kit

```bash
git clone https://github.com/ai-agentics/agentkit ~/agentkit
~/agentkit/install.sh
```

If `uv` or `task` is missing, the installer uses Homebrew when it can, and otherwise downloads the official
installers (unpinned: read them first, or install both yourself; `AK_NO_DOWNLOAD=1` installs nothing and stops if either is missing). It adds `~/.local/bin`
to PATH in your shell's startup file and prints the line to run in the current shell. Exit 0 means healthy; 10 means
installed with `ak doctor` warnings; 5 means some paths were skipped; any other code means not installed.

Check, in a new shell:

```bash
ak doctor
ak list SCOPE=p
cop-p     # or cc-p, pi-p
```

### Where skills land

`ak link` only changes links it made. Anything already there is skipped and reported (exit 5).

| Harness | Skills |
|---|---|
| pi, Copilot CLI | `~/.agents/skills` |
| Copilot CLI | `$COPILOT_HOME/skills`, default `~/.copilot/skills` |
| Claude Code | `~/.claude/skills` (only if `~/.claude` exists) |
| Tools (`bx`, `kabu`) | `~/.local/bin` |

### Launch shims

`cop-*`, `cc-*` and `pi-*` start Copilot CLI, Claude Code and pi. The suffix is a scope: `p` loads the kit only,
`w` and `a` also load linked overlays. Add pack names to load them: `cop-w my-pack`. Put harness arguments after `--`.

### Your own skill

```bash
ak new SKILL=mytools/hello-world DESC="Say hello to the user when they ask for a greeting."
```

This creates the pack, a catalogue entry, and draft `SKILL.md` and `README.md` files in your clone. Fill every empty
list item and every `<fill in>`, then run `ak check` (it must report 0 problems) and `ak link`.

### Private packs

Keep private or employer skills in your own repo (an overlay), never here:

```bash
ak overlay NAME=acme URL=<git url> DIR=~/agentkit-acme
```

### Secrets

Never in git. Use `~/.config/secrets/common.env` (`NAME=value`) with mode 600. Launch shims pass it to the agent.

### Keep it healthy

```bash
ak doctor
ak update
```

## Limits

Windows support is untested; `ak link` needs symlinks there (Developer Mode) and refuses without them. Route A does not install `ak`. `install.sh` may download unpinned installers (see above).

## Troubleshooting

| Symptom | Fix |
|---|---|
| `ak: command not found` | Route A has no `ak`. On route B open a new shell or run `export PATH="$HOME/.local/bin:$PATH"` |
| Skill missing in Claude Code | `mkdir -p ~/.claude && ak link` |
| Skill missing in Copilot | Check `$COPILOT_HOME`, then `ak link` |
| `skip` and exit 5 from `ak link` | A file or link of that name is in the way; move it and link again |
| `install.sh` exits 10 | Installed; `ak doctor` printed what to fix |
| `ak doctor` says mode | `chmod 600` that secrets file |
| `ak update` fails | Commit or stash local edits; the clone needs an upstream |
