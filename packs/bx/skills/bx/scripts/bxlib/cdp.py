"""Small async CDP client on `websockets`, plus strict loopback HTTP helpers.

Browser-level and page-level (flattened session) calls share one connection. Every call has a timeout.
`VerifiedBrowser` proves, on the connection itself, that the browser behind the port is the expected PID
(SystemInfo.getProcessInfo) and every mutating action runs on that same connection.
No domain is ever enabled here: callers use commands that work without `*.enable`.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import urllib.request
from typing import Any

import websockets

UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
INSTANCE_RE = re.compile(rf"/devtools/browser/({UUID})$")


class _NoRedirectConnect(websockets.connect):
    """websockets.connect that treats an upgrade redirect (3xx + Location) as a failure."""

    def process_redirect(self, exc):
        return exc


class CdpError(Exception):
    pass


class IdentityChanged(CdpError):
    """The browser behind the port is not the process that was verified."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def http_json(port: int, path: str, timeout: float = 2.0) -> Any:
    """GET http://127.0.0.1:<port><path> as JSON (no redirects); None on any failure."""
    try:
        with _OPENER.open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as resp:
            return json.loads(resp.read())
    except (OSError, ValueError):
        return None


def version_info(port: int) -> dict | None:
    """/json/version, accepted only with the exact loopback websocket URL for this port and a full UUID."""
    info = http_json(port, "/json/version")
    ws = info.get("webSocketDebuggerUrl") if isinstance(info, dict) else None
    if not isinstance(ws, str) or not re.fullmatch(rf"ws://127\.0\.0\.1:{port}/devtools/browser/{UUID}", ws):
        return None
    return info


def instance_id(ws_url: str) -> str:
    m = INSTANCE_RE.search(ws_url)
    return m.group(1) if m else ""


def page_targets(port: int) -> list[dict]:
    """HTTP /json/list. Diagnostic and test helper only: [] on failure, so never used to decide anything."""
    items = http_json(port, "/json/list") or []
    return [t for t in items if t.get("type") == "page"]


