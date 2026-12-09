"""Compact `bx ab` output: lossless snapshot lines, TOON for list-shaped results, action/batch summaries, a byte cap
and the observe delta. Pure functions (no I/O except the small state file helpers at the end).

Snapshot line (agent-browser 0.45.0 text -> compact), one node per line, indentation kept (2 spaces per level):

    - combobox "s" [expanded=false, ref=e3]: Standard      @e3 combobox s [expanded=false] = Standard
    - button "Add to cart" [ref=e4]                        @e4 button Add to cart
    - heading "Results" [level=1, ref=e1]                  @e1 heading Results [level=1]
    - generic "x" [ref=e2] clickable [cursor:pointer]      @e2 generic x [clickable, cursor:pointer]
    - StaticText "hi"                                      StaticText hi
    layout: [@ref] role [name] [[states]] [= value] [~hint]

The name is unquoted when non-empty, without leading/trailing space and without `[`, `~`, `=`, `"` (and control
characters); otherwise JSON-quoted. A value is quoted when empty, padded, starting with `"`, holding `~` or control
characters; a hint (last field) when empty, padded, starting with `"` or holding control characters. A node is the tuple
(depth, ref, role, name, states, value, hint); name/value/hint are None when absent. `parse_raw` and `parse_compact`
produce these tuples, and the tests require parse_raw(raw) == parse_compact(render_snapshot(raw)). A raw line this
parser does not understand makes `render_snapshot` return None (the caller then prints agent-browser's text unchanged).
agent-browser writes a hint as ` hint="..."` after the properties (it tells duplicate names apart).
"""
from __future__ import annotations

import difflib
import json
import math
import os
import re
from decimal import Decimal
from typing import Any

Node = tuple  # (depth, ref, role, name, states, value, hint)

_Q = r'"(?:[^"\\]|\\.)*"'
_RAW = re.compile(rf'^(?P<ind> *)- (?P<role>[^\s":]+)(?: (?P<name>{_Q}))?(?: \[(?P<props>[^\]]*)\])?'
                  rf'(?: hint=(?P<hint>{_Q}))?(?P<sfx>(?: (?:clickable|focusable)(?: \[[^\]]*\])?)*)'
                  rf'(?: hint=(?P<hint2>{_Q}))?(?P<rest>.*)$')
_SFX = re.compile(r" (clickable|focusable)(?: \[([^\]]*)\])?")
_SIMPLE = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", '"': '"', "'": "'", "\\": "\\", "/": "/"}


def _bad_plain(s: str, extra: str) -> bool:
    return (s == "" or s != s.strip() or s.startswith('"') or any(c in s for c in extra)
            or any(ord(c) < 32 or ord(c) == 127 for c in s))


def quote(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)


def unescape(q: str) -> str:
    """Decode a quoted string as agent-browser writes it: JSON escapes and Rust Debug escapes (`\\u{200d}`).
    Raises ValueError on anything else (the caller then prints the snapshot unchanged)."""
    body, out, i = q[1:-1], [], 0
    while i < len(body):
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        i += 1
        e = body[i:i + 1]
        if e in _SIMPLE:
            out.append(_SIMPLE[e])
            i += 1
        elif e == "u" and body[i + 1:i + 2] == "{":
            j = body.index("}", i)
            out.append(chr(int(body[i + 2:j], 16)))
            i = j + 1
        elif e == "u":
            cp = int(body[i + 1:i + 5], 16)
            i += 5
            if 0xD800 <= cp < 0xDC00 and body[i:i + 2] == "\\u":
                lo = int(body[i + 2:i + 6], 16)
                cp, i = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00), i + 6
            out.append(chr(cp))
        else:
            raise ValueError(f"unknown escape \\{e}")
    return "".join(out)


