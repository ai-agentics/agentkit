"""Record membership, rendered visibility, full-URL predicates, handoff generations and pending close."""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from test_core_support import BX, BxCase

from bxlib import cdp, contract, ensure as ens, handoff as hand, lease as ls, proc, read as rd, registry
from test_core_lifecycle import RecordingCalls


class MembershipTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("mem")
        cls.bx_ok("up", "mem")
    def read(self, path, *args):
        return self.bx("read", "mem", f"{self.base}{path}", *args)

    def test_single_line_card_never_borrows_the_neighbours_value(self):
        code, out = self.read("/cards", "--row", "Wanted", "--value-after", r"^Paperback$")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.NO_MATCH], "NO_MATCH"), out)

    def test_list_item_and_card_inside_one_grouping_article_are_ambiguous(self):
        code, out = self.read("/grouped", "--row", "Wanted")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)
        self.assertIn("Wanted A", out)

    def test_a_row_regex_spanning_sibling_articles_is_ambiguous(self):
        code, out = self.read("/two-articles", "--row", "Wanted.*Other", "--value-after", r"Other")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)

    def test_table_row_and_inline_fixtures_still_answer(self):
        code, out = self.read("/inline", "--row", "Inline Book", "--value-after", r"^Paperback\b")
        self.assertEqual(out, "OK In review")
        code, out = self.read("/editions", "--row", "Count, Treat", "--value-after", r"^Paperback\b")
        self.assertEqual(out, "OK In review")

    def test_preview_truncation_is_reported(self):
        code, data = self.bxj("read", "mem", f"{self.base}/bigrows", "--row", "BIGROWS", "--max-bytes", "5000")
        self.assertEqual(data["status"], "AMBIGUOUS")
        self.assertTrue(data["data"]["truncated"], "300-character candidate previews are reported as cut")

    def test_closed_disclosure_and_hidden_content_are_not_the_account(self):
        for path in ("/details", "/cv"):
            code, out = self.read(path, "--account", "BETA", "--account-grace-ms", "100")
            self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.WRONG_ACCOUNT], "WRONG_ACCOUNT"), (path, out))
            code, out = self.read(path, "--account", "ALPHA")
            self.assertEqual(code, 0, (path, out))
        code, out = self.read("/details-open", "--account", "BETA")  # an open disclosure is rendered text
        self.assertEqual(code, 0, out)


class RecordSelectorTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("rcs")
        cls.bx_ok("up", "rcs")
    def read(self, *args):
        return self.bx("read", "rcs", f"{self.base}/books", "--record", ".pod", *args)

    def test_exact_value_per_title_across_split_tables(self):
        # without --record the split item has no provable record
        code, out = self.bx("read", "rcs", f"{self.base}/books", "--row", "Example Book", "--value-after", r"^Paperback$")
        self.assertNotEqual(code, 0, out)
        code, out = self.read("--row", "Example Book", "--value-after", r"^Paperback$")
        self.assertEqual(out, "OK In review")
        code, out = self.read("--row", "Other Book", "--value-after", r"^Paperback$")
        self.assertEqual(out, "OK Live")
        code, out = self.read("--row", "Example Book", "--value-after", r"^Kindle$")
        self.assertEqual(out, "OK Live")

    def test_duplicate_title_is_ambiguous_and_missing_label_is_no_match(self):
        code, out = self.read("--row", "Dup Title", "--value-after", r"^Paperback$")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)
        self.assertIn("2 distinct rows", out)
        code, out = self.read("--row", "Nobody Here")
        self.assertEqual(code, contract.EXIT[contract.NO_MATCH], out)
        # the neighbour record has a Paperback, the matching record does not
        code, out = self.read("--row", "No Print", "--value-after", r"^Paperback$")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.NO_MATCH], "NO_MATCH"), out)

    def test_record_is_scoped_by_within_and_needs_row(self):
        code, out = self.read("--within", ".pod", "--row", "Example Book")  # several scopes: not guessed
        self.assertEqual(code, contract.EXIT[contract.AMBIGUOUS], out)
        code, out = self.bx("read", "rcs", f"{self.base}/books", "--record", ".pod")  # no --row
        self.assertEqual(code, contract.EXIT[contract.USAGE], out)
        code, out = self.bx("read", "rcs", f"{self.base}/books", "--record", "[[", "--row", "x")
        self.assertEqual(code, contract.EXIT[contract.USAGE], out)


class RecordBoundaryTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("rb")
        cls.bx_ok("up", "rb")
    def read(self, path, *args):
        return self.bx("read", "rb", f"{self.base}{path}", *args)

    def test_two_matching_records_are_ambiguous_in_either_dom_order(self):
        for path in ("/pods-ab", "/pods-ba"):
            code, out = self.read(path, "--record", ".pod", "--row", r"^Wanted\b", "--value-after", r"^Paperback\b")
            self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), (path, out))
            self.assertIn("2 distinct rows", out)

    def test_a_nested_record_is_a_boundary_not_a_source_of_values(self):
        code, out = self.read("/nested-pods", "--record", ".pod", "--row", r"^Wanted\b", "--value-after", r"^Paperback\b")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)
        self.assertIn("records overlap", out)
        code, out = self.read("/nested-pods", "--record", ".pod", "--row", r"^Other\b", "--value-after", r"^Paperback\b")
        self.assertEqual(out, "OK Draft")  # the nested record answers for itself

    def test_a_pruned_nested_record_keeps_its_line_boundary(self):
        code, out = self.read("/nested-glue", "--record", ".pod", "--row", r"^Wanted\b", "--value-after", r"^Paperback\b")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)  # overlap

    def test_no_fake_line_break_from_boxless_or_out_of_flow_elements(self):
        want = "OK Live with unpublished changes"
        code, out = self.read("/abs-helper", "--value-after", r"^Paperback\b")
        self.assertEqual((code, out), (0, want))
        code, out = self.read("/contents-record", "--record", ".pod", "--row", "Paperback", "--value-after", r"^Paperback\b")
        self.assertEqual((code, out), (0, want))

    def test_lines_follow_layout_geometry(self):
        # stacked blocks and <br> are separate lines; table cells are separate lines; inline fragments share one
        code, out = self.read("/editions", "--row", "Count, Treat", "--value-after", r"^Kindle$")
        self.assertEqual(out, "OK Live")
        code, out = self.read("/inline", "--row", "Pipe Book", "--value-after", r"^Paperback\b")
        self.assertEqual(out, "OK Live")

    def test_auto_mode_refuses_compact_cards_in_a_grouping_article(self):
        code, out = self.read("/cards-in-article", "--row", "Wanted", "--value-after", r"^Paperback$")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.NO_MATCH], "NO_MATCH"), out)
        self.assertIn("--record", out)

    def test_auto_mode_refuses_a_regex_spanning_articles_under_a_shelf_div(self):
        code, out = self.read("/shelf-toolbar", "--row", "Wanted.*Other")
        self.assertIn(out.split()[0], ("NO_MATCH", "AMBIGUOUS"), out)
        self.assertNotEqual(code, 0)
        self.assertIn("--record", out)


class AbGenerationTests(BxCase):
    def test_an_ab_command_advances_the_generation_so_a_waiting_handoff_is_lease_gone(self):
        ident = self.add_identity("abg")
        self.bx_ok("up", "abg")
        self.bx("open", "abg", f"{self.base}/signin", "--lease", "g")
        env = {**self.env, "BX_NOTIFY_CMD": "true"}
        p = subprocess.Popen([sys.executable, str(BX), "handoff", "abg", "--lease", "g", "--wait", "40", "--json"],
                             env=env, stdout=subprocess.PIPE, text=True)
        time.sleep(3)
        before = [g for l, g in ls.all_leases("abg") if l.name == "g"][0]
        from bxlib import driver
        with mock.patch.object(driver, "bind", return_value=["agent-browser"]), mock.patch.object(driver, "run_ab", return_value=0):
            code, out = self.main_inproc("ab", "abg", "--lease", "g", "--", "open", f"{self.base}/ok")
        self.assertEqual(code, 0, out)
        self.assertEqual([g for l, g in ls.all_leases("abg") if l.name == "g"][0], before + 1)
        res = json.loads(p.communicate(timeout=30)[0])
        self.assertEqual(res["status"], contract.LEASE_GONE, res)


class InnerTextSourceTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("itx")
        cls.bx_ok("up", "itx")
    def layout(self, case, *args):
        return self.bx("read", "itx", f"{self.base}/layout?case={case}", *args)

    def test_grid_and_flex_columns_are_separate_lines(self):
        for case in ("grid", "flex"):
            code, out = self.layout(case, "--value-after", r"^Paperback\b")
            self.assertEqual((code, out), (0, "OK In review"), case)
            code, out = self.layout(case, "--value-after", r"^Hardcover\b")
            self.assertEqual(out, "OK Draft", case)

    def test_rotated_fields_and_tight_br_keep_their_lines(self):
        for case in ("rotated", "tightbr"):
            code, out = self.layout(case, "--value-after", r"^Paperback$")
            self.assertEqual((code, out), (0, "OK In review"), case)

    def test_soft_wraps_never_split_a_value(self):
        for case in ("wrap17one", "wrap17two", "wrap50one", "wrap50two"):
            code, out = self.layout(case, "--value-after", r"^Paperback\b")
            self.assertEqual((code, out), (0, "OK Live with unpublished changes"), case)

    def test_rtl_text_keeps_its_spaces(self):
        code, out = self.layout("rtl", "--grep", "\u05e4")
        self.assertEqual(code, 0, out)
        self.assertIn("\u05e4\u05d5\u05e8\u05e1\u05dd \u05e2\u05dd \u05e9\u05d9\u05e0\u05d5\u05d9\u05d9\u05dd", out)

    def test_text_source_is_reported_and_shadow_trees_fail_closed(self):
        code, data = self.bxj("read", "itx", f"{self.base}/layout?case=grid", "--value-after", r"^Paperback\b")
        self.assertEqual(data["data"]["text_source"], "innerText")
        code, data = self.bxj("read", "itx", f"{self.base}/shadow", "--grep", "SHADOW-TOKEN")
        self.assertEqual((data["status"], data["data"]["reason"]), ("AMBIGUOUS", "shadow_dom"), data)  # fail closed

    def test_an_inline_nested_record_that_cannot_be_located_is_ambiguous(self):
        # inline nested record: its text is glued to the outer line, so the run cannot be removed exactly
        url = ("data:text/html,<div class=pod>Wanted Paperback: <span class=pod>Draft</span> Live</div>")
        code, out = self.bx("read", "itx", url, "--record", ".pod", "--row", "^Wanted", "--value-after", r"Paperback")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)


class AccountAndLabelEdgeCaseTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("edgeacct")
        cls.bx_ok("up", "edgeacct")
    def read(self, case, *args):
        return self.bx("read", "edgeacct", f"{self.base}/edge?case={case}", *args)

    def test_overlapping_records_are_ambiguous_never_subtracted(self):
        for case in ("dupline", "dupblock"):
            code, out = self.read(case, "--record", ".pod", "--row", r"^Wanted\b", "--value-after", r"^Paperback\b")
            self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), (case, out))
            self.assertIn("pass a --record selector that matches disjoint items", out)

    def test_account_evidence_is_painted_text_not_innertext(self):
        args = ("--record", ".pod", "--row", "^Wanted", "--value-after", "Paperback", "--account-grace-ms", "100")
        code, out = self.read("select-alpha", "--account", "ALPHA-ACCOUNT", *args)
        self.assertEqual((code, out), (0, "OK In review"))
        code, out = self.read("select-alpha", "--account", "BETA-ACCOUNT", *args)  # an unselected option is not evidence
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.WRONG_ACCOUNT], "WRONG_ACCOUNT"), out)
        code, out = self.read("select-beta", "--account", "BETA-ACCOUNT", *args)  # the selected option passes
        self.assertEqual((code, out), (0, "OK In review"))
        code, out = self.read("select-beta", "--account", "ALPHA-ACCOUNT", *args)
        self.assertEqual(code, contract.EXIT[contract.WRONG_ACCOUNT], out)

    def test_a_literal_tab_outside_a_table_is_horizontal_whitespace(self):
        code, out = self.read("tab", "--value-after", r"^Paperback\b")
        self.assertEqual((code, out), (0, "OK Live with unpublished changes"))

    def test_a_hidden_table_does_not_turn_tabs_into_line_breaks(self):
        code, out = self.read("tab-hidden-table", "--value-after", r"^Paperback\b")
        self.assertEqual((code, out), (0, "OK Live with unpublished changes"))

    def test_shadow_dom_fails_closed_in_every_shape(self):
        for case in ("nested-open", "table-shadow", "slotted", "child-comp", "shadow-status"):
            code, data = self.bxj("read", "edgeacct", f"{self.base}/edge?case={case}", "--value-after", r"^Paperback\b")
            self.assertEqual((data["status"], data["data"].get("reason")), ("AMBIGUOUS", "shadow_dom"), (case, data))
            self.assertIn("bx ab <id> -- snapshot -i", data["hint"], case)
            self.assertEqual(code, contract.EXIT[contract.AMBIGUOUS], case)

    def test_hidden_and_empty_shadow_hosts_do_not_trigger_it(self):
        for case in ("dead-hosts", "hidden-host"):
            code, data = self.bxj("read", "edgeacct", f"{self.base}/edge?case={case}", "--value-after", r"^Paperback\b")
            self.assertEqual((code, data["message"], data["data"]["text_source"]),
                             (0, "Live with unpublished changes", "innerText"), case)

    def test_account_evidence_is_native_text_composed_by_subtree(self):
        grace = ("--account-grace-ms", "100")
        code, out = self.read("acct-glue", "--account", r"\bops@example\.test\b", *grace)
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.WRONG_ACCOUNT], "WRONG_ACCOUNT"), out)
        code, out = self.read("acct-casey", "--account", "Casey Green", *grace)  # two unrelated blocks never join
        self.assertEqual(code, contract.EXIT[contract.WRONG_ACCOUNT], out)
        code, out = self.read("acct-casey-ok", "--account", "Casey Green", *grace)
        self.assertEqual(code, 0, out)
        code, data = self.bxj("read", "edgeacct", f"{self.base}/edge?case=acct-shadow", "--account", "Casey", *grace)
        self.assertEqual((data["status"], data["data"]["reason"]), ("NOT_READY", "account_in_shadow_dom"), data)

    def test_text_source_stays_innertext_and_unevaluable_pods_are_unknown(self):
        code, data = self.bxj("read", "edgeacct", f"{self.base}/edge?case=src-mixed", "--record", ".pod", "--row", "^Wanted",
                              "--value-after", r"^Paperback\b")
        # the other pod holds shadow content: it cannot be evaluated, so uniqueness is not proved; text_source stays innerText
        self.assertEqual((data["status"], data["data"]["reason"], data["data"]["text_source"]),
                         ("AMBIGUOUS", "unknown_candidate", "innerText"), data)


class CompetitorEdgeCaseTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("edgecomp")
        cls.bx_ok("up", "edgecomp")
    def read(self, case, *args):
        return self.bxj("read", "edgecomp", f"{self.base}/edge?case={case}", *args)

    def test_an_unevaluable_competitor_precludes_ok_in_both_modes(self):
        want = ("--row", r"^Wanted\b", "--value-after", r"^Paperback\b")
        code, data = self.read("unknown-cand", "--record", ".pod", *want)
        self.assertEqual((data["status"], data["data"]["reason"]), ("AMBIGUOUS", "unknown_candidate"), data)
        code, data = self.read("unknown-cand", *want)  # auto-row mode
        self.assertEqual((data["status"], data["data"]["reason"]), ("AMBIGUOUS", "unknown_candidate"), data)
        # narrowing to the light record still answers
        code, data = self.read("unknown-cand", "--within", "#light", "--record", ".pod", *want)
        self.assertEqual((code, data["message"]), (0, "In review"), data)

    def test_svg_without_native_text_is_never_evidence(self):
        code, data = self.read("svg-record", "--record", ".pod", "--row", "Wanted", "--value-after", r"^Paperback\b")
        self.assertEqual((data["status"], data["data"]["reason"]), ("AMBIGUOUS", "unrendered_text"), data)
        code, data = self.read("svg-account", "--account", "BETA-ACCOUNT", "--account-grace-ms", "100", "--record", ".pod",
                               "--row", "Wanted", "--value-after", r"^Paperback\b")
        self.assertEqual(data["status"], "WRONG_ACCOUNT", data)
        code, data = self.read("svg-account", "--account", "ALPHA-ACCOUNT", "--record", ".pod", "--row", "Wanted",
                               "--value-after", r"^Paperback\b")
        self.assertEqual((code, data["message"]), (0, "In review"), data)


class FullUrlTests(BxCase):
    def test_predicates_use_the_full_url_and_only_copies_are_clipped(self):
        self.add_identity("fu", login_patterns=[r"(?i)authgate=1$"])
        self.bx_ok("up", "fu")
        pad = "x" * 2300
        code, out = self.bx("read", "fu", f"{self.base}/echo/page?pad={pad}&authgate=1")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AUTH_REQUIRED], "AUTH_REQUIRED"), out[:200])
        self.assertLess(len(out), 400, "the clipped copy, not the whole URL, appears in the output")
        # '/loginListing' cut at the 2048-char boundary would end in '/login': it must not become AUTH_REQUIRED
        prefix = f"{self.base}/echo/"
        filler = "a" * (2048 - len(prefix) - len("/login"))
        url = f"{prefix}{filler}/loginListing"
        self.assertEqual(len(url[:2048]), 2048)
        self.assertTrue(url[:2048].endswith("/login"))
        code, out = self.bx("read", "fu", url)
        self.assertEqual(code, 0, out[:200])

    def test_handoff_success_predicate_sees_the_full_url(self):
        st = {"kind": "state", "href": "http://a.test/" + "x" * 100, "href_full": "http://a.test/" + "x" * 3000 + "DONE",
              "ready": "complete", "scope": "ok", "login": False}
        ident = contract.Identity("s", "ai", "s@example.test", "/x.app", "/tmp/p", 9500)
        self.assertTrue(hand.is_done(ident, st, "DONE$", None, False))
        self.assertFalse(hand.is_done(ident, {**st, "href_full": "http://a.test/other"}, "DONE$", None, False))


class HandoffGenerationTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("hg")
        cls.bx_ok("up", "hg")
    def start(self, lease, *args):
        env = {**self.env, "BX_NOTIFY_CMD": "true"}
        return subprocess.Popen([sys.executable, str(BX), "handoff", "hg", "--lease", lease, *args, "--json"], env=env,
                                stdout=subprocess.PIPE, text=True)

    def test_repurposed_lease_is_lease_gone_not_signed_in(self):
        self.bx("open", "hg", f"{self.base}/signin", "--lease", "g1")
        p = self.start("g1", "--wait", "40")
        time.sleep(3)
        self.assertIsNone(p.poll())
        self.bx("open", "hg", "about:blank", "--lease", "g1")  # another command repurposes the lease (generation moves)
        res = json.loads(p.communicate(timeout=30)[0])
        self.assertEqual(res["status"], contract.LEASE_GONE, res)

    def test_a_blank_destination_never_attests_sign_in(self):
        self.bx("open", "hg", f"{self.base}/signin", "--lease", "g2")
        p = self.start("g2", "--success", "WELCOME|^about:blank$", "--wait", "6")
        time.sleep(2)
        info = cdp.version_info(self.ident["port"])
        (lease, _), = [x for x in ls.all_leases("hg") if x[0].name == "g2"]

        async def human():
            async with cdp.Browser(info["webSocketDebuggerUrl"]) as b:
                sid = await b.attach(lease.target_id)
                await b.call("Page.navigate", {"url": "about:blank"}, sid)
        asyncio.run(human())
        res = json.loads(p.communicate(timeout=30)[0])
        self.assertEqual(res["status"], contract.NOT_READY, res)

    def test_a_release_that_wins_is_never_followed_by_a_read(self):
        self.bx("open", "hg", f"{self.base}/signin", "--lease", "g3")
        live = ens.probe(contract.Identity(**self.ident))
        (lease, gen), = [x for x in ls.all_leases("hg") if x[0].name == "g3"]
        w = hand.Waiting(lease, gen, live.pid, True, True, f"{self.base}/signin")
        ident = contract.Identity(**self.ident)
        reads = []

        async def boom(*a, **k):
            reads.append(1)
            raise AssertionError("the old tab must not be read")
        with mock.patch.object(ls, "load", return_value=None), mock.patch.object(hand, "sample", boom):
            res = asyncio.run(hand._wait(ident, w, "WELCOME", None, 5))
        self.assertEqual(res.status, contract.LEASE_GONE)
        self.assertEqual(reads, [])


class PendingCloseTests(BxCase):
    def setUp(self):
        self.slug = f"pc{int(time.time() * 1000) % 100000}"
        self.ident = self.add_identity(self.slug)
        for name in ("a", "b"):
            code, out = self.bx("open", self.slug, f"{self.base}/ok", "--lease", name)
            self.assertEqual(code, 0, out)
        self.leases = {l.name: l.target_id for l, _ in ls.all_leases(self.slug)}
        info = cdp.version_info(self.ident["port"])

        async def trim():
            async with cdp.Browser(info["webSocketDebuggerUrl"]) as b:
                for t in await b.pages():
                    if t["targetId"] not in self.leases.values():
                        await b.call("Target.closeTarget", {"targetId": t["targetId"]})
        asyncio.run(trim())
        self.pending = self.root / "state" / self.slug / "pending-close.json"

    def test_intent_is_persisted_before_the_close_and_survives_a_failed_confirmation(self):
        real_call, real_pages = cdp.Browser.call, cdp.Browser.pages
        state = {"closed": False}

        async def call(self_, method, params=None, session=None, timeout=None):
            if method == "Target.closeTarget":
                saved = json.loads(PendingCloseTests.current.pending.read_text())
                assert self.leases_target in saved["targets"], "intent must exist before dispatch"
                state["closed"] = True
                return {"success": True}
            return await real_call(self_, method, params, session, timeout)

        async def pages(self_):
            if state["closed"]:
                raise cdp.CdpError("enumeration failed after the close was accepted")
            return await real_pages(self_)
        PendingCloseTests.current = self
        self.leases_target = self.leases["a"]
        with mock.patch.object(cdp.Browser, "call", call), mock.patch.object(cdp.Browser, "pages", pages):
            code, out = self.main_inproc("release", self.slug, "--lease", "a", "--close")
        self.assertNotEqual(code, 0, out)  # confirmation failed: not claimed closed
        saved = json.loads(self.pending.read_text())
        self.assertIn(self.leases["a"], saved["targets"])
        closed = []
        real = cdp.Browser.call

        async def spy(self_, method, params=None, session=None, timeout=None):
            if method == "Target.closeTarget":
                closed.append(params["targetId"])
            return await real(self_, method, params, session, timeout)
        with mock.patch.object(cdp.Browser, "call", spy):
            code, out = self.main_inproc("release", self.slug, "--lease", "b", "--close")
        self.assertIn("kept: last page", out)
        self.assertEqual(closed, [], "the pending page is excluded from the count; nothing else is closed")

    def test_unreadable_pending_state_closes_nothing(self):
        self.pending.write_text("{not json")
        with RecordingCalls() as rec:
            code, out = self.main_inproc("release", self.slug, "--lease", "a", "--close")
        self.assertEqual(code, contract.EXIT[contract.NOT_READY], out)
        self.assertNotIn("Target.closeTarget", rec.methods())


