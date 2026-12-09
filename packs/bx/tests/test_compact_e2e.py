"""bx ab compact output against a disposable headless browser (agent-browser 0.45.0 required)."""
import json
import os
from pathlib import Path
from unittest import mock
import re
import sys
import unittest

from test_core_support import PAGES, BxCase

from bxlib import compact, contract, driver

PAGES.update({"/compact_shop": "compact_shop.html", "/compact_grid": "compact_grid.html", "/compact_edge": "compact_edge.html"})
FIXDIR = Path(__file__).resolve().parent / "fixtures"
FORM = ('<!doctype html><meta charset=utf-8><title>Search</title><form method=post action=/compact_post>'
        '<input aria-label=Query name=q><button>Search</button></form>')
SPA = ('<!doctype html><meta charset=utf-8><title>Spa</title><button id=b onclick="fetch(\'/compact_frag\').then(r=>r.text())'
       '.then(t=>setTimeout(()=>{document.getElementById(\'out\').innerHTML=t},200))">Load more</button><div id=out></div>')
import test_core_support as _support  # noqa: E402

_dynamic = _support.dynamic_page
_PAGES = {"/compact_form": FORM, "/compact_spa": SPA,
          "/compact_see": "<!doctype html><meta charset=utf-8><title>Results</title><h1>Results</h1><a href=/compact_mug>Mug result</a>",
          "/compact_mug": "<!doctype html><meta charset=utf-8><title>Mug page</title><h1>Mug</h1>",
          "/compact_frag": "<a href=/x>Fetched item</a>",
          "/compact_unicode": (FIXDIR / "compact_unicode.html").read_text(),
          "/compact_warn": ("<!doctype html><meta charset=utf-8><title>Warn</title><input id=x maxlength=3 aria-label=X>"
                            "<input id=y aria-label=Y>"),
          "/m1": "<!doctype html><meta charset=utf-8><title>M1</title><input aria-label=Q><a href=/m2>Go two</a><button>Noop</button>",
          "/m2": "<!doctype html><meta charset=utf-8><title>M2</title><a href=/m3>Go three</a><a href=/m1>Back one</a><input aria-label=R>",
          "/m3": "<!doctype html><meta charset=utf-8><title>M3</title><button>Done</button><a href=/m2>Up</a>",
          "/compact_slow": ("<!doctype html><meta charset=utf-8><title>Slow</title><button onclick=\"setTimeout(()=>"
                            "location='/compact_see',2000)\">Search</button>"),
          "/compact_ticker": ("<!doctype html><meta charset=utf-8><title>Ticker</title><button>Go</button><div id=t></div>"
                              "<script>setInterval(()=>{t.textContent=Date.now()},40)</script>"),
          "/compact_route": ("<!doctype html><meta charset=utf-8><title>Alpha</title><p>Context paragraph</p>"
                             "<button id=swap onclick=\"history.pushState({},'','/routeB');document.title='Beta'\">Swap</button>"
                             "<button>Keep</button>"),
          "/compact_sort": ("<!doctype html><meta charset=utf-8><title>Sort</title><div id=l><button>First</button>"
                            "<button>Second</button></div><button id=s onclick=\"l.append(l.firstElementChild)\">Sort</button>"),
          "/compact_toggle": ("<!doctype html><meta charset=utf-8><title>Toggle</title><p>Context paragraph</p>"
                              "<button id=t onclick=\"this.textContent='On'\">Off</button><button id=r "
                              "onclick=\"t.textContent='Updated item'\">Relabel</button>")}


def _dynamic_with_compact(path, query):
    return _PAGES.get(path) or _dynamic(path, query)


def _do_post(self):  # POST then 303, with a slow-ish load of the target
    n = int(self.headers.get("Content-Length", 0))
    self.rfile.read(n)
    self.send_response(303)
    self.send_header("Location", "/compact_see")
    self.send_header("Content-Length", "0")
    self.end_headers()


_support.dynamic_page = _dynamic_with_compact
_support.Fixture.do_POST = _do_post

EXTRACT = ("Array.from(document.querySelectorAll('tbody tr')).map(r=>({name:r.cells[0].textContent,"
           "price:parseFloat(r.cells[1].textContent.slice(1))})).filter(x=>x.price<30)")


