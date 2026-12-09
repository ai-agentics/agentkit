#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# ///
"""Check the structure and tools in one or more skill folders.

    validate.py path/to/skill [more...] [--strict] [--run] [--json]

--run executes target code. Inspect it first. Help must exit 0; invalid arguments must exit 2.
--strict adds reference-depth and Python-entrypoint checks for the current authoring rules.
Exit codes: 0 all ok, 1 problems found, 2 bad args, 7 path is not a skill.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

MAX_LINES = 200
NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
RESERVED = ("claude-", "anthropic-")
FORBIDDEN = re.compile(r"/home/\w+/|/[U]sers/\w+/|C:\\Users\\|PLUGIN_ROOT|CLAUDE_SKILL_DIR|\$ARGUMENTS|(?<![\w)])!`")
REF = re.compile(r"references/[\w./-]+\.md")
MD_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+\.md)(?:#[^)]*)?\)")
SKILL_LINK = re.compile(r"(?:\.\./)+[a-z0-9][\w./-]*/SKILL\.md")
DRAFT = "Implement the task in " "run() before use."


@dataclass
class Report:
    path: str
    lines: int = 0
    scripts: int = 0
    problems: list[str] = field(default_factory=list)
    ran: list[str] = field(default_factory=list)


def frontmatter(text: str) -> dict[str, str]:
    """Minimal YAML front matter: `key: value` and folded/literal blocks (`key: >` + indented lines)."""
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    out: dict[str, str] = {}
    if not m:
        return out
    key = None
    for line in m.group(1).splitlines():
        if km := re.match(r"^(\w[\w-]*):\s*(.*)$", line):
            key, val = km.group(1), km.group(2).strip()
            out[key] = "" if val in (">", "|", ">-", "|-") else val.strip("'\"")
        elif key and line.startswith((" ", "\t")):
            out[key] = (out[key] + " " + line.strip()).strip()
    return out


def scripts_of(skill: Path) -> list[Path]:
    d = skill / "scripts"
    return sorted(p for p in d.iterdir() if (p.is_file() or p.is_symlink()) and not p.name.startswith(("_", "."))
                  and p.suffix not in (".pyc", ".md")) if d.is_dir() else []


def valid_name(name: str) -> bool:
    return bool(NAME.fullmatch(name)) and len(name) <= 64 and not name.startswith(RESERVED)


def is_facade(text: str) -> bool:
    """A facade declares its role in the Objective section."""
    objective = re.search(r"^# Objective\s*\n(.*?)(?=^# |\Z)", text, re.M | re.S)
    return bool(objective and re.search(r"^Role: facade\.?\s*$", objective.group(1), re.M))


def is_generated_context(skill: Path, f: Path) -> bool:
    """references/context/ holds links to private overlay notes written by `ak link`: not part of the skill's authoring."""
    return f.relative_to(skill).parts[:2] == ("references", "context")


def check_doc(skill: Path, r: Report, strict: bool = False) -> str:
    md = skill / "SKILL.md"
    text = md.read_text()
    r.lines = len(text.splitlines())
    fm = frontmatter(text)
    if fm.get("name") != skill.name:
        r.problems.append(f"frontmatter name {fm.get('name')!r} != directory name {skill.name!r}")
    if not valid_name(skill.name):
        r.problems.append("use a kebab-case name of up to 64 characters, outside reserved claude-/anthropic- prefixes")
    desc = fm.get("description", "")
    if not desc:
        r.problems.append("missing description (it decides whether the skill is ever used)")
    elif len(desc) > 1024:
        r.problems.append(f"description is {len(desc)} characters (max 1024)")
    if r.lines > MAX_LINES:
        r.problems.append(f"SKILL.md has {r.lines} lines (max {MAX_LINES}): remove excess text; split only conditional detail")
    if empty := [i for i, ln in enumerate(text.splitlines(), 1) if re.fullmatch(r"\s*(\d+\.|-)\s*", ln)]:
        r.problems.append(f"unfinished scaffold: empty list items on lines {empty[:5]}")
    for i, line in enumerate(text.splitlines(), 1):   # file:line:kind only; never echo the match (it may be personal data)
        if FORBIDDEN.search(line):
            r.problems.append(f"SKILL.md:{i}: absolute path or harness-only syntax")
    # Link and reference targets can be private paths: report file:line:kind only, never the target.
    for i, line in enumerate(text.splitlines(), 1):
        for ref in REF.findall(line):
            if not (skill / ref).is_file():
                r.problems.append(f"SKILL.md:{i}: names a references/ file that does not exist")
        for dest in MD_LINK.findall(line):
            if "://" not in dest and not (skill / dest).is_file():
                r.problems.append(f"SKILL.md:{i}: links to a Markdown file that does not exist")
        if strict:
            for dest in SKILL_LINK.findall(line):
                if not is_facade(text):
                    r.problems.append(f"SKILL.md:{i}: leaf skill links to another skill; keep it self-contained or set Role: facade in Objective")
                elif not re.fullmatch(r"\.\./[a-z0-9-]+/SKILL\.md", dest):
                    r.problems.append(f"SKILL.md:{i}: facade link must be ../<skill>/SKILL.md within the same plugin")
                elif not (skill / dest).is_file():
                    r.problems.append(f"SKILL.md:{i}: facade link points to a missing skill")
    refs = sorted(f for f in (skill / "references").rglob("*.md") if not is_generated_context(skill, f)) if (skill / "references").is_dir() else []
    for f in refs:   # a file in a nested folder counts as named when SKILL.md names its folder (pick-one sets)
        folder = f"{f.parent.relative_to(skill)}/"
        if str(f.relative_to(skill)) not in text and (folder == "references/" or folder not in text):
            r.problems.append(f"{f.relative_to(skill)}: orphan reference (never named in SKILL.md, so never loaded)")
        body = f.read_text()
        for i, line in enumerate(body.splitlines(), 1):
            if strict and (REF.search(line) or any("://" not in dest for dest in MD_LINK.findall(line))):
                r.problems.append(f"{f.relative_to(skill)}:{i}: link to supporting Markdown directly from SKILL.md, not another reference")
    return text


