---
name: bx
description: >
  Reads and drives signed-in Chrome profiles by email identity with the bx CLI: typed page reads (status checks
  in one call), background tab leases, human sign-in handoff, agent-browser interaction, Lighthouse and trace audits.
  Use for "check the status on the site", "open the dashboard as <account>", "sign in needed", "audit page speed".
---

# Objective

Role: leaf

Use `bx` to work in a browser profile that stays signed in. `bx` starts the browser invisibly, gives your run its own tab (a lease), and answers reads with a typed status.

# Running bx

Call `bx` by the path your harness gives you:

| Harness | Command |
|---|---|
| Claude Code (plugin) | `bx` (the plugin's `bin/` is on PATH) |
| Copilot CLI | `<skill base dir>/../../bin/bx` (the skill base is the folder holding this file) |
| pi or `ak` | `~/.local/bin/bx` (created by `ak link`) |

Needs macOS, Python 3.12 through `uv`, and Chrome, Canary or Chromium. Run `bx doctor` if anything is missing.

# First run (no identity yet)

`bx ids` says `no registry` or lists nothing. Ask the human which email to use and whether it is `personal`, `work` or `ai` (a dedicated agent account). Then:

1. `bx add personal --email you@example.com --default` (placeholder email: use theirs). Options: `--app chrome|canary|chromium|/abs/App.app`, `--port N`, `--profile-dir DIR`, `--cls`, `--alias A`. It picks a free port and a fresh private profile dir, and refuses clashes, Chrome's default data dir and a profile dir that already holds someone's browser profile (`--adopt` only if the human asks).
2. `bx open personal https://example.com/orders` (placeholder URL: use the real target). This starts the browser invisibly and opens your lease tab. `bx up` alone starts the browser but creates no lease, so `handoff` has nothing to wait on yet.
3. If the answer is `AUTH_REQUIRED`: `bx handoff personal --reason "sign in to example.com"`. It notifies the human with `kabu send`, or with `BX_NOTIFY_CMD` if set. If no notifier is installed, say so in the chat, ask the human to sign in, then `bx read` again. The profile stays signed in afterwards.
4. When finished, run `bx release personal`. For `personal` and `work` also run `bx down personal`: while a browser has a debug port open, any local process can drive it.

Removing an identity is separate: `bx rm SLUG` (the human's call). It refuses while that browser runs unless `--force`, never kills the browser and never deletes the profile.

# Workflow

```mermaid
flowchart LR
  A[bx ids] --> B[bx read personal https://example.com/orders --row Order 1042]
  B -->|AUTH_REQUIRED| C[bx handoff personal] --> B
  B -->|needs clicks or fills| D[bx ab personal -- open, then snapshot -i, then click @e3]
  D --> E[bx release personal]
```

1. Run `bx ids`. Pick the identity by slug, email or alias; the examples below use the slug `personal`.
2. For a fact on a page, run `bx read personal https://example.com/orders --row "Order 1042"` (a table row or list item), `--grep "regex"` (matching lines), or neither (page text, 2000 bytes). Add `--value-after "^Paperback\b"` to get the value of a label inside the row or page: the text after it on the same line, else the next line (`OK In review`). Add `--account "regex"` (for example the account email) to return `WRONG_ACCOUNT` unless the page shows it; it is checked before any value. When a site splits one item across rows or tables, pass `--record "css"` with the item container (records are the elements matching it; `--row` picks one). Add `--account-grace-ms N` when the account renders late and you gave no `--expect`. Add `--expect "regex"` when the page renders late. Add `--within "css"` to limit the scope.
3. For clicks, fills and snapshots, run `bx ab personal -- open https://example.com/admin`, then `bx ab personal -- snapshot -i` once, then act with its refs (`bx ab personal -- click @e3`, `bx ab personal -- fill @e5 "Ada"`); everything after `--` goes to agent-browser, bound to your lease tab. Refs belong to one document: after `open`, `back`, `reload` or a click that navigates, run `snapshot -i` again and use the new refs (a stale one fails with `Unknown ref`). Output is compact (`@e3 link Home`, `OK` for an action).
   - A big page is folded: `snapshot -i` prints the main region plus one `~nav "Docs sidebar" 212 links -> bx ab personal -- snapshot -i -s "#sidebar"` line per other landmark; run that command to expand one, or the `full view:` command on the `~folded` line for everything (`--fold-min N` sets the size, default 80 lines). Refs stay valid across folded, scoped and full snapshots.
   - Add `--observe` before `--`, as in `bx ab personal --observe -- click @e3` (or `BX_AB_OBSERVE=1`) to see only what changed after a page-changing action (`url:`, `title:`, `+`/`-` lines; the full view when a delta cannot say it) instead of re-snapshotting. It waits for the page to settle; `no change yet` means idle (slow page: `--settle-ms N`), `pending:` means still changing, `view unavailable` means the action ran: run `snapshot -i`, never repeat the action.
   - Use `bx ab personal -- batch "fill @e1 Ada" "fill @e2 ada@example.com"` for several form fields: one call, `OK n/n`.
   - Use `bx ab personal -- eval "[...document.querySelectorAll('tr')].map(r=>({id:r.id,name:r.cells[1].textContent}))"` for extraction: an array of objects prints as a TOON table.
   - The whole reply is budgeted at 12000 bytes (`--max-bytes N`; failures and statuses are always shown); scope with read-only `bx ab personal -- snapshot -i -s "#orders"` or `get text "#orders"`. A batch step waiting for confirmation is `⏸ ... NOT run`. `--raw` prints agent-browser's output unchanged: debugging only.
4. When `read` or `open` returns `AUTH_REQUIRED`, run `bx handoff personal --reason "sign in to the admin console"`. It notifies the human once and waits (300 s by default, `--wait 120` to change) until the tab leaves the sign-in URL. Add `--success "regex"` or `--account "regex"` for stronger proof. A tab that is not on a sign-in URL needs one of them. The wait does not lock the lease. Add `--focus` only when the human must see the window.
5. For speed: `bx lh personal https://example.com/admin` (Lighthouse score) and `bx trace personal https://example.com/admin` (trace insights).
6. When done, run `bx release personal` (`--close` also closes your tab).

# Rules and checklists

- Branch on the exit code (0 means success). For `open`, `read`, `handoff`, `release`, `up`, `down`, `lh` and `trace` the first word of the output is a status code; add `--json` when a script parses it. `ids` and `status` print one record per line starting with the slug, and `bx ab` prints compact page lines, values or `OK` from agent-browser; read those for content, not for a status word.
- `WRONG_ACCOUNT`: the page shows another account. Run `bx handoff personal` so the human signs in with the right one.
- `NO_MATCH`: nothing matched. Do not guess. `AMBIGUOUS`: several rows matched, or a match has no provable row of its own. Read the candidates, then narrow the regex or add `--within`.
- `NOT_READY`: the page or `--expect` did not finish. Retry with a larger `--wait-ms`.
- `WRONG_IDENTITY`, `PORT_CONFLICT`, `RUNNING_NO_CDP`: the browser on that port is not the identity's. Stop and report. Never kill or relaunch it, and never run `pkill`, `killall` or `open -a` on a browser.
- `LEASE_GONE`: the browser restarted or the tab closed. Run `bx open personal https://example.com/admin` to start a new lease tab.
- `POLICY_DENIED`: a work identity needs `bx up personal --confirm` from the human's approval. `bx down` of an `always` identity needs `--force`.
- `bx read personal --row "Order 1042"` (no URL) continues on your lease tab; after a browser restart it returns `LEASE_GONE`. `read` with a URL, or `open`, renews the tab and says so. `--within` must match one element. `--max-bytes` (at least 32) limits page text; `--grep` cannot be combined with `--row` or `--value-after`.
- `bx read` answers light-DOM pages. Content inside shadow DOM returns `AMBIGUOUS` with reason `shadow_dom`: use `bx ab <id> -- snapshot -i`.
- Regexes are JavaScript regexes and case-insensitive. Use `--json` when a script parses the output.
- Each agent or terminal session gets its own lease automatically (harness session id, else terminal session, else agent process). If bx says it cannot tell which session this is (`USAGE`, hint `BX_RUN`), set `BX_RUN=<a name unique to you>` and retry. Set it also to share one lease between sessions on purpose.
- Use only your own lease tab. Pass `--lease NAME` to keep several tabs. Do not use `bx focus` unless the human asks.
- `ab` needs agent-browser 0.45.0 (on PATH, or through `bunx`). `bx ab` takes tab-local commands only (open, click, fill, type, press, snapshot, get, find, eval, wait, screenshot and similar). It refuses everything else, including `tab`, `session`, `close`, `connect` and any option before the command. `DEP_MISSING` names what is absent.
- `lh` and `trace` attach to a browser that already runs. Run `bx up personal` first.

# Validation

Run `bx doctor`: expect `0 errors`. Run `bx status personal`: expect `state=ready exe=ok data_dir=match`.

# Output

Report the status code of the last command, the fact you read (quote it), and which identity and lease you used. Say plainly when you stopped on `WRONG_IDENTITY`, `PORT_CONFLICT`, `RUNNING_NO_CDP` or `POLICY_DENIED`.
