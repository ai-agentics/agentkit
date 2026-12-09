#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# ///
"""new_skill: search for similar skills, then scaffold a new one in the standard shape.

    new_skill.py mytools/plan-spec -d "what it does and when" --root ~/agentkit         (agentkit: packs/mytools)
    new_skill.py acme:acme-ops/x -d "..." --root ~/agentkit                           (agentkit overlay pack)
    new_skill.py .agents/skills/release-notes -d "..."                                         (any repo: a path)

Stops when a similar skill exists unless --force. --search lists matches without writes.
--script NAME adds a Python tool. Exit codes: 0 created or no match, 1 similar skills, 2 bad args, 7 missing root.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

from validate import valid_name

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "script_template.py"
STOP = {"the", "and", "for", "use", "with", "from", "when", "this", "that", "any", "into", "user", "skill", "skills", "what", "does"}
SKIP = {".git", "node_modules", ".venv", "__pycache__"}
SKILL_MD = """---
name: {name}
description: >
  {desc}
---

# Objective

Role: leaf

# Workflow

```mermaid
flowchart LR
  A[Read inputs] --> B[Do the task] --> C[Check the result]
```

1.

# Rules and checklists

Required:
-

Flexible:
-

# Validation

# Output

# How to think
"""
README_MD = """# {name}

{desc}

## What it does

<fill in>

## Why

<fill in>

## Install

`ak link` links it into your agents. Marketplace users get it with the pack's plugin.

## Quick start

<fill in>

## How it works

<fill in>

## Limits

<fill in>

## Troubleshooting

<fill in>
"""


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9-]{2,}", text.lower()) if w not in STOP}


def all_skills(root: Path) -> list[Path]:
    out = []
    tops = [root, *sorted(d for d in (root / "overlays").glob("*") if d.is_dir())]   # overlays are symlinks rglob won't follow
    if (root.parent / "overlay.json").is_file():
        tops.append(root.parent / "packs")
    for top in tops:
        for md in top.rglob("SKILL.md"):
            if not SKIP & set(md.parts):
                out.append(md.parent)
    return sorted(set(out))


def similar(root: Path, name: str, desc: str) -> list[tuple[float, Path]]:
    want = words(name.replace("-", " ") + " " + desc)
    hits = []
    for s in all_skills(root):
        have = words(s.name.replace("-", " ") + " " + (s / "SKILL.md").read_text(errors="ignore")[:1000])
        score = len(want & have) / max(len(want), 1)
        if s.name == name or score >= 0.35:
            hits.append((score if s.name != name else 1.0, s))
    return sorted(hits, key=lambda h: -h[0])[:5]


def add_to_catalogue(root: Path, pack: str, desc: str) -> None:
    """A new kit pack is listed in the marketplace catalogue (same name, version, description as its plugin.json)."""
    f = root / ".claude-plugin" / "marketplace.json"
    if not f.is_file():
        return
    market = json.loads(f.read_text())
    if not any(e["name"] == pack for e in market["plugins"]):
        market["plugins"].append({"name": pack, "source": f"./packs/{pack}", "description": desc, "version": "0.1.0",
                                  "license": "MIT", "category": "development"})
        f.write_text(json.dumps(market, indent=2) + "\n")
        print(f"added {pack} to {f.relative_to(root)}", file=sys.stderr)


def target_dir(spec: str, root: Path, desc: str) -> Path:
    overlay, _, rest = spec.strip("/").rpartition(":")
    parts = rest.split("/")
    if len(parts) == 2 and (root / "agentkit.json").is_file():
        base = root / "overlays" / overlay if overlay else root
        parent_meta = root.parent / "overlay.json"
        if overlay and parent_meta.is_file() and json.loads(parent_meta.read_text()).get("name") == overlay:
            base = root.parent
        if not (base / "packs").is_dir() and not (overlay and (base / "overlay.json").is_file()):
            print(f"error: {base} has no packs/ directory", file=sys.stderr)
            sys.exit(7)
        pack, name = parts
        if not valid_name(pack) or (overlay and not valid_name(overlay)):
            print("error: use kebab-case pack and overlay names outside reserved prefixes", file=sys.stderr)
            sys.exit(2)
        pack_dir = base / "packs" / pack
        manifest = pack_dir / ".claude-plugin" / "plugin.json"
        if not manifest.exists():
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps({"name": pack, "version": "0.1.0", "description": desc.strip(),
                                            "skills": "./skills/"}, indent=2) + "\n")
            print(f"created pack {pack_dir}", file=sys.stderr)
            if not overlay:
                add_to_catalogue(root, pack, desc.strip())
        return pack_dir / "skills" / name
    return Path(spec).resolve()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", help="<pack>/<name> or <overlay>:<pack>/<name> (agentkit) or a directory path ending in the skill name")
    ap.add_argument("-d", "--description", required=True, help="what it does and when to use it")
    ap.add_argument("--root", type=Path, default=Path.cwd(), help="where to search for similar skills (and find repos)")
    ap.add_argument("--script", action="append", default=[], help="also add scripts/NAME.py from the template")
    ap.add_argument("--search", action="store_true", help="list similar skills without creating files")
    ap.add_argument("--json", action="store_true", help="print machine-readable results")
    ap.add_argument("--force", action="store_true", help="create even if similar skills exist")
    a = ap.parse_args()
    name = a.target.rstrip("/").split("/")[-1]
    if not valid_name(name):
        ap.error("use a kebab-case skill name of up to 64 characters, outside reserved claude-/anthropic- prefixes")
    if not 20 <= len(a.description.strip()) <= 1024 or "\n" in a.description or "\r" in a.description:
        ap.error("give a one-line description of 20 to 1024 characters: what the skill does and when")
    for script in a.script:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", script.removesuffix(".py")):
            ap.error(f"invalid script name {script!r}: use a simple Python name, such as check_input")
    root = a.root.expanduser().resolve()
    if not root.is_dir():
        print(f"error: search root not found: {root}; set --root to an existing folder", file=sys.stderr)
        return 7
    hits = similar(root, name, a.description)
    if a.search or (hits and not a.force):
        result = {"status": "similar" if hits else "none", "matches": [{"score": score, "path": str(s)} for score, s in hits]}
        if a.json:
            print(json.dumps(result, indent=2))
        else:
            print("Similar skills:" if hits else "Similar skills: none")
            for score, s in hits:
                print(f"  {score:4.0%}  {s}")
        return 1 if hits else 0
    skill = target_dir(a.target, root, a.description)
    if skill.exists():
        print(f"error: {skill} already exists", file=sys.stderr)
        return 2
    skill.mkdir(parents=True)
    body = SKILL_MD.format(name=name, desc=a.description.strip())
    (skill / "SKILL.md").write_text(body)
    (skill / "README.md").write_text(README_MD.format(name=name, desc=a.description.strip()))
    for s in a.script:
        out = skill / "scripts" / f"{s.removesuffix('.py')}.py"
        out.parent.mkdir(exist_ok=True)
        out.write_text(TEMPLATE.read_text().replace("NAME", out.stem))
        shutil.copymode(TEMPLATE, out)
        out.chmod(0o755)
    if (skill / "SKILL.md").read_text() != body or any(not (skill / "scripts" / f"{s.removesuffix('.py')}.py").is_file() for s in a.script):
        print(f"error: could not verify files in {skill}; check disk access", file=sys.stderr)
        return 1
    result = {"status": "draft", "path": str(skill), "scripts": a.script, "verified": True,
              "next": "Fill the empty sections of SKILL.md and README.md, implement tools, then run ak check."}
    if a.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"created draft {skill}/SKILL.md; files verified")
        print(result["next"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
