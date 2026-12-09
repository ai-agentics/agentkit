"""Landmark folding for compact `snapshot -i`: print the main region, fold the other landmarks into one line each.

A page whose interactive snapshot is large and that has exactly one rendered main region is shown as

    <interactive snapshot of main (`snapshot -i -s <main selector>`)>
    <regions with at most 3 refs (a header search box) and refs that no region covers, inline>
    ~folded 248 of 330 lines; full view: bx ab ai --full-page --max-bytes 9000 -- snapshot -i
    ~nav "Docs sidebar" 212 links, 3 buttons -> bx ab ai -- snapshot -i -s "#sidebar"

How it is decided (the full snapshot is always taken first, alone; a small page costs exactly one `snapshot -i`):

  | condition                                                              | result              |
  | agent passed -s/--selector, --raw, --json, or bx --full-page          | full (never folds)  |
  | full snapshot <= --fold-min lines (default 80)                         | full, no scoped call|
  | not exactly one rendered main, or a region without a unique selector   | full                |
  | the fold would hide fewer than 20 lines, or hides no region            | full                |
  | a printed or advertised ref is missing from the last full snapshot     | full                |
  | otherwise                                                              | folded              |

Landmarks come from one `eval` (rendered header/banner, nav, aside, footer/contentinfo, search, labelled
section/region outside main; outermost only) with a unique CSS selector each (id, else the shortest unique tag path,
verified in the page). Each is then scoped with `snapshot -i -s`, and counts, inline/folded choice and coverage come
from the ENGINE's refs, not from DOM guesses: a ref of the full snapshot that is in no folded region and not in main
stays inline. The sequence ends with an unscoped `snapshot -i`, so agent-browser's ref map and its `diff snapshot`
baseline are those of the whole page. The directory and the expand commands are reserved before main is clipped.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

FOLD_MIN = 80
MIN_HIDDEN = 20
SMALL = 3  # regions with at most this many interactive elements stay unfolded

REGIONS_JS = r"""(() => {
  const vis = e => { if (!e.getClientRects().length) return false; const s = getComputedStyle(e);
    return s.visibility !== 'hidden' && s.display !== 'none'; };
  const INTER = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[contenteditable=""],' +
    '[contenteditable=true],[role=button],[role=link],[role=checkbox],[role=radio],[role=tab],[role=menuitem],' +
    '[role=switch],[role=textbox],[role=combobox],[tabindex]:not([tabindex="-1"])';
  const esc = s => CSS.escape(s);
  const uniq = (sel, el) => { try { const m = document.querySelectorAll(sel); return m.length === 1 && m[0] === el; }
    catch (e) { return false; } };
  const seg = e => { let s = e.tagName.toLowerCase(); const p = e.parentElement;
    if (p) { const same = [...p.children].filter(c => c.tagName === e.tagName);
      if (same.length > 1) s += ':nth-of-type(' + (same.indexOf(e) + 1) + ')'; } return s; };
  const selOf = e => {
    if (e.id && uniq('#' + esc(e.id), e)) return '#' + esc(e.id);
    const segs = []; let cur = e;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
      if (cur.id && uniq('#' + esc(cur.id), cur)) { segs.unshift('#' + esc(cur.id)); break; }
      segs.unshift(seg(cur)); cur = cur.parentElement; }
    for (let k = 1; k <= segs.length; k++) { const s = segs.slice(-k).join(' > '); if (uniq(s, e)) return s; }
    return null; };
  const kindOf = e => { const t = e.tagName.toLowerCase(), r = e.getAttribute('role');
    if (r === 'link' || (t === 'a' && e.hasAttribute('href'))) return 'links';
    if (t === 'button' || r === 'button' || t === 'summary' ||
        (t === 'input' && ['submit', 'button', 'reset', 'image'].includes(e.type))) return 'buttons';
    return 'fields'; };
  const count = els => { const c = {links: 0, buttons: 0, fields: 0}; els.forEach(e => c[kindOf(e)]++); return c; };
  const inter = root => [...root.querySelectorAll(INTER)].filter(vis);
  const label = e => { const a = e.getAttribute('aria-label'); if (a) return a.trim();
    const l = e.getAttribute('aria-labelledby');
    if (l) return l.split(/\s+/).map(i => (document.getElementById(i) || {}).textContent || '').join(' ').trim();
    return ''; };
  const top = e => !e.closest('article,aside,main,nav,section');
  const mains = [...document.querySelectorAll('main,[role=main]')].filter(vis);
  const main = mains.length === 1 ? mains[0] : null;
  const defs = [['banner', 'header,[role=banner]', e => e.matches('[role=banner]') || top(e)],
    ['nav', 'nav,[role=navigation]', () => true], ['aside', 'aside,[role=complementary]', () => true],
    ['footer', 'footer,[role=contentinfo]', e => e.matches('[role=contentinfo]') || top(e)],
    ['search', '[role=search],search', () => true],
    ['region', 'section[aria-label],section[aria-labelledby],[role=region][aria-label],[role=region][aria-labelledby]',
      () => true]];
  const found = [];
  defs.forEach(([kind, q, ok]) => document.querySelectorAll(q).forEach(e => {
    if (vis(e) && ok(e) && !found.some(f => f.el === e)) found.push({kind, el: e}); }));
  if (main) found.push({kind: 'main', el: main});
  found.sort((a, b) => (a.el.compareDocumentPosition(b.el) & 4) ? -1 : 1);
  const kept = [];
  found.forEach(f => {
    if (f.kind !== 'main' && main && (main.contains(f.el) || f.el.contains(main))) return;
    if (kept.some(k => k.el.contains(f.el))) return;
    kept.push(f); });
  const regions = kept.map(f => ({kind: f.kind, label: label(f.el), sel: selOf(f.el), ...count(inter(f.el))}));
  regions.forEach(r => r.total = r.links + r.buttons + r.fields);
  const inside = new Set(); kept.forEach(f => inter(f.el).forEach(e => inside.add(e)));
  const out = count(inter(document.body).filter(e => !inside.has(e)));
  return {mains: mains.length, regions, outside: out};
})()"""



REF = re.compile(r"^\s*@(e\d+) (\S+)")
LINK, BUTTON = {"link"}, {"button"}
FIELDS = {"textbox", "searchbox", "combobox", "checkbox", "radio", "switch", "slider", "spinbutton", "listbox", "option"}


@dataclass
class Region:
    kind: str
    label: str
    sel: str | None
    total: int = 0  # DOM hint only; the real counts come from the engine's own snapshot of the region


def parse(value) -> list[Region] | None:
    """Landmark regions in page order from the eval result; None for an unexpected shape or a page without exactly one
    rendered main."""
    try:
        if value.get("mains") != 1:
            return None
        return [Region(r["kind"], r.get("label") or "", r.get("sel"), int(r.get("total", 0))) for r in value["regions"]]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def plan(regions: list[Region] | None) -> list[Region] | None:
    """The regions to scope (main included), or None when folding is impossible: no single main, or a region that holds
    interactive elements has no unique selector."""
    if not regions:
        return None
    mains = [r for r in regions if r.kind == "main"]
    if len(mains) != 1 or not mains[0].sel:
        return None
    if any(not r.sel and r.total for r in regions):
        return None
    if len(regions) < 2:
        return None
    return [r for r in regions if r.sel]


def refs_of(lines: list[str]) -> list[tuple[str, str]]:
    """(ref, role) of every ref-bearing line."""
    out = []
    for line in lines:
        m = REF.match(line)
        if m:
            out.append((m.group(1), m.group(2)))
    return out


def counts(lines: list[str]) -> str:
    n = {"links": 0, "buttons": 0, "fields": 0, "controls": 0}
    for _, role in refs_of(lines):
        n["links" if role in LINK else "buttons" if role in BUTTON else "fields" if role in FIELDS else "controls"] += 1
    return ", ".join(f"{v} {k if v != 1 else k[:-1]}" for k, v in n.items() if v)


def quote(sel: str) -> str:
    return f'"{sel}"' if not any(c in sel for c in '"$`\\') else shlex.quote(sel)


def _bytes(lines: list[str]) -> int:
    return sum(len(x.encode()) + 1 for x in lines)


@dataclass
class View:
    lines: list[str]  # everything, data then `keep` (what a baseline stores)
    proj: str
    keep: list[str]  # bx-generated recovery lines: the directory and clip notices; the reply never clips these


def build(regions: list[Region], scoped: dict[str, list[str]], full: list[str], prefix: str, budget: int,
          min_lines: int = FOLD_MIN) -> View | None:
    """The folded view, or None (print the full snapshot).

    regions: plan() output; scoped: selector -> lines of `snapshot -i -s <selector>`; full: lines of the final unscoped
    snapshot, the authority for refs. Coverage comes from actual refs: a ref of the full snapshot that is in no
    advertised folded region and not in main stays visible inline. Every printed ref must exist in `full`.
    budget: bytes the reply body may use; the directory and the expand commands are reserved before main is clipped.
    """
    if len(full) <= min_lines:
        return None
    full_refs = {r for r, _ in refs_of(full)}
    inline: list[str] = []
    folded: list[tuple[Region, list[str]]] = []
    entries: list[str] = []
    main_lines: list[str] = []
    main_sel = ""
    shown: set[str] = set()
    for reg in regions:
        lines = scoped.get(reg.sel or "")
        if lines is None:
            return None
        refs = [r for r, _ in refs_of(lines)]
        if reg.kind == "main":
            main_lines, main_sel = lines, reg.sel
            shown.update(refs)
            entries.append(f"{reg.sel}:inline")
        elif not refs:
            continue
        elif len(refs) <= SMALL:
            inline += lines
            shown.update(refs)
            entries.append(f"{reg.sel}:inline")
        else:
            folded.append((reg, lines))
            entries.append(f"{reg.sel}:folded")
    if not folded:
        return None
    covered = set(shown)
    for _, lines in folded:
        covered.update(r for r, _ in refs_of(lines))
    if not (covered | shown) <= full_refs:  # a printed or advertised ref the engine's last snapshot no longer has
        return None
    orphans = [line for line in full if (m := REF.match(line)) and m.group(1) not in covered]
    entries.append("outside:inline" if orphans else "outside:none")
    shown_n = len(main_lines) + len(inline) + len(orphans)
    if len(full) - shown_n < MIN_HIDDEN:
        return None
    full_bytes = _bytes(full)
    directory = [f"~folded {len(full) - shown_n} of {len(full)} lines; full view: {prefix_with(prefix, f'--full-page --max-bytes {full_bytes + 300}')} -- snapshot -i"]
    for reg, lines in folded:
        label = f' "{reg.label}"' if reg.label else ""
        directory.append(f"~{reg.kind}{label} {counts(lines)} -> {prefix} -- snapshot -i -s {quote(reg.sel)}")
    # budget: the directory (with the full-view command) first, then data: small regions and uncovered refs share what
    # main leaves, main gets the rest; whatever does not fit is clipped, never the directory
    room = budget - 400
    dir_lines = list(directory)
    while len(dir_lines) > 1 and _bytes(dir_lines) > room // 2:
        dir_lines.pop()
    if len(dir_lines) < len(directory):
        dir_lines.append(f"~{len(directory) - len(dir_lines)} more regions folded; use the full view command above")
    room -= _bytes(dir_lines)
    extra = inline + orphans
    notice = 260  # a clip notice
    if _bytes(main_lines) + _bytes(extra) + notice > room:
        extra_allow = max(room // 2, room - _bytes(main_lines)) - notice
        kept_extra = _clip(extra, extra_allow)
        extra_out = kept_extra
        clip_extra = ([f"~clipped {len(extra) - len(kept_extra)} more inline lines; "
                       "use the full view command below"] if len(kept_extra) < len(extra) else [])
        room -= _bytes(extra_out) + _bytes(clip_extra)
    else:
        extra_out, clip_extra = extra, []
        room -= _bytes(extra)
    kept = _clip(main_lines, room - notice) if _bytes(main_lines) > room else list(main_lines)
    notices = list(clip_extra)
    if len(kept) < len(main_lines):
        need = _bytes(main_lines) + 300
        notices.append(f"~main clipped, {len(main_lines) - len(kept)} more lines: "
                       f"{prefix_with(prefix, f'--max-bytes {need}')} -- snapshot -i -s {quote(main_sel)}")
    keep = notices + dir_lines
    return View(kept + extra_out + keep, "-i fold " + "|".join(entries), keep)


def _clip(lines: list[str], room: int) -> list[str]:
    out: list[str] = []
    for line in lines:
        if _bytes(out) + len(line.encode()) + 1 > room:
            break
        out.append(line)
    return out


def prefix_with(prefix: str, option: str) -> str:
    """`bx ab ai --lease x` + an option placed before the `--` that the caller appends."""
    return f"{prefix} {option}"
