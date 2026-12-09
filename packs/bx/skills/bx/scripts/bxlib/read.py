"""Typed page reads: navigate (optional), wait, then ONE synchronous page sample that checks the guards
(sign-in URL, --expect, --account) and extracts the value together, so a value is never taken from a different
document state than the one the guards approved.

Only Runtime.evaluate (returnByValue, awaitPromise, renderer-side timeout), Page.navigate and Target.attach/detach
are used. No domain is enabled. Regexes are JavaScript regexes, case-insensitive. Text is the visible text of the
browser's own rendered-text algorithm (HTMLElement.innerText) of LIGHT DOM. An answer that depends on a live open
shadow host fails closed (AMBIGUOUS, data.reason shadow_dom); there is no shadow text reconstruction. Overlapping --record matches (a matched record that holds another record) are AMBIGUOUS.

With --record CSS no heuristic runs: records are the rendered elements matching the CSS, filtered by --row.
Otherwise records: the smallest ancestor-or-self of an innermost row match that is a structural row (tr, li, article,
[role=row], [role=listitem]); without one, the smallest element whose parent has two or more element children of the
same tag. A grouping ancestor (two or more structural rows inside, or the records of other matches inside) is never
a record. A match without a provable record is reported (AMBIGUOUS, narrow with --within), never guessed. Values are
read only inside the record; a label outside it is NO_MATCH, never a neighbour's value. Text is the rendered text
(innerText honours grid/flex items, table cells, <br>, soft wraps, content-visibility, closed <details>). The whole scope is
scanned; when the work budget is exhausted the answer is NOT_READY (reason budget), never a partial success.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import cdp
from .contract import (AMBIGUOUS, AUTH_REQUIRED, ERROR, NO_MATCH, NOT_READY, OK, USAGE, WRONG_ACCOUNT, Identity, Result)

JS = r"""
(() => {
const A = __ARGS__;
let work = 0;
const tick = () => { if (++work > A.budget) throw {budget: true}; };
const SKIP = new Set(['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','HEAD','TITLE','META','LINK']);
const cpcap = (s, n) => { let i = 0, k = 0; for (const ch of s) { if (k >= n) break; i += ch.length; k++; } return s.slice(0, i); };
const u8 = (s) => new TextEncoder().encode(s).length;
try {
  const rx = {};
  for (const k of ['expect', 'account', 'row', 'grep', 'value_after']) {
    try { rx[k] = A[k] === null ? null : new RegExp(A[k], 'i'); }
    catch (e) { return {kind: 'usage', error: 'bad regex for --' + k.replace('_', '-') + ': ' + e.message}; }
  }
  for (const k of ['within', 'record']) {
    if (A[k] === null) continue;
    try { document.createDocumentFragment().querySelector(A[k]); }
    catch (e) { return {kind: 'usage', error: 'bad CSS for --' + k + ': ' + e.message}; }
  }
  let login = false;
  for (const p of A.login) { try { if (new RegExp(p, 'i').test(location.href)) login = true; } catch (e) {} }
  // Predicates run on the FULL URL (Python gets it as href_full); only the copy in results is clipped.
  if (location.href.length > 1000000) return {kind: 'error', error: 'URL longer than 1 MiB cannot be classified'};
  const st = {kind: 'state', href: cpcap(location.href, 2048), title: cpcap(document.title, 200),
              ready: document.readyState, login: login};
  if (location.href.length > 2048) st.href_full = location.href;
  if (login || document.readyState === 'loading' || (!A.early && document.readyState !== 'complete')) return st;

  // Rendered text = the browser's own innerText of LIGHT DOM content. Open shadow DOM is never reconstructed: an answer
  // that depends on a live open shadow host (rendered, with composed content) fails closed (kind "shadow").
  const rendered_ = (n, cs) => !(cs.display === 'none' || cs.visibility === 'hidden') &&
    !(cs.display !== 'contents' && n.checkVisibility &&
      !n.checkVisibility({checkOpacity: false, checkVisibilityCSS: true, contentVisibilityAuto: true}));
  function parentOf(n) { return n.assignedSlot || (n.parentNode && n.parentNode.host) || n.parentNode; }
  function lightEls(root) {   // rendered light-DOM elements (hidden, closed details, content-visibility pruned)
    const out = [];
    (function rec(n) {
      tick();
      if (n.nodeType !== 1 || SKIP.has(n.tagName)) return;
      const cs = getComputedStyle(n);
      if (!rendered_(n, cs) || n.tagName === 'BR') return;
      out.push(n);
      if (cs.contentVisibility === 'hidden') return;
      if (n.tagName === 'DETAILS' && !n.open) { for (const c of n.children) if (c.tagName === 'SUMMARY') rec(c); return; }
      for (const c of n.children) rec(c);
    })(root);
    return out;
  }
  const composedHasContent = (root) => {   // conservative: anything that could render counts; unknown = content
    try {
      for (const c of root.childNodes) { tick();
        if (c.nodeType === 3) { if (/\S/.test(c.nodeValue)) return true; continue; }
        if (c.nodeType !== 1 || SKIP.has(c.tagName) || c.tagName === 'STYLE') continue;
        if (getComputedStyle(c).display === 'none') continue;
        return true;   // a rendered element, slot or child component (checked recursively by its own root)
      }
      return false;
    } catch (e) { return true; }
  };
  const liveHosts = new Set(), shadowAnc = new Set();
  for (const e of document.querySelectorAll('*')) { tick();
    if (!e.shadowRoot) continue;
    let live = true;
    try { live = rendered_(e, getComputedStyle(e)) && composedHasContent(e.shadowRoot); } catch (x) { live = true; }
    if (live) { liveHosts.add(e); for (let p = e; p; p = parentOf(p)) shadowAnc.add(p); }
  }
  const SHADOW = () => ({kind: 'shadow'});
  let cellIdx = null;
  function hasCell(n) {   // only RENDERED table cells (td/th/display:table-cell) change the tab policy
    if (!cellIdx) {
      cellIdx = {set: new Set(), anc: new Set()};
      for (const e of document.querySelectorAll('td, th, *')) { tick();
        if (cellIdx.set.has(e)) continue;
        const cs = getComputedStyle(e);
        if ((e.tagName === 'TD' || e.tagName === 'TH' || cs.display === 'table-cell') && rendered_(e, cs)) {
          cellIdx.set.add(e); for (let p = parentOf(e); p; p = parentOf(p)) cellIdx.anc.add(p); } }
    }
    if (cellIdx.anc.has(n) || cellIdx.set.has(n)) return true;
    for (let p = parentOf(n); p; p = parentOf(p)) if (cellIdx.set.has(p)) return true;
    return false;
  }
  const cleanLines = (txt, cells) => txt.replace(/[\t\f\r\v]+/g, cells ? '\n' : ' ').split('\n')
    .map(s => s.replace(/[ \u00a0]+/g, ' ').trim()).filter(Boolean);
  function linesOf(n) {
    tick();
    const native = typeof n.innerText === 'string';   // SVG and friends have none: raw textContent is NOT evidence
    const lines = native ? cleanLines(n.innerText, hasCell(n)) : [];
    lines.src = 'innerText'; lines.nonative = !native;
    return lines;
  }
  const srcOf = () => 'innerText';
  function textOf(n) { return linesOf(n).join('\n'); }
  // Account evidence from native text: the maximal subtrees without a <select> or a live shadow host contribute their
  // innerText; a <select> contributes its selected option's label; a live shadow host fails closed. Pieces are joined
  // with a newline, never a space inside a subtree.
  function accountText(root) {
    const hasSelect = new Set();
    for (const e of root.querySelectorAll('select')) for (let p = e; p; p = parentOf(p)) { hasSelect.add(p); if (p === root) break; }
    const pieces = [];
    (function rec(n) {
      tick();
      if (n.nodeType === 3) { if (/\S/.test(n.nodeValue)) pieces.push(n.nodeValue.replace(/\s+/g, ' ').trim()); return; }
      if (n.nodeType !== 1 || SKIP.has(n.tagName)) return;
      const cs = getComputedStyle(n);
      if (!rendered_(n, cs) || cs.contentVisibility === 'hidden') return;
      if (n.tagName === 'SELECT' && !n.multiple && !(n.size > 1)) {
        pieces.push(Array.from(n.selectedOptions).map(o => o.label || o.text).join(' ')); return; }
      if (liveHosts.has(n)) throw {accountShadow: true};
      if (!hasSelect.has(n) && !shadowAnc.has(n)) { pieces.push(typeof n.innerText === 'string' ? n.innerText : ''); return; }   // no native text: nothing
      if (n.tagName === 'DETAILS' && !n.open) { for (const c of n.children) if (c.tagName === 'SUMMARY') rec(c); return; }
      for (const c of n.childNodes) rec(c);
    })(root);
    return pieces.join('\n');
  }
  function inside(anc, n) { for (let p = parentOf(n); p; p = parentOf(p)) { tick(); if (p === anc) return true; } return false; }

  let scope = null;
  const rendered = [];
  if (document.body) rendered.push(...lightEls(document.body));
  if (A.within === null) { scope = document.body; st.scope = scope ? 'ok' : 'none'; }
  else {
    const hits = rendered.filter(e => e.matches(A.within));   // the rendered composed tree only
    st.scope = hits.length === 0 ? 'none' : hits.length > 1 ? 'many' : 'ok';
    st.scope_count = hits.length;
    scope = hits[0] || null;
  }
  if (st.scope === 'none' && liveHosts.size && A.expect === null) return {...st, kind: 'shadow'};   // absence is not provable
  if (st.scope !== 'ok') return st;
  st.expect = rx.expect === null ? true : rx.expect.test(textOf(scope));
  if (rx.account === null) st.account = true;
  else {
    try { st.account = rx.account.test(accountText(scope)); }
    catch (e) { if (e && e.accountShadow) return {...st, kind: 'account_shadow'}; throw e; }
  }
  if (!A.extract || !st.expect || !st.account) return st;

  const valuesAfter = (text) => {
    const lines = text.split('\n'), vals = [];
    lines.forEach((l, i) => {
      const m = rx.value_after.exec(l);
      if (!m) return;
      const rest = l.slice(m.index + m[0].length).replace(/^[\s:|\u2013-]+/, '').trim();
      const v = rest || (i + 1 < lines.length ? lines[i + 1] : '');
      if (v && !vals.includes(v)) vals.push(v);
    });
    return vals;
  };
  const valuesOut = (vals, src) => ({kind: 'values', text_source: src, nvalues: vals.length, values: vals.slice(0, 50).map(v => cpcap(v, A.maxchars)),
                                value_bytes: vals.slice(0, 50).map(u8)});
  if ((A.within !== null || rx.row === null) && shadowAnc.has(scope)) return {...st, ...SHADOW()};   // scope or page
  if (rx.row !== null) {
    // A record is the smallest ancestor-or-self of an innermost row match that is a structural row (tr, li, article,
    // [role=row], [role=listitem]); when there is none, the smallest element whose parent has two or more element
    // children of the same tag. A grouping ancestor (it holds two or more structural rows, or the records of other
    // matches) is never a record. A match without a provable record is `unproved`. Values are read only inside the
    // record, never from a neighbour.
    const els = lightEls(scope);
    if (A.record !== null) {
      // Explicit escape hatch, no heuristics: records are the rendered elements matching --record, counted BEFORE
      // extraction with no text-based dedupe (more than one is ambiguous). A matched record that contains another
      // (non-empty) record overlaps it: nothing is subtracted or guessed, the answer is AMBIGUOUS.
      const cands = [];
      let unknownShadow = 0, unrendered = 0;
      const recEls = els.filter(e => e.matches(A.record));
      for (const e of recEls) {
        const lines = linesOf(e), t = lines.join('\n'), flat = lines.join(' | ');
        if (lines.nonative) { unrendered++; continue; }   // no native rendered text: its predicate is unknown
        if (!(t && rx.row.test(flat))) { if (shadowAnc.has(e)) unknownShadow++; continue; }   // shadow-backed: unknown
        if (shadowAnc.has(e)) return {...st, ...SHADOW()};
        if (recEls.some(x => x !== e && inside(e, x) && linesOf(x).length > 0)) return {...st, kind: 'overlap', text_source: lines.src};
        cands.push({t, flat, src: lines.src});
      }
      if (unrendered) return {...st, kind: 'unrendered'};
      if (unknownShadow) return cands.length ? {...st, kind: 'unknown_candidate'} : {...st, ...SHADOW()};
      if (cands.length === 0 && shadowAnc.has(scope)) return {...st, ...SHADOW()};   // "not found" is not provable
      if (cands.length === 1 && rx.value_after !== null) return {...st, ...valuesOut(valuesAfter(cands[0].t), cands[0].src)};
      return {...st, kind: 'rows', text_source: srcOf(cands), count: cands.length, unproved: 0,
              rows: cands.slice(0, 20).map(h => cpcap(h.flat, 300)),
              rows_cut: cands.slice(0, 20).some(h => [...h.flat].length > 300),
              row_text: cands.length === 1 ? cpcap(cands[0].flat, A.maxchars) : '',
              row_bytes: cands.length === 1 ? u8(cands[0].flat) : 0};
    }
    const inEls = new Set(els);
    const cache = new Map();
    const get = (e) => { let h = cache.get(e);
      if (!h) { const L = linesOf(e), t = L.join('\n'); h = {e, t, src: L.src, flat: L.join(' | ')}; cache.set(e, h); }
      return h; };
    const STRUCT = 'tr, li, article, [role="row"], [role="listitem"]';
    const isStruct = new Map(els.map(e => [e, e.matches(STRUCT)]));
    const kids = (p) => Array.from((p.shadowRoot || p).children).filter(c => inEls.has(c));
    const repeated = (e) => { const p = parentOf(e); if (!p || !p.children) return false;
      return kids(p).filter(c => c.tagName === e.tagName).length >= 2; };
    const matched = els.filter(e => { const h = get(e); return h.t && rx.row.test(h.flat); });
    const mset = new Set(matched), hasMatchInside = new Set();
    for (const e of matched) for (let p = parentOf(e); p; p = parentOf(p)) { tick(); if (mset.has(p)) hasMatchInside.add(p); }
    const inner = matched.filter(e => !hasMatchInside.has(e));
    const structInside = new Map();
    for (const e of els) if (isStruct.get(e)) for (let p = parentOf(e); p; p = parentOf(p)) { tick();
      structInside.set(p, (structInside.get(p) || 0) + 1); }
    // record-like: a structural row, or a repeated div/section sibling with two or more lines (a card; table cells are not). A record that holds
    // any record-like descendant is a grouping element, never a record.
    const likeInside = new Set();
    for (const d of els) {
      if (!(isStruct.get(d) || ((d.tagName === 'DIV' || d.tagName === 'SECTION') && repeated(d) && get(d).t.split('\n').length >= 2))) continue;
      for (let p = parentOf(d); p; p = parentOf(p)) { tick(); likeInside.add(p); }
    }
    const stopAt = parentOf(scope);
    const chain = (e) => { const c = []; for (let p = e; p && p !== stopAt; p = parentOf(p)) { tick(); if (inEls.has(p)) c.push(p); } return c; };
    const recOf = new Map();
    for (const m of inner) {
      const c = chain(m);
      recOf.set(m, c.find(x => isStruct.get(x)) || c.find(x => repeated(x)) || null);
    }
    const recs = new Set([...recOf.values()].filter(Boolean)), grouping = new Set();
    for (const m of inner) for (const a of chain(m)) { tick(); if (recs.has(a) && a !== recOf.get(m)) grouping.add(a); }
    const valid = new Map(); let unproved = 0, spanning = 0;
    for (const m of inner) {
      const r = recOf.get(m);
      if (!r || grouping.has(r) || likeInside.has(r)) {
        unproved++;
        if ((structInside.get(m) || 0) + (isStruct.get(m) ? 1 : 0) >= 2) spanning++;   // the match spans several rows
        continue;
      }
      valid.set(r, get(r));
    }
    const seen = new Set(), rows = [];
    for (const h of valid.values()) { const key = h.t.replace(/\s+/g, ' '); if (!seen.has(key)) { seen.add(key); rows.push(h); } }
    if (rows.some(h => shadowAnc.has(h.e)) || (rows.length === 0 && unproved === 0 && shadowAnc.has(scope))) return {...st, ...SHADOW()};
    if (rows.length === 1 && unproved === 0) {   // a same-tag competitor that holds shadow content cannot be evaluated
      const R = rows[0].e;
      if (els.some(x => x !== R && x.tagName === R.tagName && shadowAnc.has(x) && !liveHosts.has(x) && !inside(x, R) && !inside(R, x)))
        return {...st, kind: 'unknown_candidate'};
    }
    if (unproved === 0 && rows.length === 1 && rx.value_after !== null) return {...st, ...valuesOut(valuesAfter(rows[0].t), rows[0].src)};
    return {...st, kind: 'rows', text_source: srcOf(rows), count: rows.length, unproved: unproved, spanning: spanning,
            rows: rows.slice(0, 20).map(h => cpcap(h.flat, 300)),
            rows_cut: rows.slice(0, 20).some(h => [...h.flat].length > 300),
            row_text: rows.length === 1 ? cpcap(rows[0].flat, A.maxchars) : '',
            row_bytes: rows.length === 1 ? u8(rows[0].flat) : 0};
  }
  const scopeLines = linesOf(scope), text = scopeLines.join('\n'), tsrc = scopeLines.src;
  if (rx.value_after !== null) return {...st, ...valuesOut(valuesAfter(text), tsrc)};
  if (rx.grep !== null) {
    const lines = text.split('\n'), keep = new Set();
    lines.forEach((l, i) => { if (rx.grep.test(l)) { keep.add(i - 1); keep.add(i); keep.add(i + 1); } });
    const out = lines.filter((_, i) => keep.has(i)).join('\n');
    return {...st, kind: 'grep', text_source: tsrc, hit: lines.some(l => rx.grep.test(l)), text: cpcap(out, A.maxchars), total_bytes: u8(out)};
  }
  return {...st, kind: 'text', text_source: tsrc, text: cpcap(text, A.maxchars), total_bytes: u8(text)};
} catch (e) {
  if (e && e.budget) return {kind: 'budget'};
  return {kind: 'error', error: String(e && e.message || e)};
}
})()
"""

NAV_ERRORS = ("Cannot find context", "Execution context was destroyed", "Inspected target navigated",
              "context with specified id", "Cannot find default execution context")
WORK_BUDGET = int(os.environ.get("BX_READ_BUDGET", 4_000_000))  # env: tests only
MIN_BYTES = 32


@dataclass
class ReadOpts:
    url: str | None = None
    row: str | None = None
    grep: str | None = None
    within: str | None = None
    value_after: str | None = None
    record: str | None = None
    account: str | None = None
    expect: str | None = None
    max_bytes: int = 2000
    wait_ms: int = 15000
    account_grace_ms: int = 1000


def short_url(url: str) -> str:
    """Approved parts only: http(s)/ws(s) scheme + host + path, at most 80 chars. Credentials, query and fragment
    never appear; any other scheme becomes a fixed scheme-only placeholder. The full URL stays in --json data."""
    if url == "about:blank":
        return url
    try:
        u = urlsplit(url)
    except ValueError:
        return "[url]"
    if u.scheme not in ("http", "https", "ws", "wss") or not u.hostname:
        return f"{u.scheme}:…" if u.scheme.isalnum() and len(u.scheme) <= 12 else "[url]"
    host = u.hostname + (f":{u.port}" if u.port else "")
    path = "".join(ch for ch in u.path if ch.isprintable())
    out = f"{u.scheme}://{host}{path}"
    return out if len(out) <= 80 else out[:79] + "…"


def _b(text: str) -> bytes:
    return text.encode("utf-8", "replace")


def clip_bytes(text: str, budget: int, total: int | None = None) -> tuple[str, bool]:
    """Clip to `budget` UTF-8 bytes (code-point boundary) including a visible marker. `total` is the original byte
    length when `text` was already cut in the page; the marker counts the real omitted bytes."""
    raw = _b(text)
    orig = max(total or 0, len(raw))
    if orig == len(raw) and len(raw) <= budget:
        return text, False
    marker = f"…[+{orig}]"
    head = raw[:max(budget - len(_b(marker)), 0)].decode("utf-8", "ignore")
    return f"{head}…[+{orig - len(_b(head))}]", True


def fit_list(items: list[str], budget: int, per_item: int = 300) -> tuple[list[str], bool]:
    """Candidates (each at most `per_item` chars) that fit the total byte budget; flag when any were cut."""
    kept: list[str] = []
    used = 0
    cut = False
    for it in items:
        if len(it) > per_item:
            it, cut = it[:per_item] + "…", True
        size = len(_b(it)) + 1
        if used + size > budget:
            if not kept:
                it, _ = clip_bytes(it, budget)
                kept.append(it)
            cut = True
            break
        kept.append(it)
        used += size
    return kept, cut or len(kept) < len(items)


def make_args(identity: Identity, o: ReadOpts, extract: bool) -> dict:
    from .contract import COMMON_LOGIN_PATTERNS
    return {"expect": o.expect, "account": o.account, "within": o.within, "row": o.row, "grep": o.grep,
            "value_after": o.value_after, "record": o.record, "extract": extract, "budget": WORK_BUDGET,
            "maxchars": o.max_bytes + 1, "early": o.expect is not None,
            "login": [*identity.login_patterns, *COMMON_LOGIN_PATTERNS]}


async def sample(b: cdp.Browser, sid: str, args: dict, deadline: float) -> dict:
    """One page sample; retries only while the document is navigating. Deadlines shrink to the time left."""
    expr = JS.replace("__ARGS__", json.dumps(args))
    while True:
        left = max(deadline - time.monotonic(), 0.5)
        try:
            return await b.evaluate(sid, expr, timeout=min(30, left + 1), render_timeout_ms=int(min(20, left) * 1000))
        except cdp.CdpError as exc:
            msg = str(exc)
            if "terminated" in msg:
                return {"kind": "budget"}
            if any(x in msg for x in NAV_ERRORS) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
                continue
            raise


async def wait_sample(b: cdp.Browser, sid: str, identity: Identity, o: ReadOpts,
                      extract: bool) -> tuple[dict | None, Result | None]:
    """Poll samples until the guards pass. Returns (sample, None) or (None, failure Result).

    With --expect the guards start at navigation commit (readyState interactive is enough: the expectation is the
    readiness signal); otherwise the document must be complete. The account is decided at once when --expect is
    satisfied in the same sample, else after `account_grace_ms`.
    """
    args = make_args(identity, o, extract)
    start = time.monotonic()
    deadline = start + o.wait_ms / 1000
    ok_since = 0.0
    while True:
        try:
            st = await sample(b, sid, args, deadline)
        except cdp.CdpError as exc:
            return None, Result(NOT_READY, f"page not readable: {exc}")
        kind = st.get("kind")
        if kind == "usage":
            return None, Result(USAGE, st["error"])
        if kind == "budget":
            return None, Result(NOT_READY, "scan budget exhausted (reason: budget); narrow with --within",
                                {"reason": "budget"})
        if kind == "error":
            return None, Result(ERROR, f"read failed: {st['error']}")
        if kind == "shadow":
            return st, None  # build() reports it
        if kind == "account_shadow":
            return None, Result(NOT_READY, "the account cannot be proved: it may sit inside shadow DOM",
                                {"reason": "account_in_shadow_dom"}, "use: bx ab <id> -- snapshot -i")
        href = st["href"]
        if st.get("login") or identity.is_login_url(st.get("href_full", href)):  # full URL, not the clipped copy
            return None, Result(AUTH_REQUIRED, f"signed out at {short_url(href)}", {"url": href},
                                f"bx handoff {identity.slug} --reason \"sign in\"")
        now = time.monotonic()
        loaded = st["ready"] == "complete" or (args["early"] and st["ready"] != "loading")
        if not loaded:
            why = f"readyState={st['ready']}"
        elif st.get("scope") == "many":
            return None, Result(AMBIGUOUS, f"--within matches {st['scope_count']} elements; use a unique selector",
                                {"url": href, "count": st["scope_count"]})
        elif st.get("scope") == "none":
            if o.expect is None:
                return None, Result(NO_MATCH, f"--within {o.within!r} matches no element", {"url": href})
            why = "scope not found"
        elif not st.get("expect"):
            why = f"--expect /{o.expect}/ not matched"
        elif not st.get("account"):
            ok_since = ok_since or now
            if o.expect is not None or now - ok_since > o.account_grace_ms / 1000 or now > deadline:
                return None, Result(WRONG_ACCOUNT, f"expected /{o.account}/ not shown at {short_url(href)}",
                                    {"url": href}, "sign in with the right account (bx handoff)")
            await asyncio.sleep(0.05)
            continue
        else:
            return st, None
        if now > deadline:
            return None, Result(NOT_READY, f"{why} after {o.wait_ms} ms", {"url": href, "reason": "timeout"})
        await asyncio.sleep(0.025 if now - start < 2 else 0.15)


async def navigate(b: cdp.Browser, sid: str, url: str) -> str | None:
    """Page.navigate; returns the error text or None."""
    res = await b.call("Page.navigate", {"url": url}, sid, timeout=30)
    return res.get("errorText")


def build(out: dict, o: ReadOpts) -> Result:
    """Turn the page's answer into a typed, byte-bounded Result (page text is bounded; metadata is bounded apart)."""
    base = {"url": out["href"], "title": out["title"], "text_source": out.get("text_source") or "innerText"}
    if out["kind"] == "shadow":
        return Result(AMBIGUOUS, "content is inside shadow DOM", {**base, "reason": "shadow_dom"},
                      "content is inside shadow DOM; use: bx ab <id> -- snapshot -i")
    if out["kind"] == "unknown_candidate":
        return Result(AMBIGUOUS, "another candidate record cannot be evaluated (its text is partly inside shadow DOM); "
                      "uniqueness is not proved", {**base, "reason": "unknown_candidate"},
                      "narrow with --within to the one record, or use: bx ab <id> -- snapshot -i")
    if out["kind"] == "unrendered":
        return Result(AMBIGUOUS, "a candidate record has no native rendered text (for example an SVG element)",
                      {**base, "reason": "unrendered_text"},
                      "pick an HTML item container with --record, or use: bx ab <id> -- snapshot -i")
    if out["kind"] == "overlap":
        return Result(AMBIGUOUS, "the matched record contains another record; records overlap", base,
                      "records overlap; pass a --record selector that matches disjoint items")
    head = f"url={short_url(out['href'])}"
    kind, budget = out["kind"], o.max_bytes
    if kind == "values":
        vals, label, n = out["values"], f"/{o.value_after}/", out["nvalues"]
        if n == 0:
            return Result(NO_MATCH, f"no value after label {label} at {short_url(out['href'])}", base)
        if n == 1:
            val, cut = clip_bytes(vals[0], budget, out["value_bytes"][0])
            return Result(OK, val, {**base, "value": val, "truncated": cut, "total_bytes": out["value_bytes"][0]})
        kept, cut = fit_list(vals, budget)
        cands = "\n".join(f"{i}) {v}" for i, v in enumerate(kept, 1))
        return Result(AMBIGUOUS, f"{n} different values after {label}; candidates:\n{cands}",
                      {**base, "values": kept, "count": n, "truncated": cut or n > len(kept)},
                      "narrow with --row or --within")
    if kind == "rows":
        n, unproved = out["count"], out.get("unproved", 0)
        if unproved and n + unproved < 2 and not out.get("spanning"):
            return Result(NO_MATCH, f"the match at {short_url(out['href'])} has no provable record of its own "
                          f"(it sits in a grouping element)", base, "pass --record <item container css>")
        if unproved:
            kept, cut = fit_list(out["rows"], budget)
            cands = "".join(f"\n{i}) {r}" for i, r in enumerate(kept, 1))
            return Result(AMBIGUOUS, f"{unproved} match(es) without a provable record (no row, list item or repeated "
                          f"sibling holds them alone) and {n} proved; membership is not proved{cands}",
                          {**base, "rows": kept, "count": n, "unproved": unproved, "truncated": cut or out.get("rows_cut", False)},
                          "pass --record <item container css> or narrow with --within")
        if n == 0:
            return Result(NO_MATCH, f"no row matches /{o.row}/ at {short_url(out['href'])}", base)
        if n == 1:
            text, cut = clip_bytes(out["row_text"], budget, out["row_bytes"])
            return Result(OK, f"{head}\n{text}", {**base, "rows": [text], "count": 1, "truncated": cut,
                                                   "total_bytes": out["row_bytes"]})
        kept, cut = fit_list(out["rows"], budget)
        cands = "\n".join(f"{i}) {r}" for i, r in enumerate(kept, 1))
        more = f"\n(+{n - len(kept)} more)" if n > len(kept) else ""
        return Result(AMBIGUOUS, f"{n} distinct rows match /{o.row}/; candidates:\n{cands}{more}",
                      {**base, "rows": kept, "count": n, "truncated": cut or n > len(kept) or out.get("rows_cut", False)},
                      "narrow the regex or use --within")
    if kind == "grep" and not out["hit"]:
        return Result(NO_MATCH, f"no line matches /{o.grep}/ at {short_url(out['href'])}", base)
    text, cut = clip_bytes(out["text"], budget, out["total_bytes"])
    return Result(OK, f"{head}\n{text}", {**base, "truncated": cut, "total_bytes": out["total_bytes"]})


async def read_work(b: cdp.Browser, target_id: str, identity: Identity, o: ReadOpts) -> Result:
    sid = await b.attach(target_id)
    try:
        if o.url:
            err = await navigate(b, sid, o.url)
            if err:
                return Result(NOT_READY, f"navigation failed: {err}", {"url": o.url})
        st, bad = await wait_sample(b, sid, identity, o, True)
        return bad or build(st, o)
    finally:
        await b.detach(sid)


async def open_work(b: cdp.Browser, target_id: str, identity: Identity, url: str, wait_ms: int) -> Result:
    """Navigate the lease tab and wait for load. OK data has url and title."""
    sid = await b.attach(target_id)
    try:
        err = await navigate(b, sid, url)
        if err:
            return Result(NOT_READY, f"navigation failed: {err}", {"url": url})
        st, bad = await wait_sample(b, sid, identity, ReadOpts(wait_ms=wait_ms), False)
        return bad or Result(OK, "", {"url": st["href"], "title": st["title"]})
    finally:
        await b.detach(sid)
