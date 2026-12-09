#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# ///
"""ak - agentkit logic behind the Taskfile: packs, launch, links, vendor sync, doctor. Stdlib only.

Layout (this repo):
  packs/<pack>/                 portable packs: .claude-plugin/plugin.json + skills/<skill>/SKILL.md [+ commands/, bin/, lib/, jobs/]
  overlays/<name>/              gitignored link to your own private or employer repo: overlay.json, overlay.env,
                                denylist.txt, packs/<pack>/, context/<skill>.md
  vendor/<pack>/                third-party packs (gitignored, rebuilt from vendor.lock.json; empty by default)
  Scopes (agentkit.json) choose overlays: p = none, w/a = all.

  ak.py cop w [packs...] [-- args]   launch a harness (cop, cc, pi) with a scope's packs
  ak.py dirs w [packs...]            plugin dirs, one per line (cron uses this)
  ak.py list [w|p|a]                 packs and skills
  ak.py link [--dry-run]             global skills + commands, bin tools, overlay context + env, ak + cop-w.. shims
  ak.py overlay NAME URL [--dir D]   clone an overlay repo (default ../agentkit-NAME) and link it as overlays/NAME
  ak.py install                      link + vendor sync + doctor (what a fresh machine needs)
  ak.py update                       git pull every repo, then install
  ak.py vendor                       (re)build vendor/<pack>/ from vendor.lock.json
  ak.py doctor                       tools, harnesses, links, duplicate skills, secrets

Exit codes: 0 ok, 1 problems found (doctor), 10 install finished with doctor problems, 2 bad args, 3 missing prerequisite, 4 file system error,
5 some paths skipped because they are not from agentkit, 6 network/git, 7 not found.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OVERLAYS = REPO / "overlays"
CONFIG = json.loads((REPO / "agentkit.json").read_text())
SCOPES: dict[str, list[str]] = CONFIG["scopes"]   # scope -> overlay names it loads ("*" = every installed overlay)
HARNESSES: dict[str, dict] = CONFIG["harnesses"]
ALIASES: dict[str, str] = {a: h for h, spec in HARNESSES.items() for a in spec.get("aliases", [spec["alias"]])}
SESSION: list[str] = CONFIG.get("session", [])    # kit packs loaded per session; every other kit pack is global
DOCTOR_WARNINGS = 10   # `ak install` finished, but doctor found problems: distinct from a failure (any other code)
WINDOWS = os.name == "nt"
expand = lambda p: Path(os.path.expandvars(os.path.expanduser(p)))
SECRETS = expand(CONFIG.get("secrets_dir", "~/.config/secrets"))
ENV_FILE = expand(CONFIG.get("env_file", "~/.config/agentkit/env"))
STATE = expand(CONFIG.get("state_file", "~/.config/agentkit/links.json"))   # what ak linked, so it never touches anything else
PATH = os.pathsep.join(os.path.expanduser(d) for d in os.environ.get("PATH", "").split(os.pathsep))   # shells expand ~ in PATH, which() does not
BIN = expand(CONFIG["bin_dir"])


@dataclass
class Pack:
    name: str
    origin: str  # kit | vendor | <overlay name>
    path: Path

    @property
    def skills(self) -> list[Path]:
        d = self.path / "skills"
        return sorted(p.parent for p in d.glob("*/SKILL.md")) if d.is_dir() else []

    @property
    def commands(self) -> list[Path]:
        return sorted((self.path / "commands").glob("*.md"))


def die(msg: str, code: int = 2) -> None:
    print(f"ak: {msg}", file=sys.stderr)
    sys.exit(code)


def overlays() -> dict[str, Path]:
    """Installed overlays: name -> resolved repo dir (overlays/<name> is usually a symlink to a sibling clone)."""
    found = {d.name: d.resolve() for d in sorted(OVERLAYS.iterdir()) if (d / "overlay.json").is_file()} if OVERLAYS.is_dir() else {}
    metadata = REPO.parent / "overlay.json"
    if metadata.is_file():
        name = json.loads(metadata.read_text()).get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            die(f"{metadata}: set a lowercase overlay name with letters, digits and dashes")
        if name in found and found[name] != REPO.parent.resolve():
            die(f"overlay {name!r} exists both beside the bundled kit and in {OVERLAYS}", 1)
        found[name] = REPO.parent.resolve()
    return found


def overlay_meta(name: str) -> dict:
    return json.loads((overlays()[name] / "overlay.json").read_text())


def scope_overlays(scope: str) -> list[str]:
    want = SCOPES[scope]
    return [o for o in overlays() if "*" in want or o in want]


def is_global(p: "Pack") -> bool:
    if p.origin == "kit":
        return p.name not in SESSION
    if p.origin == "vendor":
        return False
    return p.name in overlay_meta(p.origin).get("global", [])


def on_name(p: "Pack") -> bool:
    """Packs a launch loads only when named: vendor packs outside vendor_default, overlay packs in on_name."""
    if p.origin == "vendor":
        return p.name not in CONFIG.get("vendor_default", [])
    return p.origin != "kit" and p.name in overlay_meta(p.origin).get("on_name", [])


def _packs_in(d: Path, origin: str) -> list[Pack]:
    return [Pack(json.loads(m.read_text())["name"], origin, m.parent.parent) for m in sorted(d.glob("*/.claude-plugin/plugin.json"))]


def discover() -> list[Pack]:
    packs = _packs_in(REPO / "packs", "kit")
    for name, path in overlays().items():
        packs += _packs_in(path / "packs", name)
    return packs + _packs_in(REPO / "vendor", "vendor")


def in_scope(p: Pack, scope: str) -> bool:
    return p.origin in ("kit", "vendor") or p.origin in scope_overlays(scope)


def select(scope: str, names: list[str]) -> list[Pack]:
    """Packs passed per session: the scope's packs minus global ones (those are always loaded)."""
    if scope not in SCOPES:
        die(f"unknown scope {scope!r} (use {', '.join(SCOPES)})")
    found = [p for p in discover() if in_scope(p, scope)]
    packs = [p for p in found if not is_global(p)]
    by_name = {p.name: p for p in packs}
    if names:
        names = [n for n in names if n not in {p.name for p in found if is_global(p)}]   # global ones are already loaded
        missing = [n for n in names if n not in by_name]
        if missing:
            die(f"no pack {missing} in scope {scope!r}; have: {', '.join(sorted(by_name))}", 7)
        return [by_name[n] for n in names]
    return [p for p in packs if not on_name(p)]


