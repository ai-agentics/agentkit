"""bx v2 compact rendering: lossless snapshot round trip, TOON encoder, batch, cap, observe table."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "skills" / "bx" / "scripts"))
from bxlib import compact  # noqa: E402

FIX = HERE / "fixtures"


class RoundTrip(unittest.TestCase):
    def test_every_snapshot_fixture_is_lossless(self):
        snaps = sorted(FIX.glob("compact_*.snap"))
        self.assertGreaterEqual(len(snaps), 8)
        for f in snaps:
            raw = f.read_text()
            nodes = compact.parse_raw(raw)
            self.assertIsNotNone(nodes, f.name)
            text = compact.render_snapshot(raw)
            self.assertEqual(compact.parse_compact(text), nodes, f.name)
            self.assertLess(len(text), len(raw), f.name)

    def test_rules(self):
        r = compact.render_snapshot
        self.assertEqual(r('- link "Home" [ref=e6]'), "@e6 link Home")
        self.assertEqual(r('- heading "Results" [level=1, ref=e3]'), "@e3 heading Results [level=1]")
        self.assertEqual(r('- combobox [expanded=false, ref=e9]: Standard'), "@e9 combobox [expanded=false] = Standard")
        self.assertEqual(r('- button " pad " [ref=e5]'), '@e5 button " pad "')
        self.assertEqual(r('- button "a=b" [ref=e5]'), '@e5 button "a=b"')
        self.assertEqual(r('- textbox "" [ref=e5]'), '@e5 textbox ""')
        self.assertEqual(r('- StaticText "hi"'), "StaticText hi")
        self.assertEqual(r('- generic "x" [ref=e2] clickable [cursor:pointer, onclick]'),
                         "@e2 generic x [clickable, cursor:pointer, onclick]")
        self.assertEqual(r('- button "View" [ref=e361] hint="in:Widget 1 $3.00"'), "@e361 button View ~in:Widget 1 $3.00")
        self.assertEqual(r('- combobox [expanded=false, ref=e9] hint="name:s": Standard'),
                         "@e9 combobox [expanded=false] = Standard ~name:s")
        self.assertEqual(r("- list\n  - listitem [level=1]"), "list\n  listitem [level=1]")

    def test_nesting_is_kept(self):
        text = compact.render_snapshot((FIX / "compact_tricky.snap").read_text())
        self.assertIn("\n  @e3 option [selected]" if False else "\n  @e3 option Alpha [selected]", text)
        self.assertIn("\n    @e5 option ", text)

    def test_hints_round_trip(self):
        for hint in ("name:s", "in:Blue mug $12", ' padded ', '"quoted"', "a=b [c]", ""):
            n = (1, "e13", "button", "Add to cart", ["a=1"], None, hint)
            self.assertEqual(compact.parse_compact(compact.render_node(n)), [n], hint)
        n = (0, "e9", "combobox", None, [], "Standard", "name:s")
        self.assertEqual(compact.render_node(n), "@e9 combobox = Standard ~name:s")
        self.assertEqual(compact.parse_compact(compact.render_node(n)), [n])
        for val in ("~", "a ~ b", '"q"', "", " x"):
            n = (0, "e1", "textbox", "n", [], val, "h")
            self.assertEqual(compact.parse_compact(compact.render_node(n)), [n], val)

    def test_unknown_grammar_falls_back(self):
        self.assertIsNone(compact.render_snapshot("(no elements)\n"))
        self.assertIsNone(compact.render_snapshot('- link "x" [ref=e1] surprise'))
        self.assertIsNone(compact.render_snapshot('- button "a\\qb" [ref=e1]'))  # unknown escape
        self.assertIsNone(compact.render_snapshot('\n- button "x" [ref=e1]'))  # blank line with nothing to continue

    def test_real_unicode_fixture_matches_the_authored_dom(self):
        """Hints are Rust Debug strings (\\u{200d}); values may span lines. Expected values come from the HTML."""
        html = (FIX / "compact_unicode.html").read_text()
        nodes = compact.parse_raw((FIX / "compact_unicode.snap").read_text())
        self.assertIsNotNone(nodes)
        by = {n[1]: n for n in nodes}
        self.assertIn("Owner 👩\u200d💻", html)
        self.assertEqual(by["e5"][6], "in:Owner 👩\u200d💻")
        self.assertEqual(by["e6"][6], "in:Owner 👨\u200d🍳")
        self.assertEqual(by["e7"][6], 'in:Quote "q" and \\ back')
        self.assertEqual(by["e1"][5], "A\n\n")  # the textarea holds "A", newline, newline
        self.assertEqual(by["e2"][3], "After")
        self.assertEqual(by["e3"][3], "ctl\x01x")
        self.assertEqual(by["e3"][4], ["focusable", "tabindex"])
        text = compact.render_snapshot((FIX / "compact_unicode.snap").read_text())
        self.assertIn("@e1 textbox Notes = " + json.dumps("A\n\n"), text)
        self.assertIn("~in:Owner 👩\u200d💻", text)
        self.assertEqual(compact.parse_compact(text), nodes)

    def test_surrogate_and_rust_escapes(self):
        self.assertEqual(compact.unescape('"a\\u{1f600}b"'), "a😀b")
        self.assertEqual(compact.unescape('"\\ud83d\\ude00"'), "😀")
        self.assertEqual(compact.unescape('"\\u0001\\n\\t\\\\\\""'), '\x01\n\t\\"')


REF = FIX / "compact_toonref"


def decode_all(texts: list[str]) -> list[dict]:
    """Decode with the reference implementation @toon-format/toon (version pinned in compact_toonref/package.json).
    It is installed outside the repo (a temp cache dir) so the pack keeps no third-party files."""
    if shutil.which("bun") is None:
        raise unittest.SkipTest("bun is needed for the reference TOON decoder")
    work = Path(tempfile.gettempdir()) / "bx-toonref-cache"
    if not (work / "node_modules" / "@toon-format").is_dir():
        work.mkdir(exist_ok=True)
        for f in REF.iterdir():
            if f.is_file():
                shutil.copy(f, work / f.name)
        r = subprocess.run(["bun", "install", "--frozen-lockfile"], cwd=work, capture_output=True, text=True)
        if r.returncode != 0:
            raise unittest.SkipTest(f"reference decoder not installable: {r.stderr[-200:]}")
    r = subprocess.run(["bun", "decode.mjs"], cwd=work, input=json.dumps(texts), capture_output=True, text=True, timeout=120)
    return json.loads(r.stdout)


def norm(v):
    if isinstance(v, float):
        return 0 if v == 0 else v
    if isinstance(v, list):
        return [norm(x) for x in v]
    if isinstance(v, dict):
        return {k: norm(x) for k, x in v.items()}
    return v


class Toon(unittest.TestCase):
    def roundtrip(self, values):
        texts = [compact.toon(v) for v in values]
        for v, t, d in zip(values, texts, decode_all(texts)):
            self.assertEqual(d.get("ok", d), norm(v), (v, t, d))

    def test_spec_examples_text_and_reference(self):
        t = compact.toon
        v1 = {"user": {"id": 123, "name": "Ada", "tags": ["reading", "gaming"], "active": True, "preferences": []}}
        self.assertEqual(t(v1), "user:\n  id: 123\n  name: Ada\n  tags[2]: reading,gaming\n  active: true\n  preferences[0]:")
        v2 = {"items": [{"sku": "A1", "qty": 2, "price": 9.99}, {"sku": "B2", "qty": 1, "price": 14.5}]}
        self.assertEqual(t(v2), "items[2]{sku,qty,price}:\n  A1,2,9.99\n  B2,1,14.5")
        v3 = {"items": [1, {"a": 1}, "text"]}
        self.assertEqual(t(v3), "items[3]:\n  - 1\n  - a: 1\n  - text")
        v4 = {"items": [{"id": 1, "tags": ["a", "b"]}]}
        self.assertEqual(t(v4), "items[1]:\n  - id: 1\n    tags[2]: a,b")
        self.assertEqual(t([{"id": 1}, {"id": 2}]), "[2]{id}:\n  1\n  2")
        self.roundtrip([v1, v2, v3, v4, [{"id": 1}, {"id": 2}], {"pairs": [[1, 2], [3, 4]]}])

    def test_numbers_are_exact(self):
        t = compact.toon
        self.assertEqual(t([{"rate": 1e-7}, {"rate": 1.23456789e-5}]), "[2]{rate}:\n  0.0000001\n  0.0000123456789")
        self.assertEqual(t({"a": 1.0, "b": -0.0, "c": float("nan"), "d": 1e21, "e": 123456789.123}),
                         "a: 1\nb: 0\nc: null\nd: 1000000000000000000000\ne: 123456789.123")
        self.roundtrip([[{"rate": 1e-7}, {"rate": 1.23456789e-5}], {"x": 0.1}, {"x": 2.5e-10}, {"x": 1e21}, [1.5, 2.25]])

    def test_nested_arrays_decode(self):
        self.roundtrip([[[{"k": 1}, {"k": 2}], [{"k": 3}]], [[1, 2], [3]], [[1, 2], [{"k": 1}]],
                        {"a": [{"x": [{"k": 1}, {"k": 2}], "y": 1}]}, [{"a": {"b": [{"k": 1}]}}],
                        [[[1], [2, 3]], []], {"a": [[{"k": "x,y"}]]}, [{}, {"a": 1}], [{"a": [[1]]}]])

    def test_root_strings_and_empties(self):
        t = compact.toon
        for raw in ("null", "true", "12", "", " x", "a: b", "- x", "[1]", "plain", "a,b", "a\nb"):
            text = t(raw)
            self.assertEqual(decode_all([text])[0]["ok"], raw, (raw, text))
        self.assertEqual(t(""), '""')
        self.assertEqual(t("title text", typed_string=True), "title text")  # `get title`: known text
        self.assertEqual(t(None), "null")
        self.assertEqual(t({}), "")  # the empty document; run_ab prints a status instead
        self.assertEqual(decode_all([""])[0]["ok"], {})
        self.roundtrip([{"a": {}}, {"a": [], "b": ""}, {"k": ["", "x"]}, [""], {"": 1}])

    def test_keys_use_full_match(self):
        self.roundtrip([{"a\n": 1}, {"a b": 1, "ok_k.1": 2, "x:y": 3, "": 4, "1a": 5, "a\tb": 6}, [{"a,b": "x,y"}]])
        self.assertEqual(compact.toon({"a\n": 1}), '"a\\n": 1')

    def test_quoting_table(self):
        cases = {"a,b": '"a,b"', "a:b": '"a:b"', 'say "hi"': '"say \\"hi\\""', " lead": '" lead"', "trail ": '"trail "',
                 "": '""', "true": '"true"', "null": '"null"', "42": '"42"', "-5": '"-5"', "05": '"05"', "1e3": '"1e3"',
                 "-": '"-"', "- x": '"- x"', "a\nb": '"a\\nb"', "back\\slash": '"back\\\\slash"', "[x]": '"[x]"',
                 "{x}": '"{x}"', "plain text": "plain text", "héllo ☃": "héllo ☃", "a-b": "a-b", "1.2.3": "1.2.3"}
        for raw, want in cases.items():
            self.assertEqual(compact.toon({"k": raw}), f"k: {want}", repr(raw))
            self.assertEqual(compact.toon([raw, "z"]), f"[2]: {want},z", repr(raw))
        self.roundtrip([{"k": s} for s in cases] + [[s, "z"] for s in cases])

    def test_random_structures_round_trip(self):
        import random
        rnd = random.Random(11)
        strs = ["a", "", "null", "true", "12", "-3", "1e-7", "a,b", "a: b", " x ", "-", "- x", "é☃", "a\nb", 'q"q',
                "[x]", "{y}", "back\\slash", "tab\t", "0123", "ctl\x01x"]
        keys = ["a", "b", "a b", "", "x:y", "k.1", "_z", "1a", "a\n"]

        def val(d):
            r = rnd.random()
            if d > 3 or r < .5:
                return rnd.choice([None, True, False, 0, 1, -2, 1.5, 1e-7, 1.23456789e-5, 123456789.123, 1e21, rnd.choice(strs)])
            if r < .75:
                return [val(d + 1) for _ in range(rnd.randrange(0, 4))]
            return {rnd.choice(keys): val(d + 1) for _ in range(rnd.randrange(0, 4))}

        def rows():
            ks = rnd.sample(keys, rnd.randrange(1, 3))
            return [{k: rnd.choice([1, "x", None, "a,b"]) for k in ks} for _ in range(rnd.randrange(1, 4))]

        vals = []
        for i in range(400):
            v = val(0) if i % 3 else rnd.choice([rows(), [rows(), rows()], {"k": rows()}, [{"a": rows(), "b": 1}],
                                                  [{"a": {"b": rows()}}], [[1, 2], [rows()]]])
            if not isinstance(v, str):
                vals.append(v)
        self.roundtrip(vals)


class Batch(unittest.TestCase):
    def steps(self, *items):
        return [{"command": c, "success": ok, "result": res, "error": err} for c, ok, res, err in items]

    def test_acks_are_suppressed_only_when_known(self):
        cmds = [["fill", "@e1", "x"]] * 3
        r = compact.render_batch(cmds, self.steps(*[(c, True, {"filled": "@e1"}, None) for c in cmds]))
        self.assertEqual((r.render(None), r.done, r.pending, r.failed), ("OK 3/3", 3, 0, 0))
        # an unknown key on a plain action is printed, not hidden
        r = compact.render_batch([["click", "@e1"]], self.steps((["click", "@e1"], True, {"clicked": "@e1", "note": "overlay"}, None)))
        self.assertIn("note: overlay", r.render(None))

    def test_engine_warnings_are_numbered_and_kept(self):
        """Real 0.45.0 receipt: the warning is a sibling of result (step.warning), on a successful fill."""
        warn = "value_truncated: <input type=\"text\"> accepts at most 3 characters (maxlength) but 6 were given"
        step = {"command": ["fill", "@e1", "ABCDEF"], "error": None, "result": {"filled": "@e1"}, "success": True, "warning": warn}
        r = compact.render_batch([["fill", "@e1", "ABCDEF"], ["fill", "@e2", "ok"]],
                                 [step, {"command": ["fill", "@e2", "ok"], "error": None, "result": {"filled": "@e2"}, "success": True}])
        self.assertEqual(r.render(None), f"OK 2/2\n⚠ 1 fill @e1: {warn}")
        bad = {"command": ["click", "@e1"], "error": "boom", "result": None, "success": False, "warning": "w1"}
        self.assertEqual(compact.render_batch([["click", "@e1"]], [bad]).render(None),
                         "FAIL 0/1\n⚠ 1 click @e1: w1\n✗ 1 click @e1: boom")

    def test_unserializable_receipt_is_not_null(self):
        d = {"origin": "o", "result": None, "unserializable": "12345678901234567890n"}
        self.assertEqual(compact.toon(compact.payload(["eval", "x"], d)), "result: null\nunserializable: 12345678901234567890n")
        self.assertEqual(compact.toon(compact.payload(["eval", "null"], {"origin": "o", "result": None})), "null")

    def test_empty_text_and_empty_object_differ(self):
        self.assertEqual(compact.value_text(["get", "value"], ""), '""')
        self.assertEqual(compact.value_text(["eval", "x"], ""), '""')
        self.assertEqual(compact.value_text(["eval", "x"], {}), "(empty object)")
        self.assertEqual(compact.value_text(["get", "title"], "T"), "T")

    def test_reads_and_navigation_keep_their_payload(self):
        cmds = [["read"], ["open", "http://h/two"], ["get", "title"], ["eval", "[1]"]]
        steps = self.steps((cmds[0], True, {"origin": "o", "text": "Context paragraph"}, None),
                           (cmds[1], True, {"title": "Two", "url": "http://h/two", "targetId": "T"}, None),
                           (cmds[2], True, {"title": "Shop", "lifecycle": {}}, None),
                           (cmds[3], True, {"origin": "o", "result": [{"a": 1}, {"a": 2}]}, None))
        out = compact.render_batch(cmds, steps).render(None)
        self.assertEqual(out, 'OK 4/4\n1: text: Context paragraph\n2:\ntitle: Two\nurl: "http://h/two"\n3: Shop\n4:\n[2]{a}:\n  1\n  2')

    def test_pending_is_not_success_and_failure_is_numbered(self):
        cmds = [["fill", "@e1", "a"], ["click", "@e2"], ["click", "@e9"], ["press", "Tab"]]
        steps = self.steps((cmds[0], True, {"filled": "@e1"}, None),
                           (cmds[1], True, {"action": "click", "confirmation_id": "conf9", "confirmation_required": True}, None),
                           (cmds[2], False, None, "Unknown ref: e9"))
        r = compact.render_batch(cmds, steps)
        out = r.render(None)
        self.assertEqual((r.done, r.pending, r.failed), (1, 1, 1))
        self.assertTrue(out.startswith("FAIL 1/4\n"), out)
        self.assertIn("⏸ 2 click @e2: NOT run, waiting for confirmation", out)
        self.assertIn("conf9", out)
        self.assertIn("✗ 3 click @e9: Unknown ref: e9", out)
        self.assertIn("✗ 4..4: not run", out)

    def test_omitted_commands_are_mapped_by_position(self):
        steps = [{"index": 0, "success": True, "result": {"title": "T"}, "error": None}]
        self.assertEqual(compact.render_batch([["get", "title"]], steps).render(None), "OK 1/1\n1: T")


class Cap(unittest.TestCase):
    def reply(self, status, body):
        r = compact.Reply()
        r.status, r.body = status, body
        return r

    def test_budget_includes_the_marker_and_is_utf8_safe(self):
        body = ["日本語" * 10 for _ in range(100)]
        for budget in (200, 500, 1000, 6000):
            out = self.reply(["OK"], body).render(budget)
            self.assertLessEqual(len(out.encode()), budget, budget)
            out.encode().decode("utf-8")
        out = self.reply(["OK"], body).render(500)
        marker = out.rsplit("\n", 1)[1]
        n = int(marker.split("+")[1].split()[0])
        kept = out[len("OK\n"):out.rindex("\n")]
        self.assertEqual(n, len("\n".join(body).encode()) - len(kept.encode()))
        self.assertIn('read-only: snapshot -i -s "css"', marker)
        self.assertNotIn("rerun", marker)

    def test_status_lines_survive_a_tiny_budget(self):
        r = self.reply(["FAIL 1/2", "✗ 2 click @e999999: Unknown ref: e999999"], ["1: " + "123," * 50])
        out = r.render(48)
        self.assertIn("✗ 2 click @e999999: Unknown ref: e999999", out)
        self.assertIn("FAIL 1/2", out)
        self.assertEqual(self.reply([], ["short"]).render(200), "short")


class Observe(unittest.TestCase):
    KEY = {"lease": "main", "session": "s", "instance": "i1", "target": "t"}
    BIG = [f"@e{i} link Item number {i}" for i in range(40)]

    def prev(self, lines=None, **kw):
        return {"key": self.KEY, "proj": "-i", "url": "http://h/a", "title": "A", "lines": lines or list(self.BIG), **kw}

    def cur(self, lines, **kw):
        return {"url": "http://h/a", "title": "A", "lines": lines, **kw}

    def obs(self, prev, cur, quiet=True, proj="-i"):
        st, body, new = compact.observe(prev, self.KEY, proj, cur, quiet)
        return "\n".join([*st, *body]), new

    def test_absent_and_stale_give_full(self):
        cur = self.cur(["@e1 button Add"])
        text, new = self.obs(None, cur)
        self.assertEqual(text, "url: http://h/a\ntitle: A\n@e1 button Add")
        self.assertEqual(new["lines"], ["@e1 button Add"])
        for k in ("instance", "target"):
            text, _ = self.obs(self.prev(key={**self.KEY, k: "old"}), cur)
            self.assertTrue(text.startswith("url: "), k)

    def test_other_projection_is_not_compared(self):
        text, _ = self.obs(self.prev(proj="-s #cart"), self.cur(self.BIG))
        self.assertTrue(text.startswith("url: http://h/a\ntitle: A\n@e0"))

    def test_shorter_delta_is_ordered_and_keeps_indentation(self):
        lines = self.BIG[:5] + ["  @e99 button Done"] + self.BIG[6:]
        text, new = self.obs(self.prev(), self.cur(lines))
        self.assertEqual(text, "- @e5 link Item number 5\n+   @e99 button Done")
        self.assertEqual(new["lines"], lines)

    def test_move_or_reorder_prints_full(self):
        a, b = "@e53 button First", "@e54 button Second"
        base = self.BIG + [a, b]
        text, _ = self.obs(self.prev(base), self.cur(self.BIG + [b, a]))
        self.assertTrue(text.startswith("url: http://h/a"), text)
        # a node moved one level deeper: same ref, different depth
        base = self.BIG + ["@e98 group", "@e99 button Move"]
        text, _ = self.obs(self.prev(base), self.cur(self.BIG + ["@e98 group", "  @e99 button Move"]))
        self.assertEqual(text, "- @e99 button Move\n+   @e99 button Move")  # expressible: the indentation differs
        # a duplicate line that left and came back elsewhere is a reorder
        text, _ = self.obs(self.prev(self.BIG + ["StaticText x"]), self.cur(["StaticText x"] + self.BIG))
        self.assertTrue(text.startswith("url: "))

    def test_longer_delta_gives_full(self):
        text, _ = self.obs(self.prev(["@e1 link A"]), self.cur(["@e7 heading Other", "@e8 button Go"], url="http://h/b", title="B"))
        self.assertEqual(text, "url: http://h/b\ntitle: B\n@e7 heading Other\n@e8 button Go")

    def test_url_title_only_when_changed_and_no_change(self):
        text, _ = self.obs(self.prev(), self.cur(self.BIG, url="http://h/a?page=2", title="A2"))
        self.assertEqual(text, "url: /a?page=2\ntitle: A2")
        self.assertTrue(self.obs(self.prev(), self.cur(self.BIG))[0].startswith("no change yet"))

    def test_not_quiet_says_pending_never_no_change(self):
        text, _ = self.obs(self.prev(), self.cur(self.BIG), quiet=False)
        self.assertTrue(text.startswith("pending:"))
        self.assertNotIn("no change yet", text)

    def test_state_file_is_private(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            compact.store(p, {"key": self.KEY, "lines": []})
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            self.assertEqual(compact.load_state(p)["key"], self.KEY)
            self.assertIsNone(compact.load_state(Path(d) / "none.json"))


if __name__ == "__main__":
    unittest.main()
