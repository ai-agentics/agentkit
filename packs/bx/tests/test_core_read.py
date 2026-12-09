import asyncio
import json
import os
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from test_core_support import BxCase

from bxlib import cdp, contract, driver, ensure as ens, lease as ls, proc, read as rd
from test_core_lifecycle import RecordingCalls


class ReadTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("rd")
        cls.bx_ok("up", "rd")
    def read(self, path, *args):
        return self.bx("read", "rd", f"{self.base}{path}", *args)

    def test_row_ok_no_match_ambiguous(self):
        code, out = self.read("/rows", "--row", "Solo Book")
        self.assertEqual(code, 0, out)
        self.assertTrue(out.startswith("OK "))
        self.assertIn("Solo Book | Edition 1 | Published", out)
        code, out = self.read("/rows", "--row", "Dune.*Edition 2")
        self.assertEqual(code, 0, out)
        self.assertIn("Dune | Edition 2 | Draft", out)
        self.assertNotIn("Edition 1", out)
        code, out = self.read("/rows", "--row", "Nonexistent Title")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.NO_MATCH], "NO_MATCH"), out)
        code, out = self.read("/rows", "--row", "Dune")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)
        self.assertIn("1) Dune | Edition 1 | Live", out)
        self.assertIn("2) Dune | Edition 2 | Draft", out)
        # identical rows are one candidate, not an ambiguity
        code, out = self.read("/rows", "--row", "Alpha Tale")
        self.assertEqual(code, 0, out)
        # hidden rows are not visible text
        code, out = self.read("/rows", "--row", "Hidden Book")
        self.assertEqual(code, contract.EXIT[contract.NO_MATCH], out)

    def test_value_after_label_in_a_row(self):
        code, out = self.read("/editions", "--row", "Count, Treat", "--value-after", "^Paperback$")
        self.assertEqual((code, out), (0, "OK In review"))
        code, out = self.read("/editions", "--row", "Count, Treat", "--value-after", "^Kindle$")
        self.assertEqual(out, "OK Live")
        code, out = self.read("/editions", "--row", "Count, Treat", "--value-after", "^Audiobook$")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.NO_MATCH], "NO_MATCH"), out)
        # one row, same label with two different values
        code, out = self.read("/editions", "--row", "Other Book", "--value-after", "^Paperback$")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)
        self.assertIn("1) Live", out)
        self.assertIn("2) Draft", out)
        # whole page scope: Paperback has several values
        code, out = self.read("/editions", "--value-after", "^Hardcover$")
        self.assertEqual(out, "OK Draft")
        # an ambiguous row selector still wins
        code, out = self.read("/editions", "--row", "Paperback", "--value-after", "^Paperback$")
        self.assertEqual(code, contract.EXIT[contract.AMBIGUOUS], out)
        self.assertIn("rows match", out)

    def test_value_after_inline_and_split_labels(self):
        label = r"^Paperback\b"
        for book, want in (("Inline Book", "In review"), ("Colon Book", "In review"), ("Pipe Book", "Live"),
                           ("Split Book", "Draft")):
            code, out = self.read("/inline", "--row", book, "--value-after", label)
            self.assertEqual((code, out), (0, f"OK {want}"), book)
        code, out = self.read("/inline", "--row", "Mixed Book", "--value-after", label)
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)
        self.assertIn("1) Live", out)
        self.assertIn("2) Draft", out)
        # label at the end of a line, value on the next line (editions fixture)
        code, out = self.read("/editions", "--row", "Count, Treat", "--value-after", r"^Paperback\b")
        self.assertEqual(out, "OK In review")

    def test_text_walker_follows_rendered_layout(self):
        cases = {
            "br_between_inline_spans": (
                "data:text/html,<table><tr><td>Count, Treat, Recount <span>Kindle eBook</span> <span>Live</span>"
                "<br>Paperback <span>In review</span></td></tr></table>"),
            "br_in_list_item": "data:text/html,<li>Count, Treat, Recount<br>Paperback: In review</li>",
            "table_cells": ("data:text/html,<table><tr><td>Count, Treat, Recount</td>"
                            "<td>Kindle eBook <i>Live</i></td><td>Paperback <b>In review</b></td></tr></table>"),
        }
        for name, url in cases.items():
            for _ in range(2):
                code, out = self.bx("read", "rd", url, "--row", "Count, Treat", "--value-after", r"^Paperback\b")
                self.assertEqual((code, out), (0, "OK In review"), name)
        code, out = self.bx("read", "rd", cases["br_between_inline_spans"], "--row", "Count, Treat")
        self.assertIn("Live | Paperback In review", out)  # no gluing of 'Live' and 'Paperback'
        code, out = self.bx("read", "rd", cases["br_between_inline_spans"], "--row", "Count, Treat",
                            "--value-after", "Kindle")
        self.assertEqual(out, "OK eBook Live")  # remainder of the same line

    def test_account_is_checked_before_any_value(self):
        code, out = self.read("/editions", "--account", "ACCT-ALPHA", "--row", "Count, Treat",
                              "--value-after", "^Paperback$")
        self.assertEqual((code, out), (0, "OK In review"))
        code, out = self.read("/editions", "--account", "ACCT-BETA", "--row", "Count, Treat",
                              "--value-after", "^Paperback$")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.WRONG_ACCOUNT], "WRONG_ACCOUNT"), out)
        self.assertNotIn("In review", out)
        code, data = self.bxj("read", "rd", f"{self.base}/shadow", "--account", "SHADOW-TOKEN")  # in shadow DOM: not provable
        self.assertEqual((data["status"], data["data"]["reason"]), ("NOT_READY", "account_in_shadow_dom"), data)

    def test_auth_required_on_sign_in_url(self):
        code, out = self.read("/signin?next=/rows", "--row", "x")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AUTH_REQUIRED], "AUTH_REQUIRED"), out)
        code, out = self.read("/ap/signin")
        self.assertEqual(code, contract.EXIT[contract.AUTH_REQUIRED], out)

    def test_expect_waits_for_delayed_content(self):
        t0 = time.monotonic()
        code, out = self.read("/delayed", "--expect", "READY-TOKEN", "--grep", "READY-TOKEN")
        self.assertEqual(code, 0, out)
        self.assertIn("READY-TOKEN shown", out)
        self.assertGreater(time.monotonic() - t0, 1.0)
        code, out = self.read("/delayed", "--expect", "NEVER-APPEARS", "--wait-ms", "600")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.NOT_READY], "NOT_READY"), out)

    def test_text_grep_within_and_shadow(self):
        code, data = self.bxj("read", "rd", f"{self.base}/shadow", "--grep", "SHADOW-TOKEN")
        self.assertEqual((data["status"], data["data"]["reason"]), ("AMBIGUOUS", "shadow_dom"), data)
        code, out = self.read("/rows", "--within", "#nope")
        self.assertEqual(code, contract.EXIT[contract.NO_MATCH], out)
        code, out = self.read("/rows", "--max-bytes", "40")
        self.assertIn("…[+", out)
        code, out = self.read("/rows", "--grep", "zzzz")
        self.assertEqual(code, contract.EXIT[contract.NO_MATCH], out)

    def test_repeated_reads_on_one_lease_do_not_collide(self):
        # regression: top-level const in the page script broke the second evaluate in the same document
        data_url = "data:text/html,<table><tr><td>Example Book</td><td>Paperback</td><td>In review</td></tr></table>"
        for _ in range(2):
            code, out = self.bx("read", "rd", data_url, "--row", "Example Book")
            self.assertEqual(code, 0, out)
            self.assertIn("Example Book | Paperback | In review", out)
            self.assertNotIn("<table>", out)
        code, out = self.bx("read", "rd", "--row", "Example Book")  # no navigation, same document again
        self.assertEqual(code, 0, out)

    def test_read_never_enables_domains(self):
        # the lease tab must stay free of enabled Runtime/Network/Page agents after a read
        code, data = self.bxj("read", "rd", f"{self.base}/ok")
        self.assertEqual(code, 0, data)
        self.assertIn("WELCOME", data["message"])

    def recorder(self, name="recorder.sh"):
        rec = self.root / name
        log = self.root / (name + ".log")
        rec.write_text(f'#!/bin/bash\nprintf "%s|%s\\n" "$1" "$2" >> "{log}"\n')
        rec.chmod(rec.stat().st_mode | stat.S_IXUSR)
        return rec, log

    def navigate_lease_later(self, lease_name, path, delay=2.5):
        def human():
            time.sleep(delay)
            info = cdp.version_info(self.ident["port"])
            target = next(l.target_id for l, _ in ls.all_leases("rd") if l.name == lease_name)

            async def go():
                async with cdp.Browser(info["webSocketDebuggerUrl"]) as b:
                    sid = await b.attach(target)
                    await b.call("Page.navigate", {"url": f"{self.base}{path}"}, sid)
            asyncio.run(go())
        th = threading.Thread(target=human)
        th.start()
        return th

    def test_handoff_notifies_once_sanitized_and_needs_positive_evidence(self):
        rec, log = self.recorder()
        code, lease = self.bxj("open", "rd", f"{self.base}/signin?token=SECRET#frag", "--lease", "hand")
        self.assertEqual(lease["status"], contract.AUTH_REQUIRED, lease)
        th = self.navigate_lease_later("hand", "/ok")
        code, out = self.bx("handoff", "rd", "--lease", "hand", "--reason", "Example login", "--success", "WELCOME",
                            "--wait", "30", env={"BX_NOTIFY_CMD": str(rec)})
        th.join()
        self.assertEqual(code, 0, out)
        self.assertIn("signed in", out)
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("bx: sign-in needed|rd (rd@example.test) at http://127.0.0.1:"), lines)
        self.assertIn("Example login", lines[0])
        for leak in ("token", "SECRET", "frag", "?"):
            self.assertNotIn(leak, lines[0].split("|", 1)[1].replace("Example login", ""))
        code, out = self.bx("handoff", "rd", "--lease", "hand", "--success", "WELCOME", "--wait", "5",
                            env={"BX_NOTIFY_CMD": str(rec)})
        self.assertIn("already signed in", out)
        self.assertEqual(len(log.read_text().splitlines()), 1)
        # bare handoff on an already-loaded non-sign-in page: no evidence, NOT_READY, nothing notified
        code, out = self.bx("handoff", "rd", "--lease", "hand", env={"BX_NOTIFY_CMD": str(rec)})
        self.assertEqual(code, contract.EXIT[contract.NOT_READY], out)
        self.assertEqual(len(log.read_text().splitlines()), 1)

    def test_handoff_does_not_accept_a_wrong_account_or_blank_page(self):
        self.bx("open", "rd", f"{self.base}/editions", "--lease", "acc")  # a non-login page for another account
        code, out = self.bx("handoff", "rd", "--lease", "acc", "--account", "ACCT-BETA", "--wait", "2.5",
                            env={"BX_NOTIFY_CMD": "true"})
        self.assertEqual(code, contract.EXIT[contract.NOT_READY], out)
        self.bx("open", "rd", "about:blank", "--lease", "blank")
        code, out = self.bx("handoff", "rd", "--lease", "blank", "--success", "WELCOME", "--wait", "2.5",
                            env={"BX_NOTIFY_CMD": "true"})
        self.assertEqual(code, contract.EXIT[contract.NOT_READY], out)
        code, out = self.bx("handoff", "rd", "--lease", "acc", "--account", "ACCT-ALPHA", "--wait", "2.5",
                            env={"BX_NOTIFY_CMD": "true"})
        self.assertIn("already signed in", out)

    def test_handoff_failed_notifier_is_an_immediate_error(self):
        self.bx("open", "rd", f"{self.base}/signin", "--lease", "nf")
        t0 = time.monotonic()
        code, out = self.bx("handoff", "rd", "--lease", "nf", "--success", "WELCOME", "--wait", "30",
                            env={"BX_NOTIFY_CMD": "false"})
        self.assertEqual(code, contract.EXIT[contract.ERROR], out)
        self.assertIn("notification failed", out)
        self.assertLess(time.monotonic() - t0, 15)

    def test_handoff_times_out_as_not_ready(self):
        self.bx("open", "rd", f"{self.base}/signin", "--lease", "slow")
        code, out = self.bx("handoff", "rd", "--lease", "slow", "--success", "WELCOME", "--wait", "2",
                            env={"BX_NOTIFY_CMD": "true"})
        self.assertEqual(code, contract.EXIT[contract.NOT_READY], out)

    def test_ab_binds_to_the_lease_tab_and_leaves_other_tabs_alone(self):
        if driver.find_agent_browser() is None:
            self.skipTest("agent-browser 0.45.0 unavailable (no binary on PATH, no bunx)")
        info = cdp.version_info(self.ident["port"])

        async def sentinel() -> str:
            async with cdp.Browser(info["webSocketDebuggerUrl"]) as b:
                return (await b.call("Target.createTarget", {"url": f"{self.base}/rows", "background": True}))["targetId"]
        sentinel_id = asyncio.run(sentinel())  # a human tab, not leased
        time.sleep(1)
        code, data = self.bxj("open", "rd", f"{self.base}/ok", "--lease", "abl")
        self.assertEqual(code, 0, data)
        before = {t["id"]: t["url"] for t in cdp.page_targets(self.ident["port"])}
        code, out = self.bx("ab", "rd", "--lease", "abl", "--", "get", "url")
        self.assertEqual(code, 0, out)
        self.assertIn("/ok", out)
        now = {t["id"]: t["url"] for t in cdp.page_targets(self.ident["port"])}
        self.assertTrue(all(now.get(k) == v for k, v in before.items()), "no existing tab changed or closed")
        code, out = self.bx("ab", "rd", "--lease", "abl", "--", "get", "title")
        self.assertIn("Home", out)
        # tab, session and connection control belong to bx
        for forbidden in (("tab", sentinel_id), ("tab", "new"), ("session", "list"), ("close",), ("connect", "9222"),
                          ("--session", "x", "get", "url"), ("--cdp", "9222", "get", "url"), ("--auto-connect", "get", "url"),
                          ("--no-pin-tab", "get", "url"), ("-p", "x", "get", "url"), ("batch", "tab list"),
                          ("flow", "session x"), ("window", "new")):
            code, out = self.bx("ab", "rd", "--lease", "abl", "--", *forbidden)
            self.assertEqual(code, contract.EXIT[contract.USAGE], (forbidden, out))
        after = {t["id"]: t["url"] for t in cdp.page_targets(self.ident["port"])}
        self.assertTrue(all(after.get(k) == v for k, v in before.items()), "rejected commands touch no tab")
        self.assertEqual(after[sentinel_id], f"{self.base}/rows")
        self.bx("release", "rd", "--lease", "abl", "--close")


