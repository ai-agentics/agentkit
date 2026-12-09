"""Shared harness for the bx core tests: disposable registry, state, ports, fixture server, cleanup."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "skills" / "bx" / "scripts"
BX = SCRIPTS / "bx"
sys.path.insert(0, str(SCRIPTS))
from bxlib import apps  # noqa: E402
try:  # lazy and non-fatal: pure unit tests import this module on a Mac with no Chrome installed
    APP = apps.find_app()
except apps.AppNotFound:
    APP = apps.CANDIDATES["chrome"]  # a path only; tests that start a browser fail clearly when it is absent

PAGES = {"/rows": "core_rows.html", "/delayed": "core_delayed.html", "/shadow": "core_shadow.html",
         "/signin": "core_signin.html", "/ap/signin": "core_signin.html", "/ok": "core_ok.html",
         "/editions": "core_editions.html", "/inline": "core_inline.html", "/wrapper": "core_wrapper.html",
         "/hidden": "core_hidden.html", "/within": "core_within.html"}


def dynamic_page(path: str, query: dict) -> str | None:
    if path == "/many":  # n articles; articles listed in `match` (1-based, comma separated) carry the word NEEDLE
        n = int(query.get("n", ["10"])[0])
        match = {int(x) for x in query.get("match", [""])[0].split(",") if x}
        rows = "".join(f"<article>Item {i}{' NEEDLE' if i in match else ''} filler</article>" for i in range(1, n + 1))
        return f"<!doctype html><title>Many</title>{rows}"
    if path == "/titles":  # n distinct rows that all match "Book"
        n = int(query.get("n", ["1000"])[0])
        rows = "".join(f"<li>Book number {i} with a fairly long distinctive title {i * 7919}</li>" for i in range(n))
        return f"<!doctype html><title>Titles</title><ul>{rows}</ul>"
    if path == "/mixed":  # sibling records of different element types
        return "<!doctype html><title>Mixed</title><article>Wanted A</article><div>Wanted B</div>"
    if path == "/divrecords":  # compact-div records beside each other
        return ("<!doctype html><title>Div records</title><div class='shelf'>"
                "<div class='rec'><div>Wanted</div><div>Kindle</div><div>Live</div></div>"
                "<div class='rec'><div>Other</div><div>Paperback</div><div>Draft</div></div></div>")
    if path == "/hiddenbr":
        return ("<!doctype html><title>Hidden br</title><article><span>Wanted</span><br style='display:none'>"
                "<span>Paperback</span><br>Draft</article>")
    if path == "/emoji":
        return "<!doctype html><title>Emoji</title><ul><li>EMOJIROW " + chr(0x1F600) * 50 + "</li></ul>"
    if path == "/bigrow":
        return "<!doctype html><title>" + "T" * 10000 + "</title><ul><li>BIGROW " + "word " * 1000 + "</li></ul>"
    if path == "/cards":  # single-line card beside a multiline card
        return ("<!doctype html><title>Cards</title><div class='shelf'><div>Wanted</div>"
                "<div>Other<br>Paperback<br>Draft</div></div>")
    if path == "/grouped":  # a list item and a sibling compact card inside one grouping article
        return ("<!doctype html><title>Grouped</title><article><ul><li>Wanted A</li></ul>"
                "<div>Wanted B</div></article>")
    if path == "/two-articles":
        return "<!doctype html><title>Two</title><article>Wanted</article><article>Other</article>"
    if path == "/details":
        return ("<!doctype html><title>Details</title><p>Signed in as ALPHA</p>"
                "<details><summary>Switch account</summary>Signed in as BETA</details>")
    if path == "/details-open":
        return "<!doctype html><title>Open</title><details open><summary>Account</summary>Signed in as BETA</details>"
    if path == "/cv":
        return ("<!doctype html><title>CV</title><p>Signed in as ALPHA</p>"
                "<div style='content-visibility:hidden'>Signed in as BETA</div>")
    if path == "/bigrows":
        return ("<!doctype html><title>Big</title><ul><li>BIGROWS first " + "a" * 400 + "</li><li>BIGROWS second "
                + "b" * 400 + "</li></ul>")
    if path.startswith("/echo/"):
        return "<!doctype html><title>Echo</title><p>ECHO PAGE</p>"
    if path == "/books":  # one book split across a digital table and a print table inside one container
        def pod(title, dig, prn):
            printed = f"<tr><td>Paperback</td><td>{prn}</td></tr>" if prn else ""
            return (f'<div class="pod"><div class="nested-digital"><table><tr><td>{title}</td><td>Kindle</td>'
                    f'<td>{dig}</td></tr></table></div><div class="nested-print"><table>{printed}</table></div></div>')
        return ("<!doctype html><title>Books</title>" + pod("Example Book", "Live", "In review") + pod("Other Book", "Draft", "Live")
                + pod("Dup Title", "Live", "Draft") + pod("Dup Title", "Live", "Live") + pod("No Print", "Live", ""))
    if path in ("/pods-ab", "/pods-ba"):  # two disjoint records whose answers differ; only the DOM order changes
        a = ('<div class="pod"><p>Wanted</p><p>Editions</p><p>Paperback Live</p><p>History: Paperback Draft</p></div>')
        b = ('<div class="pod"><p>Wanted</p><p>Editions Paperback Live</p><p>History:</p><p>Paperback Draft</p></div>')
        return "<!doctype html><title>Pods</title>" + (a + b if path == "/pods-ab" else b + a)
    if path == "/nested-pods":  # a related book (a record itself) nested inside the Wanted record
        return ("<!doctype html><title>Nested</title><div class='pod'><p>Wanted</p><p>Kindle Live</p>"
                "<div class='pod'><p>Other</p><p>Paperback Draft</p></div></div>")
    if path == "/nested-glue":  # no whitespace between elements: a pruned nested record must not glue lines
        return ('<!doctype html><title>Glue</title><section class="pod"><h2>Wanted</h2><span>Paperback: In review</span>'
                '<div class="pod"><strong>Other</strong><p>Kindle Draft</p></div><a href="#details">View details</a></section>')
    if path == "/abs-helper":  # an out-of-flow, content-hidden helper between two inline fragments
        return ('<!doctype html><title>Abs</title><div><span>Paperback: Live</span>'
                '<span style="position:absolute;content-visibility:hidden">About this status</span>'
                '<span> with unpublished changes</span></div>')
    if path == "/contents-record":  # a boxless (display:contents) nested record between inline fragments
        return ('<!doctype html><title>Contents</title><div class="pod"><span>Paperback: Live</span>'
                '<div class="pod" style="display:contents"></div><span> with unpublished changes</span></div>')
    if path == "/layout":  # layout edge cases, selected by ?case=
        case = query.get("case", [""])[0]
        body = {
            "grid": '<div style="display:grid;grid-template-columns:1fr 1fr"><div>Paperback: In review</div><div>Hardcover: Draft</div></div>',
            "flex": '<div style="display:flex"><div>Paperback: In review</div><div>Hardcover: Draft</div></div>',
            "rotated": '<div style="transform:rotate(90deg)"><div>Paperback</div><div>In review</div></div>',
            "tightbr": '<div style="line-height:0.2;font-size:30px">Paperback<br>In review</div>',
            "wrap17one": '<div style="width:17ch"><span>Paperback: Live with unpublished changes</span></div>',
            "wrap17two": '<div style="width:17ch"><span>Paperback: Live</span><span> with unpublished changes</span></div>',
            "wrap50one": '<div style="width:50ch"><span>Paperback: Live with unpublished changes</span></div>',
            "wrap50two": '<div style="width:50ch"><span>Paperback: Live</span><span> with unpublished changes</span></div>',
            "rtl": '<div dir="rtl">\u05e4\u05d5\u05e8\u05e1\u05dd \u05e2\u05dd \u05e9\u05d9\u05e0\u05d5\u05d9\u05d9\u05dd</div>',
        }[case]
        return f"<!doctype html><meta charset=utf-8><title>Layout</title>{body}"
    if path == "/edge":  # account, label and record edge cases, selected by ?case=
        case = query.get("case", [""])[0]
        body = {
            "dupline": '<section class="pod"><h2>Wanted</h2><p>Paperback</p><p>In review</p><p><span class="pod">Paperback</span>: Live</p></section>',
            "dupblock": '<section class="pod"><h2>Wanted</h2><p>Paperback</p><p>In review</p><div class="pod"><p>Paperback</p><p>Live</p></div></section>',
            "select-alpha": ('<p>Signed in as ALPHA-ACCOUNT</p><select><option selected>ALPHA-ACCOUNT</option><option>BETA-ACCOUNT</option></select>'
                             '<div class="pod">Wanted<br>Paperback<br>In review</div>'),
            "select-beta": ('<select><option>ALPHA-ACCOUNT</option><option selected>BETA-ACCOUNT</option></select>'
                            '<div class="pod">Wanted<br>Paperback<br>In review</div>'),
            "nested-open": ('<div id="a"></div><script>const r=document.getElementById("a").attachShadow({mode:"open"});'
                            'r.innerHTML="<div id=b></div>";r.getElementById("b").attachShadow({mode:"open"}).innerHTML="<p>Paperback: Live</p>";</script>'),
            "table-shadow": ('<div id="a"></div><script>document.getElementById("a").attachShadow({mode:"open"}).innerHTML='
                             '"<table><tr><td>Paperback</td><td>Live</td></tr></table>";</script>'),
            "slotted": ('<div id="a" style="white-space:pre-wrap">Paperback: Live\\twith  unpublished changes</div><script>'
                        'document.getElementById("a").attachShadow({mode:"open"}).innerHTML="<slot></slot>";</script>'),
            "child-comp": ('<div id="a"></div><script>const r=document.getElementById("a").attachShadow({mode:"open"});'
                           'r.innerHTML="<child-comp></child-comp>";r.querySelector("child-comp").attachShadow({mode:"open"}).innerHTML="<p>Paperback: Live</p>";</script>'),
            "dead-hosts": ('<div>Paperback: Live with unpublished changes</div><div id="h" style="display:none"></div><div id="e"></div>'
                           '<script>document.getElementById("h").attachShadow({mode:"open"}).innerHTML="<b>x</b>";'
                           'document.getElementById("e").attachShadow({mode:"open"}).innerHTML="<style>b{}</style>";</script>'),
            "acct-glue": '<div><b>sales</b><span>ops@example.test</span></div><p>Paperback: Live</p>',
            "acct-casey": '<p>Signed in as Casey</p><h2>Green energy reports</h2><p>Paperback: Live</p>',
            "acct-casey-ok": '<p>Signed in as Casey Green</p><p>Paperback: Live</p>',
            "acct-shadow": ('<div id="a"></div><script>document.getElementById("a").attachShadow({mode:"open"}).innerHTML='
                            '"<p>Signed in as Casey</p>";</script><p>Paperback: Live</p>'),
            "svg-record": ('<svg width="200" height="60"><g class="pod"><text x="0" y="20">Wanted</text>'
                           '<text x="0" y="40" style="display:none">Paperback: Draft</text></g></svg>'),
            "svg-account": ('<p>Signed in as ALPHA-ACCOUNT</p><select><option>English</option><option>Deutsch</option></select>'
                            '<svg width="100" height="20"><text x="0" y="10" style="display:none">BETA-ACCOUNT</text></svg>'
                            '<div class="pod">Wanted<br>Paperback: In review</div>'),
            "unknown-cand": ('<article class="pod" id="light"><p>Wanted</p><p>Paperback: In review</p></article>'
                             '<article class="pod"><div id="s"></div></article><script>document.getElementById("s").attachShadow('
                             '{mode:"open"}).innerHTML="<p>Wanted</p><p>Paperback: Draft</p>";</script>'),
            "tab-hidden-table": ('<table style="display:none"><tr><td>x</td><td>y</td></tr></table>'
                                 '<div style="white-space:pre-wrap">Paperback: Live\twith unpublished changes</div>'),
            "tab": '<div style="white-space:pre-wrap">Paperback: Live\twith unpublished changes</div>',
            "hidden-host": ('<div>Paperback: Live\nwith unpublished changes</div><div id="h" style="display:none"></div>'
                            '<div id="e"></div><script>document.getElementById("h").attachShadow({mode:"open"}).innerHTML="<b>x</b>";'
                            'document.getElementById("e").attachShadow({mode:"open"});</script>'),
            "shadow-status": ('<div id="h"></div><script>document.getElementById("h").attachShadow({mode:"open"}).innerHTML='
                              '"<div>Paperback: Live\\nwith unpublished changes</div>";</script>'),
            "src-mixed": ('<div class="pod">Wanted<br>Paperback<br>Live</div><div class="pod" id="s">Other</div>'
                          '<script>document.getElementById("s").attachShadow({mode:"open"}).innerHTML="<i>shadow text</i>";</script>'),
        }[case]
        return f"<!doctype html><meta charset=utf-8><title>R8</title>{body}"
    if path == "/cards-in-article":
        return ("<!doctype html><title>CIA</title><article><div>Wanted</div>"
                "<div>Other<br>Paperback<br>Draft</div></article>")
    if path == "/shelf-toolbar":
        return ("<!doctype html><title>ST</title><div class='shelf'><article>Wanted</article><article>Other</article></div>"
                "<div class='toolbar'>Search</div>")
    if path == "/long":
        return "<!doctype html><title>Long</title><ul><li>LONGROW " + "word " * 80 + "</li></ul>"
    return None


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        from urllib.parse import parse_qs, urlsplit
        u = urlsplit(self.path)
        name = PAGES.get(u.path)
        html = dynamic_page(u.path, parse_qs(u.query))
        if not name and html is None:
            self.send_error(404)
            return
        body = html.encode() if html is not None else (HERE / "fixtures" / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


PORT_LOCKS = Path(tempfile.gettempdir()) / "bx-test-ports"
_HELD: dict[int, int] = {}


def _bindable(port: int) -> bool:
    """Free on loopback v4 and v6 (Chrome listens on both)."""
    for fam, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(fam) as s:
                s.bind((addr, port))
        except OSError as exc:
            if fam == socket.AF_INET6 and exc.errno in (49, 99):  # no ::1 on this host
                continue
            return False
    return True


def free_port(taken: set[int]) -> int:
    """A test port in 9500-9549, reserved across processes by a lock file until release_port. The low half is
    preferred: other suites (reviews, benchmarks) tend to use 9530 and up."""
    import fcntl
    import random
    PORT_LOCKS.mkdir(exist_ok=True, mode=0o700)
    low, high = list(range(9500, 9530)), list(range(9530, 9550))
    random.shuffle(low)
    random.shuffle(high)
    for port in low + high:
        if port in taken:
            continue
        fd = os.open(PORT_LOCKS / f"{port}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        if not _bindable(port):
            os.close(fd)
            continue
        taken.add(port)
        _HELD[port] = fd
        return port
    raise RuntimeError("no free test port in 9500-9549")


def release_port(port: int, taken: set[int]) -> None:
    taken.discard(port)
    fd = _HELD.pop(port, None)
    if fd is not None:
        os.close(fd)  # closing releases the flock


class BxCase(unittest.TestCase):
    """Temp BX_CONFIG/BX_STATE, headless test mode, a fixture server, and guaranteed browser cleanup."""

    taken: set[int] = set()

    @classmethod
    def setUpClass(cls) -> None:
        if not os.path.isdir(APP):
            raise unittest.SkipTest(f"{APP} not installed")
        cls.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="bxt-")))  # mkdtemp: private (700), fresh
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.identities: list[dict] = []
        cls.spawned: list[subprocess.Popen] = []
        cls.env_patch = {"BX_CONFIG": str(cls.root / "identities.json"), "BX_STATE": str(cls.root / "state"),
                         "BX_TEST_ROOT": str(cls.root), "BX_TEST_HEADLESS": "1", "BX_RUN": "testrun",
                         "BX_DEBUG": "1",
                         # private daemon sockets and restore state for agent-browser sessions of this fixture
                         "AGENT_BROWSER_NAMESPACE": "bxt" + "".join(c for c in cls.root.name if c.isalnum())}
        cls.saved_env = {k: os.environ.get(k) for k in [*cls.env_patch, "BX_ID", "BX_NOTIFY_CMD", "BX_READ_BUDGET"]}
        os.environ.update(cls.env_patch)  # parent and child processes share the disposable dirs
        for k in ("BX_ID", "BX_NOTIFY_CMD", "BX_READ_BUDGET"):
            os.environ.pop(k, None)
        cls.env = dict(os.environ)
        cls.addClassCleanup(cls._cleanup_class)  # runs even when this (or a subclass) setUpClass fails later

    @classmethod
    def tearDownClass(cls) -> None:
        pass  # everything is done by _cleanup_class, which also runs when setUpClass fails

    @classmethod
    def _cleanup_class(cls) -> None:
        """Stop only what the fixture started: `bx down` (verified Browser.close) and its own child handles."""
        from bxlib import proc
        cls.close_agent_browser_sessions()
        for p in cls.spawned:  # foreign browsers first, through our own handles
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
        for ident in cls.identities:
            cls.bx("down", ident["slug"], "--force")
            try:
                if proc.listeners(ident["port"]):
                    print(f"warning: cleanup incomplete, port {ident['port']} still listens (not signalled)",
                          file=sys.stderr)
            except proc.ProcUnknown:
                pass
        for ident in cls.identities:
            release_port(ident["port"], cls.taken)  # ports are only reserved while the class that took them runs
        cls.server.shutdown()
        for k, v in cls.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.root, ignore_errors=True)

    @classmethod
    def close_agent_browser_sessions(cls) -> None:
        """Close the daemon sessions of this fixture's private namespace (never any other namespace)."""
        cache = cls.root / "state" / "agent-browser.json"
        try:
            cmd = json.loads(cache.read_text())["cmd"]
        except (OSError, ValueError, KeyError):
            return  # agent-browser was never used by this fixture
        try:
            subprocess.run([*cmd, "close", "--all"], capture_output=True, timeout=60, env=dict(os.environ),
                           stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            print("warning: agent-browser sessions of the fixture may still be open", file=sys.stderr)

    @classmethod
    def spawn_browser(cls, data_dir: str, port: int, cwd: str | None = None) -> subprocess.Popen:
        """A foreign headless browser the test owns (and reaps through this handle)."""
        from bxlib import proc
        os.makedirs(data_dir if os.path.isabs(data_dir) else os.path.join(cwd or ".", data_dir), exist_ok=True)
        p = subprocess.Popen([proc.app_exe(APP), "--headless=new", f"--user-data-dir={data_dir}",
                              f"--remote-debugging-port={port}", "--no-first-run", "--use-mock-keychain"], cwd=cwd,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        cls.spawned.append(p)
        for _ in range(120):
            if proc.listeners(port):
                break
            time.sleep(0.25)
        return p

    @classmethod
    def main_inproc(cls, *args: str) -> tuple[int, str]:
        """cli.main in this process (for recording doubles)."""
        import contextlib
        import io
        from bxlib import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(list(args))
        return code, buf.getvalue().strip()

    @classmethod
    def add_identity(klass, slug: str, **kw) -> dict:
        ident = {"slug": slug, "cls": "ai", "email": f"{slug}@example.test", "app": APP,
                 "user_data_dir": str(klass.root / f"prof-{slug}"), "port": free_port(klass.taken), **kw}
        klass.identities.append(ident)
        klass.write_registry()
        return ident

    @classmethod
    def write_registry(cls) -> None:
        Path(cls.env["BX_CONFIG"]).write_text(json.dumps({"version": 1, "default": None, "identities": cls.identities}))
        os.chmod(cls.env["BX_CONFIG"], 0o600)

    @classmethod
    def bx(cls, *args: str, env: dict | None = None, timeout: float = 120) -> tuple[int, str]:
        r = subprocess.run([sys.executable, str(BX), *args], capture_output=True, text=True, timeout=timeout,
                           env={**cls.env, **(env or {})})
        return r.returncode, (r.stdout + r.stderr).strip()

    @classmethod
    def bx_ok(cls, *args: str, **kw) -> str:
        """Run bx and require exit 0, with the command and its output in the failure message."""
        code, out = cls.bx(*args, **kw)
        if code != 0:
            raise AssertionError(f"bx {' '.join(args)[:120]} exited {code}: {out[:400]}")
        return out

    @classmethod
    def bxj(cls, *args: str, **kw) -> tuple[int, dict]:
        code, out = cls.bx(*args, "--json", **kw)
        return code, json.loads(out.splitlines()[-1])
