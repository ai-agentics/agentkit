#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# ///
"""Regression tests for ak: skill linking (including the active Copilot home), doctor, overlays and update."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ak

REAL_PATH = os.environ.get("PATH", "")   # the setUp below narrows PATH; git-using tests restore it
GIT = shutil.which("git") or "git"


class LinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.repo = self.home / "repo"
        self.skill = self.repo / "packs/dev/skills/create-plan"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text("---\nname: create-plan\ndescription: Plan work.\n---\n")
        self.shared = self.home / ".agents/skills"
        self.work = self.home / "copilot-home/skills"
        self.work.mkdir(parents=True)
        self.bin = self.home / "bin"
        config = {
            "global_skill_dirs": [str(self.shared)],
            "command_dirs": [],
                    }
        patches = [
            patch.dict(os.environ, HOME=str(self.home), COPILOT_HOME=str(self.work.parent), PATH=str(self.bin)),
            patch.multiple(ak, REPO=self.repo, OVERLAYS=self.repo / "overlays", CONFIG=config,
                           BIN=self.bin, ENV_FILE=self.home / "env", STATE=self.home / "links.json", SECRETS=self.home / "secrets",
                           HARNESSES={}, PATH=str(self.bin)),
            patch.object(ak, "discover", return_value=[ak.Pack("dev", "kit", self.repo / "packs/dev")]),
            patch.object(ak.shutil, "which", return_value="/tool"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def link(self, dry: bool = False, status: int = 0) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(ak.cmd_link(dry), status)
        return output.getvalue()

    @staticmethod
    def decisions(output: str) -> list[str]:
        """The verb and path of every link decision, with the dry-run prefix removed."""
        return [re.sub(r"^plan ", "", ln).split(None, 1)[0] + " " + ln.split()[-1] for ln in output.splitlines()
                if re.match(r"(plan )?(link|relink|same|skip|unlink)\s", ln)]

    def doctor(self) -> tuple[int, str]:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            status = ak.cmd_doctor()
        return status, output.getvalue()

    def test_existing_work_directory_preserves_unmanaged_skills(self) -> None:
        local = self.work / "local/SKILL.md"
        local.parent.mkdir()
        local.write_text("user-owned skill")
        self.link()
        self.assertEqual((self.work / "create-plan").resolve(), self.skill)
        self.assertEqual(local.read_text(), "user-owned skill")
        self.assertEqual(self.doctor()[0], 0)


    def test_default_home_is_used_without_copilot_home(self) -> None:
        del os.environ["COPILOT_HOME"]
        self.link()
        self.assertTrue((self.home / ".copilot/skills/create-plan/SKILL.md").is_file())
        self.assertEqual(self.doctor()[0], 0)

    def test_other_copilot_profiles_are_left_alone(self) -> None:
        other = self.home / ".copilot-other"
        other.mkdir()
        self.link()
        self.assertEqual(list(other.iterdir()), [])

    def test_custom_active_home_is_created_and_linked(self) -> None:
        custom = self.home / "custom/copilot/skills"
        os.environ["COPILOT_HOME"] = str(custom.parent)
        self.link()
        self.assertTrue((custom / "create-plan/SKILL.md").is_file())
        self.assertEqual(self.doctor()[0], 0)


    def test_dry_run_includes_active_home_without_writing(self) -> None:
        output = self.link(dry=True)
        self.assertIn(str(self.work), output)
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertFalse(self.shared.exists())


    def test_doctor_rejects_incomplete_active_home(self) -> None:
        self.link()
        self.assertTrue((self.work / "create-plan").is_symlink())
        (self.work / "create-plan").unlink()
        status, output = self.doctor()
        self.assertEqual(status, 1)
        self.assertIn(f"BAD {self.work}", output)
        self.assertIn("missing create-plan", output)

    def test_doctor_rejects_broken_links(self) -> None:
        self.link()
        (self.skill / "SKILL.md").unlink()
        self.skill.rmdir()                      # our own link now dangles
        status, output = self.doctor()
        self.assertEqual(status, 1)
        self.assertIn(f"BAD {self.work} broken: create-plan", output)

    def test_relink_is_idempotent_and_prunes_only_what_ak_made(self) -> None:
        stale = self.work / "stale"
        stale.symlink_to(self.skill)          # a user link into the repo: not recorded, so never pruned
        self.link()
        self.assertTrue(stale.is_symlink())
        before = (self.work / "create-plan").lstat()
        self.link()
        self.assertEqual((self.work / "create-plan").lstat().st_mtime_ns, before.st_mtime_ns)
        with patch.object(ak, "discover", return_value=[ak.Pack("none", "kit", self.repo / "packs/none")]):
            self.link()                        # the skill is no longer wanted: ak removes its own link only
        self.assertFalse((self.work / "create-plan").exists())
        self.assertTrue(stale.is_symlink())
        self.link()
        self.assertEqual(self.doctor()[0], 0)

    def test_existing_links_and_files_are_never_replaced(self) -> None:
        other = self.home / "someone-elses-skill"
        other.mkdir()
        (other / "SKILL.md").write_text("---\nname: create-plan\ndescription: Other.\n---\n")
        self.shared.mkdir(parents=True)
        (self.shared / "create-plan").symlink_to(other)         # working link elsewhere
        (self.work / "dangling").symlink_to(self.home / "missing")   # broken, not ours
        self.bin.mkdir()
        (self.bin / "ak").write_text("#!/bin/sh\necho mine\n")    # a user's script where a shim would go
        out = self.link(status=5)
        self.assertEqual((self.shared / "create-plan").resolve(), other.resolve())
        self.assertTrue((self.work / "dangling").is_symlink())
        self.assertEqual((self.bin / "ak").read_text(), "#!/bin/sh\necho mine\n")
        self.assertIn("skip", out)
        self.assertEqual(self.doctor()[0], 0)    # a user's broken link is not a doctor failure

    def test_a_directory_where_a_shim_goes_is_skipped_not_fatal(self) -> None:
        (self.bin / "ak").mkdir(parents=True)
        self.link(status=5)
        self.assertTrue((self.bin / "ak").is_dir())

    def test_user_replacing_a_link_after_install_is_left_alone(self) -> None:
        self.link()
        mine = self.work / "create-plan"
        mine.unlink()
        mine.mkdir()
        (mine / "SKILL.md").write_text("user copy")
        self.link(status=5)
        self.assertEqual((mine / "SKILL.md").read_text(), "user copy")
        with patch.object(ak, "discover", return_value=[]):
            self.link()                       # pruning also leaves it alone
        self.assertEqual((mine / "SKILL.md").read_text(), "user copy")

    def test_dry_run_takes_the_same_decisions(self) -> None:
        other = self.home / "someone-elses-skill"
        other.mkdir()
        self.shared.mkdir(parents=True)
        (self.shared / "create-plan").symlink_to(other)
        self.bin.mkdir()
        (self.bin / "ak").write_text("mine")
        dry = self.decisions(self.link(dry=True, status=5))
        self.assertFalse((self.work / "create-plan").exists())
        real = self.decisions(self.link(status=5))
        self.assertEqual(dry, real)
        self.link(status=5)
        later = self.decisions(self.link(dry=True, status=5))
        self.assertEqual(later, self.decisions(self.link(status=5)))

    def test_bundled_parent_overlay_loads_config_and_context(self) -> None:
        (self.home / "overlay.json").write_text(json.dumps({"name": "acme", "global": []}))
        (self.home / "overlay.env").write_text("EXAMPLE_HOST=example.com\n")
        context = self.home / "context/create-plan.md"
        context.parent.mkdir()
        context.write_text("Employer notes.\n")
        self.assertEqual(ak.overlays(), {"acme": self.home})
        self.assertEqual(ak.overlay_meta("acme")["name"], "acme")
        self.assertEqual(ak.load_env("w")["EXAMPLE_HOST"], "example.com")
        self.assertNotIn("EXAMPLE_HOST", ak.load_env("p"))
        self.link()
        self.assertEqual((self.skill / "references/context/acme.md").resolve(), context)
        self.assertFalse((self.repo / "overlays/acme").exists())
        self.link()
        self.assertEqual(self.doctor()[0], 0)

    def test_overlay_context_never_makes_stageable_files(self) -> None:
        (self.home / "overlay.json").write_text(json.dumps({"name": "acme", "global": []}))
        context = self.home / "context/create-plan.md"
        context.parent.mkdir()
        context.write_text("Private notes.\n")
        shutil.copy(Path(__file__).resolve().parent.parent / ".gitignore", self.repo / ".gitignore")
        git = lambda *a: subprocess.run([GIT, "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                                        capture_output=True, text=True, check=True).stdout
        git("init", "-q")
        git("add", "-A")
        git("commit", "-qm", "init")
        self.link()
        self.assertTrue((self.skill / "references/context/acme.md").is_symlink())
        self.assertEqual(git("status", "--porcelain", "--untracked-files=all"), "")
        self.link()
        self.assertEqual(git("status", "--porcelain", "--untracked-files=all"), "")

    def test_linked_overlay_and_its_context_survive_relinking(self) -> None:
        ov = self.home / "acme-overlay"
        (ov / "context").mkdir(parents=True)
        (ov / "overlay.json").write_text(json.dumps({"name": "acme"}))
        (ov / "context/create-plan.md").write_text("notes\n")
        links = ak.Links(False)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(links.place(ov, self.repo / "overlays/acme"), "link")   # what `ak overlay` does
        links.save()
        for _ in range(2):
            self.link()
            self.assertTrue((self.repo / "overlays/acme").is_symlink())
            self.assertTrue((self.skill / "references/context/acme.md").is_symlink())

    def test_without_symlinks_ak_refuses_before_writing_and_keeps_user_skills(self) -> None:
        mine = self.work / "my-own-skill"
        mine.mkdir()
        (mine / "SKILL.md").write_text("user skill")
        with patch.object(ak, "symlinks_work", return_value=False), contextlib.redirect_stderr(io.StringIO()) as err:
            for _ in range(2):                       # two installs, as in the reviewer's scenario
                self.assertEqual(ak.cmd_link(False), 4)
        self.assertIn("Developer Mode", err.getvalue())
        self.assertEqual((mine / "SKILL.md").read_text(), "user skill")
        self.assertFalse(self.shared.exists() or ak.STATE.exists() or self.bin.exists())

    def test_a_binary_file_at_a_shim_path_is_skipped_without_decoding(self) -> None:
        self.bin.mkdir()
        blob = b"\xcf\xfa\xed\xfe\x00\xff compiled"
        (self.bin / "ak").write_bytes(blob)
        self.link(status=5)
        self.assertEqual((self.bin / "ak").read_bytes(), blob)
        self.assertTrue((self.work / "create-plan").is_symlink())   # everything else was still installed
        self.assertTrue(ak.STATE.is_file())

    def test_switching_copilot_home_keeps_the_other_homes_links(self) -> None:
        a, b = self.home / "home-a", self.home / "home-b"
        os.environ["COPILOT_HOME"] = str(a)
        self.link()
        os.environ["COPILOT_HOME"] = str(b)
        out = self.link()
        self.assertNotIn(f"unlink  {a}", out)
        self.assertTrue((a / "skills").is_symlink() and (a / "skills/create-plan/SKILL.md").is_file())
        self.assertTrue((b / "skills/create-plan/SKILL.md").is_file())
        os.environ["COPILOT_HOME"] = str(a)
        self.assertNotIn("unlink", self.link())

    def test_ak_shim_passes_the_task_exit_code_through(self) -> None:
        self.link()
        self.assertIn("task --exit-code", (self.bin / "ak").read_text())

    def test_install_tells_doctor_problems_from_failure(self) -> None:
        with patch.object(ak, "cmd_vendor", return_value=0), patch.object(ak, "cmd_link", return_value=0), \
             patch.object(ak, "cmd_doctor", return_value=1), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ak.cmd_install(), ak.DOCTOR_WARNINGS)
        with patch.object(ak, "cmd_doctor", side_effect=RuntimeError("boom")), patch.object(ak.sys, "argv", ["ak.py", "doctor"]), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ak.main(), 4)           # a crash is never exit 1 or 10

    def test_env_file_is_private(self) -> None:
        (self.home / "overlay.json").write_text(json.dumps({"name": "acme"}))
        (self.home / "overlay.env").write_text("EXAMPLE_HOST=example.com\n")
        ak.ENV_FILE.write_text("old\n")
        ak.ENV_FILE.chmod(0o644)
        self.link()
        self.assertEqual(ak.ENV_FILE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(ak.STATE.stat().st_mode & 0o777, 0o600)

    def test_vendor_pins_a_commit(self) -> None:
        src = self.home / "upstream"
        (src / "skills/demo").mkdir(parents=True)
        (src / "skills/demo/SKILL.md").write_text("---\nname: demo\ndescription: Demo skill for tests.\n---\n")
        git = lambda *a, cwd=src: subprocess.run([GIT, "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                                                 capture_output=True, text=True, check=True).stdout.strip()
        git("init", "-q")
        git("add", "-A")
        git("commit", "-qm", "one")
        pinned = git("rev-parse", "HEAD")
        (src / "skills/demo/SKILL.md").write_text("changed upstream\n")
        git("commit", "-qam", "two")
        entry = {"sourceUrl": src.as_uri(), "source": "example/upstream", "skillPath": "skills/demo/SKILL.md", "pack": "tools"}
        (self.repo / "vendor.lock.json").write_text(json.dumps({"skills": {"demo": entry}}))
        for p in (patch.dict(os.environ, PATH=REAL_PATH), patch.object(ak.shutil, "which", return_value=GIT)):
            p.start()
            self.addCleanup(p.stop)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ak.cmd_vendor(), 6)              # no commit: refused
        self.assertIn("40-character", out.getvalue())
        (self.repo / "vendor.lock.json").write_text(json.dumps({"skills": {"demo": {**entry, "commit": pinned}}}))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ak.cmd_vendor(), 0)
        self.assertIn("name: demo", (self.repo / "vendor/tools/skills/demo/SKILL.md").read_text())

    def test_on_name_overlay_pack_loads_only_when_named(self) -> None:
        (self.home / "overlay.json").write_text(json.dumps({"name": "acme", "on_name": ["acme-mail"]}))
        ops, mail = ak.Pack("acme-ops", "acme", self.home / "packs/acme-ops"), ak.Pack("acme-mail", "acme", self.home / "packs/acme-mail")
        with patch.object(ak, "discover", return_value=[ops, mail]):
            for scope in ("w", "a"):
                self.assertEqual(ak.select(scope, []), [ops])
            self.assertEqual(ak.select("w", ["acme-mail"]), [mail])

    def test_update_pulls_bundled_git_root_once_then_installs(self) -> None:
        def git(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, stdout=str(self.home) + "\n", stderr="")

        with patch.object(ak, "overlays", return_value={"acme": self.home}), \
             patch.object(ak.subprocess, "run", side_effect=git) as run, \
             patch.object(ak, "cmd_install", return_value=0) as install, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ak.cmd_update(), 0)
        pulls = [c.args[0] for c in run.call_args_list if "pull" in c.args[0]]
        self.assertEqual(pulls, [["git", "-C", str(self.home), "pull", "--ff-only", "--quiet"]])
        install.assert_called_once_with()

    def test_update_still_pulls_separate_repositories(self) -> None:
        overlay = self.home / "other"

        def git(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, stdout=args[2] + "\n", stderr="")

        with patch.object(ak, "overlays", return_value={"acme": overlay}), \
             patch.object(ak.subprocess, "run", side_effect=git) as run, \
             patch.object(ak, "cmd_install", return_value=0), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ak.cmd_update(), 0)
        pulls = [c.args[0][2] for c in run.call_args_list if "pull" in c.args[0]]
        self.assertEqual(pulls, [str(self.repo), str(overlay)])

    def test_update_stops_if_git_root_cannot_be_read(self) -> None:
        with patch.object(ak, "overlays", return_value={}), \
             patch.object(ak.subprocess, "run", return_value=subprocess.CompletedProcess([], 128, "", "not a repository")), \
             patch.object(ak, "cmd_install") as install, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ak.cmd_update(), 6)
        install.assert_not_called()


if __name__ == "__main__":
    unittest.main()