def check_scripts(skill: Path, r: Report, run: bool, strict: bool = False) -> None:
    for p in scripts_of(skill):
        r.scripts += 1
        if p.is_symlink() and not p.exists():
            r.problems.append(f"broken symlink scripts/{p.name}")
            continue
        src = p.read_text(errors="ignore")
        if strict and DRAFT in src:
            r.problems.append(f"scripts/{p.name}: implement the template's run() function before use")
        python = p.suffix == ".py" or bool(re.match(r"#![^\n]*(?:python|uv run)", src))
        runnable = src.startswith("#!") and p.stat().st_mode & 0o111
        if strict and not python and (runnable or p.suffix in {".sh", ".bash", ".js", ".ts"}):
            r.problems.append(f"scripts/{p.name}: use a Python script")
            continue
        if python:
            try:
                compile(src, str(p), "exec")
            except SyntaxError as e:
                r.problems.append(f"scripts/{p.name}: syntax error line {e.lineno}: {e.msg}")
                continue
        if strict and python and "__name__" in src and "__main__" in src and not runnable:
            r.problems.append(f"scripts/{p.name}: add a shebang and execute permission")
        if not run or not runnable:
            continue
        for args, want in ((["--help"], 0), (["--definitely-not-an-option"], 2)):
            try:
                code = subprocess.run([str(p), *args], capture_output=True, text=True, timeout=300).returncode
            except subprocess.TimeoutExpired:
                code = -1
            except OSError as e:
                r.problems.append(f"scripts/{p.name}: cannot start ({type(e).__name__}); check its interpreter and permissions")
                break
            r.ran.append(f"scripts/{p.name} {args[0]}: exit {code}")
            if code != want:
                r.problems.append(f"scripts/{p.name} {args[0]} exited {code} (want {want})")


def validate(skill: Path, run: bool = False, strict: bool = False) -> Report:
    r = Report(str(skill))
    if not (skill / "SKILL.md").is_file():
        r.problems.append("no SKILL.md")
        return r
    check_doc(skill, r, strict)
    check_scripts(skill, r, run, strict)
    return r


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("skills", nargs="+", type=Path)
    ap.add_argument("--run", action="store_true", help="also run each script's --help and a bad-argument case")
    ap.add_argument("--strict", action="store_true", help="also check reference depth and Python entrypoints")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    missing = [str(s) for s in a.skills if not (s / "SKILL.md").is_file()]
    if missing:
        print(f"error: not a skill directory (no SKILL.md): {', '.join(missing)}", file=sys.stderr)
        return 7
    reports = [validate(s.resolve(), a.run, a.strict) for s in a.skills]
    if a.json:
        print(json.dumps([asdict(r) for r in reports], indent=1))
    for r in reports if not a.json else []:
        print(f"{'ok ' if not r.problems else 'BAD'} {r.path}  SKILL.md={r.lines} scripts={r.scripts}")
        for line in r.ran:
            print(f"      ran {line}")
        for p in r.problems:
            print(f"      - {p}")
    return 1 if any(r.problems for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
