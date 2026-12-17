# Claude usage dashboard

Local token + cost tracker for Claude Code. Reads session transcripts in `~/.claude/projects` (read-only), dedupes per API request, prices with `pricing.json`, renders `dashboard.html`. Nothing leaves the machine.

## Run

Python 3.9 or newer (macOS's built-in `python3` works), standard library only.

```bash
python3 -I collect.py                        # update store, print summary, write dashboard.html
python3 -I collect.py --no-html              # same, without the dashboard
python3 -I collect.py --root DIR --out DIR   # other transcripts folder + its own store (testing)
open dashboard.html                          # works offline
```

Inside Claude Code, `/claude-usage` runs the collector, summarises the numbers and points to the dashboard. It is a personal skill: `skill/claude-usage/SKILL.md` is a template with a placeholder path that you copy to `~/.claude/skills/claude-usage/`.

**[SETUP.md](SETUP.md)** walks through installing it, plus optional `~/.claude/settings.json` entries:

- An allow rule for the exact collector command and sandbox write access to `data/` and `dashboard.html`, so `/claude-usage` works from any project without prompts.
- A `SessionEnd` hook that runs the collector whenever a Claude Code session ends (`/exit`, `/clear` or `/new`, `/resume`, logout), so the dashboard stays current on its own. Each run appends one line (time, end reason, ok/FAILED) to `data/collect.log`. Remove the hook via `/hooks` to stop it.

`dashboard.html` is written next to the store folder (repo root by default). It is self-contained: inline CSS/JS, data embedded as JSON, no network. Tiles for today / 7 days / month-to-date / all-time, then a 7/30/90/all range filter that scopes everything below it: cost and per-day average, daily cost by model (stacked columns, hover or arrow keys for a day's breakdown, table view), tokens vs cost by token type, main session vs subagent / workflow / side calls, and tables by project, top sessions and model. Light and dark follow the system theme. The page's markup and script live in `dashboard_template.html`.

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
