"""Landmark folding of compact `snapshot -i` (fold.py) on realistic docs pages, with real agent-browser 0.45.0."""
import json
import re
import unittest
from unittest import mock

from test_compact_e2e import _PAGES
from test_core_support import BxCase

from bxlib import compact, driver, fold

SIDEBAR = "".join(f'<li><a href="/d/{i}">Topic {i}</a></li>' for i in range(200))
MAIN_LINKS = "".join(f'<li><a href="/c/{i}">Config page {i}</a></li>' for i in range(5))
DOCS = f"""<!doctype html><meta charset=utf-8><title>Docs</title>
<header><a href="/">Home</a><form role=search><input aria-label="Search docs"><button type=button>Go</button></form></header>
<div id=cookie><button>Accept cookies</button></div>
<nav id=sidebar aria-label="Docs sidebar"><ul>{SIDEBAR}</ul><button>Collapse</button><button>Pin</button><button>Help</button></nav>
<main><h1>Configuration</h1><ul>{MAIN_LINKS}</ul>
<form><label>Timeout <input aria-label="Timeout seconds"></label><button type=button id=add onclick="o.insertAdjacentHTML('beforeend','<a href=/new>New entry</a>')">Add entry</button>
<button type=button id=hide onclick="sidebar.style.display='none'">Hide sidebar</button></form><div id=o></div></main>
<footer><a href="/a">About</a><a href="/b">Blog</a><a href="/c">Careers</a><a href="/d">Docs</a></footer>"""
NOMAIN = f"""<!doctype html><meta charset=utf-8><title>NoMain</title><nav aria-label="All">{SIDEBAR}</nav><div><button>Only button</button></div>"""
SMALLNAV = ("<!doctype html><meta charset=utf-8><title>Small</title><nav aria-label=\"Tiny\">"
            + "".join(f'<a href="/n{i}">Nav {i}</a>' for i in range(8))
            + "</nav><main>" + "".join(f'<a href="/m{i}">Main item {i}</a>' for i in range(120)) + "</main>")
COVER = ("<!doctype html><meta charset=utf-8><title>Cover</title><nav aria-label=\"Big\">"
         + "".join(f'<a href="/n{i}">Nav {i}</a>' for i in range(100))
         + "</nav><main><h1>Cover</h1>" + "".join(f'<a href="/m{i}">Main {i}</a>' for i in range(10)) + "</main>"
         "<aside><div onclick=\"1\" style=\"cursor:pointer\">Open inspector</div></aside>"
         "<div onclick=\"1\" style=\"cursor:pointer\">Consent options</div>")
BIGMAIN = ("<!doctype html><meta charset=utf-8><title>Big</title><nav aria-label=\"Big\">"
           + "".join(f'<a href="/n{i}">Topic {i}</a>' for i in range(100))
           + "</nav><main>" + "".join(f'<button>Control with a rather long descriptive name number {i} for the test</button>' for i in range(220))
           + "</main>")
GROW = ("<!doctype html><meta charset=utf-8><title>Grow</title><nav aria-label=\"Big\">"
        + "".join(f'<a href="/n{i}">Nav {i}</a>' for i in range(100))
        + "</nav><main><h1>Grow</h1>" + "".join(f'<a href="/m{i}">Main {i}</a>' for i in range(10))
        + "<button id=g onclick=\"a.insertAdjacentHTML('beforeend','<button>Four</button>')\">Grow aside</button></main>"
        "<aside id=a aria-label=\"Tools\"><button>One</button><button>Two</button><button>Three</button></aside>")
BASE = ("<!doctype html><meta charset=utf-8><title>Base</title><header><button id=old>Old name</button></header>"
        "<main><a href=/x>X</a><input aria-label=Q></main><footer><a href=/f>F</a></footer>")
OUTSIDE = ("<!doctype html><meta charset=utf-8><title>Outside</title><nav aria-label=\"Big\">"
           + "".join(f'<a href="/n{i}">Topic {i}</a>' for i in range(100))
           + "</nav>" + "".join(f'<button>Outside control with a rather long descriptive name number {i} for the test</button>' for i in range(220))
           + "<main><h1>Overview</h1><a href=/o>One link</a></main>")