def parse_raw(text: str) -> list[Node] | None:
    """Tuples from agent-browser's text snapshot, or None when any line is not in its grammar. Lines that are not
    nodes continue the previous node's multi-line value (blank lines included)."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    nodes: list[list] = []
    try:
        for line in lines:
            m = _RAW.match(line)
            if not m:
                if not nodes or nodes[-1][5] is None or line.lstrip().startswith("- "):
                    return None
                nodes[-1][5] += "\n" + line
                continue
            if len(m["ind"]) % 2:
                return None
            rest, value = m["rest"], None
            if rest == ":":
                value = ""
            elif rest.startswith(": "):
                value = rest[2:]
            elif rest:
                return None
            ref, states = None, []
            for p in m["props"].split(", ") if m["props"] else []:
                if p.startswith("ref=") and ref is None:
                    ref = p[4:]
                else:
                    states.append(p)
            for word, items in _SFX.findall(m["sfx"]):
                states.append(word)
                states.extend(x for x in items.split(", ") if x)
            h = m["hint"] or m["hint2"]
            nodes.append([len(m["ind"]) // 2, ref, m["role"], unescape(m["name"]) if m["name"] else None, states, value,
                          unescape(h) if h else None])
    except (ValueError, IndexError):
        return None
    return [tuple(n) for n in nodes]


def render_node(n: Node) -> str:
    depth, ref, role, name, states, value, hint = n
    parts = [f"@{ref}"] if ref else []
    parts.append(role)
    if name is not None:
        parts.append(quote(name) if _bad_plain(name, '[~="') else name)
    if states:
        parts.append("[" + ", ".join(states) + "]")
    if value is not None:
        parts.append("= " + (quote(value) if _bad_plain(value, "~") else value))
    if hint is not None:
        parts.append("~" + (quote(hint) if _bad_plain(hint, "") else hint))
    return "  " * depth + " ".join(parts)


def parse_compact(text: str) -> list[Node]:
    nodes: list[Node] = []
    dec = json.JSONDecoder()
    for line in text.splitlines():
        if not line.strip():
            continue
        body = line.lstrip(" ")
        depth = (len(line) - len(body)) // 2
        ref = None
        if body.startswith("@"):
            tok, _, body = body.partition(" ")
            ref = tok[1:]
        role, _, body = body.partition(" ")
        name = states = value = hint = None
        if body.startswith('"'):
            name, end = dec.raw_decode(body)
            body = body[end:].lstrip(" ")
        elif body and body[0] not in "[=~":
            i = min((body.find(c) for c in "[=~" if c in body), default=len(body))
            name, body = body[:i].rstrip(" ") if i < len(body) else body, body[i:]
        sts: list[str] = []
        if body.startswith("["):
            j = body.index("]")
            sts = body[1:j].split(", ") if body[1:j] else []
            body = body[j + 1:].lstrip(" ")
        if body.startswith("="):
            body = body[1:].lstrip(" ")
            if body.startswith('"'):
                value, end = dec.raw_decode(body)
                body = body[end:].lstrip(" ")
            else:
                i = body.find("~")
                value, body = (body, "") if i < 0 else (body[:i].rstrip(" "), body[i:])
        if body.startswith("~"):
            body = body[1:]
            hint = dec.raw_decode(body)[0] if body.startswith('"') else body
        nodes.append((depth, ref, role, name, sts, value, hint))
    return nodes


def render_snapshot(text: str) -> str | None:
    nodes = parse_raw(text)
    if nodes is None:
        return None
    return "\n".join(render_node(n) for n in nodes)


# --- TOON (https://github.com/toon-format/spec, v3): the subset that JSON values need ---------------------------
# Every encoder test round-trips through the reference decoder @toon-format/toon (tests/fixtures/compact_toonref).

_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_NUMLIKE = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|-?0\d+")
_ESC = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_SPECIAL = (":", '"', "\\", "[", "]", "{", "}", "\n", "\r", "\t", ",")


def _quote_toon(s: str) -> str:
    return '"' + "".join(_ESC[c] if c in _ESC else (f"\\u{ord(c):04x}" if ord(c) < 32 else c) for c in s) + '"'


def _needs_quote(s: str) -> bool:
    return (s == "" or s != s.strip() or s in ("true", "false", "null") or _NUMLIKE.fullmatch(s) is not None
            or s.startswith("-") or any(c in s for c in _SPECIAL) or any(ord(c) < 32 or ord(c) == 127 for c in s))


def _str(s: str) -> str:
    return _quote_toon(s) if _needs_quote(s) else s


def _num(v: float | int) -> str:
    if isinstance(v, float):
        if not math.isfinite(v):
            return "null"
        if v == 0:
            return "0"
        if v == int(v):
            return str(int(v))
        return format(Decimal(repr(v)).normalize(), "f")  # shortest round-trip digits, no exponent, no rounding
    return str(v)


def _prim(v: Any) -> str:
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, (int, float)):
        return _num(v)
    return _str(str(v))


def _key(k: str) -> str:
    return k if _KEY.fullmatch(k) else _quote_toon(k)


def _is_prim(v: Any) -> bool:
    return not isinstance(v, (dict, list))


def _tabular(arr: list) -> list[str] | None:
    if not arr or not all(isinstance(x, dict) and x for x in arr):
        return None
    keys = list(arr[0])
    if any(set(x) != set(keys) for x in arr):
        return None
    if not all(_is_prim(x[k]) for x in arr for k in x):
        return None
    return keys


def _array(prefix: str, v: list, depth: int, out: list[str], row_depth: int) -> None:
    """`prefix` is the text before `[N]` on the header line (a key, or empty). Rows go at row_depth."""
    n = len(v)
    pad = "  " * depth
    if n == 0:
        out.append(f"{pad}{prefix}[0]:")
    elif all(_is_prim(x) for x in v):
        out.append(f"{pad}{prefix}[{n}]: " + ",".join(_prim(x) for x in v))
    elif (keys := _tabular(v)) is not None:
        out.append(f"{pad}{prefix}[{n}]{{{','.join(_key(c) for c in keys)}}}:")
        out.extend("  " * row_depth + ",".join(_prim(x[c]) for c in keys) for x in v)
    else:
        out.append(f"{pad}{prefix}[{n}]:")
        for x in v:
            _item(x, row_depth, out)


def _field(key: str, v: Any, depth: int, out: list[str]) -> None:
    """One `key: value` field at `depth`; nested lines go one level deeper."""
    pad = "  " * depth
    k = _key(key)
    if isinstance(v, dict):
        out.append(f"{pad}{k}:")
        for kk, vv in v.items():
            _field(kk, vv, depth + 1, out)
    elif isinstance(v, list):
        _array(k, v, depth, out, depth + 1)
    else:
        out.append(f"{pad}{k}: {_prim(v)}")


def _item(x: Any, depth: int, out: list[str]) -> None:
    pad = "  " * depth
    if isinstance(x, dict) and x:
        sub: list[str] = []
        for kk, vv in x.items():
            _field(kk, vv, depth + 1, sub)
        # the first field rides on the hyphen line; its nested lines (rows, children) stay where they are
        out.append(pad + "- " + sub[0].lstrip(" "))
        out.extend(sub[1:])
    elif isinstance(x, dict):
        out.append(pad + "-")
    elif isinstance(x, list):
        sub = []
        _array("", x, depth, sub, depth + 1)
        out.append(pad + "- " + sub[0].lstrip(" "))
        out.extend(sub[1:])
    else:
        out.append(f"{pad}- {_prim(x)}")


def toon(v: Any, typed_string: bool = False) -> str:
    """TOON text of a JSON value. A root string is quoted when plain text would decode as something else (empty,
    `null`, a number, `a: b`...) unless typed_string (the result is known to be text, like `get title`). A root empty
    object is the empty document: the caller prints a status instead of nothing."""
    if isinstance(v, str):
        return v if typed_string else _str(v)
    if isinstance(v, dict):
        out: list[str] = []
        for kk, vv in v.items():
            _field(kk, vv, 0, out)
        return "\n".join(out)
    if isinstance(v, list):
        out = []
        _array("", v, 0, out, 1)
        return "\n".join(out)
    return _prim(v)


# --- action, batch and JSON-shaped results ---------------------------------------------------------------------

DONE = "✓ Done"
JSON_SHAPED = {"eval", "get", "is", "console", "errors"}
PAGE_CHANGING = {"open", "goto", "navigate", "back", "forward", "reload", "click", "dblclick", "check", "uncheck", "fill",
                 "type", "press", "keyboard", "select", "drag", "upload", "scroll", "batch"}
# Commands whose success is a plain acknowledgement, and the keys such an acknowledgement may carry (agent-browser
# 0.45.0 JSON results). Anything else a step returns is printed.
PLAIN = {"click", "dblclick", "hover", "focus", "check", "uncheck", "drag", "scroll", "scrollintoview", "tap", "type",
         "fill", "press", "keyboard", "select", "upload", "wait", "mouse", "highlight", "frame"}
ACK_KEYS = {"clicked", "hovered", "focused", "checked", "unchecked", "scrolled", "typed", "filled", "pressed", "selected",
            "dragged", "uploaded", "tapped", "ms", "waited", "moved", "x", "y", "highlighted", "frame", "done"}
ENVELOPE = ("lifecycle", "origin", "targetId")
PAYLOAD_KEY = {"eval": "result", "network": "requests", "console": "messages", "errors": "errors"}


def is_json_shaped(args: list[str]) -> bool:
    return bool(args) and (args[0] in JSON_SHAPED or (args[0] == "network" and args[1:2] == ["requests"]))


def payload(args: list[str], data: Any) -> Any:
    """The command's own payload from agent-browser's `data` object. Only known commands collapse to one field; an
    unknown shape keeps all its fields."""
    if not isinstance(data, dict):
        return data
    d = {k: v for k, v in data.items() if k not in ENVELOPE}
    if args[:1] in (["get"], ["is"]) and len(args) > 1 and args[1] in d:
        return d[args[1]]
    key = PAYLOAD_KEY.get(args[0]) if args else None
    if key:
        extra = {k: v for k, v in d.items() if k != key}
        if extra:  # e.g. result:null + unserializable:"123n": the receipt is not a plain null
            return d
        return d.get(key) if key in d else None
    return d


def pending_of(data: Any) -> dict | None:
    """The confirmation/pending receipt of a step that did not run yet, or None."""
    if isinstance(data, dict):
        for k, v in data.items():
            if v and ("confirm" in k.lower() or "pending" in k.lower()) and k != "confirmation_id":
                return {x: y for x, y in data.items() if x not in ENVELOPE}
    return None


def is_ack(cmd: list[str], data: Any) -> bool:
    if not cmd or cmd[0] not in PLAIN:
        return False
    d = {k: v for k, v in (data or {}).items() if k not in ENVELOPE} if isinstance(data, dict) else None
    return d is not None and set(d) <= ACK_KEYS and all(not isinstance(v, (dict, list)) for v in d.values())


class Reply:
    """status lines (never cut: an outcome must stay readable at any --max-bytes), payload lines (budgeted, marker
    included) and `keep` lines: recovery lines bx itself generated (fold directory, full-view command, clip notices).
    Protection follows who produced a line, never its text: everything derived from the page is clippable."""

    def __init__(self) -> None:
        self.status: list[str] = []
        self.body: list[str] = []
        self.keep: list[str] = []
        self.done = self.pending = self.failed = 0  # batch steps, tracked separately

    def render(self, max_bytes: int | None) -> str:
        head = "\n".join(self.status)
        body = "\n".join(self.body)
        keep = "\n".join(self.keep)
        tail = [keep] if keep else []
        if not max_bytes:
            return "\n".join(x for x in (head, body, *tail) if x)
        room = max_bytes - len(head.encode()) - (1 if head else 0) - (len(keep.encode()) + 1 if keep else 0)
        total = len(body.encode())
        if total <= room:
            return "\n".join(x for x in (head, body, *tail) if x)
        marker = lambda n: f'… [+{n} bytes; read-only: snapshot -i -s "css" or get text "css"; or raise --max-bytes]'
        cut_room = max(room - len(marker(total).encode()) - 1, 0)
        cut = body.encode()[:cut_room].decode("utf-8", errors="ignore")
        nl = cut.rfind("\n")
        if nl > 0:
            cut = cut[:nl]
        dropped = total - len(cut.encode())
        return "\n".join(x for x in (head, cut, marker(dropped), *tail) if x)


def value_text(cmd: list[str], value: Any) -> str:
    """TOON text of a payload; branches on the TYPE so empty text and an empty object stay distinct."""
    if isinstance(value, dict) and not value:
        return "(empty object)"
    if isinstance(value, str) and value == "":
        return '""'
    return toon(value, typed_string=cmd[:1] == ["get"])


def render_batch(commands: list[list[str]], steps: list[dict]) -> Reply:
    """`OK n/n` only when every step completed. Completed, pending (parked for confirmation) and failed steps are
    counted separately (reply.done / .pending / .failed). Numbered engine warnings always print; completed steps
    print their payload unless it is a plain acknowledgement. Commands come from the request (the engine may omit
    them)."""
    r = Reply()
    for i, s in enumerate(steps, 1):
        cmd = commands[i - 1] if i - 1 < len(commands) else (s.get("command") or [])
        label = " ".join(cmd[:2])
        if s.get("warning"):
            r.status.append(f"⚠ {i} {label}: {s['warning']}")
        if not s.get("success"):
            r.failed += 1
            r.status.append(f"✗ {i} {label}: {s.get('error')}")
            continue
        res = s.get("result")
        pend = pending_of(res)
        if pend is not None:
            r.pending += 1
            r.status.append(f"⏸ {i} {label}: NOT run, waiting for confirmation ({toon(pend).replace(chr(10), ', ')})")
            continue
        r.done += 1
        if is_ack(cmd, res):
            continue
        if cmd[:1] == ["snapshot"] and isinstance(res, dict) and isinstance(res.get("snapshot"), str):
            text = render_snapshot(res["snapshot"]) or res["snapshot"].rstrip("\n")
        else:
            text = value_text(cmd, payload(cmd, res))
        r.body.append(f"{i}: {text}" if "\n" not in text else f"{i}:\n{text}")
    n = max(len(commands), len(steps))
    unrun = n - len(steps)
    if unrun > 0:
        r.status.append(f"✗ {len(steps) + 1}..{n}: not run")
    ok = r.done == n and not (r.pending or r.failed or unrun)
    r.status.insert(0, f"OK {r.done}/{n}" if ok else f"FAIL {r.done}/{n}")
    return r


# --- observe -------------------------------------------------------------------------------------------------

def observe(prev: dict | None, key: dict, proj: str, cur: dict, quiet: bool = True) -> tuple[list[str], list[str], dict]:
    """(status lines, body lines, state to store) for the view after a page-changing command.

    prev: stored {"key", "proj", "url", "title", "lines"} or None. key identifies lease, session, browser instance
    and lease tab; proj is the snapshot projection ("-i" for observe; a snapshot taken another way is another
    projection). cur: {"url", "title", "lines"}, one coherent sample. quiet: the page stopped changing.

      baseline                             | result                         | prints
      -------------------------------------+--------------------------------+---------------------------------------
      absent                               | -                              | full snapshot (url, title, all lines)
      other key (instance, lease, tab)     | stale                          | full snapshot
      other projection (mode or scope)     | not comparable                 | full snapshot
      same key and projection              | a node moved or was reordered  | full snapshot
      same key and projection              | delta text >= full text        | full snapshot
      same key and projection              | shorter delta                  | url/title if changed, ordered `- `/`+ `
                                           |                                | lines with their indentation
      same key and projection              | nothing changed                | "no change yet" (page idle)
    If the page was still changing (not quiet) a status line `pending` is printed too, and "no change yet" is not.
    Every outcome stores `cur`.
    """
    new = {"key": key, "proj": proj, "url": cur["url"], "title": cur["title"], "lines": cur["lines"]}
    status = [] if quiet else ["pending: the page was still changing after the wait; run `snapshot -i` for the settled view"]
    full = [f"url: {cur['url']}", f"title: {cur['title']}", *cur["lines"]]
    if not prev or prev.get("key") != key or prev.get("proj") != proj:
        return status, full, new
    old = [x for x in prev.get("lines", []) if not x.startswith("~folded ")]  # a running summary, not page content
    now = [x for x in cur["lines"] if not x.startswith("~folded ")]
    if len(old) * len(now) > 4_000_000:
        return status, full, new
    removed, added = [], []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, now, autojunk=False).get_opcodes():
        if tag != "equal":
            removed += old[i1:i2]
            added += now[j1:j2]
    if set(removed) & set(added):  # the same line left and came back: a move or reorder
        return status, full, new
    head = []
    if prev.get("url") != cur["url"]:
        head.append(f"url: {_path(prev.get('url'), cur['url'])}")
    if prev.get("title") != cur["title"]:
        head.append(f"title: {cur['title']}")
    delta = head + [f"- {x}" for x in removed] + [f"+ {x}" for x in added]
    if not delta:
        return status, ([] if not quiet else ["no change yet"]), new
    if len("\n".join(delta).encode()) >= len("\n".join(full).encode()):
        return status, full, new
    return status, delta, new


def _path(old: str | None, new: str) -> str:
    m = re.match(r"^(\w+://[^/]+)(/.*)?$", new or "")
    o = re.match(r"^(\w+://[^/]+)", old or "")
    if m and o and m.group(1) == o.group(1):
        return m.group(2) or "/"
    return new


def load_state(path) -> dict | None:
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def store(path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)
