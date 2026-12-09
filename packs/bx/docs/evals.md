# bx evaluation summary

These are descriptive results from small studies on synthetic local pages. They do not rank tools in general. The harness that produced them is not part of 0.1.0 and will be published later; raw run data is not shipped.

## Setup

- Tools compared: agent-browser 0.45.0, chrome-devtools-axi 0.1.46, the official `chrome-devtools` CLI (chrome-devtools-mcp 1.15.0), Lighthouse 13.7.0, and bx.
- Every run used a disposable profile, temporary `BX_CONFIG` and `BX_STATE`, loopback fixtures and ports 9600-9649. No real profile or account was touched.
- Tokens are o200k estimates of the command text and output, or the model's reported usage for the agent runs.

## 1. Typed reads (one expert command sequence per task)

Four tasks on a bookshelf fixture (a delayed-render edition status, a signed-out redirect, duplicate titles, a wrong account), ten repetitions each, cold and warm session: 80 attempts per tool. Every tool, bx included, passed 80/80.

Task 1 (read one edition's status), cold session:

| Tool | Calls | Total tokens | p50 seconds |
|---|---:|---:|---:|
| agent-browser | 2 | 421 | 1.8 |
| chrome-devtools-axi | 1 | 255 | 2.5 |
| official DevTools CLI | 3 | 650 | 2.3 |
| bx | 1 | 67 | 2.4 |

Finding: bx answers in one call with a typed status and the lowest token cost. It is not faster in wall time than agent-browser. The wrong-account, signed-out and duplicate-title cases return `WRONG_ACCOUNT`, `AUTH_REQUIRED` and `AMBIGUOUS` natively in every attempt.

## 2. Agent flows (model in the loop)

**Historical.** These runs used an earlier bx build that reused a 60-second ownership receipt instead of verifying ownership on every call. A review found that shortcut unsafe and it was removed. The agent runs were not repeated on the current verifier, so the cost and completion numbers below describe the earlier build. A later timing-only run with full verification passed all scripted checks (150/150, scoped docs 30/30) but did not rerun the model. Per-attempt time caps affect both completions and tokens per completion, so do not treat the table as a measurement of the current build.

Fixture tasks: three flows (checkout, admin edit, docs lookup), three attempts each, so nine attempts per condition. Same small model, thinking off, 180 s cap. Costs include failed and capped attempts, divided by verified completions.

| Condition | Completed | Tokens per completion |
|---|---:|---:|
| agent-browser | 6/9 | 694,845 |
| chrome-devtools-axi | 6/9 | 861,030 |
| bx raw output | 6/9 | 503,898 |
| bx compact output | 7/9 | 271,376 |
| bx compact + `--observe` | 8/9 | 292,911 |

Findings:

- Compact output has the lowest cost per completion. `--observe` completed one more task for about 8% more tokens, so it stays opt-in.
- On an unscoped docs page, output fell from about 11,600 tokens raw to about 1,600 compact. A scoped read costs about 300 either way.
- Confident agent claims were not enough for consequential actions: validate with a deterministic check or ask the human.

## 3. Performance audits

`bx lh` returns a Lighthouse performance score and `bx trace` returns trace insights, both attached to a browser bx verified. The score is present and stable on the fixture. A discrepancy against a standalone Lighthouse run on a cache-bypassed page was investigated and not fully resolved. Treat bx scores as comparable between bx runs, not with other tools.

## Caveats

- Small n (three attempts per flow, ten per read task) and unpaired random seeds.
- Synthetic local HTML. No production auth, network loss, large SPAs or hostile page content.
- Fixed short instructions, not full skill onboarding.
- Wall times depend on the machine. The earlier build skipped a per-call ownership check and was faster; it was rejected. Only the scripted timing run used the verifying build (see section 2).
- No global winner or production reliability claim follows.