class ReadSafetyTests(BxCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ident = cls.add_identity("rs")
        cls.bx_ok("up", "rs")
    def read(self, path, *args, env=None):
        return self.bx("read", "rs", f"{self.base}{path}", *args, env=env)

    def test_wrapper_never_lends_a_neighbours_value(self):
        code, out = self.read("/wrapper", "--row", "Wanted", "--value-after", r"^Paperback$")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.NO_MATCH], "NO_MATCH"), out)
        code, out = self.read("/wrapper", "--row", "Other", "--value-after", r"^Paperback$")
        self.assertEqual(out, "OK Draft")
        code, out = self.read("/wrapper", "--row", "Wanted", "--value-after", r"^Kindle$")
        self.assertEqual(out, "OK Live")

    def test_hidden_ancestors_are_pruned(self):
        code, out = self.read("/hidden", "--row", "Hidden Book")
        self.assertEqual(code, contract.EXIT[contract.NO_MATCH], out)
        code, out = self.read("/hidden", "--row", "Visible Book", "--value-after", r"^Paperback$")
        self.assertEqual(out, "OK Draft")

    def test_whole_scope_is_scanned_without_a_cutoff(self):
        code, out = self.read("/many?n=5200&match=1,5100", "--row", "NEEDLE")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)
        self.assertIn("2 distinct rows", out)
        code, out = self.read("/many?n=5200&match=5150", "--row", "NEEDLE")
        self.assertEqual(code, 0, out)
        self.assertIn("Item 5150 NEEDLE", out)

    def test_exhausted_budget_is_not_ready_never_a_partial_answer(self):
        code, out = self.read("/many?n=300&match=1", "--row", "NEEDLE", env={"BX_READ_BUDGET": "500"})
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.NOT_READY], "NOT_READY"), out)
        self.assertIn("budget", out)

    def test_within_includes_the_scope_element_and_fails_closed_on_shadow_dom(self):
        code, out = self.read("/within", "--within", "#row-a", "--row", "Solo W", "--value-after", r"^Paperback$")
        self.assertEqual(out, "OK Draft")  # the scoped tr is itself the record
        code, data = self.bxj("read", "rs", f"{self.base}/within", "--within", "#inner", "--row", "Deep Book",
                              "--value-after", r"^Paperback$")  # an id inside an open shadow root
        self.assertEqual((data["status"], data["data"]["reason"]), ("AMBIGUOUS", "shadow_dom"), data)
        self.assertIn("bx ab <id> -- snapshot -i", data["hint"])
        code, out = self.read("/within", "--within", "tr", "--grep", "Solo")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.AMBIGUOUS], "AMBIGUOUS"), out)  # not arbitrary

    def test_invalid_input_is_a_prompt_usage_error(self):
        t0 = time.monotonic()
        code, out = self.read("/ok", "--row", "(")
        self.assertEqual((code, out.split()[0]), (contract.EXIT[contract.USAGE], "USAGE"), out)
        code, out = self.read("/ok", "--within", "[[")
        self.assertEqual(code, contract.EXIT[contract.USAGE], out)
        self.assertLess(time.monotonic() - t0, 20)
        for bad in ("0", "-5", "10"):
            code, out = self.read("/ok", "--max-bytes", bad)
            self.assertEqual(code, contract.EXIT[contract.USAGE], (bad, out))

    def test_grep_with_row_or_value_is_rejected_before_a_browser_is_touched(self):
        self.add_identity("cold")
        port = [i["port"] for i in self.identities if i["slug"] == "cold"][0]
        for extra in (("--row", "a"), ("--value-after", "b")):
            code, out = self.bx("read", "cold", f"{self.base}/ok", "--grep", "x", *extra)
            self.assertEqual(code, contract.EXIT[contract.USAGE], out)
        self.assertFalse(proc.listeners(port), "nothing may be launched for a rejected command")

    def test_max_bytes_bounds_every_status_and_both_formats(self):
        code, out = self.read("/titles?n=1000", "--row", "Book", "--max-bytes", "200")
        self.assertEqual(out.split()[0], "AMBIGUOUS")
        self.assertLess(len(out.encode()), 600)
        code, data = self.bxj("read", "rs", f"{self.base}/titles?n=1000", "--row", "Book", "--max-bytes", "200")
        self.assertEqual(data["data"]["count"], 1000)
        self.assertTrue(data["data"]["truncated"])
        self.assertLessEqual(sum(len(r.encode()) + 1 for r in data["data"]["rows"]), 200)
        self.assertLess(len(json.dumps(data).encode()), 900)
        code, data = self.bxj("read", "rs", f"{self.base}/long", "--row", "LONGROW", "--max-bytes", "2000")
        self.assertEqual(code, 0, data)
        self.assertGreater(len(data["data"]["rows"][0]), 300)  # a unique row is not clipped to 300 with room left
        code, data = self.bxj("read", "rs", f"{self.base}/long", "--row", "LONGROW", "--max-bytes", "40")
        self.assertTrue(data["data"]["truncated"])
        self.assertLessEqual(len(data["data"]["rows"][0].encode()), 40)

    def test_guards_and_value_come_from_one_sample(self):
        calls = []

        class FakeBrowser:
            async def attach(self, t):
                return "s"

            async def detach(self, s):
                pass

            async def call(self, *a, **k):
                return {}

            async def evaluate(self, sid, expr, timeout=None, render_timeout_ms=None):
                calls.append(expr)
                if len(calls) == 1:  # first sample: account not shown yet, no value may be extracted
                    return {"kind": "state", "href": "https://a.test/books", "title": "t", "ready": "complete",
                            "login": False, "scope": "ok", "expect": True, "account": False}
                return {"kind": "values", "href": "https://a.test/books", "title": "t", "ready": "complete",
                        "login": False, "scope": "ok", "expect": True, "account": True, "nvalues": 1, "values": ["Live"], "value_bytes": [4]}
        ident = contract.Identity("s", "ai", "s@example.test", "/x.app", "/tmp/p", 9500)
        o = rd.ReadOpts(url=None, row="x", value_after="^Paperback$", account="me", wait_ms=5000)
        res = asyncio.run(rd.read_work(FakeBrowser(), "T", ident, o))
        self.assertEqual((res.status, res.message), ("OK", "Live"))
        self.assertEqual(len(calls), 2)
        self.assertTrue(all('"account":"me"' in c.replace(" ", "") and '"value_after"' in c for c in calls),
                        "every sample carries the guards AND the extraction request")
        # a final sample on a sign-in URL is never an OK, whatever the earlier samples said
        calls.clear()

        class SigninBrowser(FakeBrowser):
            async def evaluate(self, sid, expr, timeout=None, render_timeout_ms=None):
                return {"kind": "state", "href": "https://a.test/ap/signin", "title": "t", "ready": "complete",
                        "login": False}
        res = asyncio.run(rd.read_work(SigninBrowser(), "T", ident, rd.ReadOpts(row="x")))
        self.assertEqual(res.status, contract.AUTH_REQUIRED)

    def test_reads_enable_no_domains(self):
        with RecordingCalls() as rec:
            code, out = self.main_inproc("read", "rs", f"{self.base}/rows", "--row", "Solo Book")
        self.assertEqual(code, 0, out)
        for m in ("Runtime.enable", "Network.enable", "Page.enable", "DOM.enable", "Target.activateTarget"):
            self.assertNotIn(m, rec.methods())
        evals = [p for m, p in rec.calls if m == "Runtime.evaluate"]
        self.assertTrue(evals and all(p.get("returnByValue") and p.get("timeout") for p in evals), "renderer timeout set")

    def test_focus_checks_both_activations(self):
        self.assertIn("? 'ok' : 'refused'", driver.FOCUS_JS)

        class B:
            async def call(self, method, params=None, **k):
                raise cdp.CdpError("No target with given id found (-32602)")
        done = subprocess.CompletedProcess([], 0, stdout="ok\n", stderr="")
        with mock.patch.object(driver.subprocess, "run", return_value=done):
            res = asyncio.run(driver.focus_instance(B(), 4242, "T" * 32))
        self.assertEqual(res.status, contract.LEASE_GONE)
        refused = subprocess.CompletedProcess([], 0, stdout="refused\n", stderr="")
        with mock.patch.object(driver.subprocess, "run", return_value=refused):
            res = asyncio.run(driver.focus_instance(B(), 4242, None))
        self.assertEqual(res.status, contract.ERROR)

    def test_check_args_is_an_allowlist(self):
        for bad in (["tab", "list"], ["tab", "new"], ["session"], ["close"], ["connect", "9222"], ["--session=x", "get", "url"],
                    ["--cdp", "1", "snapshot"], ["-p", "x", "get", "url"], ["batch", "click @e1", "tab new"],
                    ["batch"], ["batch", "--stdin"], ["batch", "batch click @e1"], ["window", "new"], ["unknowncmd"],
                    ["click", "@e1", "--new-tab"], ["diff", "url", "a", "b"], ["network", "route", "x"],
                    ["cookies", "set", "a=b"], ["cookies", "get"], ["cookies"], ["storage", "local", "clear"], ["download", "@e1", "/tmp/x"], []):
            self.assertIsNotNone(driver.check_args(bad), bad)
        for ok in (["snapshot", "-i"], ["click", "@e3"], ["fill", "@e1", "tab"], ["get", "url"], ["screenshot", "--full"],
                   ["batch", "click @e1", "get url"], ["eval", "-1"], ["network", "requests"],
                   ["diff", "snapshot"], ["storage", "local", "get", "k"]):
            self.assertIsNone(driver.check_args(ok), ok)


class ShortUrlTests(unittest.TestCase):
    def test_text_output_drops_query_and_clips(self):
        from bxlib.read import short_url
        self.assertEqual(short_url("https://a.test/p/q?token=secret#x"), "https://a.test/p/q")
        self.assertEqual(short_url("data:text/html,<table>" + "x" * 500), "data:…")
        self.assertEqual(short_url("blob:https://a.test/uuid#fragment-marker"), "blob:…")
        self.assertEqual(short_url("https://user:secret-pass" + "@a.test:8443/p?q=1#f"), "https://a.test:8443/p")
        self.assertEqual(short_url("about:blank"), "about:blank")
        self.assertLessEqual(len(short_url("https://a.test/" + "p" * 300)), 80)


class FocusScriptTests(unittest.TestCase):
    def test_focus_uses_pid_activation_not_app_name(self):
        js = driver.FOCUS_JS % 4242
        self.assertIn("runningApplicationWithProcessIdentifier(4242)", js)
        self.assertIn("ObjC.import('AppKit')", js)
        self.assertNotIn("application(", js)


if __name__ == "__main__":
    unittest.main()
