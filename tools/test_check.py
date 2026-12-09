#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# ///
"""Tests for check.py: the personal-data scan covers every text format, never echoes matches, and keeps overlay
context out of git. All markers are synthetic."""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check

# built from parts so this file does not match the scan it tests
EMAIL = "someone" + "@" + "acme-corp.io"
HOME = "/" + "Users/jdoe/project"
SLACK = "U01" + "ABCDEFGH"
GIT = "git"


class ScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve()
        for p in (patch.object(check, "REPO", self.repo), patch.object(check, "DENY", None)):
            p.start()
            self.addCleanup(p.stop)
        self.git("init", "-q")

    def git(self, *a: str) -> str:
        return subprocess.run([GIT, "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                              capture_output=True, text=True, check=True).stdout

    def put(self, name: str, body: bytes | str) -> Path:
        f = self.repo / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(body if isinstance(body, bytes) else body.encode())
        return f

    def test_every_text_format_is_scanned_by_content(self) -> None:
        for suffix in (".html", ".snap", ".mjs", ".cjs", ".ps1", ".lock", ".toml", ".cfg", ".svg", ".csv", ""):
            self.put(f"packs/p/data/file{suffix}", f"contact {EMAIL}\n")
        found = check.scan_kit_repo()
        self.assertEqual(len(found), 11, found)

    def test_each_kind_is_found(self) -> None:
        self.put("a.txt", f"{EMAIL}\n{HOME}\n{SLACK}\n")
        kinds = " ".join(check.scan_kit_repo())
        for kind in ("email address", "absolute home path", "slack user id"):
            self.assertIn(kind, kinds)

    def test_matches_are_never_echoed(self) -> None:
        self.put("a.html", f"{EMAIL} {HOME} {SLACK}\n")
        out = " ".join(check.scan_kit_repo())
        for marker in (EMAIL, "jdoe", SLACK):
            self.assertNotIn(marker, out)

    def test_placeholders_and_binaries_pass(self) -> None:
        self.put("a.md", "you@example.com /home/user/x U00000000 /" + "Users/you/x\n")
        self.put("img.png", f"{EMAIL}".encode())
        self.put("blob.dat", b"\0\1\2" + EMAIL.encode())
        self.assertEqual(check.scan_kit_repo(), [])

    def test_overlay_context_must_not_be_stageable(self) -> None:
        self.put("packs/p/skills/s/references/context/acme.md", "notes\n")
        self.assertTrue(any("overlay context" in x for x in check.scan_kit_repo()))
        self.put(".gitignore", "packs/*/skills/*/references/context/\n")
        self.assertFalse(any("overlay context" in x for x in check.scan_kit_repo()))

    def test_tracked_absolute_symlink_is_rejected(self) -> None:
        (self.repo / "x").mkdir()
        os.symlink("/opt/elsewhere", self.repo / "x/link")
        self.assertTrue(any("absolute target" in x for x in check.scan_kit_repo()))

    def test_overlay_term_is_reported_without_the_term(self) -> None:
        self.put("a.md", "internal-hostname.corp\n")
        import re
        with patch.object(check, "DENY", re.compile("internal-hostname", re.I)):
            found = check.scan_kit_repo()
        self.assertEqual(len(found), 1)
        self.assertNotIn("internal-hostname", found[0])

    def test_large_text_files_are_streamed_not_skipped(self) -> None:
        f = self.put("big.log", "x" * 80 + "\n")
        with f.open("a") as fh:
            for _ in range(80_000):
                fh.write("y" * 80 + "\n")           # about 6.5 MB
            fh.write(f"contact {EMAIL}\n")
        self.assertGreater(f.stat().st_size, 5_000_000)
        self.assertTrue(any("email address" in x for x in check.scan_kit_repo()))

    def test_filenames_with_odd_characters_are_scanned(self) -> None:
        self.put("packs/p/d\u00e9j\u00e0 vu \"q\".txt", f"{EMAIL}\n")
        found = check.scan_kit_repo()
        self.assertEqual(len(found), 1, found)

    def test_skill_lint_does_not_echo_matches(self) -> None:
        skill = self.repo / "packs/p/skills/s"
        self.put("packs/p/skills/s/SKILL.md", f"---\nname: s\ndescription: A skill for tests.\n---\nLook in {HOME}/x\n")
        s = check.Skill(skill, "p", "kit")
        check.check_doc(s, [])
        text = " ".join(s.problems)
        self.assertIn("SKILL.md:5:", text)
        self.assertNotIn("jdoe", text)

    def test_missing_link_and_reference_targets_are_not_echoed(self) -> None:
        skill = self.repo / "packs/p/skills/s"
        self.put("packs/p/skills/s/SKILL.md", "---\nname: s\ndescription: A skill for tests.\n---\n"
                 f"See [notes]({HOME}/notes.md) and references/{HOME.strip('/')}.md\n")
        s = check.Skill(skill, "p", "kit")
        check.check_doc(s, [])
        text = " ".join(s.problems)
        self.assertIn("SKILL.md:5: links to a Markdown file that does not exist", text)
        self.assertNotIn("jdoe", text)
        self.assertNotIn("Users", text)

    def test_generated_overlay_context_is_not_authoring_lint(self) -> None:
        skill = self.repo / "packs/p/skills/s"
        self.put("packs/p/skills/s/SKILL.md", "---\nname: s\ndescription: A skill for tests.\n---\n# Objective\n\nRole: leaf\n")
        self.put("packs/p/skills/s/README.md", "# s\n")
        (skill / "references/context").mkdir(parents=True)
        (skill / "references/context/acme.md").symlink_to(self.repo / "private-note.md")
        s = check.Skill(skill, "p", "kit")
        check.check_doc(s, [])
        self.assertEqual(s.problems, [])

    def test_manifests_must_agree(self) -> None:
        self.put(".claude-plugin/marketplace.json", '{"plugins":[{"name":"p","source":"./packs/p","version":"1","description":"d"}]}')
        self.put("agentkit.json", "{}")
        self.put("packs/p/.claude-plugin/plugin.json", '{"name":"p","version":"2","description":"d"}')
        self.assertEqual(check.check_manifests(), ["p: version differs between plugin.json and the catalogue (edit both)"])
        self.put("packs/p/.claude-plugin/plugin.json", '{"name":"p","version":"1","description":"d"}')
        self.assertEqual(check.check_manifests(), [])
        self.put("packs/q/.claude-plugin/plugin.json", '{"name":"q","version":"1","description":"d"}')
        self.assertTrue(check.check_manifests())


if __name__ == "__main__":
    unittest.main()
