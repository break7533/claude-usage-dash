# AI usage dashboard (Claude Code + GitHub Copilot)

Local token + cost tracker for Claude Code and GitHub Copilot CLI. Reads Claude session transcripts in `~/.claude/projects` and Copilot session logs in `~/.copilot/session-state` (both read-only), dedupes per API request, renders `dashboard.html` with a switch between All / Claude Code / GitHub Copilot. Nothing leaves the machine.

## Run

Python 3.9 or newer (macOS's built-in `python3` works), standard library only.

```bash
python3 -I collect.py                        # update store, print summary, write dashboard.html
python3 -I collect.py --no-html              # same, without the dashboard
python3 -I collect.py --no-copilot           # Claude Code only
python3 -I collect.py --copilot-root DIR     # other Copilot sessions folder
python3 -I collect.py --root DIR --out DIR   # other transcripts folder + its own store (testing; skips Copilot unless --copilot-root is also given)
open dashboard.html                          # works offline
```

Inside Claude Code, `/claude-usage` runs the collector, summarises the numbers and points to the dashboard. It is a personal skill: `skill/claude-usage/SKILL.md` is a template with a placeholder path that you copy to `~/.claude/skills/claude-usage/`.

To delegate auto-update setup, ask an agent: “Follow the [hook installation checklist](SETUP.md#agent-hook-installation) to install and verify the Claude Code and Copilot CLI hooks for this clone.” You can name just one tool instead. Neither hook requires the skill.

**[SETUP.md](SETUP.md)** walks through installing the skill, plus optional `~/.claude/settings.json` entries:

- An allow rule for the exact collector command and sandbox write access to `data/` and `dashboard.html`, so `/claude-usage` works from any project without prompts.
- A `SessionEnd` hook that runs the collector whenever a Claude Code session ends (`/exit`, `/clear` or `/new`, `/resume`, logout), so the dashboard stays current on its own. Each run appends one line (time, end reason, ok/FAILED) to `data/collect.log`. Remove the hook via `/hooks` to stop it.

`dashboard.html` is written next to the store folder (repo root by default). It is self-contained: inline CSS/JS, data embedded as JSON, no network. A tab bar at the top switches between **All**, **Claude Code** and **GitHub Copilot** (it appears when both have data, and is remembered in the URL hash, e.g. `#source=copilot&range=30`); the combined view adds a cost-by-tool card. Tiles for today / 7 days / month-to-date / all-time, then a 7/30/90/all range filter that scopes everything below it: cost and per-day average, daily cost by model (stacked columns, hover or arrow keys for a day's breakdown, table view), tokens vs cost by token type, main session vs subagent / workflow / side calls, and tables by project, top sessions and model. Light and dark follow the system theme. The page's markup and script live in `dashboard_template.html`.

## GitHub Copilot

- Source: `~/.copilot/session-state/<session>/events.jsonl` (Copilot CLI). Each `session.usage_record` line is one model call with tokens by type and the cost GitHub metered for it (`totalNanoAiu`; 1 AI credit = $0.01 = 1e9 nano-AIU, which matches the per-token rates in the same record). `pricing.json` and its `multiplier` are not used for Copilot.
- Cost is the metered list-price equivalent, **not your Copilot invoice** (seat / premium-request billing can differ). Copilot in VS Code / JetBrains chat does not log tokens locally and is not included.
- Forked and resumed sessions replay earlier calls into new folders; they are deduped by `sourceSessionId` + `sequence` (without this, cost is overcounted by about a third).
- Projects come from each session's `workspace.yaml` `cwd`. Calls made by sub-agents show as "subagent"; there is no workflow or side-call split.
- Store: `data/copilot_usage.jsonl` and `data/copilot_state.json` (same incremental rules as the Claude store). A broken Copilot store is reported and skipped; the Claude run still completes. If `~/.copilot/session-state` is gone, the stored history is still shown.
- Both tools refresh whenever the collector runs. For automatic updates after Copilot CLI sessions, install the optional user-level `sessionEnd` hook in [Setup, step 4](SETUP.md#4-optional-copilot-cli-auto-update).
- No model allowlist is needed. The daily chart and model table list models individually when they have recorded usage in the selected source and date range.
- Relies on Copilot CLI's local log format, which is undocumented too. Unknown token types and calls without `accounting.sequence` are reported with a `WARNING`; after a Copilot CLI update, those are the first thing to check.

## Notes

- One API request is logged several times (streaming partials, resumed sessions). Dedupe key = `message.id | requestId`, keeping the copy with the most output tokens.
- Subagent and workflow transcripts live in nested folders (`<session>/subagents/…`) and are billed too; they are included.
- Costs are estimates (list price x multiplier), not your actual bill.
- `pricing.json`: USD per million tokens per model, `multiplier` (applied to every $), `fast_mode_multiplier`, optional `long_context` tier. Cost is computed at report time, so editing it re-prices all history. Models missing from it are counted in tokens, left out of $, and flagged with a warning.
- Side calls: Claude Code also bills helper calls it never logs as requests (can be a sizeable share of $). It saves its `/usage` totals as `cost-state` lines in each transcript; the gap between those totals and the logged requests is added as "side calls", booked on the days of that process's requests. Per process the result matches Claude Code's own $ within a cent. A session still running has no saved total yet, so it shows logged requests only until it saves one.
- Store (`data/`): `usage.jsonl` (one line per request), `snapshots.jsonl` (Claude Code's saved `/usage` totals per process), `state.json` (size + mtime per transcript; unchanged files are skipped). Records stay when Claude Code prunes old transcripts. Deleting `state.json` makes the next run re-read every transcript (the store is kept and merged). A corrupt store or a store built from another `--root` stops the run without touching it.
- Generated files (`data/`, `dashboard.html`) are gitignored: they contain local project names, session ids and costs. A custom `--out` folder is not: put it outside the repo or under `data/` (for example `--out data/test`).
- Relies on Claude Code's local transcript format (`~/.claude/projects/**/*.jsonl`, including the `cost-state` lines). That format is undocumented and can change with any Claude Code release; if numbers look off after an update, that is the first suspect.

## Phases

- [x] 1. Parser — scan, dedupe, per-model token totals
- [x] 2. Pricing — `pricing.json`, cost calc, period summary
- [x] 3. Store + incremental — `data/usage.jsonl`, `data/snapshots.jsonl`, `data/state.json`
- [x] 4. Dashboard v1 — tiles, tables, range filter
- [x] 5. Dashboard v2 — charts, light/dark
- [x] 6. Skill — `~/.claude/skills/claude-usage/SKILL.md`
- [x] 7. Settings — sandbox write allow + Bash allow rule + auto-update hook

## License

MIT, see [LICENSE](LICENSE). Independent project, not affiliated with or endorsed by Anthropic. "Claude" and "Claude Code" are trademarks of Anthropic.