TILDE = ("<!doctype html><meta charset=utf-8><title>Tilde</title><pre>"
         + "\n".join(f"~/projects/app/file{i}.txt with some trailing words to take space" for i in range(2000)) + "</pre>")
_PAGES.update({"/fold_tilde": TILDE, "/fold_outside": OUTSIDE, "/fold_docs": DOCS, "/fold_nomain": NOMAIN, "/fold_smallnav": SMALLNAV, "/fold_cover": COVER,
               "/fold_bigmain": BIGMAIN, "/fold_grow": GROW, "/fold_base": BASE})


def snap(prefix, n, role="link", start=1):
    return [f"@e{start + i} {role} {prefix} {i}" for i in range(n)]


class BuildUnit(unittest.TestCase):
    MAIN = fold.Region("main", "", "main", 1)
    NAV = fold.Region("nav", "Docs sidebar", "#sidebar", 1)

    def build(self, scoped, full, regions=None, budget=12000):
        return fold.build(regions or [self.MAIN, self.NAV], scoped, full, "bx ab ai", budget)

    def case(self, nav=90, main=10):
        mainl, navl = snap("Main", main, start=1000), snap("Nav", nav, start=2000)
        full = mainl + navl
        return {"main": mainl, "#sidebar": navl}, full

    def test_folds_with_actual_counts_and_concrete_commands(self):
        scoped, full = self.case()
        v = self.build(scoped, full)
        self.assertEqual(v.lines[:10], scoped["main"])
        self.assertIn("~folded 90 of 100 lines; full view: bx ab ai --full-page --max-bytes", v.lines[-2])
        self.assertEqual(v.lines[-1], '~nav "Docs sidebar" 90 links -> bx ab ai -- snapshot -i -s "#sidebar"')
        self.assertEqual(v.proj, "-i fold main:inline|#sidebar:folded|outside:none")

    def test_small_page_and_small_hidden_part_are_not_folded(self):
        scoped, full = self.case(nav=5, main=10)
        self.assertIsNone(self.build(scoped, full))
        scoped, full = self.case(nav=10, main=90)  # 100 lines but only 10 hidden
        self.assertIsNone(self.build(scoped, full))

    def test_refs_not_in_the_last_full_snapshot_decline_the_fold(self):
        scoped, full = self.case()
        stale = dict(scoped, main=scoped["main"] + ["@e1 textbox Original lookup"])
        self.assertIsNone(self.build(stale, full))
        stale_nav = dict(scoped, **{"#sidebar": scoped["#sidebar"] + ["@e1 link Gone"]})
        self.assertIsNone(self.build(stale_nav, full))

    def test_uncovered_refs_stay_inline_and_small_regions_too(self):
        scoped, full = self.case()
        search = fold.Region("banner", "", "header", 1)
        scoped["header"] = ["@e3000 textbox Search", "@e3001 button Go"]
        orphan = "@e4000 button Consent options [clickable, cursor:pointer, onclick]"
        v = self.build(scoped, full + scoped["header"] + [orphan], [search, self.MAIN, self.NAV])
        self.assertIn("@e3000 textbox Search", v.lines)
        self.assertIn(orphan, v.lines)
        self.assertTrue(v.proj.endswith("outside:inline"))
        self.assertNotIn("~outside", "\n".join(v.lines))

    def test_projection_marks_inline_versus_folded(self):
        scoped, full = self.case()
        aside = fold.Region("aside", "", "aside", 3)
        scoped["aside"] = snap("A", 3, "button", 3000)
        three = self.build(scoped, full + scoped["aside"], [self.MAIN, aside, self.NAV])
        scoped["aside"] = snap("A", 4, "button", 3000)
        four = self.build(scoped, full + scoped["aside"], [self.MAIN, aside, self.NAV])
        self.assertIn("aside:inline", three.proj)
        self.assertIn("aside:folded", four.proj)
        self.assertNotEqual(three.proj, four.proj)

    def test_directory_and_expand_commands_survive_a_small_budget(self):
        mainl = [f"@e{1000 + i} button {'long name ' * 12}{i}" for i in range(220)]
        scoped, full = {"main": mainl, "#sidebar": snap("Nav", 100, start=2000)}, None
        full = mainl + scoped["#sidebar"]
        v = self.build(scoped, full, budget=4000)
        text = "\n".join(v.lines)
        self.assertLessEqual(len(text.encode()), 4000)
        self.assertIn("~folded", text)
        self.assertIn('-s "#sidebar"', text)
        self.assertRegex(text, r'~main clipped, \d+ more lines: bx ab ai --max-bytes \d+ -- snapshot -i -s "main"')

    def test_many_regions_keep_one_actionable_command(self):
        regs = [self.MAIN] + [fold.Region("nav", f"Nav {i}", f"#n{i}", 5) for i in range(40)]
        scoped = {"main": snap("Main", 30, start=1000)}
        full = list(scoped["main"])
        for i in range(40):
            scoped[f"#n{i}"] = snap(f"Item{i}-", 5, start=5000 + i * 10)
            full += scoped[f"#n{i}"]
        v = self.build(scoped, full, regs, budget=1500)
        text = "\n".join(v.lines)
        self.assertLessEqual(len(text.encode()), 1500)
        self.assertIn("full view: bx ab ai --full-page --max-bytes", text)
        self.assertRegex(text, r"~\d+ more regions folded")


