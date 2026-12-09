# Kabu for Claude Code and GitHub Copilot CLI

> This directory is a synced copy of the Kabu plugin. The source of truth is the Kabu repo
> ([ai-agentics/plugins](https://github.com/ai-agentics/plugins), `plugins/kabu`). Fix problems there, not here.
> Inside agentkit, `ak link` puts `bin/kabu` on your PATH and links the `kabu-notify` skill.
> Install it on its own with `/plugin marketplace add ai-agentics/agentkit` then `/plugin install kabu@agentkit`.

[Kabu](https://usekabu.com) puts your coding agent on your phone. The agent tells you when work finishes or fails,
asks before risky steps, lets you pick an option or type an answer from the Lock Screen, and reports a long run's
session progress. You need the Kabu app on your iPhone and Python 3.9 or later as `python3`.

| Part | What it does |
|---|---|
| `kabu-notify` skill | Teaches the agent when and how to notify and ask, with the `kabu` CLI |
| `bin/kabu` | The `kabu` CLI: one Python file, standard library only |
| `kabu` MCP server | `kabu mcp`: Kabu's MCP tools over stdio, signed in with your saved login |
| Presence, on by default | The app shows whether the agent is working, idle, waiting for you at the computer or gone (`KABU_PRESENCE=0` turns it off) |
| Hooks, off by default | A push when the agent finishes a turn or needs your input (`KABU_HOOKS=1`) |

## Install

Claude Code:

```text
/plugin marketplace add ai-agentics/plugins
/plugin install kabu@ai-agentics
```

GitHub Copilot CLI:

```bash
copilot plugin marketplace add ai-agentics/plugins
copilot plugin install kabu@ai-agentics
```

Then log in, below, and restart the session, so the skill, the MCP server and the hooks load with your login.

## Log in

Connect this computer once. In the Kabu app, open Connect a computer and enter the code it prints (or open the link
it prints in a browser); an admin or owner of the workspace must approve it. Its own key is then saved to
`~/.config/kabu/config.json` (mode 600), and the skill, the MCP server and the hooks all use it. No key goes in any
plugin or agent config.

```bash
kabu login --device
```

The simplest way is to ask the agent to log you in to Kabu: it runs that command with the plugin's copy of the CLI and
shows you the code. Claude Code puts the plugin's `bin/` on the PATH of the agent's shell, not of your terminal. To run
`kabu` in your own terminal, use the plugin's copy:

| Client | The CLI |
|---|---|
| Claude Code | `~/.claude/plugins/cache/ai-agentics/kabu/<version>/bin/kabu` |
| Copilot CLI | `~/.copilot/installed-plugins/ai-agentics/kabu/bin/kabu` |

Or install it on your PATH: `mkdir -p ~/.local/bin && curl -fsSL https://usekabu.com/kabu -o ~/.local/bin/kabu && chmod +x ~/.local/bin/kabu`.
Check the login with `kabu whoami`.

## Every agent on this computer

The plugin's skill reaches the client it is installed in. To have every coding agent on this computer ask and update
you through Kabu (Claude Code and every Copilot home, Codex, Gemini CLI, pi and OpenCode; Cursor gets the text to paste
into its settings), put Kabu's rules in their global instructions:

```bash
kabu agents install --dry-run   # each change as a diff; nothing is written
kabu agents install             # after a backup; running it again changes nothing
kabu agents status              # which agents have the rules
```

It writes a file of its own, or a marked block in the file the agent reads, never through a link, and `kabu agents
uninstall` takes it out. `kabu agents install --plugin` also installs this plugin in each Copilot home without it.

## Use it

Ask in plain words: "tell me on my phone when the tests finish", "ask me before you deploy". The agent loads the
`kabu-notify` skill and runs commands such as:

```bash
kabu send "Tests passed" "412 passed, 0 failed"
kabu ask "Deploy v1.4.2 to prod?" "Canary green for 30 min"     # exit 0 approved, 10 rejected
kabu ask "Which environment?" -c staging -c production         # the pick is in the JSON: option
kabu session start --title "Migrate billing" --headline "Copying tables" --progress 1/4
```

Every command prints JSON; `kabu --help` and `kabu COMMAND --help` list the options, limits and exit codes.

## Projects

Every message names a project, and the app groups threads by it. `kabu` names it for you, the same for every agent,
subagent, subfolder and worktree of one piece of work: from the folder the agent session started in, the nearest
`.kabu` file (`project = NAME`) or `KABU_PROJECT` in `.env`, up to your home folder; else the name you gave that folder
or one above it with `kabu project set`; else its git repository. So the agent never needs `--project`. When nothing
names one, it sends the folder's name and your computer's, such as `notes@my-mac`, and the output's
`project_source.hint` says how to name it once:

```bash
kabu project                                              # the project here, and why
kabu project set "CTF Nov 2026" --dir ~/work/ctf-nov-2026 # every folder, repository and agent in it, no file needed
kabu project list
```

## MCP

The plugin starts an MCP server named `kabu` as `python3 bin/kabu mcp`. It relays MCP over stdio to
`https://usekabu.com/mcp` (or `KABU_BASE_URL`) with your saved key, so the agent also gets the tools `notify_human`,
`ask_human`, `wait_for_human_answer` and `upload_file_for_human`. For the tools that take a project it fills in the
project `kabu send` would name (Projects, above), at each call, unless your key is bound to a project. Check it with
`/mcp` in Claude Code or Copilot CLI.
It reads the login saved by `kabu login --device`, which works in both clients. Settings such as `KABU_API_KEY` and
`KABU_BASE_URL` reach it only if the client passes your shell's environment on to its MCP servers, so prefer the
saved login.

## Hooks

Off unless `KABU_HOOKS=1` is set in the environment the agent starts from:

| When | Push | Claude Code event | Copilot CLI event |
|---|---|---|---|
| The agent finishes a turn | "Turn finished", with the first 300 characters of the agent's last message when the client sends it | `Stop` | `agentStop` |
| The agent needs you: a permission prompt, a question, or a link to open, its own or a subagent's | "Needs your input", with the prompt | `Notification` | `notification` |

The hooks run in the background and print nothing, so they never slow or block the agent; a failed push is dropped.
The text they send, that excerpt or the prompt, leaves your machine and shows on your Lock Screen: leave the hooks
off if your agent may print secrets.
They need a POSIX shell (macOS or Linux). If you already use Kabu's older hooks from `~/.kabu/hooks`, leave
`KABU_HOOKS` unset to avoid two pushes.

## Presence

On by default. The app shows, on Threads and Agents, whether each agent session is working, idle (ready for a prompt),
waiting for you at the computer (a permission prompt) or gone. The plugin's hooks write one small file per event in a
private folder of yours on this computer (in its temp folder); they never read the event, never call the network and
start no program, so they add about a millisecond to each event. One `kabu presence run` per computer, started by the
hooks and gone 10 minutes after the last session ends, sends the state about once a minute, and at once when it
changes.

What leaves your computer: the state (working, idle, waiting at the computer, gone), ids made from a hash (never the
client's own session id), the client's name (such as `claude-code`) and the project the session runs in, as `kabu send` already
sends with every message (when nothing names one, its folder's name and your computer's, until `kabu project set` names
it). Never a prompt, a file path, a tool name or a title. `kabu send` and `kabu ask` in the same session go in that
session, and when its project changes, its presence moves with its next message.

| To | Run |
|---|---|
| See what it reports | `kabu presence status` |
| Turn it off on this computer | `kabu presence off` (`kabu presence on` turns it back on) |
| Turn it off for one agent | Set `KABU_PRESENCE=0` in the environment the agent starts from |

Without the plugin, `kabu presence install --harness claude` (or `--harness copilot`) adds the same hook to the
client's settings, after a backup; `kabu presence uninstall` takes it out. Use one or the other. `--harness copilot`
adds it to every Copilot home it finds: `COPILOT_HOME`, `~/.copilot` and each `~/.copilot-*` profile with a
`settings.json` or `config.json`, the Copilot app's included. Copilot reads its hooks when a session starts, so restart
the sessions `kabu presence status` lists under `copilot`.

Other agents get presence the same way, with `kabu presence install --harness NAME` and the `kabu` CLI on your PATH:

| Agent | `--harness` | How it reports | Note |
|---|---|---|---|
| Claude Code | `claude` | hooks (the plugin has them) | |
| GitHub Copilot CLI | `copilot` | hooks (the plugin has them) | |
| Codex | `codex` | hooks, in `~/.codex/hooks.json` | Codex asks you to trust them once: open `/hooks` |
| Gemini CLI | `gemini` | hooks, in `~/.gemini/settings.json` | |
| Cursor and `cursor-agent` | `cursor` | hooks, in `~/.cursor/hooks.json` | no "waiting at the computer": Cursor has no hook for a permission prompt that cannot block it |
| pi | `pi` | an extension pi loads, in `~/.pi/agent/extensions` | restart pi to load it |

Each reports working, idle and gone; all but Cursor also report waiting for you at the computer.

If you run your agents in Herdr, `kabu presence herdr on` adds Herdr's view: every 5 seconds
the reporter runs `herdr agent list`, and for a session Herdr names by the same session id (Claude Code, Gemini CLI,
pi), Herdr's working, blocked (waiting at the computer) or idle replaces what the hooks said, unless the hooks said
something since Herdr looked. Only that state is used;
nothing else Herdr prints leaves your computer. It is off by default, and `kabu presence herdr off` turns it off.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `missing_api_key` | Log in (above), or set `KABU_API_KEY`; then reconnect `kabu` in `/mcp`, or restart the session |
| `kabu: command not found` | Use the plugin's copy, as in Log in, or `python3 <plugin>/bin/kabu` |
| MCP server failed, or `HTTP 401` from a tool | Log in again: the key is missing or revoked (`kabu whoami` shows which is in use). Then reconnect `kabu` in `/mcp`, or restart |
| No push arrives | `kabu send "Test" --dry-run` shows what would be sent; check the app is signed in to the same account |
| Messages land in another project | The project is what the folder the agent session started in names, whatever folder a command runs in (Projects, above); `kabu project` shows it and, in `project_source`, why. Name a workspace once with `kabu project set NAME --dir DIR`; set `KABU_PROJECT` to choose another for one agent |
| A Copilot session never reads working | `kabu presence status` lists it under `copilot`: run `kabu presence install --harness copilot` if it says `no_hook`, then restart that session |
| An ask returns exit 20 | It expired unanswered; raise `--expires-in` (default 300 seconds) |
| An agent asks in the terminal, or never sends updates | `kabu agents status` shows which agents lack Kabu's rules; `kabu agents install` adds them |
| No hook pushes | Set `KABU_HOOKS=1` before starting the agent, then restart it |
| The app shows no presence | `kabu presence status`: `enabled`, a `lanes` entry for the session and `last_beat` without an `error`; log in if it is `missing_api_key` |

`KABU_BASE_URL`, `KABU_PROJECT`, `KABU_AGENT` and `KABU_CONFIG_PATH` override the defaults; see `kabu --help`.

## License

MIT, see [LICENSE](LICENSE). The Kabu name and logo, including `.claude-plugin/icon.png`, are trademarks of NexAI Tech
and are not licensed under MIT; the icon is here only to show this plugin in plugin lists.
