# Setup

How to use this on your own machine: run the collector, add the `/claude-usage` skill to Claude Code, and optionally make it run without prompts and refresh itself when a session ends.

Every snippet here uses the placeholder **`/path/to/claude-usage`**. Replace it with the absolute path of your clone (the output of `pwd` inside it). Pick a path without spaces, or quote it yourself everywhere it appears.

| What | File | Placeholder occurrences |
|---|---|---|
| Skill (step 2) | `~/.claude/skills/claude-usage/SKILL.md`, copied from `skill/claude-usage/SKILL.md` | 5 (the `sed` command below replaces them all) |
| Bash allow rule (step 3a) | `~/.claude/settings.json` | 1 |
| Sandbox write access (step 3b) | `~/.claude/settings.json` | 3 |
| Auto-update hook (step 3c) | `~/.claude/settings.json` | 1 (`D=…` at the start) |
| Copilot CLI hook (step 4) | `~/.copilot/hooks/usage-dashboard.json` | 1 (`env.D`) |

## Requirements

- Claude Code with transcripts in `~/.claude/projects`, GitHub Copilot CLI with session logs in `~/.copilot/session-state`, or both. The collector reads both by default; `--no-copilot` leaves Copilot out.
- Python 3.9 or newer, standard library only. macOS's built-in `/usr/bin/python3` works.
- Tested on macOS. Linux should work (use `xdg-open` instead of `open`); Windows is untested.
- Optional: `jq`, only for the end reason in the hook's log line (without it the line says `unknown`).

## Agent hook installation

**Only install hooks when the user asks.** These are user-level commands that run across projects, not just in this repository. Install only the requested tool(s). Both refresh the same dashboard. Skip the skill and permission changes in steps 2, 3a and 3b unless separately requested.

