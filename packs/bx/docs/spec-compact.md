# bx v2: compact interaction output and realistic flows (spec addendum)

Status: contract for compact interaction output, an addendum to [spec.md](spec.md).

## Goal

Minimize the total tokens an agent spends per **completed** browsing task: the commands it writes plus the output it reads, summed over every call, with no loss of the information needed to act correctly. Status reads are already compact (`bx read`). This covers browsing and interaction through `bx ab`.

Measured earlier (agent-browser 0.45.0, a small shop page): `snapshot -i` 737 B (each line `- role "name" [ref=eN]`), `--json snapshot -i` 2,024 B, `diff snapshot` 284 B but it drops the refs, `--observe` does not exist in 0.45.0, and every action prints `✓ Done`. AXI's idea worth taking: TOON (compact tabular notation) for list-like results and one call that both acts and observes.

## Decisions

1. Keep agent-browser 0.45.0 as the engine. bx changes only what the agent sees and how many calls it needs. The `bx ab` allowlist and lease binding stay as they are.
2. Compact output is the default for `bx ab` text output. `bx ab SEL --raw -- ...` prints agent-browser's output unchanged. `--json` (inside the agent-browser args) also passes through unchanged.
3. Act-and-observe and its default are decided by measurement (see Evaluation). Ship it behind `--observe` (and `BX_AB_OBSERVE=1`) first.

## Compact rendering (`bxlib/compact.py`)

- **Snapshot.** One line per node, indentation kept for nesting: `@e6 link Home`, `@e3 heading Results [level=1]`, `@e10 checkbox "Gift wrap" [checked=false]`, `@e9 combobox = Standard ~name:s`, `@e13 button "Add to cart" ~in:Blue mug $12`. Rules: ref first as `@eN`; role; the accessible name unquoted when it has no leading or trailing space, no `[`, `~`, `=` or `"` and is non-empty, otherwise JSON-quoted; states and properties in `[...]` without `ref=`; the combobox value as `= value`; the hint as `~hint`. Lines without a ref keep their role and name. The rendering must be lossless: a parser in the tests turns compact output back into (depth, ref, role, name, states, value, hint) tuples equal to those parsed from agent-browser's own output, on every fixture.
- **Actions.** `✓ Done` becomes `OK`. A batch prints `OK n/n` plus only the outputs that are not `✓ Done` (each prefixed with its step number); a failed step prints its index and error.
- **JSON-shaped results** (`eval`, `get`, `is`, `console`, `errors`, `network requests`): bx requests `--json` from agent-browser internally, drops the envelope (`success`, `lifecycle`, `origin`) and renders `data.result` (or the command's payload) as TOON: an array of uniform objects becomes a table `[N]{k1,k2}:` followed by one comma-separated row per item (TOON quoting rules); scalars print plainly; other shapes use TOON's indented object form. Write a small encoder in `compact.py` (no new dependency) and test it against examples from the TOON spec. Errors keep agent-browser's message.
- **Cap.** Default `--max-bytes 12000` on compact output (UTF-8 safe), with an explicit `… [+N bytes; scope with -s "css" or pass --max-bytes]` marker. `--raw` is uncapped.

## Act-and-observe (`--observe`)

- After a page-changing command (`open`, `goto`, `navigate`, `back`, `forward`, `reload`, `click`, `dblclick`, `check`, `uncheck`, `fill`, `type`, `press`, `keyboard`, `select`, `drag`, `upload`, `scroll`, `batch`), bx runs `snapshot -i` and prints only the change against the last snapshot it saw for this lease and session: `url: <path>` and `title: <text>` when they changed, then `+ <compact line>` and `- <compact line>` (refs included; unchanged lines omitted). No prior snapshot: print the full compact snapshot. If the delta is longer than the full snapshot: print the full snapshot. Store the last compact snapshot in the lease state dir (mode 600), keyed by lease, session and browser instance; any explicit `snapshot` also updates it.
- `batch` with `--observe` prints one delta after the last step.

## SKILL.md

Teach the efficient loop in at most 8 lines: `bx open`, then `bx ab SEL -- snapshot -i` once, then act with refs, using `--observe` (or the default if measurements support it) instead of re-snapshotting; use `batch` for several form fields; use `eval` returning arrays for extraction (TOON output); `--raw` only when debugging.

## Evaluation design (the harness is published later)

Fixtures are realistic multi-step web apps (a large nav, a footer, 40+ list items, forms with validation, a modal, pagination) served locally. Required flows:

1. **Shop checkout.** Search "mug", open the cheapest result, add it to the cart, set quantity 2, check out (name, email, shipping select, gift checkbox), place the order and report the order number.
2. **Admin edit.** Filter users by role, paginate to a named user, open the edit modal, change the role, save, confirm the toast and the updated row.
3. **Wizard with recovery.** Submit a form with an invalid email, read the validation error, fix it, continue through 3 steps (one file upload), confirm the summary.
4. **Docs research.** On a docs site with a long sidebar (200+ links), find a configuration value that is only on a page two links deep and report it.
5. **Extraction.** From a 60-row product grid, return name and price of all items under a price threshold.

Conditions: raw agent-browser (expert best practice: `snapshot -i`, refs, batch), chrome-devtools-axi 0.1.46 (best practice: its combined commands, `run`), `bx ab --raw`, `bx ab` compact, `bx ab` compact with `--observe`.

Two measurements:
- **A. Scripted expert trajectories** (deterministic, 10 rounds): per flow and condition, correctness, number of calls, bytes and o200k tokens of commands written plus outputs read, p50 and p95 wall time.
- **B. Agent in the loop** (the realistic number): a pi agent on a small, cheap model, given only that condition's instructions and the task in natural language, with 3 repeats per flow and condition on flows 1, 2 and 4. Record success (checked against the fixture's server-side state, not the agent's claim), total input and output tokens from pi's own session usage, turns and wall time. Use the same model and thinking level for every condition.

Report a table per measurement and a decision: whether `--observe` becomes the default and which compact defaults to keep.