class RecoveryUnit(unittest.TestCase):
    """If the unscoped retake after a failed fold fails, the first snapshot (older than the failed sequence) must never be
    returned or stored as current."""

    def sample(self, again):
        full = "\n".join(f'- link "Item {i}" [ref=e{i + 1}]' for i in range(100))
        regs = [fold.Region("main", "", "main", 3), fold.Region("nav", "n", "nav", 90)]
        calls = []

        def view(base, steps):
            calls.append(steps)
            if len(calls) == 1:
                return "u", "t", [{"result": {"snapshot": full}}]
            if len(calls) == 2:
                return None  # a scoped snapshot failed
            return again

        with mock.patch.object(driver, "_view_batch", view), mock.patch.object(driver, "_regions", lambda b: regs):
            return driver._sample(["ab"], ["-i"], driver.FoldOpts(80, "bx ab ai"), 12000), calls

    def test_failed_moved_or_empty_recovery_returns_none(self):
        for again in (None, "moved", ("u", "t", [{"result": {}}])):
            res, calls = self.sample(again)
            self.assertIsNone(res, again)
            self.assertEqual(len(calls), 3)

    def test_successful_recovery_returns_the_new_snapshot(self):
        res, _ = self.sample(("u2", "t2", [{"result": {"snapshot": '- link "Fresh" [ref=e500]'}}]))
        self.assertEqual((res["url"], res["lines"], res["proj"]), ("u2", ["@e500 link Fresh"], "-i"))


class ProtectedLines(unittest.TestCase):
    def test_bx_recovery_lines_survive_any_budget_and_data_is_clipped(self):
        r = compact.Reply()
        r.status = ["OK"]
        r.body = ["\n".join(f"@e{i} button {'x' * 80}" for i in range(300))]
        r.keep = ["~folded 290 of 300 lines; full view: bx ab ai --lease l --full-page --max-bytes 30000 -- snapshot -i",
                  '~nav "n" 100 links -> bx ab ai --lease l -- snapshot -i -s "nav"']
        for budget in (300, 1000, 5000):
            out = r.render(budget)
            self.assertIn("full view: bx ab ai --lease l --full-page --max-bytes 30000", out)
            self.assertIn('-s "nav"', out)
            self.assertIn("OK", out)
            self.assertLessEqual(len(out.encode()), budget + 220, budget)  # data is clipped; the lines stay

    def test_page_text_that_looks_like_a_directory_line_is_still_clipped(self):
        r = compact.Reply()
        r.body = ["\n".join(f"~/projects/app/file{i}.txt with some trailing words to take space" for i in range(2000))]
        out = r.render(12000)
        self.assertLessEqual(len(out.encode()), 12000)
        self.assertRegex(out, r"… \[\+\d+ bytes; read-only")


