# hermes-dsh-delegation

When Hermes hands development work to dsh, keep project memory out of the wrong place — and make dsh report back properly.

It is a guard that runs before and after each delegated task. It does not write code. It also adds three read-only tools for listing dsh sessions and reading their transcripts by turn.

> The Chinese [`README.md`](README.md) is the full guide (scenarios, step-by-step setup, troubleshooting). This file is a shorter English version.

---

## Two things that go wrong without it

**Memory lands in the wrong place.** Hindsight stores memory in "banks" — one shared bank for Hermes, one per project. Which bank a dsh run writes to is decided by *the directory it was told to work in*. If that directory is missing or wrong, project findings end up in the shared bank, and later get quoted as if they were general knowledge.

**No handover.** The task finishes with a wall of prose. What changed, what was remembered, which findings generalize — all missing, so you go read the diff yourself.

## Three pieces

| Piece | Job | Analogy |
|---|---|---|
| Hermes | plans, delegates, keeps long-term memory | the foreman |
| dsh | writes code, runs tests | the worker |
| Hindsight | stores memory in banks | the archive room |
| this plugin | checks the handover | the paperwork rule |

```
TUI / CLI / Telegram / WeChat / DingTalk / cron
                 │
                 ▼
   Hermes ── memory ──► Hindsight bank "hermes"      (shared shelf)
     │
     │ plugin `dsh`         → dsh_agent / dsh_session
     │ plugin `this plugin` → 3 hooks: cwd→bank, receipt, audit
     ▼
   dsh (writes code, runs tests) ── memory ──► Hindsight banks
     │                                          coding-agent::<repo>  (one per repo)
     ▼
   repos on disk  ~/project/a  ~/project/b  …
```

Two things this picture usually gets wrong: the repos live on disk while the banks live in Hindsight (they are linked only by the `cwd → bank` rule), and only Hermes has entrances — WeChat, DingTalk and the rest talk to Hermes, never to dsh.

## What it requires (only for project banks)

1. An explicit working directory — never left for dsh to guess.
2. A task containing `【派活说明】` (context brief) and `【验收】` (acceptance command). Missing either one is blocked, and the block names the bank it would have written to.
3. A six-line receipt at the end: what changed, what was remembered, findings that hold in another project, what is unverified. Missing fields are reported back with the session id to use.

Anywhere else — a scratch directory, a one-off script — it does nothing at all.

## What it looks like

```
[dsh-delegation] this call would write into project memory but the contract is incomplete:
  - no explicit cwd
  - no 【派活说明】
  - no 【验收】
  target: cwd=/…/project/my-app → bank=coding-agent::my-app
```

After fixing that, the model sees `[contract] 回执完整` when the receipt is complete, and every call leaves one JSON record in `~/.hermes/state/dsh-calls/` (`scripts/report.py` summarises them).

## Long tasks: dispatch and stop

A dsh tool call is synchronous — the turn waits for it, up to 30 minutes. Prefix the task with `[后台]` and the call is not executed in the turn: it becomes a background job, the tool returns a job id immediately, and the finished answer is injected back into the session as a `[dsh 后台] …` message.

- Progress: read `~/.hermes/state/dsh-jobs/<id>.json` (status, turns, last tool, elapsed).
- Cancel: write `<id>.cancel` next to it.
- Restart: finished jobs that never reached the session are re-delivered on plugin load.

This needs one config line, otherwise the job runs but nothing is delivered:

```yaml
plugins:
  entries:
    hermes-dsh-delegation:
      allow_gateway_injection: true
```

Only `dsh_agent` is offloadable today; `dsh_session` stays synchronous.

## Worktrees and concurrency

The plugin never creates, merges or removes worktrees; it only asserts. Worktree operations go through the ops script `scripts/delegate.py` (not registered as a plugin tool):

- `new` creates `<repo>/.agents/worktrees/hermes-dsh-<slug>-<4hex>` on branch `hermes-dsh/<slug>-<4hex>`; it is the only naming it generates. Repeating `--task` creates several trees in one call (output then becomes `{"worktrees": [...]}`), so a parallel fan-out needs only one command.
- `list` shows both plugin-created trees and dsh-created trees.
- `merge` / `drop` accept any valid worktree directory name under `<repo>/.agents/worktrees/`, including the `dsh-<8hex>` trees created by dsh's experimental worktree plugin. The name must not be empty, start with `.`, or contain `/`, `\` or `..`; the tree must appear in `git worktree list` and live under the managed root.
- The branch is always the actual branch reported by `git worktree list`, never guessed from the name. `drop` deletes that branch unless `--keep-branch` is passed.