def split_args(rest: list[str]) -> tuple[list[str], list[str]]:
    """Leading args that name a pack are packs; the rest (after an optional --) goes to the harness."""
    known = {p.name for p in discover()}
    i = 0
    while i < len(rest) and rest[i] in known:
        i += 1
    extra = rest[i:]
    return rest[:i], extra[1:] if extra[:1] == ["--"] else extra


def read_env(f: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in f.read_text().splitlines() if f.is_file() else []:
        if m := re.match(r"^\s*(?:export\s+)?([A-Za-z_]\w*)=(.*)$", line):
            env[m.group(1)] = os.path.expanduser(m.group(2).strip().strip("'\""))
    return env


def load_env(scope: str) -> dict[str, str]:
    """Overlay config (overlay.env), then secrets: common.env, <overlay>.env for the scope's overlays."""
    env: dict[str, str] = {}
    for o in scope_overlays(scope):
        env.update(read_env(overlays()[o] / "overlay.env"))
    for name in ["common", *scope_overlays(scope)]:
        env.update(read_env(SECRETS / f"{name}.env"))
    return env


def cmd_launch(harness: str, scope: str, rest: list[str]) -> int:
    h = HARNESSES[harness]
    names, extra = split_args(rest)
    packs = select(scope, names)
    args = list(h["cmd"])
    for p in packs:
        args += [h["flag"], str(p.path / "skills" if h.get("target") == "skills" else p.path)]
    args += extra
    exe = shutil.which(args[0], path=PATH)
    if exe is None:
        die(f"{args[0]} not found on PATH", 3)
    env = {**os.environ, **{k: str(expand(v)) for k, v in h.get("env", {}).items()}, **load_env(scope), "AK_SCOPE": scope}
    print(f"ak: {harness} [{scope}] packs: {', '.join(p.name for p in packs) or '(global only)'}", file=sys.stderr)
    if WINDOWS:   # no real exec on Windows
        return subprocess.call([exe, *args[1:]], env=env)
    os.execvpe(exe, args, env)
    return 0


def cmd_dirs(scope: str, names: list[str]) -> int:
    for p in select(scope, names):
        print(p.path)
    return 0


def cmd_list(scope: str | None) -> int:
    if scope and scope not in SCOPES:
        die(f"unknown scope {scope!r} (use {', '.join(SCOPES)})")
    for p in discover():
        if scope and not in_scope(p, scope):
            continue
        tag = "global" if is_global(p) else ("on-name" if on_name(p) else "")
        cmds = f" + {len(p.commands)} commands" if p.commands else ""
        print(f"{p.origin:8} {p.name:12} {len(p.skills):2d} skills{cmds} {tag}")
        print(f"{'':20}{', '.join(s.name for s in p.skills)}")
    return 0


# ---------- links (symlinks; on Windows without symlink rights, copies) ----------
# ak only touches what it made: every link, copy and shim is recorded in STATE, and a path is replaced or removed
# only while it still matches its record. Anything else (user files, other links, broken links) is skipped and
# reported. A dry run takes the same decisions and writes nothing.

def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def symlinks_work() -> bool:
    """ak links with symlinks only. Where they cannot be made (Windows without Developer Mode) it refuses before writing:
    a recursive copy cannot be told apart from the user's own edits and additions."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            os.symlink(tmp, Path(tmp) / "probe", target_is_directory=True)
            return True
        except OSError:
            return False


class Links:
    def __init__(self, dry: bool) -> None:
        self.dry = dry
        self.state: dict[str, dict] = json.loads(STATE.read_text()) if STATE.is_file() else {}
        self.start = json.dumps(self.state, sort_keys=True)
        self.wanted: set[str] = set()
        self.scope: set[str] = set()   # directories this invocation manages: only entries directly inside are pruned
        self.skipped = 0

    def owned(self, path: Path) -> bool:
        e = self.state.get(str(path))
        if not e:
            return False
        if e["kind"] == "link":
            return path.is_symlink() and os.readlink(path) == e["target"]
        return path.is_file() and not path.is_symlink() and sha(path.read_bytes()) == e["sha"]   # bytes: never decode a user's file

    def report(self, verb: str, path: Path) -> str:
        print(f"{'plan ' if self.dry else ''}{verb:7} {path}")
        self.skipped += verb == "skip"
        return verb

    def remove(self, path: Path) -> None:
        path.unlink()   # only ever a link or shim we recorded; never a directory tree

    def place(self, src: Path, path: Path) -> str:
        """Make path a link to src. Verbs: link, relink (ours, stale), same, skip (not ours)."""
        self.wanted.add(str(path))
        present = path.is_symlink() or path.exists()
        if present and path.is_symlink() and path.exists() and path.resolve() == src.resolve():
            return self.report("same", path)
        if present and not self.owned(path):
            return self.report("skip", path)
        verb = "relink" if present else "link"
        if not self.dry:
            if present:
                self.remove(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(src, target_is_directory=src.is_dir())
            self.state[str(path)] = {"kind": "link", "target": os.readlink(path)}
        return self.report(verb, path)

    def write(self, path: Path, body: str) -> str:
        """Make path a small executable with this body (a shim)."""
        self.wanted.add(str(path))
        present = path.is_symlink() or path.exists()
        data = body.encode()
        if present and path.is_file() and not path.is_symlink() and path.read_bytes() == data:
            return self.report("same", path)
        if present and not self.owned(path):
            return self.report("skip", path)
        if not self.dry:
            BIN.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o755)
            self.state[str(path)] = {"kind": "file", "sha": sha(data)}
        return self.report("relink" if present else "link", path)

    def prune(self) -> None:
        for name in sorted(set(self.state) - self.wanted):
            path = Path(name)
            if str(path.parent) not in self.scope:
                continue   # a destination this run did not manage (e.g. the other COPILOT_HOME): leave it
            if self.owned(path):
                if not self.dry:
                    self.remove(path)
                    if path.parent.name == "context" and not any(path.parent.iterdir()):
                        path.parent.rmdir()
                print(f"{'plan ' if self.dry else ''}unlink  {path}")
            if not self.dry:
                del self.state[name]

    def save(self) -> None:
        if self.dry or json.dumps(self.state, sort_keys=True) == self.start:
            return
        STATE.parent.mkdir(parents=True, exist_ok=True)
        write_private(STATE, json.dumps(self.state, indent=1, sort_keys=True) + "\n")


def write_private(path: Path, body: str) -> None:
    """Write a file only its owner can read (secrets-adjacent state and env)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(body)
    if not WINDOWS:
        path.chmod(0o600)


def shim_body(posix: str, cmd: str) -> str:
    return f"@{cmd} %*\r\n" if WINDOWS else f"#!/bin/sh\nexec {posix} \"$@\"\n"


def copilot_skill_dirs() -> list[Path]:
    """The skill dir of the active Copilot home: $COPILOT_HOME, else ~/.copilot. Created on link if missing."""
    return [expand(os.environ.get("COPILOT_HOME") or "~/.copilot") / "skills"]


def cmd_link(dry: bool) -> int:
    if not dry and not symlinks_work():
        print("ak: this system cannot create symbolic links, and ak does not copy (a copy could overwrite your edits). "
              "On Windows, turn on Developer Mode (Settings > For developers), then run ak link again.", file=sys.stderr)
        return 4
    L = Links(dry)
    L.wanted.update(str(OVERLAYS / name) for name in overlays())   # recorded by `ak overlay`; keep them
    L.scope.add(str(OVERLAYS))
    packs = discover()
    gpacks = [p for p in packs if is_global(p)]
    skills = {s.name: s for p in gpacks for s in p.skills}
    commands = {c.name: c for p in gpacks for c in p.commands}
    shared = expand(CONFIG["global_skill_dirs"][0])
    for i, d in enumerate(map(expand, CONFIG["global_skill_dirs"])):
        if i == 0 or d.parent.exists():   # the first dir is the shared one (pi, Copilot): always create it
            L.scope.add(str(d))
            for name, src in skills.items():
                L.place(src, d / name)
    for d in map(expand, CONFIG.get("command_dirs", [])):
        if d.parent.exists():
            L.scope.add(str(d))
            for name, src in commands.items():
                L.place(src, d / name)
    for copilot in copilot_skill_dirs():
        L.scope.update((str(copilot), str(copilot.parent)))   # only the active home; another home keeps its links
        if copilot.is_dir() and not copilot.is_symlink():
            for name, src in skills.items():
                L.place(src, copilot / name)
        elif copilot.is_symlink() and not owned_link_to(L, copilot):
            L.report("skip", copilot)
        else:
            L.place(shared, copilot)
    link_context(packs, L)
    L.scope.add(str(BIN))
    write_env(dry)
    for p in packs:
        for tool in sorted((p.path / "bin").glob("*")) if (p.path / "bin").is_dir() else []:
            other = shutil.which(tool.name, path=PATH)
            if other and Path(other).resolve() != tool.resolve() and Path(other).parent != BIN:
                print(f"{'plan ' if dry else ''}note    {tool.name}: {other} already on PATH; not linked")
            else:
                L.place(tool, BIN / tool.name)
    uv, me = "uv run --quiet --script", REPO / "tools" / "ak.py"
    L.write(BIN / ("ak.cmd" if WINDOWS else "ak"), shim_body(f'task --exit-code -d "{REPO}"', f'task --exit-code -d "{REPO}"'))
    for h, spec in HARNESSES.items():
        for alias in spec.get("aliases", [spec["alias"]]):
            for s in SCOPES:
                name = f"{alias}-{s}" + (".cmd" if WINDOWS else "")
                L.write(BIN / name, shim_body(f'{uv} "{me}" {h} {s}', f'{uv} "{me}" {h} {s}'))
    L.prune()
    L.save()
    if L.skipped:
        print(f"{L.skipped} path(s) skipped: they exist and are not from agentkit. Move or remove them, then run ak link again.")
    return 5 if L.skipped else 0


def owned_link_to(L: Links, path: Path) -> bool:
    return L.owned(path) or (path.is_symlink() and path.exists() and path.resolve() == expand(CONFIG["global_skill_dirs"][0]).resolve())


def link_context(packs: list[Pack], L: Links) -> None:
    """overlays/<o>/context/<skill>.md -> <kit skill>/references/context/<o>.md. These links are generated and
    ignored by git (.gitignore) and `ak check` rejects any that are tracked."""
    kit = {s.name: s for p in packs if p.origin == "kit" for s in p.skills}
    L.scope.update(str(s / "references" / "context") for s in kit.values())
    for o, path in overlays().items():
        for f in sorted((path / "context").glob("*.md")):
            if f.stem not in kit:
                print(f"skip     context {o}/{f.name}: no kit skill {f.stem!r}")
                continue
            L.place(f, kit[f.stem] / "references" / "context" / f"{o}.md")


def write_env(dry: bool) -> None:
    """Merge every installed overlay's overlay.env into one file scripts can read outside an ak launch (cron)."""
    lines = ["# written by `ak link` from overlays/*/overlay.env; edit those, not this file"]
    for o, path in overlays().items():
        lines += [f"# {o}", *(f"{k}={v}" for k, v in read_env(path / "overlay.env").items())]
    body = "\n".join(lines) + "\n"
    if dry:
        print(f"plan     {ENV_FILE}")
    elif not ENV_FILE.is_file() or ENV_FILE.read_text() != body or ENV_FILE.stat().st_mode & 0o077:
        ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
        write_private(ENV_FILE, body)
        print(f"wrote    {ENV_FILE}")


def cmd_overlay(name: str, url: str, where: str | None) -> int:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        die("overlay name must be lowercase letters, digits and dashes")
    dest = expand(where) if where else REPO.parent / f"{REPO.name}-{name}"
    if not (dest / ".git").exists():
        r = subprocess.run(["git", "clone", "--quiet", url, str(dest)], capture_output=True, text=True)
        if r.returncode:
            die(f"clone {url}: {r.stderr.strip()[-200:]}", 6)
        print(f"cloned   {url} -> {dest}")
    if not (dest / "overlay.json").is_file():
        die(f"{dest} has no overlay.json", 7)
    L = Links(False)
    if L.place(dest, OVERLAYS / name) == "skip":
        die(f"{OVERLAYS / name} exists and is not from agentkit", 5)
    L.save()
    return cmd_install()


# ---------- vendor packs: third-party skills rebuilt from vendor.lock.json ----------

def fetch_commit(url: str, commit: str, dest: Path) -> bool:
    """Check out exactly this commit of url into dest (a pinned, reviewable source)."""
    steps = [["init", "--quiet"], ["remote", "add", "origin", url], ["fetch", "--quiet", "--depth", "1", "origin", commit],
             ["checkout", "--quiet", "--detach", "FETCH_HEAD"]]
    dest.mkdir(parents=True)
    for step in steps:
        if subprocess.run(["git", "-C", str(dest), *step], capture_output=True, text=True).returncode:
            return False
    head = subprocess.run(["git", "-C", str(dest), "rev-parse", "HEAD"], capture_output=True, text=True)
    return head.returncode == 0 and head.stdout.strip() == commit


def cmd_vendor() -> int:
    lock = json.loads((REPO / "vendor.lock.json").read_text())["skills"]
    if not shutil.which("git"):
        die("git not found", 3)
    by_url: dict[str, list[tuple[str, dict]]] = {}
    for name, s in lock.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", s.get("pack", "tools")) \
                or ".." in Path(s["skillPath"]).parts or Path(s["skillPath"]).is_absolute():
            die(f"vendor.lock.json: bad name, pack or skillPath for {name!r}")
        by_url.setdefault(s["sourceUrl"], []).append((name, s))
    bad = 0
    with tempfile.TemporaryDirectory() as tmp:
        for i, (url, skills) in enumerate(sorted(by_url.items())):
            dest = Path(tmp) / str(i)
            commits = {s.get("commit", "") for _, s in skills}
            if any(not re.fullmatch(r"[0-9a-f]{40}", c) for c in commits):
                print(f"BAD  {url}: every vendor.lock.json entry needs a 40-character \"commit\" to pin")
                bad += 1
                continue
            if len(commits) != 1:
                print(f"BAD  {url}: entries from one source must pin the same commit")
                bad += 1
                continue
            (commit,) = commits
            if not fetch_commit(url, commit, dest):
                print(f"BAD  {url}: cannot fetch pinned commit {commit}")
                bad += 1
                continue
            for name, s in skills:
                pack = REPO / "vendor" / s.get("pack", "tools")
                src, out = dest / Path(s["skillPath"]).parent, pack / "skills" / name
                if out.exists():
                    shutil.rmtree(out)
                shutil.copytree(src, out, ignore=shutil.ignore_patterns(".git"))
                for fix in s.get("patches", []):   # local fixes, re-applied on every sync; warn when upstream moved
                    f = out / fix["file"]
                    text = f.read_text()
                    if fix["new"] in text:
                        continue
                    if fix["old"] not in text:
                        print(f"warn vendor/{pack.name}/{name}: patch no longer applies to {fix['file']}: {fix['old'][:50]}...")
                        continue
                    f.write_text(text.replace(fix["old"], fix["new"], 1))
                manifest = pack / ".claude-plugin" / "plugin.json"
                if not manifest.exists():
                    manifest.parent.mkdir(parents=True)
                    manifest.write_text(json.dumps({"name": pack.name, "version": "1.0.0", "description": "Third-party skills (vendored).",
                                                    "skills": "./skills/"}) + "\n")
                print(f"ok   vendor/{pack.name}/{name}  <- {s['source']}@{commit[:10]}")
    return 6 if bad else 0


# ---------- doctor ----------

def cmd_doctor() -> int:
    bad = 0
    for tool in ("git", "uv", "task", "gh"):
        ok = shutil.which(tool, path=PATH) is not None
        bad += not ok and tool != "gh"
        print(f"{'ok ' if ok else ('-- ' if tool == 'gh' else 'BAD')} tool {tool}")
    for h, spec in HARNESSES.items():
        ok = shutil.which(spec["cmd"][0], path=PATH) is not None
        print(f"{'ok ' if ok else '-- '} harness {h}: {spec['cmd'][0]}{'' if ok else ' (not installed here)'}")
    print(f"{'ok ' if str(BIN) in os.environ.get('PATH', '') else 'BAD'} {BIN} on PATH")
    bad += str(BIN) not in os.environ.get("PATH", "")
    want = {s.name for p in discover() if is_global(p) for s in p.skills}
    copilot = copilot_skill_dirs()
    skill_dirs = list(dict.fromkeys([*map(expand, CONFIG["global_skill_dirs"]), *copilot]))
    for d in skill_dirs:
        if d in copilot and not d.is_dir():
            bad += 1
            print(f"BAD {d}: missing skill directory (run ak link)")
        if d.is_dir():
            have = {e.name for e in d.iterdir() if (e / "SKILL.md").is_file()}
            missing = sorted(want - have)
            bad += bool(missing)
            print(f"{'ok ' if not missing else 'BAD'} {d}: {len(want & have)} of {len(want)} global skills"
                  + (f"; missing {', '.join(missing[:6])}{'...' if len(missing) > 6 else ''} (run ak link)" if missing else ""))
    mine = Links(True)
    for d in dict.fromkeys([*skill_dirs, *map(expand, CONFIG.get("command_dirs", []))]):
        if d.is_dir():
            dangling = [e for e in d.iterdir() if e.is_symlink() and not e.exists()]
            broken = [e.name for e in dangling if mine.owned(e)]   # only our own broken links are a problem
            unmanaged = [] if mine.owned(d) else sorted(e.name for e in d.iterdir() if not mine.owned(e))
            if unmanaged:
                print(f"--  {d}: not from agentkit: {', '.join(unmanaged)}")
            bad += bool(broken)
            print(f"{'ok ' if not broken else 'BAD'} {d}{' broken: ' + ', '.join(broken) if broken else ''}")
    names: dict[str, str] = {}
    for p in discover():
        for s in p.skills:
            if s.name in names:
                bad += 1
                print(f"BAD duplicate skill {s.name}: {names[s.name]} and {p.origin}/{p.name}")
            names[s.name] = f"{p.origin}/{p.name}"
    for o, d in overlays().items():
        print(f"ok  overlay {o} -> {d}{'' if (d / 'denylist.txt').is_file() else ' (no denylist.txt: ak check cannot guard the kit)'}")
    print(f"{'ok ' if SECRETS.is_dir() else '-- '} secrets dir {SECRETS}{'' if SECRETS.is_dir() else ' (none yet)'}")
    for f in sorted(SECRETS.glob("*.env")) if SECRETS.is_dir() and not WINDOWS else []:
        mode = f.stat().st_mode & 0o777
        bad += mode & 0o077 != 0
        print(f"{'ok ' if mode & 0o077 == 0 else 'BAD'} {f.name} mode {oct(mode)} (want 0o600)")
    return 1 if bad else 0


def cmd_update() -> int:
    repos: list[Path] = []
    for path in [REPO, *overlays().values()]:
        root = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        if root.returncode:
            print(f"BAD git root {path}: {root.stderr.strip()[-200:]}")
            return 6
        repo = Path(root.stdout.strip()).resolve()
        if repo not in repos:
            repos.append(repo)
    for repo in repos:
        r = subprocess.run(["git", "-C", str(repo), "pull", "--ff-only", "--quiet"], capture_output=True, text=True)
        print(f"{'ok ' if not r.returncode else 'BAD'} pull {repo.name}{'' if not r.returncode else ': ' + r.stderr.strip()[-200:]}")
        if r.returncode:
            return 6
    return cmd_install()


def cmd_install() -> int:
    vendored = cmd_vendor() if not (REPO / "vendor").is_dir() else 0
    linked = cmd_link(False)
    healthy = cmd_doctor()
    return vendored or linked or (DOCTOR_WARNINGS if healthy else 0)


def main() -> int:
    argv = sys.argv[1:]
    if argv and (argv[0] in HARNESSES or argv[0] in ALIASES):
        if len(argv) < 2:
            die(f"usage: ak.py {argv[0]} <{'|'.join(SCOPES)}> [packs...] [-- args]")
        return cmd_launch(argv[0] if argv[0] in HARNESSES else ALIASES[argv[0]], argv[1], argv[2:])
    ap = argparse.ArgumentParser(prog="ak.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("dirs")
    d.add_argument("scope")
    d.add_argument("packs", nargs="*")
    sub.add_parser("list").add_argument("scope", nargs="?")
    sub.add_parser("link").add_argument("--dry-run", action="store_true")
    o = sub.add_parser("overlay")
    o.add_argument("name")
    o.add_argument("url")
    o.add_argument("--dir")
    for c in ("install", "update", "vendor", "doctor"):
        sub.add_parser(c)
    a = ap.parse_args(argv)
    try:
        return run(a)
    except Exception as e:   # never a bare traceback (exit 1 is "doctor found problems"): fail loudly with exit 4
        print(f"ak: error: {type(e).__name__}: {e}", file=sys.stderr)
        return 4


def run(a: argparse.Namespace) -> int:
    return {"dirs": lambda: cmd_dirs(a.scope, a.packs), "list": lambda: cmd_list(a.scope), "link": lambda: cmd_link(a.dry_run), "overlay": lambda: cmd_overlay(a.name, a.url, a.dir),
            "install": cmd_install, "update": cmd_update, "vendor": cmd_vendor, "doctor": cmd_doctor}[a.cmd]()


if __name__ == "__main__":
    sys.exit(main())