class PlanUnit(unittest.TestCase):
    def test_plan_needs_a_single_main_and_unique_selectors(self):
        main, nav = fold.Region("main", "", "main", 5), fold.Region("nav", "x", "#s", 9)
        self.assertEqual([r.sel for r in fold.plan([nav, main])], ["#s", "main"])
        self.assertIsNone(fold.plan([fold.Region("main", "", None, 5), nav]))
        self.assertIsNone(fold.plan([main, fold.Region("nav", "x", None, 9)]))
        self.assertEqual([r.sel for r in fold.plan([main, fold.Region("nav", "x", None, 0), nav])], ["main", "#s"])
        self.assertIsNone(fold.plan([main]))
        self.assertIsNone(fold.plan(None))

    def test_parse_requires_exactly_one_main(self):
        ok = {"mains": 1, "regions": [{"kind": "main", "label": "", "sel": "main", "total": 3}]}
        self.assertIsNotNone(fold.parse(ok))
        self.assertIsNone(fold.parse({**ok, "mains": 2}))
        self.assertIsNone(fold.parse({**ok, "mains": 0}))
        self.assertIsNone(fold.parse("garbage"))

    def test_odd_selectors_are_quoted_for_the_shell(self):
        self.assertEqual(fold.quote("#a"), '"#a"')
        self.assertEqual(fold.quote('a[title="x"]'), "'a[title=\"x\"]'")


class FoldTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("fd")
        cls.bx_ok("up", "fd")

    def ab(self, *args, lease="fl", pre=()):
        return self.bx("ab", "fd", "--lease", lease, *pre, "--", *args)

    def open(self, page, lease="fl"):
        code, out = self.bx("open", "fd", f"{self.base}/{page}", "--lease", lease)
        self.assertEqual(code, 0, out)

    def ref(self, text, pattern):
        m = re.search(rf"^\s*@(e\d+) {pattern}", text, re.M)
        self.assertIsNotNone(m, (pattern, text[:400]))
        return "@" + m.group(1)

    def test_docs_page_is_folded_to_main_plus_one_line_per_region(self):
        self.open("fold_docs")
        code, out = self.ab("snapshot", "-i")
        self.assertEqual(code, 0, out)
        self.assertIn("heading Configuration", out)
        self.assertIn("link Config page 4", out)
        self.assertIn("textbox Search docs", out)  # a header search box (<= 3 interactive elements) stays unfolded
        self.assertNotIn("Topic 150", out)
        self.assertRegex(out, r'~nav "Docs sidebar" 200 links, 3 buttons(, 1 control)? -> bx ab fd --lease fl -- snapshot -i -s "#sidebar"')
        self.assertRegex(out, r'~footer 4 links -> bx ab fd --lease fl -- snapshot -i -s "footer"')
        self.assertIn("button Accept cookies", out)  # in no region: stays inline, never hidden
        self.assertRegex(out, r"~folded \d+ of \d+ lines; full view: bx ab fd --lease fl --full-page --max-bytes \d+ -- snapshot -i")
        full = self.ab("snapshot", "-i", pre=("--full-page",))[1]
        self.assertIn("Topic 150", full)
        self.assertLess(len(out), len(full) / 3)

    def test_agent_scope_raw_and_json_are_never_folded(self):
        self.open("fold_docs")
        for args, pre in ((("snapshot", "-i", "-s", "#sidebar"), ()), (("snapshot", "-i"), ("--raw",)),
                          (("snapshot", "-i", "--json"), ())):
            code, out = self.ab(*args, pre=pre)
            self.assertEqual(code, 0, out)
            self.assertIn("Topic 150", out, (args, pre))
            self.assertNotIn("~folded", out)

    def test_no_main_or_little_to_hide_prints_the_full_snapshot(self):
        self.open("fold_nomain")
        out = self.ab("snapshot", "-i")[1]
        self.assertIn("Topic 199", out)
        self.assertNotIn("~folded", out)
        self.open("fold_smallnav")  # a main, but the fold would hide only 8 lines
        out = self.ab("snapshot", "-i")[1]
        self.assertIn("Main item 119", out)
        self.assertIn("Nav 7", out)
        self.assertNotIn("~folded", out)

    def test_fold_min_controls_the_threshold(self):
        self.open("fold_docs")
        out = self.ab("snapshot", "-i", pre=("--fold-min", "5000"))[1]
        self.assertIn("Topic 150", out)
        self.assertNotIn("~folded", out)

    def test_refs_survive_scoped_and_expand_snapshots(self):
        self.open("fold_docs")
        folded = self.ab("snapshot", "-i")[1]
        timeout, add = self.ref(folded, "textbox Timeout seconds"), self.ref(folded, "button Add entry")
        search = self.ref(folded, "textbox Search docs")
        expand = self.ab("snapshot", "-i", "-s", "#sidebar")[1]  # expand a folded region
        self.assertIn("Topic 150", expand)
        for ref in (timeout, search):  # refs handed out before the expansion still work
            code, out = self.ab("fill", ref, "x")
            self.assertEqual((code, out), (0, "OK"), (ref, out))
        full = self.ab("snapshot", "-i", pre=("--full-page",))[1]
        self.assertEqual(self.ref(full, "textbox Timeout seconds"), timeout)
        self.assertEqual(self.ref(full, "button Add entry"), add)
        code, out = self.ab("click", add)
        self.assertEqual((code, out), (0, "OK"))
        side = self.ref(expand, "link Topic 7")
        self.assertEqual(self.ref(full, "link Topic 7"), side)

    def test_observe_uses_the_folded_projection_and_unfold_prints_the_full_view(self):
        self.open("fold_docs")
        folded = self.ab("snapshot", "-i")[1]
        add, hide = self.ref(folded, "button Add entry"), self.ref(folded, "button Hide sidebar")
        code, out = self.ab("click", add, pre=("--observe",))
        self.assertEqual(code, 0, out)
        self.assertTrue(out.startswith("OK\n+ @e") or "\n+ @e" in out, out)
        self.assertIn("link New entry", out)
        self.assertNotIn("Topic", out)
        self.assertNotIn("~folded", out)  # a delta, not the whole folded view
        code, out = self.ab("click", hide, pre=("--observe",))  # the sidebar disappears: the fold no longer applies
        self.assertEqual(code, 0, out)
        self.assertIn("url: ", out)
        self.assertIn("title: Docs", out)
        self.assertNotIn("Topic", out)


    def test_cover_actual_refs_decide_small_regions_and_orphans(self):
        self.open("fold_cover")
        out = self.ab("snapshot", "-i")[1]
        self.assertIn("~folded", out)
        self.assertIn("Open inspector", out)   # a one-handler aside is inline, not lost
        self.assertIn("Consent options", out)  # a control in no landmark stays visible
        self.assertNotIn("Nav 50", out)
        self.assertRegex(out, r'~nav "Big" 100 links(, 1 control)? -> bx ab fd --lease fl -- snapshot -i -s "nav"')

    def test_budget_keeps_the_directory_and_a_working_expand_command(self):
        self.open("fold_bigmain")
        code, out = self.ab("snapshot", "-i")
        self.assertEqual(code, 0, out)
        self.assertLessEqual(len(out.encode()), 12000)
        self.assertIn("~folded", out)
        self.assertRegex(out, r'~nav "Big" 100 links')
        m = re.search(r"~main clipped, (\d+) more lines: bx ab fd --lease fl --max-bytes (\d+) -- snapshot -i -s \"main\"", out)
        self.assertIsNotNone(m, out[-600:])
        code, rest = self.ab("snapshot", "-i", "-s", "main", pre=("--max-bytes", m.group(2)))
        self.assertNotIn("[+", rest)  # the advertised budget shows all of main
        self.assertIn("number 219", rest)
        full = re.search(r"full view: bx ab fd --lease fl --full-page --max-bytes (\d+) -- snapshot -i", out)
        code, allp = self.ab("snapshot", "-i", pre=("--full-page", "--max-bytes", full.group(1)))
        self.assertNotIn("[+", allp)
        self.assertIn("Topic 99", allp)

    def test_engine_baseline_matches_the_whole_page(self):
        for page, lease in (("fold_base", "bl1"), ("fold_docs", "bl2")):
            self.open(page, lease)
            self.ab("snapshot", "-i", lease=lease)
            if page == "fold_base":
                self.ab("eval", "document.getElementById('old').textContent='New name'", lease=lease)
            else:
                self.ab("eval", "document.querySelector('h1').textContent='Renamed config'", lease=lease)
            code, out = self.ab("diff", "snapshot", lease=lease)
            self.assertEqual(code, 0, out)
            self.assertNotIn("No changes", out, (page, out))
            self.bx("release", "fd", "--lease", lease, "--close")

    def test_small_page_takes_exactly_one_snapshot(self):
        self.open("fold_base")
        calls = []
        real = driver._json

        def spy(base, args):
            calls.append(args)
            return real(base, args)
        from unittest import mock
        with mock.patch.object(driver, "_json", spy):
            code, out = self.main_inproc("ab", "fd", "--lease", "fl", "--", "snapshot", "-i")
        self.assertEqual(code, 0, out)
        snaps = [a for a in calls if a[:1] == ["batch"]]
        self.assertEqual(len(snaps), 1)
        self.assertEqual(sum(1 for x in snaps[0] if x.startswith("snapshot")), 1)
        self.assertFalse([a for a in calls if a[:1] == ["eval"]], "no landmark probing for a small page")

    def test_inline_to_folded_transition_prints_the_full_view(self):
        self.open("fold_grow")
        folded = self.ab("snapshot", "-i")[1]
        self.assertIn("button One", folded)
        self.assertNotIn("~aside", folded)
        grow = self.ref(folded, "button Grow aside")
        code, out = self.ab("click", grow, pre=("--observe",))
        self.assertEqual(code, 0, out)
        self.assertIn("url: ", out)
        self.assertRegex(out, r'~aside "Tools" 4 buttons ->')
        self.assertNotIn("\n- @e", out)


    def test_directory_survives_when_uncovered_controls_fill_the_budget(self):
        self.open("fold_outside")
        code, out = self.ab("snapshot", "-i")
        self.assertEqual(code, 0, out)
        self.assertLessEqual(len(out.encode()), 12000)
        m = re.search(r"full view: bx ab fd --lease fl --full-page --max-bytes (\d+) -- snapshot -i", out)
        self.assertIsNotNone(m, out[-700:])
        self.assertRegex(out, r'~nav "Big" 100 links(, 1 control)? -> bx ab fd --lease fl -- snapshot -i -s "nav"')
        self.assertIn("~clipped", out)
        code, nav = self.ab("snapshot", "-i", "-s", "nav")
        self.assertIn("Topic 0", nav)
        code, allp = self.ab("snapshot", "-i", pre=("--full-page", "--max-bytes", m.group(1)))
        self.assertNotIn("[+", allp)
        self.assertIn("Topic 0", allp)
        self.assertIn("control with a rather long descriptive name number 219", allp)


    def test_page_text_starting_with_tilde_respects_the_cap(self):
        self.open("fold_tilde")
        code, out = self.ab("get", "text", "pre")
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out.encode()), 12000)
        self.assertRegex(out, r"… \[\+\d+ bytes; read-only")
        code, out = self.ab("eval", "document.querySelector('pre').textContent")
        self.assertLessEqual(len(out.encode()), 12000)


if __name__ == "__main__":
    unittest.main()
