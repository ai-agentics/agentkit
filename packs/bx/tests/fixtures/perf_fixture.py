"""Fixture HTTP server and disposable Chrome harness for bx perf tests."""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import struct
import zlib
import websockets


def _make_hero_png(width: int = 800, height: int = 500) -> bytes:
    """Generate a valid high-entropy RGB PNG so Chromium LCP heuristics never ignore it."""
    import random
    rng = random.Random(42)
    raw_rows = bytearray()
    for _ in range(height):
        raw_rows.append(0)  # filter type 0
        raw_rows.extend(rng.randbytes(width * 3))
    compressed = zlib.compress(bytes(raw_rows), level=1)

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")


HERO_PNG = _make_hero_png(800, 500)

PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>bx Perf Fixture</title>
  <style>
    body { margin: 0; font-family: sans-serif; }
    #above-fold { height: 80px; background: #e2e8f0; padding: 12px; }
    #hero-wrap { min-height: 600px; }
  </style>
</head>
<body>
  <div id="above-fold">Initial Header Block</div>
  <div id="hero-wrap">
    <img id="lcp-hero-img" src="/hero.png?delay=1600" width="800" height="500" alt="Hero Banner">
  </div>
  <button id="interact-btn" onclick="runInteractionWork()">Trigger Interaction</button>
  <script>
    function plantedLongTask() {
      const start = performance.now();
      while (performance.now() - start < 320) {}
    }
    plantedLongTask();

    setTimeout(() => {
      const banner = document.createElement('div');
      banner.id = 'late-cls-banner';
      banner.style.height = '280px';
      banner.style.background = '#ef4444';
      banner.style.color = '#ffffff';
      banner.textContent = 'Late inserted promotional banner causing layout shift';
      const first = document.getElementById('above-fold');
      document.body.insertBefore(banner, first);
    }, 350);

    function runInteractionWork() {
      const s = performance.now();
      while (performance.now() - s < 310) {}
      document.getElementById('interact-btn').textContent = 'Interacted';
    }
  </script>
</body>
</html>
"""

SEED_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Seed Sentinels</title></head>
<body>
  <div id="seed-status">seeding</div>
  <input id="user-input" value="initial-user-text">
  <script>
    localStorage.setItem('bx_sentinel_ls', 'alive-local-storage-123');
    (async () => {
      try {
        const c = await caches.open('bx-sentinel-cache');
        await c.put('/sentinel-cache-entry', new Response('alive-cache-storage-789'));
      } catch (e) {}
      try {
        if ('serviceWorker' in navigator) {
          const reg = await navigator.serviceWorker.register('/sw.js');
          await navigator.serviceWorker.ready;
        }
      } catch (e) {}
      try {
        await new Promise((resolve) => {
          const img = new Image();
          img.onload = resolve;
          img.onerror = resolve;
          img.src = '/cached-asset.png';
        });
      } catch (e) {}
      document.getElementById('seed-status').textContent = 'seeded:' + localStorage.getItem('bx_sentinel_ls');
    })();
  </script>
</body>
</html>
"""

SW_JS = b"self.addEventListener('install', () => self.skipWaiting()); self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));\n"

AUTH_OK_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Authenticated Dashboard</title></head>
<body>
  <h1>Welcome Authenticated User</h1>
  <img id="auth-hero" src="/hero.png?delay=200" width="800" height="500" alt="Authenticated Hero">
</body>
</html>
"""

SIGNIN_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Sign In Required</title></head>
<body>
  <h1>Please Sign In</h1>
  <form action="/signin"><input name="user"><button type="submit">Log in</button></form>
</body>
</html>
"""

LAYOUT_ONLY_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'><title>Layout Only</title>"
    "<style>.box { display: grid; grid-template-columns: 1fr 1fr 1fr; padding: 2px; border: 1px solid #ccc; box-shadow: 1px 1px 2px #000; }</style>"
    "</head><body><h1>Scriptless Layout Work</h1>"
    + ("<div class='box'><span>a</span><span>b</span><span>c</span></div>" * 12000)
    + "</body></html>"
).encode("utf-8")