class LowFindingTests(BxCase):
    def test_unavailable_facts_of_a_live_candidate_are_unknown(self):
        mine = contract.Identity(**self.add_identity("cand"))
        with mock.patch.object(proc, "all_pids", return_value=[4242]), mock.patch.object(proc, "pidpath", return_value=None), \
                mock.patch.object(proc, "argv_exact", return_value=None), \
                mock.patch.object(proc, "procname", return_value="Google Chrome Canary"), \
                mock.patch.object(proc, "_same_user_alive", return_value=True):
            used, why = proc.profile_in_use(mine)
        self.assertIsNone(used, why)
        with mock.patch.object(proc, "all_pids", return_value=[4242]), mock.patch.object(proc, "pidpath", return_value=None), \
                mock.patch.object(proc, "argv_exact", return_value=None), mock.patch.object(proc, "procname", return_value="mdworker"):
            self.assertEqual(proc.profile_in_use(mine), (False, ""))

    def test_user_temp_dir_comes_from_the_darwin_confstr_key_and_fails_closed(self):
        self.assertEqual(ens.trusted_temp_roots(), [os.path.realpath(os.confstr(65537))])
        with mock.patch.object(os, "confstr", side_effect=OSError("no key")):
            self.assertEqual(ens.trusted_temp_roots(), [])
            self.add_identity("fc")
            with self.assertRaises(registry.BxError):
                ens.test_mode(contract.Identity(**self.identities[-1]))

    def test_doctor_writes_no_state_outside_the_test_scope(self):
        self.add_identity("dr")
        cache = self.root / "state" / "agent-browser.json"
        cache.unlink(missing_ok=True)
        code, out = self.bx("doctor", env={"BX_TEST_ROOT": os.path.expanduser("~")})
        self.assertEqual(code, 1, out)
        self.assertIn("refused", out)
        self.assertFalse(cache.exists())

    def test_launcher_timeout_keeps_the_launch_receipt(self):
        ident = contract.Identity(**self.add_identity("lt"))
        rec = registry.ident_dir("lt") / "launch.json"
        with mock.patch.object(ens, "_launch", side_effect=subprocess.TimeoutExpired("open", 1)), \
                mock.patch.object(ens, "LAUNCH_WAIT", 0.5):
            with self.assertRaises(registry.BxError):
                ens.ensure_process_locked(ident)
        self.assertTrue(rec.exists(), "the launcher may have accepted the request: the intent stays")
        rec.unlink()

    def test_fixture_isolates_the_agent_browser_namespace(self):
        self.assertTrue(self.env["AGENT_BROWSER_NAMESPACE"].startswith("bxt"))
        self.assertEqual(os.environ["AGENT_BROWSER_NAMESPACE"], self.env["AGENT_BROWSER_NAMESPACE"])


if __name__ == "__main__":
    unittest.main()


