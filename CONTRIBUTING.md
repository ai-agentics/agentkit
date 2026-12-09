# Contributing

Thanks for helping. Small, focused changes get reviewed fastest.

## Set up

```bash
git clone https://github.com/ai-agentics/agentkit
cd agentkit
sh install.sh        # installs uv and task if missing, then links skills into your home
```

To work without touching your real home, use a throwaway one: `HOME=$(mktemp -d) sh install.sh`.

## Before you open a pull request

```bash
task test          # portable: ak tests, check tests, skill lint, personal-data scan, catalogue check
```

This runs on Linux and macOS and needs no browser. CI runs it on both. If you change a pack with its own suite:

```bash
task test-packs    # runs packs/*/tests/run.sh; macOS only
```

The bx suite needs macOS, Chrome, Node 22 or newer and Bun. CI runs it in its own workflow (`bx.yml`), once, on macOS.
On Linux `task test-packs` skips it.

## Adding a skill

```bash
ak new SKILL=<pack>/<name> DESC="what it does and when to use it"
```

This writes draft `SKILL.md` and `README.md` files and, for a new pack, a catalogue entry in
`.claude-plugin/marketplace.json`. Fill every empty item and `<fill in>`; `ak check` must then report 0 problems.

Rules (details in [AGENTS.md](AGENTS.md)):

- `SKILL.md` is for the agent: under 200 lines, front matter with `name` and `description`.
- `README.md` next to it is for people: what, why, install, quick start, how it works, limits, troubleshooting.
- Scripts are Python with a shebang, `--help` exits 0, bad arguments exit 2.
- Skill names are unique and kebab-case.

## Commits and pull requests

- Conventional commits: `feat(bx): ...`, `fix(ak): ...`, `docs: ...`. Imperative, specific, short.
- The pull request says why, what changed, what you verified and what is not done.

## Never commit

Secrets, tokens, real names, emails, hostnames, absolute home paths or ids from your own accounts. Use
`you@example.com` and `~`. Private or employer skills belong in an overlay repo.

## The kabu pack

`packs/kabu` is a synced copy. Send changes to its upstream, [ai-agentics/plugins](https://github.com/ai-agentics/plugins).

By contributing you agree your work is licensed under the MIT license.