class _PerfFixtureHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _safe_write(self, data: bytes) -> None:
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/seed":
            body = SEED_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "bx_sentinel_cookie=alive-cookie-456; Path=/; HttpOnly")
            self.send_header("Set-Cookie", "bx_auth=valid-session-token; Path=/")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)
            return

        if parsed.path == "/sw.js":
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(SW_JS)))
            self.end_headers()
            self._safe_write(SW_JS)
            return

        if parsed.path == "/cached-asset.png":
            self.server.cached_asset_hits = getattr(self.server, "cached_asset_hits", 0) + 1  # type: ignore[attr-defined]
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "public, max-age=3600, immutable")
            self.send_header("Content-Length", str(len(HERO_PNG)))
            self.end_headers()
            self._safe_write(HERO_PNG)
            return

        if parsed.path == "/redirect-to-home":
            self.send_response(302)
            self.send_header("Location", "/")
            self.end_headers()
            return

        if parsed.path == "/slow":
            self.server.slow_hits = getattr(self.server, "slow_hits", 0) + 1  # type: ignore[attr-defined]
            delay_ms = int((qs.get("delay") or ["15000"])[0])
            time.sleep(delay_ms / 1000.0)
            body = b"<!doctype html><title>Slow</title><h1>Slow Page</h1>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)
            return

        if parsed.path == "/layout-only":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(LAYOUT_ONLY_HTML)))
            self.end_headers()
            self._safe_write(LAYOUT_ONLY_HTML)
            return

        if parsed.path == "/404":
            body = b"<!doctype html><title>Not Found</title><h1>404 Not Found</h1>"
            self.send_response(404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)
            return

        if parsed.path == "/500":
            body = b"<!doctype html><title>Server Error</title><h1>500 Internal Error</h1>"
            self.send_response(500)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)
            return

        if parsed.path in ("/hero.png", "/hero.svg"):
            delay_ms = int((qs.get("delay") or ["1600"])[0])
            time.sleep(delay_ms / 1000.0)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "public, max-age=3600, immutable")
            self.send_header("Content-Length", str(len(HERO_PNG)))
            self.end_headers()
            self._safe_write(HERO_PNG)
            return

        if parsed.path == "/protected":
            cookie_hdr = self.headers.get("Cookie") or ""
            if "bx_auth=valid-session-token" not in cookie_hdr:
                self.send_response(302)
                self.send_header("Location", "/signin")
                self.end_headers()
                return
            body = AUTH_OK_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)
            return

        if parsed.path in ("/signin", "/login", "/ap/signin"):
            body = SIGNIN_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)
            return

        body = PAGE_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._safe_write(body)


class PerfFixtureServer:
    def __init__(self) -> None:
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PerfFixtureHandler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def find_chrome_app() -> str:
    from bxlib import apps
    try:
        return apps.find_app()
    except apps.AppNotFound as exc:
        raise RuntimeError(str(exc))


def pick_free_port(start: int = 9550, end: int = 9599) -> int:
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"No free port available in range {start}-{end}")


class DisposableIdentityBrowser:
    """Starts a disposable headless Chrome on a port in 9550-9599 with a temp profile."""

    def __init__(self, port: int | None = None) -> None:
        self.app_path = find_chrome_app()
        self.port = port or pick_free_port(9550, 9599)
        self.temp_root = Path(tempfile.mkdtemp(prefix="bx-perf-test-"))
        os.chmod(self.temp_root, 0o700)
        self.user_data_dir = self.temp_root / "profile"
        self.user_data_dir.mkdir(mode=0o700)
        self.reports_dir = self.temp_root / "reports"
        self.reports_dir.mkdir(mode=0o700)
        self.proc: subprocess.Popen[bytes] | None = None
        self.ws_url: str = ""
        self.instance: str = ""

    def start(self) -> None:
        macos_dir = Path(self.app_path) / "Contents" / "MacOS"
        exe = next(p for p in macos_dir.iterdir() if p.is_file() and os.access(p, os.X_OK))
        cmd = [
            str(exe),
            f"--user-data-dir={self.user_data_dir}",
            f"--remote-debugging-port={self.port}",
            "--headless=new",
            "--no-first-run",
            "--no-default-browser-check",
            "--use-mock-keychain",
            "--password-store=basic",
            "about:blank",
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/version", timeout=1) as resp:
                    info = json.loads(resp.read().decode("utf-8"))
                if not self._owns_endpoint():
                    break  # something else answers this port: never attach to it, never close it
                self.ws_url = info["webSocketDebuggerUrl"]
                from bxlib import cdp as core_cdp
                self.instance = core_cdp.instance_id(self.ws_url)
                return
            except Exception:
                time.sleep(0.1)
        self.stop()
        raise RuntimeError(f"Disposable Chrome failed to listen on 127.0.0.1:{self.port}")

    def _owns_endpoint(self) -> bool:
        """The only loopback listener on the port is the child this fixture spawned, with its private profile."""
        from bxlib import proc
        try:
            found = proc.listeners(self.port)
        except proc.ProcUnknown:
            return False
        if self.proc is None or {pid for pid, _ in found} != {self.proc.pid} or any(a != "127.0.0.1" for _, a in found):
            return False
        argv = proc.argv_exact(self.proc.pid) or []
        return f"--user-data-dir={self.user_data_dir}" in argv

    def stop(self) -> None:
        if self.ws_url and self._owns_endpoint():  # Browser.close only after the ownership proof
            try:
                self.cdp("Browser.close")
            except Exception:
                pass
        if self.proc is not None:
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
            self.proc = None
        shutil.rmtree(self.temp_root, ignore_errors=True)

    def _verified(self):
        """A connection proven (instance, reported pid, kernel socket peer) to belong to the child this fixture spawned."""
        from bxlib import cdp as core_cdp
        if self.proc is None or not self._owns_endpoint():
            raise RuntimeError("the endpoint is not provably this fixture's browser; refusing to connect")
        return core_cdp.VerifiedBrowser(self.port, self.proc.pid, expected_instance=self.instance)

    def cdp(self, method: str, params: dict[str, Any] | None = None, session_id: str | None = None) -> dict[str, Any]:
        async def _call() -> dict[str, Any]:
            async with self._verified() as b:
                return await b.call(method, params or {}, session=session_id) or {}

        return asyncio.run(_call())

    def eval_on_target(self, target_id: str, expression: str) -> Any:
        async def _eval() -> Any:
            async with self._verified() as b:
                sid = await b.attach(target_id)
                return await b.evaluate(sid, expression)

        return asyncio.run(_eval())