class Browser:
    """Async context manager: one websocket to the browser endpoint."""

    def __init__(self, ws_url: str, timeout: float = 10.0):
        self.ws_url = ws_url
        self.timeout = timeout
        self._ws: Any = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None

    async def __aenter__(self) -> "Browser":
        try:
            # every handshake failure is fatal: a redirect or retry must never reach another endpoint
            kw = dict(max_size=64 * 2**20, ping_interval=None, open_timeout=self.timeout,
                      process_exception=lambda exc: exc)
            try:
                self._ws = await _NoRedirectConnect(self.ws_url, proxy=None, **kw)
            except TypeError:  # older websockets without the proxy argument
                self._ws = await _NoRedirectConnect(self.ws_url, **kw)
            self._check_endpoint()
        except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as exc:
            raise CdpError(f"cannot connect to {self.ws_url}: {exc}") from exc
        self._reader = asyncio.create_task(self._read())
        return self

    def _check_endpoint(self) -> None:
        """The socket must be connected to the exact URL we asked for (no followed upgrade redirect)."""
        from urllib.parse import urlsplit
        want = urlsplit(self.ws_url)
        addr = getattr(self._ws, "remote_address", None) or ()
        path = getattr(getattr(self._ws, "request", None), "path", want.path)
        if path != want.path or (len(addr) >= 2 and (addr[0] != want.hostname or addr[1] != want.port)):
            raise CdpError(f"connected to {addr} {path}, not {self.ws_url}")

    async def __aexit__(self, *exc: Any) -> None:
        if self._reader:
            self._reader.cancel()
        if self._ws:
            try:
                await asyncio.wait_for(self._ws.close(), 2)
            except Exception:
                pass
        self._fail_all(CdpError("connection closed"))

    def _fail_all(self, err: Exception) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()

    async def _read(self) -> None:
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                fut = self._pending.pop(msg.get("id", -1), None)
                if fut and not fut.done():
                    if "error" in msg:
                        fut.set_exception(CdpError(f"{msg['error'].get('message')} ({msg['error'].get('code')})"))
                    else:
                        fut.set_result(msg.get("result", {}))
        except Exception as exc:  # connection dropped
            self._fail_all(CdpError(f"connection lost: {exc}"))
            return
        self._fail_all(CdpError("connection closed"))

    async def call(self, method: str, params: dict | None = None, session: str | None = None,
                   timeout: float | None = None) -> dict:
        mid = next(self._ids)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        msg: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        try:
            await self._ws.send(json.dumps(msg))
            return await asyncio.wait_for(fut, timeout or self.timeout)
        except asyncio.TimeoutError:
            raise CdpError(f"{method} timed out") from None
        finally:
            self._pending.pop(mid, None)

    async def pages(self) -> list[dict]:
        """Page targets on this connection. Raises CdpError (unknown) rather than returning [] on failure."""
        res = await self.call("Target.getTargets", timeout=5)
        infos = res.get("targetInfos")
        if not isinstance(infos, list):
            raise CdpError("Target.getTargets returned no targetInfos")
        return [t for t in infos if t.get("type") == "page"]

    async def attach(self, target_id: str) -> str:
        res = await self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        return res["sessionId"]

    async def detach(self, session: str) -> None:
        try:
            await self.call("Target.detachFromTarget", {"sessionId": session}, timeout=2)
        except CdpError:
            pass

    async def evaluate(self, session: str, expression: str, timeout: float | None = None,
                       render_timeout_ms: int | None = None) -> Any:
        """Runtime.evaluate with returnByValue and awaitPromise; raises CdpError on a page exception.

        `render_timeout_ms` is the renderer-side execution deadline (the client deadline alone cannot stop the page).
        """
        params: dict[str, Any] = {"expression": expression, "returnByValue": True, "awaitPromise": True}
        if render_timeout_ms:
            params["timeout"] = render_timeout_ms
        res = await self.call("Runtime.evaluate", params, session, timeout)
        if "exceptionDetails" in res:
            d = res["exceptionDetails"]
            raise CdpError((d.get("exception") or {}).get("description") or d.get("text", "page exception"))
        return res.get("result", {}).get("value")


class VerifiedBrowser(Browser):
    """A browser connection proven to belong to `pid` (the verified listener). Mismatch raises IdentityChanged.

    Proof: (1) the strict endpoint's instance UUID equals `expected_instance` when given, (2) the browser reports
    `pid` as its browser process over this very connection, (3) the kernel owner of the peer end of the socket is
    `pid` too (lsof on our local port). Residual risk: the PID check in (2) is peer-reported; (3) closes it unless
    lsof cannot answer, in which case the connection is refused as unknown.
    """

    def __init__(self, port: int, pid: int, timeout: float = 10.0, expected_instance: str = ""):
        super().__init__("", timeout)
        self.port, self.pid, self.instance = port, pid, ""
        self.expected_instance = expected_instance

    async def __aenter__(self) -> "VerifiedBrowser":
        from . import proc
        info = version_info(self.port)
        if not info:
            raise CdpError(f"no valid CDP endpoint on 127.0.0.1:{self.port}")
        self.ws_url = info["webSocketDebuggerUrl"]
        self.instance = instance_id(self.ws_url)
        if self.expected_instance and self.instance != self.expected_instance:
            raise IdentityChanged(f"browser instance on port {self.port} changed since it was probed")
        await super().__aenter__()
        try:
            res = await self.call("SystemInfo.getProcessInfo", timeout=5)
            ids = [p.get("id") for p in res.get("processInfo", []) if p.get("type") == "browser"]
            if self.pid not in ids:
                raise IdentityChanged(f"browser behind port {self.port} is not pid {self.pid}")
            sock = self._ws.transport.get_extra_info("sockname")
            peer = proc.peer_pid(sock[1], os.getpid()) if sock else None
            if peer is None:
                raise CdpError("cannot determine the owner of the connected socket (lsof)")
            if peer != self.pid:
                raise IdentityChanged(f"socket peer is pid {peer}, not {self.pid}")
        except BaseException:
            await super().__aexit__()
            raise
        return self
