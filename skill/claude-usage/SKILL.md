---
name: claude-usage
description: Refresh and summarise local Claude Code and GitHub Copilot CLI token usage and cost. Runs the local collector, reports today / last 7 days / month-to-date / all-time for each tool, and points to dashboard.html.
disable-model-invocation: true
---

<!--
  Template: the repo path in the steps below is a placeholder (/path/to/…). Replace it with the
  absolute path of your clone and save as ~/.claude/skills/claude-usage/SKILL.md. See SETUP.md.
-->

# Claude usage

Run the local usage collector and report what it prints. Everything stays on this machine.

If the commands below still start with `/path/to/`, this skill was installed without being set up:
tell the user to follow SETUP.md in the repo this skill came from, and stop.

## Steps

1. Run exactly this with the Bash tool:

   ```bash
   python3 -I /path/to/claude-usage/collect.py
   ```

   It reads `~/.claude/projects` (and `~/.copilot/session-state` when present) read-only, updates the store in
   `/path/to/claude-usage/data/` and rewrites
   `/path/to/claude-usage/dashboard.html`. It takes about a second.
   Add no flags unless the user asks for them.

2. Relay the result in a few lines, because the user may not see the raw output:
   - Cost by period: today, last 7 days, month-to-date and all-time, each with $ and tokens.
     The output has a Claude Code part and, after the `====` line, a GitHub Copilot part. Report
     each separately and label it; don't add them up yourself. Claude Code cost is an estimate;
     Copilot cost is what GitHub metered (not the Copilot invoice). The dashboard's All view
     shows them combined; say so if the user asks for one total.
   - Top projects this month (up to 5) with $ and share.
   - One line with the side-calls share and the main / subagent / workflow split.
   - Every `WARNING` line, copied exactly (unpriced models, store not saved, dashboard not written).

   Quote numbers exactly as printed. Don't recompute, re-round or add advice unless asked.

3. Tell the user to open the dashboard themselves (the sandbox blocks `open`):

   ```
   ! open /path/to/claude-usage/dashboard.html
   ```

## If something goes wrong

- `store not saved` or `dashboard not written` with `Operation not permitted`: the sandbox blocked
  writing to the repo (happens when this runs from another project). The printed numbers are still
  complete. Say so, and suggest running it outside the sandbox:
  `! python3 -I /path/to/claude-usage/collect.py`.
  Don't change settings or disable the sandbox unless the user asks.
- `Cannot load store` or `Cannot load pricing`: show the message as printed and stop.
  Don't delete or rewrite anything in `data/` or `pricing.json`.
- Claude Code costs are estimates (list price × the multiplier in `pricing.json`), not your actual bill.
  Copilot costs are GitHub's metered AI credits, which `pricing.json` doesn't affect.

## Don't

- Don't edit `collect.py`, `pricing.json`, `data/` or `dashboard.html` as part of this skill.
- Don't send the output anywhere outside this conversation: it contains project names, session ids and costs.
