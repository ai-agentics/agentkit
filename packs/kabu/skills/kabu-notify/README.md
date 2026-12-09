# kabu-notify

Lets your coding agent reach you on your phone through [Kabu](https://usekabu.com).

## What it does

The agent sends a push when long work finishes, fails or is blocked. It asks before risky steps (deploys,
migrations, deleting data) and waits for your answer: approve, pick an option, or type a reply. For a long run it
can also report session progress.

## Why

You can walk away from a long task and still stay in control. No answer is never treated as a yes.

## Install

Run `ak link` from agentkit. It links the skill and puts `kabu` on your PATH (`~/.local/bin/kabu`). You need the
Kabu app on your iPhone and Python 3.9 or later as `python3`.

## Quick start

```bash
kabu login --device
kabu send "Tests passed" "412 passed, 0 failed"
```

Then ask your agent: "ping me on my phone when the build finishes".

## Limits

- Needs the Kabu app and an account. Nothing is sent without credentials: a saved login, or `KABU_API_KEY` in the environment.
- The skill never asks for, prints or passes your API key.

## Troubleshooting

- `missing_api_key`: run `kabu login --device` and enter the code in the app.
- `kabu: command not found`: run `ak link`, then open a new shell so `~/.local/bin` is on PATH.

Full details: [SKILL.md](SKILL.md) and the [plugin README](../../README.md).