1. Confirm the user trusts this clone. From its root, get the absolute path with `pwd -P` and run `python3 -I collect.py` once (step 1). Resolve errors before installing. Keep usage output private.
2. Check the requested tool's existing hooks for this collector. Leave an equivalent hook alone; update a stale path rather than adding a duplicate. Back up existing files privately outside the repo before editing. Stop and report malformed JSON or conflicting entries instead of overwriting them.
3. Use the exact JSON examples below, replacing `/path/to/claude-usage` with the resolved path. For Claude, shell-quote the path in the `D=` assignment, then JSON-encode the command. For Copilot, use the literal path as the `env.D` JSON string, without shell quoting.
   - **Claude Code:** merge the entry from [step 3c](#3c-refresh-the-dashboard-when-a-session-ends) into `hooks.SessionEnd` in `~/.claude/settings.json`. Preserve all other settings and hooks.
   - **Copilot CLI:** create the user hooks directory if missing and use [step 4](#4-optional-copilot-cli-auto-update). Check all `*.json` files there for duplicates. If the target file is shared, append only the `hooks.sessionEnd` entry, preserving the other entries.
4. Parse the saved JSON and verify each requested hook points to this clone exactly once. Test only the new command from outside the clone with `{"reason":"user_exit"}` on stdin and the configured environment. Check for a **new** `SessionEnd user_exit ok` (`unknown` without `jq`) or `Copilot sessionEnd exit=0` line in `data/collect.log` and a refreshed `dashboard.html`. Claude's command can log a failure even when the shell exits successfully.
5. Tell the user which hooks changed and whether a real session end was tested. If only the command was tested, have them restart the client, open and exit a session, then check the new log line and reload the dashboard. To undo, remove only the installed entries; delete a dedicated hook file only if nothing else uses it.

## 1. Clone and run once

```bash
git clone <this repo's URL> claude-usage
cd claude-usage
pwd                      # this is your /path/to/claude-usage
python3 -I collect.py    # creates data/ and dashboard.html, prints a summary
open dashboard.html
```

Claude Code costs are list prices from `pricing.json`. If your rate differs, set `multiplier` there (for example `1.1` for +10%); history is re-priced on the next run. If the summary prints `WARNING: unpriced models`, add those models to `pricing.json`.

GitHub Copilot costs are what GitHub metered per call (AI credits, recorded in its own logs), so `pricing.json` doesn't affect them. When Copilot CLI logs are found, the summary has a second part after a `====` line and the dashboard gets an All / Claude Code / GitHub Copilot switch.

## 2. Install the skill

`skill/claude-usage/SKILL.md` is a template. Copy it into your personal skills with the path filled in. Run this from inside your clone:

```bash
mkdir -p ~/.claude/skills/claude-usage
sed "s|/path/to/claude-usage|$PWD|g" skill/claude-usage/SKILL.md > ~/.claude/skills/claude-usage/SKILL.md
grep -c "$PWD" ~/.claude/skills/claude-usage/SKILL.md                      # expect 5
grep -n "path/to/claude-usage" ~/.claude/skills/claude-usage/SKILL.md   # expect no output
```

Start a new Claude Code session and type `/claude-usage`. It runs the collector, summarises today / last 7 days / month-to-date / all-time, and tells you how to open the dashboard. It only runs when you type it (`disable-model-invocation: true`).

If you move the clone later, run the `sed` command again from the new location.

## 3. Optional: settings in `~/.claude/settings.json`

Without these, `/claude-usage` asks for permission to run, and from another project the sandbox may block writing the store (the numbers still print, with a `WARNING: store not saved`). Merge the keys below into your existing file; don't replace it. If a key already exists (`permissions.allow`, `sandbox`, `hooks`), add to it.

### 3a. Allow the collector command

Lets `/claude-usage` run without a prompt. The rule matches this exact command only, which is the command the skill runs.

```json
{
  "permissions": {
    "allow": [
      "Bash(python3 -I /path/to/claude-usage/collect.py)"
    ]
  }
}
```

### 3b. Sandbox write access

Only matters if you use the Bash sandbox. The collector writes its store to `data/` and replaces `dashboard.html` through `dashboard.html.tmp`. These three paths are all it needs; the rest of the repo stays read-only.

```json
{
  "sandbox": {
    "filesystem": {
      "allowWrite": [
        "/path/to/claude-usage/data",
        "/path/to/claude-usage/dashboard.html",
        "/path/to/claude-usage/dashboard.html.tmp"
      ]
    }
  }
}
```

### 3c. Refresh the dashboard when a session ends

A `SessionEnd` hook runs the collector after `/exit`, `/clear`, `/new`, `/resume` or logout, so the dashboard stays current without running `/claude-usage`. Each run appends one line to `data/collect.log`, for example `2026-12-14 18:02:11 SessionEnd prompt_input_exit ok`, or `FAILED (exit N)` with the collector's error above it.

```json
{
  "hooks": {
    "SessionEnd": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "D=/path/to/claude-usage; L=\"$D/data/collect.log\"; r=$(jq -r '.reason // empty' 2>/dev/null); if python3 -I \"$D/collect.py\" >/dev/null 2>>\"$L\"; then s=ok; else s=\"FAILED (exit $?)\"; fi; echo \"$(date '+%F %T') SessionEnd ${r:-unknown} $s\" >> \"$L\"",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

- Run step 1 first: the log goes into `data/`, which the first run creates.
- `timeout: 5` matters. SessionEnd hooks share a short time budget by default (about 1.5 s); a per-hook `timeout` raises it. A normal run takes well under a second.
- To see or remove the hook later, use `/hooks` in Claude Code.
- The hook also refreshes Copilot usage, but only Claude Code sessions trigger it.

## 4. Optional: Copilot CLI auto-update

After running step 1, create `~/.copilot/hooks/usage-dashboard.json` (create the `hooks` directory if needed). This [user-level hook](https://docs.github.com/en/copilot/reference/hooks-reference) runs across projects, independently of the Claude skill. Use a trusted clone: the hook executes its collector automatically.

```json
{
  "version": 1,
  "hooks": {
    "sessionEnd": [
      {
        "type": "command",
        "env": { "D": "/path/to/claude-usage" },
        "bash": "L=\"$D/data/collect.log\"; python3 -I \"$D/collect.py\" >/dev/null 2>>\"$L\"; rc=$?; echo \"$(date '+%F %T') Copilot sessionEnd exit=$rc\" >>\"$L\"; exit \"$rc\"",
        "timeoutSec": 10
      }
    ]
  }
}
```

Restart Copilot CLI, then exit normally or use `/clear`. Check `data/collect.log` for `Copilot sessionEnd exit=0` and reload the dashboard. Clients that don't fire CLI hooks still need a manual refresh with `python3 -I collect.py`. To disable it, remove the dashboard entry (or its dedicated file) and restart the CLI.

## Privacy

The collector reads `~/.claude/projects` and `~/.copilot/session-state` read-only and makes no network calls; the dashboard works offline. `data/`, `dashboard.html` and `data/collect.log` contain your project names, session ids and costs, and are gitignored. Don't commit or share them.