@unittest.skipIf(driver.find_agent_browser() is None, "agent-browser 0.45.0 unavailable")
class CompactTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("cp")
        cls.bx_ok("up", "cp")

    def ab(self, *args, lease="cl", pre=()):
        return self.bx("ab", "cp", "--lease", lease, *pre, "--", *args)

    def open(self, page, lease="cl"):
        code, out = self.bx("open", "cp", f"{self.base}/{page}", "--lease", lease)
        self.assertEqual(code, 0, out)

    def ref(self, snap, pattern):
        m = re.search(rf"^\s*@(e\d+) {pattern}", snap, re.M)
        self.assertIsNotNone(m, (pattern, snap[:300]))
        return "@" + m.group(1)

    def test_snapshot_is_compact_lossless_and_raw_is_unchanged(self):
        self.open("compact_edge")
        code, comp = self.ab("snapshot", "-i")
        self.assertEqual(code, 0, comp)
        code, raw = self.ab("snapshot", "-i", pre=("--raw",))
        self.assertEqual(code, 0, raw)
        self.assertIn('- button "Add to cart" [ref=', raw)
        self.assertEqual(compact.parse_compact(comp), compact.parse_raw(raw))
        self.assertLess(len(comp), len(raw))
        code, js = self.ab("--json", "snapshot", "-i") if False else self.bx("ab", "cp", "--lease", "cl", "--", "snapshot", "-i", "--json")
        self.assertEqual(code, 0, js)
        self.assertTrue(js.lstrip().startswith("{") and '"success"' in js, "agent --json passes through")

    def test_actions_batch_and_extraction(self):
        self.open("compact_shop")
        code, snap = self.ab("snapshot", "-i")
        name = self.ref(snap, "textbox Name")
        code, out = self.ab("fill", name, "Ada")
        self.assertEqual((code, out), (0, "OK"))
        code, out = self.ab("batch", f"fill {name} Bob", "get title", f"fill {self.ref(snap, 'textbox Email')} bob@example.test")
        self.assertEqual((code, out), (0, "OK 3/3\n2: Shop"))
        code, out = self.ab("batch", f"fill {name} Bob", "click @e99999")
        self.assertNotEqual(code, 0)
        self.assertTrue(out.startswith("FAIL 1/2\n✗ 2 click @e99999"), out)
        self.open("compact_grid")
        code, out = self.ab("eval", EXTRACT)
        self.assertEqual(code, 0, out)
        self.assertTrue(out.startswith("[") and "{name,price}:\n  Widget " in out, out[:80])
        code, out = self.ab("get", "title")
        self.assertEqual((code, out), (0, "Grid"))
        code, out = self.ab("eval", "1+")
        self.assertNotEqual(code, 0)

    def test_observe_waits_for_a_navigating_submit_and_for_spa_updates(self):
        self.open("compact_form")
        code, snap = self.ab("snapshot", "-i")
        q = self.ref(snap, "textbox Query")
        self.ab("fill", q, "mug")
        btn = self.ref(snap, "button Search")
        code, out = self.ab("click", btn, pre=("--observe",))
        self.assertEqual(code, 0, out)
        self.assertIn("title: Results", out)
        self.assertRegex(out, r"url: (http\S+)?/compact_see")
        self.assertIn("Mug result", out)
        self.assertNotIn("no change", out)
        # the refs printed belong to the new document and work
        link = self.ref(out, "link Mug result")
        code, out = self.ab("click", link, pre=("--observe",))
        self.assertEqual(code, 0, out)
        self.assertIn("title: Mug page", out)
        # same-document update through fetch
        self.open("compact_spa")
        code, snap = self.ab("snapshot", "-i")
        code, out = self.ab("click", self.ref(snap, "button Load more"), pre=("--observe",))
        self.assertEqual(code, 0, out)
        self.assertIn("Fetched item", out)
        self.assertNotIn("title:", out)

    def test_cap_budget_includes_marker_and_failures_come_first(self):
        self.open("compact_grid")
        code, out = self.ab("snapshot", "-i", pre=("--max-bytes", "400"))
        self.assertEqual(code, 0)
        self.assertRegex(out, r"\[\+\d+ bytes; read-only: snapshot -i -s \"css\" or get text \"css\"; or raise --max-bytes\]$")
        self.assertLessEqual(len(out.encode()), 400)
        code, out = self.ab("snapshot", "-i", pre=("--max-bytes", "5"))
        self.assertEqual(code, contract.EXIT[contract.USAGE], out)
        code, out = self.ab("batch", "eval 'Array(50).fill(123)'", "click @e999999", pre=("--max-bytes", "48"))
        self.assertNotEqual(code, 0)
        self.assertIn("FAIL 1/2", out)
        self.assertIn("✗ 2 click @e999999: Unknown ref", out)

    def test_observe_delta(self):
        self.open("compact_grid")
        code, first = self.ab("click", "@e1", pre=("--observe",))  # unknown ref: fails, nothing observed
        self.assertNotEqual(code, 0)
        code, snap = self.ab("snapshot", "-i")
        nxt = self.ref(snap, "button Next page")
        code, out = self.ab("click", nxt, pre=("--observe",))
        self.assertEqual(code, 0, out)
        self.assertTrue(out.startswith("OK\ntitle: Grid 2\n- @"), out)
        self.assertIn("- " + nxt, out)
        self.assertLess(len(out), 400)
        code, out = self.ab("scroll", "down", pre=("--observe",))
        self.assertTrue(out.startswith("OK\nno change"), out)
        # navigation to another page: absent-or-longer delta prints the full snapshot with url and title
        self.open("compact_edge")
        code, out = self.ab("scroll", "down", pre=("--observe",))
        self.assertIn("title: Edge", out)
        self.assertIn("@e", out)
        # env default
        code, out = self.bx("ab", "cp", "--lease", "cl", "--", "scroll", "down", env={"BX_AB_OBSERVE": "1"})
        self.assertTrue(out.startswith("OK\nno change"), out)

    def test_observe_state_is_private_and_stale_instance_is_full(self):
        self.open("compact_shop")
        self.ab("snapshot", "-i")
        files = list((self.root / "state" / "cp" / "ab").glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        d = json.loads(files[0].read_text())
        d["key"]["instance"] = "old-instance"
        files[0].write_text(json.dumps(d))
        code, out = self.ab("scroll", "down", pre=("--observe",))
        self.assertIn("title: Shop", out)
        self.assertIn("@e", out)

    def test_batch_keeps_reads_and_navigation_payloads_in_real_output(self):
        self.open("compact_toggle")
        code, out = self.ab("batch", "get title", f"open {self.base}/compact_see", "get url")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"^OK 3/3\nrefs reset: run `snapshot -i` before using refs\n1: Toggle\n2:\ntitle: Results\nurl: \"?http\S+/compact_see\"?\n3: ")
        code, out = self.ab("batch", "read")
        self.assertEqual(code, 0, out)
        self.assertNotEqual(out.strip(), "OK 1/1")

    def test_a_confirmation_pending_step_is_not_success(self):
        env = {"AGENT_BROWSER_CONFIRM_ACTIONS": "click"}
        self.bx("open", "cp", f"{self.base}/compact_toggle", "--lease", "cf")
        code, out = self.bx("ab", "cp", "--lease", "cf", "--", "snapshot", "-i", env=env)
        btn = self.ref(out, "button Off")
        code, out = self.bx("ab", "cp", "--lease", "cf", "--", "batch", f"click {btn}", "get title", env=env)
        self.assertEqual(code, 1, out)
        self.assertTrue(out.startswith("FAIL 1/2\n⏸ 1 click"), out)
        self.assertIn("confirmation", out)
        code, out = self.bx("ab", "cp", "--lease", "cf", "--", "get", "text", "#t", env=env)
        self.assertEqual(out, "Off", "the button did not run")
        self.bx("release", "cp", "--lease", "cf", "--close")

    def test_unicode_hints_and_multiline_values_keep_every_ref(self):
        self.open("compact_unicode")
        code, out = self.ab("snapshot", "-i")
        self.assertEqual(code, 0, out)
        self.assertIn("~in:Owner 👩\u200d💻", out)
        self.assertIn('= "A\\n\\n"', out)
        self.assertEqual(len(re.findall(r"^@e\d+ ", out, re.M)), 7)
        code, raw = self.ab("snapshot", "-i", pre=("--raw",))
        self.assertEqual(compact.parse_compact(out), compact.parse_raw(raw))

    def test_slow_navigation_needs_settle_ms_and_idle_says_so(self):
        self.open("compact_slow")
        code, snap = self.ab("snapshot", "-i")
        btn = self.ref(snap, "button Search")
        code, out = self.ab("click", btn, pre=("--observe",))
        self.assertIn("no change yet", out)  # an honest answer for a 2 s navigation seen at 300 ms
        self.open("compact_slow")
        code, snap = self.ab("snapshot", "-i")
        code, out = self.ab("click", self.ref(snap, "button Search"), pre=("--observe", "--settle-ms", "2600"))
        self.assertIn("title: Results", out)

    def test_a_page_that_keeps_changing_says_pending(self):
        self.open("compact_ticker")
        code, snap = self.ab("snapshot", "-i")
        code, out = self.ab("click", self.ref(snap, "button Go"), pre=("--observe",))
        self.assertIn("pending:", out)
        self.assertNotIn("no change", out)

    def test_batch_snapshot_does_not_inherit_final_metadata(self):
        self.open("compact_route")
        code, out = self.ab("batch", "snapshot -i", "click #swap", pre=("--observe",))
        self.assertEqual(code, 0, out)
        self.assertIn("title: Beta", out)
        self.assertIn("/routeB", out)
        self.assertIn("button Keep", out)  # the baseline was dropped, so a full view

    def test_reorder_prints_the_full_snapshot(self):
        self.open("compact_sort")
        code, snap = self.ab("snapshot", "-i")
        code, out = self.ab("click", self.ref(snap, "button Sort"), pre=("--observe",))
        self.assertTrue(out.startswith("OK\nurl: "), out)
        self.assertLess(out.index("button Second"), out.index("button First"))

    def test_scoped_or_full_snapshot_is_not_a_false_baseline(self):
        self.open("compact_toggle")
        code, full = self.ab("snapshot")
        self.assertIn("Context paragraph", full)
        code, out = self.ab("scroll", "down", pre=("--observe",))
        self.assertNotIn("- paragraph", out)
        self.assertNotIn("- StaticText", out)
        self.assertIn("button Off", out)  # fresh interactive view

    def test_passthrough_snapshots_invalidate_the_baseline(self):
        self.open("compact_toggle")
        code, snap = self.ab("snapshot", "-i")
        self.ab("click", self.ref(snap, "button Relabel"))
        code, raw = self.ab("snapshot", "-i", pre=("--raw",))
        self.assertIn("Updated item", raw)
        code, out = self.ab("scroll", "down", pre=("--observe",))
        self.assertNotIn("- @", out)
        self.assertIn("Updated item", out)
        code, snap = self.ab("snapshot", "-i")
        code, js = self.ab("snapshot", "-i", "--json")
        self.assertEqual(code, 0)
        code, out = self.ab("scroll", "down", pre=("--observe",))
        self.assertIn("url: ", out)  # baseline dropped by the --json snapshot
        code, out = self.ab("batch", "--omit-command", "snapshot -i")
        self.assertEqual(code, 0, out)
        self.assertIn("button Off" if "button Off" in out else "button", out)
        code, out = self.ab("scroll", "down", pre=("--observe",))
        self.assertIn("url: ", out)

    def test_partly_failed_batch_is_still_observed(self):
        self.open("compact_toggle")
        code, snap = self.ab("snapshot", "-i")
        code, out = self.ab("batch", f"click {self.ref(snap, 'button Off')}", "click @e999999", pre=("--observe",))
        self.assertEqual(code, 1, out)
        self.assertTrue(out.startswith("FAIL 1/2\n✗ 2 click @e999999"), out)
        self.assertIn("+ @", out)
        self.assertIn("button On", out)

    def test_observation_failure_says_the_action_ran(self):
        self.open("compact_toggle")
        code, snap = self.ab("snapshot", "-i")
        btn = self.ref(snap, "button Off")
        with mock.patch.object(driver, "_sample", return_value=None):
            code, out = self.main_inproc("ab", "cp", "--lease", "cl", "--observe", "--", "click", btn)
        self.assertEqual(code, 0, out)
        self.assertIn("view unavailable: the action ran", out)
        self.assertIn("do not repeat", out)
        self.assertEqual(list((self.root / "state" / "cp" / "ab").glob("*.json")), [])
        code, txt = self.ab("get", "text", "#t")
        self.assertEqual(txt, "On")

    def test_release_deletes_the_baseline(self):
        self.bx("open", "cp", f"{self.base}/compact_toggle", "--lease", "rl")
        self.bx("ab", "cp", "--lease", "rl", "--", "snapshot", "-i")
        d = self.root / "state" / "cp" / "ab"
        n = len(list(d.glob("*.json")))
        self.assertGreaterEqual(n, 1)
        self.bx("release", "cp", "--lease", "rl", "--close")
        self.assertEqual(len([p for p in d.glob("*.json") if json.loads(p.read_text())["key"]["lease"] == "rl"]), 0)

    def test_g1_all_parked_batch_is_not_observed(self):
        env = {"AGENT_BROWSER_CONFIRM_ACTIONS": "click,snapshot"}
        self.bx("open", "cp", f"{self.base}/compact_toggle", "--lease", "cg")
        code, out = self.bx("ab", "cp", "--lease", "cg", "--", "snapshot", "-i", env={"AGENT_BROWSER_CONFIRM_ACTIONS": "click"})
        code, out = self.bx("ab", "cp", "--lease", "cg", "--observe", "--", "batch", "click #t", env=env)
        self.assertEqual(code, 1, out)
        self.assertTrue(out.startswith("FAIL 0/1\n⏸ 1 click"), out)
        self.assertNotIn("view unavailable", out)
        self.assertNotIn("the action ran", out)
        self.bx("release", "cp", "--lease", "cg", "--close")

    def test_g1_partial_batch_names_the_steps_that_ran(self):
        self.open("compact_toggle")
        code, snap = self.ab("snapshot", "-i")
        with mock.patch.object(driver, "_sample", return_value=None):
            code, out = self.main_inproc("ab", "cp", "--lease", "cl", "--observe", "--", "batch",
                                         f"click {self.ref(snap, 'button Off')}", "click @e999999")
        self.assertEqual(code, 1, out)
        self.assertIn("view unavailable: 1 step(s) ran (do not repeat them)", out)

    def test_g2_engine_warnings_are_shown(self):
        self.open("compact_warn")
        code, snap = self.ab("snapshot", "-i")
        x = self.ref(snap, "textbox X")
        code, out = self.ab("batch", f"fill {x} ABCDEF")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"^OK 1/1\n⚠ 1 fill @e\d+: value_truncated")
        code, out = self.ab("fill", x, "ABCDEF")
        self.assertEqual(code, 0, out)
        self.assertIn("value_truncated", out)  # the engine prints warnings on stderr
        self.assertIn("OK", out)
        code, out = self.ab("get", "value", "#x")
        self.assertEqual(out, "ABC")

    def test_g3_cleanup_is_by_exact_owner(self):
        d = self.root / "state" / "cp" / "ab"
        envA, envB = {"BX_RUN": "run-A"}, {"BX_RUN": "run-B"}
        for env in (envA, envB):
            self.bx("open", "cp", f"{self.base}/compact_toggle", "--lease", "mn", env=env)
        self.bx("ab", "cp", "--lease", "mn", "--", "snapshot", "-i", env=envA)
        self.bx("ab", "cp", "--lease", "mn", "--", "snapshot", "-i", env=envB)
        owners = sorted(json.loads(p.read_text())["key"].get("run") for p in d.glob("*.json")
                        if json.loads(p.read_text())["key"]["lease"] == "mn")
        self.assertEqual(owners, ["run-A", "run-B"], "B's save did not delete A's baseline")
        self.bx("release", "cp", "--lease", "mn", "--close", env=envA)
        left = [json.loads(p.read_text())["key"].get("run") for p in d.glob("*.json")
                if json.loads(p.read_text())["key"]["lease"] == "mn"]
        self.assertEqual(left, ["run-B"], "A's release kept B's baseline")
        junk = d / "unknown-owner.json"
        junk.write_text("{not json")
        code, out = self.bx("ab", "cp", "--lease", "mn", "--observe", "--", "scroll", "down", env=envB)
        self.assertTrue(out.startswith("OK\nno change yet"), out)
        self.bx("release", "cp", "--lease", "mn", "--close", env=envB)
        self.assertTrue(junk.exists(), "unreadable files of unknown owner are never deleted")
        junk.unlink()

    def test_g4_g5_typed_payloads(self):
        self.open("compact_warn")
        code, out = self.ab("eval", "12345678901234567890n")
        self.assertEqual(out, "result: null\nunserializable: 12345678901234567890n")
        code, out = self.ab("eval", "undefined")
        self.assertIn("unserializable: undefined", out)
        code, out = self.ab("eval", "Infinity")
        self.assertIn("unserializable: Infinity", out)
        self.assertEqual(self.ab("eval", "null")[1], "null")
        self.assertEqual(self.ab("get", "value", "#y")[1], '""')
        self.assertEqual(self.ab("eval", "({})")[1], "(empty object)")
        self.assertEqual(self.ab("eval", "''")[1], '""')

    def test_refs_survive_many_calls_across_navigations(self):
        """Root-cause check for 'Unknown ref' reports: `tab <id>` (which clears agent-browser's ref map) must run once
        per session, not per call. 17 consecutive bx ab calls over 3 navigations, zero ref errors."""
        log = self.root / "ab-calls.log"
        log.unlink(missing_ok=True)
        wrap = self.root / "abwrap"
        wrap.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexec {" ".join(driver.find_agent_browser())} "$@"\n')
        wrap.chmod(0o755)
        cache = self.root / "state" / "agent-browser.json"
        saved = cache.read_text()
        cache.write_text(json.dumps({"cmd": [str(wrap)], "version": driver.AB_VERSION}))
        outs = []
        try:
            def ab(*a):
                code, out = self.ab(*a)
                outs.append((a, code, out))
                self.assertEqual(code, 0, (a, out))
                return out
            self.open("m1")
            s = ab("snapshot", "-i")
            ab("fill", self.ref(s, "textbox Q"), "hello")
            ab("click", self.ref(s, "link Go two"))                      # navigation 1
            s = ab("snapshot", "-i")
            ab("fill", self.ref(s, "textbox R"), "x")
            ab("click", self.ref(s, "link Go three"))                    # navigation 2
            s = ab("snapshot", "-i")
            ab("click", self.ref(s, "button Done"))
            ab("back")                                                   # navigation 3
            s = ab("snapshot", "-i")
            ab("fill", self.ref(s, "textbox R"), "again")
            ab("click", self.ref(s, "link Back one"))                    # navigation 4
            s = ab("snapshot", "-i")
            ab("fill", self.ref(s, "textbox Q"), "z")
            ab("get", "title")
            ab("eval", "document.title")
            ab("scroll", "down")
        finally:
            cache.write_text(saved)
        self.assertGreaterEqual(len(outs), 15)
        for a, code, out in outs:
            self.assertNotRegex(out, r"Unknown ref|no longer loaded", (a, out))
        tabs = [l for l in log.read_text().splitlines() if re.search(r"--pin-tab tab [0-9A-F]{16,}", l)]
        self.assertLessEqual(len(tabs), 1, "tab <id> ran more than once: it clears the ref map\n" + "\n".join(tabs))

    def test_snapshot_then_fill_in_separate_calls_on_a_fresh_lease(self):
        """The reported pair: `snapshot -i` then `fill <ref>` (with and without @) in the next bx call, on a lease
        whose agent-browser session has just opened its own blank tab."""
        for lease, prefix in (("pair1", "@"), ("pair2", "")):
            self.bx("open", "cp", f"{self.base}/m1", "--lease", lease)
            code, snap = self.bx("ab", "cp", "--lease", lease, "--", "snapshot", "-i")
            ref = self.ref(snap, "textbox Q").lstrip("@")
            code, out = self.bx("ab", "cp", "--lease", lease, "--", "fill", prefix + ref, "mug")
            self.assertEqual((code, out), (0, "OK"), (lease, out))
            code, out = self.bx("ab", "cp", "--lease", lease, "--raw", "--", "fill", prefix + ref, "mug2")
            self.assertEqual(code, 0, out)
            self.bx("release", "cp", "--lease", lease, "--close")

    def test_open_says_refs_were_reset(self):
        self.open("m1")
        code, out = self.ab("open", f"{self.base}/m2")
        self.assertIn("refs reset", out)
        code, out = self.ab("open", f"{self.base}/m1", pre=("--observe",))
        self.assertNotIn("refs reset", out)

    def test_stale_ref_error_says_how_to_recover(self):
        self.open("m1")
        s = self.ab("snapshot", "-i")[1]
        q = self.ref(s, "textbox Q")
        self.open("m1")  # a new document: the old refs are dead
        code, out = self.ab("fill", q, "x")
        self.assertNotEqual(code, 0)
        self.assertRegex(out, r"Unknown ref|no longer loaded")
        self.assertIn("Run `snapshot -i` and use the new refs", out)
        code, out = self.ab("batch", f"fill {q} x")
        self.assertIn("hint: refs belong to one document", out)

    def test_allowlist_is_unchanged_by_bx_options(self):
        self.open("compact_shop")
        for bad in (["tab", "list"], ["--session", "x", "get", "url"], ["--raw", "get", "url"], ["close"]):
            code, out = self.ab(*bad)
            self.assertEqual(code, contract.EXIT[contract.USAGE], (bad, out))
        # bx options after -- are agent-browser's, and rejected there
        code, out = self.bx("ab", "cp", "--lease", "cl", "--", "get", "url", "--observe")
        self.assertEqual(code, contract.EXIT[contract.USAGE], out)

    def test_measure(self):
        """Opt-in (BX_COMPACT_MEASURE=1): print raw vs compact vs observe bytes on three pages."""
        if os.environ.get("BX_COMPACT_MEASURE") != "1":
            self.skipTest("set BX_COMPACT_MEASURE=1")
        rows = []
        plans = {"shop": ("textbox Name", ["textbox Name", "textbox Email", "combobox Shipping", "checkbox Gift"]),
                 "grid": ("button Next page", None), "edge": ("button Add to cart", None)}
        for page, (target, fields) in plans.items():
            self.open(f"compact_{page}")
            _, raw = self.ab("snapshot", "-i", pre=("--raw",))
            _, comp = self.ab("snapshot", "-i")
            snap_ref = comp
            tgt = self.ref(snap_ref, target)
            _, a_raw = self.ab("scroll", "down", pre=("--raw",))
            _, a_comp = self.ab("scroll", "down")
            _, a_obs = self.ab("scroll", "down", pre=("--observe",))
            if page == "shop":
                steps = [f"fill {self.ref(snap_ref, 'textbox Name')} Ada", f"fill {self.ref(snap_ref, 'textbox Email')} ada@example.test",
                         f"select {self.ref(snap_ref, 'combobox Shipping')} Express", f"check {self.ref(snap_ref, 'checkbox Gift')}"]
            elif page == "edge":
                steps = [f"fill {self.ref(snap_ref, 'textbox Only ph')} A", f"fill {self.ref(snap_ref, 'textbox Rq')} ada@example.test",
                         "get title", "get url"]
            else:
                steps = ["get title", "get url", "scroll down", "get count button"]
            _, b_raw = self.ab("batch", *steps, pre=("--raw",))
            _, b_comp = self.ab("batch", *steps)
            ex = "Array.from(document.querySelectorAll('a,button,td')).slice(0,40).map(e=>({t:e.textContent.trim(),tag:e.tagName}))"
            _, e_raw = self.ab("eval", ex, pre=("--raw",))
            _, e_comp = self.ab("eval", ex)
            rows.append((page, len(raw), len(comp), len(a_raw), len(a_comp), len(a_obs), len(b_raw), len(b_comp),
                         len(e_raw), len(e_comp)))
        print("\nMEASURE page snap_raw snap_cmp act_raw act_cmp act_obs batch_raw batch_cmp eval_raw eval_cmp", file=sys.stderr)
        for r in rows:
            print("MEASURE", *r, file=sys.stderr)


if __name__ == "__main__":
    unittest.main()
