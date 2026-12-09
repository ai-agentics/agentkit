#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# ///
"""Lint every skill in agentkit and any linked overlay. Stdlib only.

Per-skill rules (frontmatter, size, references, script contract) come from tools/validate.py, so there is one
definition of a good skill. This adds the agentkit rules on top.

  task check                 static checks (fast)
  task check RUN=1           also run `--help` on every script (slow: uv resolves deps)
  task check PACK=bx         only that pack

Rules beyond AGENTS.md: nothing in this repo (the portable kit) may match an installed overlay's denylist.txt,
since overlays hold the private or employer-specific terms and this repo is public; no personal data anywhere;
skill names are unique across the kit and every overlay. Every text file git would commit is scanned by content
(narrow binary exclusions), and matches are never printed, only where they are. No generated overlay context may be
stageable. The catalogue (.claude-plugin/marketplace.json) must agree with every pack's plugin.json, and every skill
needs a README.md. Packs listed in SYNCED are copies of an upstream plugin: they get the safety scans but not the
authoring-style rules, so they stay identical to upstream. Exit 0 clean, 1 problems found.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

REPO = Path(__file__).resolve().parent.parent
OVERLAYS = REPO / "overlays"
SYNCED = {"kabu"}
_spec = importlib.util.spec_from_file_location("validate", REPO / "tools/validate.py")
validate = sys.modules["validate"] = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(validate)


def overlay_dirs() -> List[Path]:
    found = sorted(d for d in OVERLAYS.glob("*") if (d / "overlay.json").is_file()) if OVERLAYS.is_dir() else []
    if (REPO.parent / "overlay.json").is_file() and REPO.parent.resolve() not in [d.resolve() for d in found]:
        found.append(REPO.parent)
    return found


def load_denylist() -> "re.Pattern[str] | None":
    pats = [ln.strip() for d in overlay_dirs() if (d / "denylist.txt").is_file()
            for ln in (d / "denylist.txt").read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    return re.compile("|".join(f"(?:{x})" for x in pats), re.I) if pats else None


DENY = load_denylist()
# Personal data never goes in any repo: Slack user IDs, real email addresses and absolute home paths. Slack channel
# IDs are fine in a private overlay but not in the kit. Placeholders (U00000000, a@x.com, /home/user/) pass.
USER_ID = re.compile(r"\b[UW]0(?!0{6,})[A-Z0-9]{7,11}\b")
CHANNEL_ID = re.compile(r"\b[CGD]0[A-Z0-9]{7,11}\b")
EMAIL = re.compile(r"[\w.+-]+@(?!users\.noreply\.github\.com\b|example\.\w+\b|x\.com\b|co\.com\b"
                   r"|\d+x\d+(?:-\w+)?\.(?:png|jpe?g|webp)\b)[\w-]+\.[a-z.]{2,}")   # <screen>@<W>x<H>.png shot names
HOME_PATH = re.compile(r"(?<![\w.-])(?:/Users|/home)/(?!(?:you|user|name|example|runner|me|\$|<|\{)\b)[\w.-]+/")
# Files that are binary by nature are skipped by name; anything else is read and skipped only if it holds a NUL byte.
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".icns", ".pdf", ".zip", ".gz", ".tgz", ".xz", ".bz2",
                   ".7z", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".mov", ".wav", ".webm", ".pyc", ".so", ".dylib",
                   ".wasm", ".onnx", ".bin"}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv"}
PLACEHOLDER = "<fill in>"   # scaffolded READMEs carry this until the author writes them


@dataclass
class Skill:
    path: Path
    pack: str
    origin: str  # kit | <overlay name>
    problems: List[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.path.name


def rel(p: Path) -> str:
    for base in (REPO, *(d.resolve().parent for d in overlay_dirs())):
        try:
            return str(p.relative_to(base))
        except ValueError:
            pass
    return str(p)


def check_doc(s: Skill, outsiders: List[str]) -> None:
    r = validate.Report(str(s.path))
    text = validate.check_doc(s.path, r)
    s.problems.extend(r.problems)
    docs = [s.path / "SKILL.md", *sorted(f for f in (s.path / "references").rglob("*.md") if not validate.is_generated_context(s.path, f))] \
        if (s.path / "references").is_dir() else [s.path / "SKILL.md"]
    facade = validate.is_facade(text)
    for doc in docs:
        body = doc.read_text()
        for o in outsiders:
            if facade and (s.path.parent / o / "SKILL.md").is_file():
                continue
            if re.search(rf"(?<![\w-])/{o}\b|\b{o}\b skill|skills/{o}\b", body):
                s.problems.append(f"{rel(doc)}: names skill {o!r} (keep the leaf self-contained or declare a facade in Objective)")
    readme = s.path / "README.md"
    if not readme.is_file():
        s.problems.append("README.md is missing (SKILL.md is for the agent; README.md is for people)")
    elif any(ln.strip() == PLACEHOLDER for ln in readme.read_text().splitlines()):
        s.problems.append(f"README.md still has a scaffold line {PLACEHOLDER!r} to fill in")


def scan_lines(f: Path, kit: bool) -> List[str]:
    """Findings for one file, streamed line by line so a large text file is scanned, never skipped. Matches are never
    echoed: a CI log is public, so only the file, line and kind are shown."""
    out = []
    with f.open(errors="ignore") as fh:
        for i, line in enumerate(fh, 1):
            if kit and DENY and DENY.search(line):
                out.append(f"{rel(f)}:{i}: overlay-only term in the kit (move it to the overlay)")
            for kind, pat in (("slack user id", USER_ID), ("email address", EMAIL), ("absolute home path", HOME_PATH)):
                if pat.search(line):
                    out.append(f"{rel(f)}:{i}: personal data ({kind}); move it to ~/.config or an env var")
            if kit and CHANNEL_ID.search(line):
                out.append(f"{rel(f)}:{i}: personal data (slack channel id); move it to ~/.config or an env var")
    return out


def is_text(f: Path) -> bool:
    if not f.is_file() or f.is_symlink() or SKIP_DIRS & set(f.parts) or f.suffix.lower() in BINARY_SUFFIXES:
        return False
    try:
        with f.open("rb") as fh:
            return b"\0" not in fh.read(8192)
    except OSError:
        return False


def scan_text(root: Path, kit: bool) -> List[str]:
    """Findings in every text file under root. references/context/ holds links to overlay files; skip them."""
    out = []
    for f in sorted(root.rglob("*")):
        if is_text(f) and "context" not in f.relative_to(root).parts:
            out += scan_lines(f, kit)
    return out


def stageable() -> List[str]:
    """Every file git would commit (tracked, or untracked and not ignored), relative to the repo root."""
    r = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "-co", "--exclude-standard"], capture_output=True)
    if r.returncode:
        return [str(p.relative_to(REPO)) for p in sorted(REPO.rglob("*")) if p.is_file() and not SKIP_DIRS & set(p.parts)]
    return sorted(set(n.decode("utf-8", "surrogateescape") for n in r.stdout.split(b"\0") if n))


def scan_kit_repo(pack: str | None = None) -> List[str]:
    """Scan everything git would commit in the kit, by content; reject overlay context and absolute symlinks."""
    out = []
    for name in stageable():
        if pack and not name.startswith(f"packs/{pack}/"):
            continue
        f = REPO / name
        parts = Path(name).parts
        if "references" in parts and "context" in parts[parts.index("references"):]:
            out.append(f"{name}: generated overlay context must stay ignored, never tracked or stageable")
        elif f.is_symlink():
            if os.path.isabs(os.readlink(f)):
                out.append(f"{name}: tracked symlink with an absolute target")
        elif is_text(f):
            out += scan_lines(f, True)
    return out


def check_manifests() -> List[str]:
    """The catalogue and every pack agree (name, version, description, source), and configs parse."""
    out = []
    market_file = REPO / ".claude-plugin/marketplace.json"
    if not market_file.is_file():
        return [".claude-plugin/marketplace.json is missing"]
    try:
        market = json.loads(market_file.read_text())
        entries = {e["name"]: e for e in market["plugins"]}
        packs = {}
        for m in sorted((REPO / "packs").glob("*/.claude-plugin/plugin.json")):
            packs[json.loads(m.read_text())["name"]] = m.parent.parent
        json.loads((REPO / "agentkit.json").read_text())
    except (ValueError, KeyError, TypeError) as e:
        return [f"manifest does not parse: {type(e).__name__}"]
    if sorted(entries) != sorted(packs):
        out.append(f"marketplace plugins {sorted(entries)} differ from packs {sorted(packs)}; `ak new` adds a catalogue entry for a new pack")
    for name, root in packs.items():
        entry = entries.get(name)
        if entry is None:
            continue
        want = f"./{root.relative_to(REPO).as_posix()}"
        if entry.get("source") != want:
            out.append(f"{name}: catalogue source must be {want}")
        manifest = json.loads((root / ".claude-plugin/plugin.json").read_text())
        for key in ("name", "version", "description"):
            if manifest.get(key) != entry.get(key):
                out.append(f"{name}: {key} differs between plugin.json and the catalogue (edit both)")
        for config in ("hooks/hooks.json", ".mcp.json"):
            if (root / config).exists():
                try:
                    json.loads((root / config).read_text())
                except ValueError:
                    out.append(f"{name}/{config}: does not parse")
    return out


def scripts(s: Skill) -> List[Path]:
    return validate.scripts_of(s.path)


def check_scripts(s: Skill, run: bool) -> None:
    r = validate.Report(str(s.path))
    validate.check_scripts(s.path, r, run)
    s.problems.extend(r.problems)
    for line in r.ran:
        print(f"  {s.name}/{line}")


def discover() -> List[Skill]:
    out = [Skill(md.parent, md.parent.parent.parent.name, "kit") for md in sorted(REPO.glob("packs/*/skills/*/SKILL.md"))]
    for d in overlay_dirs():
        out += [Skill(md.parent, md.parent.parent.parent.name, d.name) for md in sorted(d.glob("packs/*/skills/*/SKILL.md"))]
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--pack")
    a = ap.parse_args()
    skills = discover()
    seen: dict = {}
    for s in skills:
        if s.name in seen:
            s.problems.append(f"duplicate skill name (also in {seen[s.name]})")
        seen[s.name] = f"{s.origin}/{s.pack}"
    bad = 0
    shown = [s for s in skills if not a.pack or s.pack == a.pack]
    for s in shown:
        if s.pack not in SYNCED:
            check_doc(s, [o.name for o in skills if o.name != s.name])
            check_scripts(s, a.run)
        if s.origin != "kit":   # overlay files are not in this repo's git
            s.problems.extend(scan_text(s.path, False))
        lines = len((s.path / "SKILL.md").read_text().splitlines())  # noqa: same count validate reports
        label = f"{s.origin}/{s.pack}/{s.name}"
        print(f"{'ok ' if not s.problems else 'BAD'} {label:45} SKILL.md={lines:3d} scripts={len(scripts(s))}")
        for p in s.problems[:8]:
            print(f"      - {p}")
        if len(s.problems) > 8:
            print(f"      ... {len(s.problems) - 8} more")
        bad += bool(s.problems)
    packs = sorted({(s.path.parent.parent, s.origin) for s in shown})
    findings = scan_kit_repo(a.pack) + ([] if a.pack else check_manifests())
    for x in findings:
        print(f"BAD kit: {x}")
    bad += bool(findings)
    if DENY is None:
        print("note: no overlay with a denylist.txt installed, so overlay-only terms are not checked")
    print(f"\n{len(shown)} skills in {len(packs)} packs, {bad} with problems")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