class CloneImageTests(BxCase):
    """After a Chrome update on disk the running browser executes from the per-user code-sign clone."""

    BUNDLE = "com.example.fakebrowser"

    def setUp(self):
        import plistlib
        self.app = self.root / "Fake Browser.app"
        macos = self.app / "Contents" / "MacOS"
        macos.mkdir(parents=True, exist_ok=True)
        (macos / "Fake Browser").write_text("#!/bin/sh\n")
        os.chmod(macos / "Fake Browser", 0o755)
        (self.app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(
            {"CFBundleIdentifier": self.BUNDLE, "CFBundleExecutable": "Fake Browser"}))
        self.xdir = self.root / "X"
        self.xdir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.xdir, 0o700)
        self.dd = str(self.root / "clone-profile")
        self.ident = contract.Identity("cl", "ai", "cl@example.test", str(self.app), self.dd, 9544)
        self.exe = str(macos / "Fake Browser")

    def clone(self, bundle=None, token="7GV3H7"):
        return str(self.xdir / f"{bundle or self.BUNDLE}.code_sign_clone" / f"code_sign_clone.{token}"
                   / "Fake Browser.app.bundle" / "Contents" / "MacOS" / "Fake Browser")

    def make(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()
        os.chmod(self.xdir / f"{os.path.relpath(path, self.xdir).split(os.sep)[0]}", 0o700)

    def fake_codesign(self, req="REQ1", verify_rc=0, team_clone="TEAM1", ident_clone=None, cdhash_run="HASH1",
                      cdhash_disk="HASH1", timeout=False, calls=None, running_exe=None):
        """Emulates codesign for the registered app, the running process and the clone executable on disk."""
        bundle_id = ident_clone or self.BUNDLE

        def run(args, timeout_=30.0):
            if calls is not None:
                calls.append(list(args))
            if timeout:
                raise proc.ProcUnknown("codesign timed out")
            if args[:2] == ["-d", "-r-"]:
                return 0, f"Executable=x\ndesignated => {req}"
            if args[0] == "--verify":
                return verify_rc, "" if verify_rc == 0 else "code object is not signed at all"
            if args[0] == "-dvvv":
                if args[-1] == str(self.app):
                    return 0, f"Identifier={self.BUNDLE}\nTeamIdentifier=TEAM1\nCDHash=APPHASH\n"
                if args[-1] == "4242":  # the running process
                    return 0, (f"Executable={running_exe or self.running_exe}\nIdentifier={bundle_id}\nTeamIdentifier={team_clone}\n"
                               f"CDHash={cdhash_run}\n")
                return 0, f"Identifier={bundle_id}\nTeamIdentifier={team_clone}\nCDHash={cdhash_disk}\n"
            raise AssertionError(args)
        return run

    def owner(self, path, argv0=None, uid=None, codesign=None, keep_cache=False):
        self.running_exe = path
        argv = [argv0 or self.exe, f"--user-data-dir={self.dd}", "--remote-debugging-port=9544"]
        if not keep_cache:
            proc._PROOF.clear()
            (contract.state_dir() / "clone-proof.json").unlink(missing_ok=True)
        patches = [mock.patch.object(proc, "_codesign", codesign or self.fake_codesign()),
                   mock.patch.object(proc, "_start_time", return_value="Tue Dec  8 22:43:55 2026"),
                   mock.patch.object(proc, "listeners", return_value=[(4242, "127.0.0.1")]),
                   mock.patch.object(proc, "pidpath", return_value=path),
                   mock.patch.object(proc, "argv_exact", return_value=argv),
                   mock.patch.object(proc, "user_x_dir", return_value=os.path.realpath(self.xdir))]
        if uid is not None:
            patches.append(mock.patch.object(os, "getuid", return_value=uid))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return proc.verify_owner(self.ident)

    def test_updated_clone_with_matching_argv_is_accepted_not_a_port_conflict(self):
        path = os.path.realpath(self.clone())
        self.make(path)
        own = self.owner(path)
        self.assertTrue(own.ok, own)
        self.assertEqual(own.image, "clone")
        self.assertNotEqual(own.code, "port_conflict")

    def test_signer_proof_rejects_unsigned_other_team_and_tool_failure(self):
        path = os.path.realpath(self.clone())
        self.make(path)
        own = self.owner(path, codesign=self.fake_codesign(verify_rc=1))  # an unsigned/empty file at a clone-shaped path
        self.assertEqual((own.ok, own.code), (False, "port_conflict"), own)
        own = self.owner(path, codesign=self.fake_codesign(team_clone="OTHERTEAM"))
        self.assertEqual((own.ok, own.code), (False, "port_conflict"), own)
        own = self.owner(path, codesign=self.fake_codesign(ident_clone="com.example.other"))
        self.assertEqual((own.ok, own.code), (False, "port_conflict"), own)
        own = self.owner(path, codesign=self.fake_codesign(cdhash_disk="OTHERHASH"))  # disk file is not the loaded code
        self.assertEqual((own.ok, own.code), (False, "port_conflict"), own)
        own = self.owner(path, codesign=self.fake_codesign(running_exe="/Applications/Other.app/Contents/MacOS/Other"))
        self.assertEqual((own.ok, own.code), (False, "port_conflict"), own)  # reported Executable is neither
        own = self.owner(path, codesign=self.fake_codesign(timeout=True))  # cannot prove: unknown, never ownership
        self.assertEqual((own.ok, own.code), (False, "unknown"), own)
        own = self.owner(path)  # matching identifiers and a passing verify: accepted
        self.assertTrue(own.ok, own)

    def test_a_warm_cache_never_outlives_the_current_requirement_or_the_loaded_code(self):
        path = os.path.realpath(self.clone())
        self.make(path)
        calls = []
        self.assertTrue(self.owner(path, codesign=self.fake_codesign(calls=calls)).ok)
        self.assertTrue(any(c[0] == "--verify" for c in calls))
        # same pid, start time, running hash and requirement: the proof is reused (no verification), memory cleared
        proc._PROOF.clear()
        calls2 = []
        self.assertTrue(self.owner(path, codesign=self.fake_codesign(calls=calls2), keep_cache=True).ok)
        self.assertFalse(any(c[0] == "--verify" for c in calls2), calls2)
        # the registered app's requirement changed: cache miss, full verification, and it now fails
        proc._PROOF.clear()
        calls3 = []
        own = self.owner(path, codesign=self.fake_codesign(req="REQ2", verify_rc=1, calls=calls3), keep_cache=True)
        self.assertEqual((own.ok, own.code), (False, "port_conflict"), own)
        self.assertTrue(any(c[0] == "--verify" for c in calls3))
        # a different loaded code (CDHash) under the same pid: cache miss as well
        proc._PROOF.clear()
        calls4 = []
        own = self.owner(path, codesign=self.fake_codesign(cdhash_run="HASH2", cdhash_disk="HASH2", calls=calls4), keep_cache=True)
        self.assertTrue(own.ok and any(c[0] == "--verify" for c in calls4), calls4)

    def test_malformed_cache_entries_are_a_miss_and_are_reverified(self):
        path = os.path.realpath(self.clone())
        self.make(path)
        self.assertTrue(self.owner(path).ok)  # primes the persisted cache with a proper record
        cache = contract.state_dir() / "clone-proof.json"
        known = json.loads(cache.read_text())
        (key, good), = known.items()
        self.assertEqual(good["result"], "ok")
        for bad in ("ok", True, ["ok"], {"result": "yes", **{k: v for k, v in good.items() if k != "result"}},
                    {**good, "cdhash": "OTHER"}, {**good, "pid": 1}, {k: v for k, v in good.items() if k != "req_sha256"},
                    {"result": "ok"}):
            cache.write_text(json.dumps({key: bad}))
            proc._PROOF.clear()
            calls = []
            own = self.owner(path, codesign=self.fake_codesign(calls=calls), keep_cache=True)
            self.assertTrue(own.ok, (bad, own))
            self.assertTrue(any(c[0] == "--verify" for c in calls), f"{bad!r} must be a miss")
        cache.write_text("{not json")  # unreadable cache: a miss too
        proc._PROOF.clear()
        calls = []
        self.assertTrue(self.owner(path, codesign=self.fake_codesign(calls=calls), keep_cache=True).ok)
        self.assertTrue(any(c[0] == "--verify" for c in calls))
        # a proper record is still a hit
        proc._PROOF.clear()
        calls = []
        self.assertTrue(self.owner(path, codesign=self.fake_codesign(calls=calls), keep_cache=True).ok)
        self.assertFalse(any(c[0] == "--verify" for c in calls), calls)

    def test_codesign_may_report_the_registered_executable_for_a_clone_process(self):
        path = os.path.realpath(self.clone())
        self.make(path)
        own = self.owner(path, codesign=self.fake_codesign(running_exe=self.exe))  # seen under load on real launches
        self.assertTrue(own.ok, own)
        self.assertEqual(own.image, "clone")

    def test_unreadable_registered_requirement_fails_closed_as_unknown(self):
        path = os.path.realpath(self.clone())
        self.make(path)
        base = self.fake_codesign()

        def run(args, timeout_=30.0):
            if args[:2] == ["-d", "-r-"]:
                return 1, "code object is not signed at all"  # the registered app's requirement cannot be read
            return base(args, timeout_)
        own = self.owner(path, codesign=run)  # must not raise
        self.assertEqual((own.ok, own.code), (False, "unknown"), own)
        self.assertIn("cannot read the registered requirement", own.reason)
        proof, why = proc.clone_signer_proof(self.ident, path, 4242)  # direct call: a 2-tuple on every path
        self.assertIn(proof, ("ok", "bad", "unknown"))

    def test_native_image_still_accepted(self):
        own = self.owner(self.exe)
        self.assertTrue(own.ok, own)
        self.assertEqual(own.image, "native")

    def test_clone_of_another_bundle_wrong_owner_or_argv_is_refused(self):
        path = os.path.realpath(self.clone())
        self.make(path)
        other = os.path.realpath(self.clone(bundle="com.example.other"))
        self.make(other)
        self.assertEqual(self.owner(other).code, "port_conflict")  # clone of a different bundle id
        self.assertEqual(self.owner(path, argv0="/Applications/Other.app/Contents/MacOS/Other").code, "port_conflict")
        self.assertEqual(self.owner(path, uid=os.getuid() + 1).code, "port_conflict")  # X owned by someone else
        os.chmod(self.xdir, 0o770)  # group-writable X directory
        try:
            self.assertEqual(self.owner(path).code, "port_conflict")
        finally:
            os.chmod(self.xdir, 0o700)
        outside = self.root / "elsewhere" / f"{self.BUNDLE}.code_sign_clone" / "code_sign_clone.AB" / "Fake Browser.app.bundle" / "Contents" / "MacOS" / "Fake Browser"
        outside.parent.mkdir(parents=True)
        outside.write_text("")
        self.assertEqual(self.owner(str(outside)).code, "port_conflict")  # not under the user's X dir

    def test_status_and_doctor_report_the_update(self):
        path = os.path.realpath(self.clone())
        self.make(path)
        from bxlib import cli
        own = proc.Ownership(True, "ok", 4242, argv=[self.exe, f"--user-data-dir={self.dd}"], image="clone")
        probe = ens.Probe(ens.READY, 4242, "ws://127.0.0.1:9544/devtools/browser/5522fc06-06f9-4f32-a9b7-01bc6432c362",
                          "5522fc06-06f9-4f32-a9b7-01bc6432c362")
        with mock.patch.object(proc, "verify_owner", return_value=own), mock.patch.object(proc, "pidpath", return_value=path), \
                mock.patch.object(proc, "user_x_dir", return_value=os.path.realpath(self.xdir)), \
                mock.patch.object(cli.ens, "probe", return_value=probe), mock.patch.object(cli, "_live_pages", return_value=set()):
            line, data = cli.status_line(self.ident)
            self.assertIn("exe=ok(updated-clone)", line)
            self.assertEqual(data["exe_image"], "clone")
            reg = registry.Registry(None, [self.ident])
            res, _ = cli.cmd_doctor(reg, None)
        self.assertIn("browser updated on disk; restart the identity to apply the update", res.message)
