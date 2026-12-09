# agentkit: rules for agents working in this repo

agentkit is a public repo of skills and tools for coding agents. Keep changes small and checked.

## Layout

    agentkit.json  Taskfile.yml  install.sh  install.ps1  vendor.lock.json
    tools/ak.py          link, launch, doctor, update, overlay, vendor
    tools/check.py       lint every skill; scan for personal data
    tools/validate.py    the per-skill rules; tools/new_skill.py scaffolds a skill
    tools/test_ak.py, tools/test_check.py   tests for ak and check
    packs/<pack>/        a pack is a plugin: .claude-plugin/plugin.json + skills/<skill>/ [+ commands/, bin/, lib/]
    .claude-plugin/marketplace.json   catalogue for Claude Code and Copilot CLI

A pack's `name` in `plugin.json` equals its folder name, except `packs/setup` (`agentkit-setup`). Every plugin is
listed in the marketplace with the same name, version and description.

## Skill format

- `skills/<name>/SKILL.md` for agents, `skills/<name>/README.md` for people.
- Front matter: `name` (equals the folder) and `description` (what it does and when to use it, up to 1024 chars).
- `SKILL.md` stays under 200 lines. Sections: Objective (`Role: leaf` or `Role: facade`), Workflow, Rules,
  Validation, Output. Detail that is only sometimes needed goes in `references/*.md`, named from `SKILL.md`.
- Scripts: Python, shebang, `--help` exits 0, bad arguments exit 2, stable exit codes. No generated files in a skill.
- A leaf skill does not name other skills.

## Before you finish

    task test         # ak tests, check tests, tools/check.py (lint, privacy scan, catalogue)

All must pass. Run the commands you document.

## Never

- Commit secrets, tokens, real emails, hostnames, ids, or absolute home paths (`~` and `$HOME` only).
- Add personal or employer specifics. Use `you@example.com`, identities `personal` and `work`, `Example Book`.
- Commit generated `references/context/` files (overlay notes linked in by `ak link`; git ignores them).
- Edit `packs/kabu` here: it is synced from its upstream.
- Weaken a safety rule (read-only by default, explicit confirmation for writes) to make a test pass.

## Style

Plain, short sentences. No hype, no emoji. Commits are conventional (`feat(bx): ...`, `fix(ak): ...`, `docs: ...`),
imperative and specific. One change per commit.
