# agentkit-setup

A plugin with one skill, `agentkit-setup`. It helps you, or your agent, install and use agentkit with Claude Code,
GitHub Copilot CLI and pi.

## Why

agentkit has two install routes and three harnesses. The skill knows which commands apply to which, where skills
land, and how to fix the usual problems, so you do not have to read the whole repo.

## Install

Claude Code:

```text
/plugin marketplace add ai-agentics/agentkit
/plugin install agentkit-setup@agentkit
```

(Or from a terminal: `claude plugin marketplace add ai-agentics/agentkit`, `claude plugin install agentkit-setup@agentkit`.)

GitHub Copilot CLI:

```bash
copilot plugin marketplace add ai-agentics/agentkit
copilot plugin install agentkit-setup@agentkit
```

With the full kit (route B in the skill), `install.sh` links it for you.

## Quick start

Ask your agent: "set up agentkit on this machine" or "add my own skill to agentkit".

## How it works

[skills/agentkit-setup/SKILL.md](skills/agentkit-setup/SKILL.md) is the agent-facing guide. Every command in it was
run on a clean throwaway home directory. [The skill README](skills/agentkit-setup/README.md) is the human version.

## Limits

It does not install Claude Code, Copilot CLI or pi. It never writes secrets to git.

## Troubleshooting

See the troubleshooting section of the skill README.