Concurrency: one live owner per tree is a within-tree rule only. Different worktrees share no working state and run in parallel (verified: two tasks dispatched in the same reply overlap for their whole duration). Both the system prompt section and the dispatch notice tell the model to split independent tasks across trees and issue all their `dsh_agent` calls in one reply. Two headless runs in the *same* directory can come back "ok but empty" (dsh-side); the plugin flags that instead of calling it a missing receipt.

## Requirements

Hermes `>= 0.22` (three hooks), the `dsh` plugin (`haroon0x/hermes-dsh`, 2.x) for `dsh_agent`/`dsh_session`, the dsh CLI, and — optional but the point of all this — Hindsight. Without Hindsight there are no project banks, so the plugin stays silent.

## Install

```bash
hermes plugins install jssda/hermes-dsh-delegation --enable
hermes plugins doctor hermes-dsh-delegation     # expect: 3 tool(s), 3 hook(s)
hermes plugins update hermes-dsh-delegation     # upgrade later
```

After changing plugin code, the long-running gateway must reload: `hermes plugins disable <name>` then `enable`.

## Setting up another machine

Order matters: archive room first, then the worker, then the paperwork.

1. **Hindsight on `127.0.0.1:8888`** — run one locally, or forward an existing instance over SSH
   (`ssh -N -L 127.0.0.1:8888:127.0.0.1:8888 <alias>`, wrapped in a systemd user unit).
   Check: `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8888/health` → `200`.
2. **Memory for dsh:**
   ```bash
   npm i -g @vectorize-io/hindsight-coding-agents
   hindsight-coding-agents install dsh --server self-hosted \
     --api-url http://127.0.0.1:8888 --api-token <token>
   ```
   Then edit `~/.hindsight/coding-agent.json` so `optInPaths` covers your project root.
   Check: `node ~/.hindsight/coding-agents/dist/status.js --repo .` → `"bank":"coding-agent::<repo>"`.
3. **Memory for Hermes:** `memory.provider: hindsight` in `~/.hermes/config.yaml`, plus
   `~/.hermes/hindsight/config.json` with `mode`, `api_url`, `api_key`, `bank_id: "hermes"`.
   These are **two different files** — Hermes reads the second, dsh reads the first.
4. **The dsh tools:** `hermes plugins install haroon0x/hermes-dsh --enable`
   (check: `hermes plugins doctor dsh` → 2 tools, 1 hook).
5. **This plugin:** `hermes plugins install jssda/hermes-dsh-delegation --enable`.

Then delegate a read-only task in a repo without a brief: it should be blocked with the target bank; add `【派活说明】`/`【验收】` and it should come back with `[contract] 回执完整`.

## Missing a piece

The plugin is built to fail quiet: when something is absent it simply stops judging.

| Missing | Effect | Fix |
|---|---|---|
| Hindsight service | dsh cannot store; no bank can be computed, nothing is blocked | step 1 |
| `~/.hindsight/coding-agent.json` | dsh stores no project memory; plugin silent | step 2 |
| dsh-side mount in `cordis.patch.yml` | dsh has no memory at all | step 2 |
| `~/.hermes/hindsight/config.json` | Hermes itself remembers nothing; generalizable findings go nowhere | step 3 |
| the `dsh` plugin | no `dsh_agent`/`dsh_session`, nothing to hook | step 4 |
| this plugin | dsh runs normally, without contract, receipt or audit | step 5 |

## How the bank is decided

Same rules Hindsight uses, in order: no config → do nothing; outside `optInPaths` → do nothing; `paths.<dir>.disabled` → do nothing; `mapPathToBank` longest prefix wins; otherwise the template (default `coding-agent::{gitProject}`, worktrees resolve to the main repo); if the result is the shared bank → do nothing.

## Caveats

- Hooks Hermes-side calls only; running `dsh` by hand is unaffected.
- Memory boundary only — **not a sandbox**. In dsh's default permission preset its `write` tool reached paths outside the workspace in testing.
- A single call is capped at `timeout_s` 600 s **by the dsh plugin**, not by Hermes; pass a larger value (max 1800) or split the task and resume with the session id.
- Two runs in the same directory at once can come back "successful but empty" (a dsh issue); the plugin labels it instead of calling it a missing receipt.
- It guarantees structure, not honesty.

## Development

```bash
python3 -m unittest discover -s tests   # 174 tests, no Hermes/dsh/token needed
python3 scripts/report.py               # audit summary
```

## License

MIT
