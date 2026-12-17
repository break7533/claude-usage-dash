#!/usr/bin/env python3
"""Claude Code usage collector.

Reads Claude Code session transcripts under ~/.claude/projects (read-only),
dedupes per API request, and reports token usage and estimated cost.

Phase 1: scan + dedupe + per-model token totals. Writes nothing.
Phase 2: price records with pricing.json at report time; period / project / kind summary.
         Side calls: Claude Code saves its /usage totals ("cost-state" lines) and they
         include helper calls never logged as requests; the gap is added as "side" records.
Phase 3: persistent store in data/ (usage.jsonl, snapshots.jsonl, state.json). Only new or
         changed transcripts are read; records survive when Claude Code prunes transcripts.

Run: python3 -I collect.py [--root DIR] [--out DIR]
"""

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.expanduser("~/.claude/projects")
DEFAULT_OUT = os.path.join(HERE, "data")
PRICING_PATH = os.path.join(HERE, "pricing.json")
TEMPLATE_PATH = os.path.join(HERE, "dashboard_template.html")
STORE_VERSION = 1
USAGE_FILE, SNAPSHOT_FILE, STATE_FILE = "usage.jsonl", "snapshots.jsonl", "state.json"
SKIP_MODELS = {"<synthetic>"}
TOKEN_FIELDS = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")
GAP_FIELDS = TOKEN_FIELDS + ("web_search",)
# Some providers prefix model ids with a region / vendor: us.anthropic.claude-opus-5-5
MODEL_PREFIXES = ("global.", "us.", "eu.", "apac.", "anthropic.")
KINDS = ("main", "subagent", "workflow", "side")
KIND_LABELS = {"side": "side calls"}

# GitHub Copilot CLI keeps one folder per session under ~/.copilot/session-state, each with an
# events.jsonl whose "session.usage_record" lines carry tokens and GitHub's own metered cost.
COPILOT_ROOT = os.path.expanduser("~/.copilot/session-state")
COPILOT_FILE, COPILOT_STATE_FILE = "copilot_usage.jsonl", "copilot_state.json"
NANO_PER_USD = 1e11  # 1 GitHub AI credit = $0.01 = 1e9 nano-AIU (matches the per-token rates in tokenDetails)
COPILOT_TOKEN_TYPES = {"input": "input", "output": "output", "cache_read": "cache_read", "cache_write": "cache_write_5m"}
SOURCES = ("claude", "copilot")
SOURCE_LABELS = {"claude": "Claude Code", "copilot": "GitHub Copilot"}


def source_of(rec):
    return rec.get("source", "claude")


# ---------------------------------------------------------------- scanning


def iter_transcripts(root):
    """Yield every *.jsonl under root, including nested subagent/workflow logs."""
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
        dirnames.sort()
        for name in sorted(filenames):
            if name.endswith(".jsonl"):
                yield os.path.join(dirpath, name)


def kind_from_path(path):
    parts = path.split(os.sep)
    if "workflows" in parts:
        return "workflow"
    if "subagents" in parts:
        return "subagent"
    return "main"


def _int(value):
    return value if isinstance(value, int) and value > 0 else 0


def parse_entry(line):
    """Return a usage record for one transcript line, or None if not billable."""
    if '"usage"' not in line:
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("type") != "assistant":
        return None
    msg = d.get("message")
    if not isinstance(msg, dict):
        return None
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return None
    model = msg.get("model") or "unknown"
    if model in SKIP_MODELS:
        return None

    msg_id, req_id = msg.get("id"), d.get("requestId")
    key = f"{msg_id}|{req_id}" if (msg_id or req_id) else d.get("uuid")
    if not key:
        return None

    # Cache writes: split by TTL when the transcript has it; any remainder -> 5m.
    cw_total = _int(usage.get("cache_creation_input_tokens"))
    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    cw_1h = _int(split.get("ephemeral_1h_input_tokens"))
    cw_5m = _int(split.get("ephemeral_5m_input_tokens"))
    cw_5m += max(0, cw_total - cw_5m - cw_1h)

    stu = usage.get("server_tool_use") if isinstance(usage.get("server_tool_use"), dict) else {}

    return {
        "key": key,
        "ts": d.get("timestamp") or "",
        "session": d.get("sessionId") or d.get("session_id") or "",
        "cwd": d.get("cwd") or "",
        "sidechain": bool(d.get("isSidechain")),
        "model": model,
        "speed": usage.get("speed") or "standard",
        "web_search": _int(stu.get("web_search_requests")),
        "input": _int(usage.get("input_tokens")),
        "output": _int(usage.get("output_tokens")),
        "cache_write_5m": cw_5m,
        "cache_write_1h": cw_1h,
        "cache_read": _int(usage.get("cache_read_input_tokens")),
    }


def _better(new, old):
    """Streaming writes partial copies of a request; the final one has the most output.

    Ties (same request copied into a resumed / forked session file) go to the
    earliest copy, then the lowest session id, so the winner never depends on
    the order files are read in (full scan vs incremental run).
    """
    rn = (new["output"], sum(new[f] for f in TOKEN_FIELDS))
    ro = (old["output"], sum(old[f] for f in TOKEN_FIELDS))
    if rn != ro:
        return rn > ro
    order = ("ts", "session", "kind", "project_dir")
    return tuple(new[k] for k in order) < tuple(old[k] for k in order)


def encode_dir(path):
    """Claude Code names project folders by replacing non-alphanumerics with '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def project_labels(cwds_by_dir):
    """Map project folder -> readable label (project root path relative to ~)."""
    home = os.path.expanduser("~")
    labels = {}
    for pdir, cwds in cwds_by_dir.items():
        root_cwd = next((c for c in sorted(cwds, key=len) if encode_dir(c) == pdir), None)
        if root_cwd is None:
            labels[pdir] = pdir
        elif root_cwd == home:
            labels[pdir] = "~"
        elif root_cwd.startswith(home + os.sep):
            labels[pdir] = os.path.relpath(root_cwd, home)
        else:
            labels[pdir] = root_cwd
    return labels


def parse_cost_state(line):
    """Claude Code's saved /usage totals ("cost-state" line), or None.

    One snapshot covers one Claude Code process and is cumulative: later
    snapshots of the same process include everything in earlier ones.
    """
    if '"cost-state"' not in line:
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("type") != "cost-state" or not isinstance(d.get("modelUsage"), dict):
        return None
    models = defaultdict(Counter)
    for name, u in d["modelUsage"].items():
        model = re.sub(r"\[[^\]]*\]$", "", name)  # claude-opus-5-5[1m] -> claude-opus-5-5
        if not isinstance(u, dict) or model in SKIP_MODELS:
            continue
        cw_1h = _int(u.get("cacheCreationEphemeral1hInputTokens"))
        cw_5m = _int(u.get("cacheCreationEphemeral5mInputTokens"))
        cw_5m += max(0, _int(u.get("cacheCreationInputTokens")) - cw_5m - cw_1h)
        t = models[model]
        t["input"] += _int(u.get("inputTokens"))
        t["output"] += _int(u.get("outputTokens"))  # includes thinking, like transcripts
        t["cache_write_5m"] += cw_5m
        t["cache_write_1h"] += cw_1h
        t["cache_read"] += _int(u.get("cacheReadInputTokens"))
        t["web_search"] += _int(u.get("webSearchRequests"))
    start = d.get("startTime")
    return {
        "session": d.get("sessionId") or "",
        "start": start if _num(start) else None,
        "usd": d.get("totalCostUSD") if _num(d.get("totalCostUSD")) else 0,
        "models": {m: dict(t) for m, t in models.items()},
    }


def _snap_better(new, old):
    """Snapshots are cumulative: the biggest is the latest. Ties break on content."""
    size = lambda s: (s["usd"], sum(sum(t.values()) for t in s["models"].values()))
    if size(new) != size(old):
        return size(new) > size(old)
    return (new["session"], new["project_dir"]) < (old["session"], old["project_dir"])


def merge_snapshot(snapshots, snap):
    """Keep the latest snapshot per process; remember every session id it was saved under."""
    proc = snap["start"] if snap["start"] is not None else snap["session"]
    old = snapshots.get(proc)
    sessions = (old["sessions"] if old else set()) | snap.get("sessions", set()) | {snap["session"]}
    if old is None or _snap_better(snap, old):
        snapshots[proc] = snap
    snapshots[proc]["sessions"] = sessions


def apply_labels(records, snapshots):
    """Set "project" on every record / snapshot from the cwds seen in that project folder."""
    cwds_by_dir = defaultdict(set)
    for r in records.values():
        if r["cwd"]:
            cwds_by_dir[r["project_dir"]].add(r["cwd"])
    labels = project_labels(cwds_by_dir)
    for item in list(records.values()) + list(snapshots.values()):
        item["project"] = labels.get(item["project_dir"], item["project_dir"])


def scan(root, records=None, snapshots=None, state=None):
    """Merge transcripts under root into records / snapshots; return (records, snapshots, stats).

    records: logged API requests, deduped across all files (key -> record).
    snapshots: latest cost-state per Claude Code process (keyed by process start
    time), with "sessions" = every session id that process saved a snapshot for.
    state: optional {relative path: [mtime_ns, size]} of files already merged.
    Unchanged files are skipped; the dict is updated in place (gone files dropped).
    """
    records = {} if records is None else records
    snapshots = {} if snapshots is None else snapshots
    stats = Counter()
    seen = set()
    for path in iter_transcripts(root):
        stats["files"] += 1
        rel = os.path.relpath(path, root)
        seen.add(rel)
        parts = rel.split(os.sep)
        pdir = parts[0] if len(parts) > 1 else "(root)"
        kind = kind_from_path(rel)
        try:
            st = os.stat(path)
            sig = [st.st_mtime_ns, st.st_size]
            if state is not None and state.get(rel) == sig:
                stats["unchanged"] += 1
                continue
            fh = open(path, encoding="utf-8", errors="replace")
        except OSError:
            stats["unreadable"] += 1
            continue
        stats["read"] += 1
        with fh:
            for line in fh:
                rec = parse_entry(line)
                if rec is None:
                    snap = parse_cost_state(line)
                    if snap is not None:
                        stats["cost_states"] += 1
                        snap["project_dir"] = pdir
                        merge_snapshot(snapshots, snap)
                    continue
                stats["entries"] += 1
                rec["project_dir"] = pdir
                rec["kind"] = kind
                old = records.get(rec["key"])
                if old is None or _better(rec, old):
                    records[rec["key"]] = rec
        if state is not None:
            state[rel] = sig  # stat taken before reading: a file that grew meanwhile is re-read next run
    if state is not None:
        for rel in set(state) - seen:
            del state[rel]
            stats["gone"] += 1
    apply_labels(records, snapshots)
    stats["unique"] = len(records)
    stats["processes"] = len(snapshots)
    return records, snapshots, stats


# ---------------------------------------------------------------- store


class StoreError(Exception):
    pass


def _read_jsonl(path, required):
    items = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                item = None
            if not isinstance(item, dict) or any(k not in item for k in required):
                raise StoreError(f"{path}:{n}: unreadable record. Store left untouched; fix or move it away.")
            items.append(item)
    return items


def load_store(out, root):
    """Return (records, snapshots, state) saved in out/; empty ones when there is no store yet."""
    usage_path = os.path.join(out, USAGE_FILE)
    snap_path = os.path.join(out, SNAPSHOT_FILE)
    state_path = os.path.join(out, STATE_FILE)
    if not os.path.exists(usage_path):
        return {}, {}, {}
    records = {r["key"]: r for r in _read_jsonl(usage_path, ("key", "ts", "session", "cwd", "model", "speed",
                                                             "project_dir", "kind") + GAP_FIELDS)}
    snapshots = {}
    if os.path.exists(snap_path):
        for s in _read_jsonl(snap_path, ("session", "start", "usd", "models", "project_dir", "sessions")):
            s["sessions"] = set(s["sessions"])
            merge_snapshot(snapshots, s)
    state = {}
    if os.path.exists(state_path) and os.path.exists(snap_path):  # state is only valid with its data
        state = _read_state(state_path, out, root, "transcripts", "Use --out for another root.")
    return records, snapshots, state


def _read_state(path, out, root, what, fix):
    """The per-file signatures saved in a state file; StoreError when the file is unusable."""
    try:
        with open(path, encoding="utf-8") as fh:
            saved = json.load(fh)
    except ValueError:
        raise StoreError(f"{path}: not valid JSON. Delete it to re-read all {what}.")
    files = (saved.get("files") or {}) if isinstance(saved, dict) else None
    if not isinstance(files, dict):
        raise StoreError(f"{path}: not a store state file. Delete it to re-read all {what}.")
    if saved.get("version") != STORE_VERSION:
        raise StoreError(f"{path}: store version {saved.get('version')}, expected {STORE_VERSION}.")
    if saved.get("root") != root:
        raise StoreError(f"{out} was built from {saved.get('root')}, not {root}. {fix}")
    return files


def _write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def save_store(out, root, records, snapshots, state):
    """Write the store. Each file is replaced atomically; state goes last, so an
    interrupted save only means some transcripts are read again next run."""
    os.makedirs(out, exist_ok=True)
    derived = ("project",)  # recomputed on every run
    recs = sorted(records.values(), key=lambda r: (r["ts"], r["key"]))
    _write_atomic(os.path.join(out, USAGE_FILE), "".join(
        json.dumps({k: v for k, v in r.items() if k not in derived}, sort_keys=True) + "\n" for r in recs))
    snaps = sorted(snapshots.values(), key=lambda s: (str(s["start"]), s["session"]))
    _write_atomic(os.path.join(out, SNAPSHOT_FILE), "".join(
        json.dumps({**{k: v for k, v in s.items() if k not in derived}, "sessions": sorted(s["sessions"])},
                   sort_keys=True) + "\n" for s in snaps))
    _write_atomic(os.path.join(out, STATE_FILE), json.dumps(
        {"version": STORE_VERSION, "root": root, "files": dict(sorted(state.items()))}, indent=1) + "\n")


def _iso_from_ms(ms):
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def side_records(records, snapshots):
    """Usage Claude Code billed but never logged as a request (helper calls).

    Per process: gap = saved /usage totals minus its logged requests, per model
    and token type (never below 0). The gap is booked on the days the process
    logged requests, split by request count, so it lands in the right periods
    and projects. A process with no logged requests is booked at its start time.
    Returns synthetic records (kind "side", aggregate=True) keyed like records.
    """
    by_session = defaultdict(list)
    for r in records.values():
        by_session[r["session"]].append(r)
    out = {}
    for proc, snap in snapshots.items():
        logged = [r for s in sorted(snap["sessions"]) for r in by_session.get(s, ())]
        have = defaultdict(Counter)
        for r in logged:
            for f in GAP_FIELDS:
                have[r["model"]][f] += r[f]
        gaps = {}
        for model, t in snap["models"].items():
            gap = {f: max(0, t.get(f, 0) - have[model][f]) for f in GAP_FIELDS}
            if any(gap.values()):
                gaps[model] = gap
        if not gaps:
            continue

        by_day = defaultdict(list)
        for r in logged:
            by_day[local_day(r["ts"])].append(r)
        anchors = []  # (ts, weight, session, project_dir, project)
        for rs in sorted(by_day.values(), key=lambda rs: max(r["ts"] for r in rs)):
            top = Counter((r["session"], r["project_dir"], r["project"]) for r in rs).most_common(1)[0][0]
            anchors.append((max(r["ts"] for r in rs), len(rs)) + top)
        if not anchors:
            anchors = [(_iso_from_ms(snap["start"]), 1, snap["session"], snap["project_dir"], snap["project"])]

        weight = sum(a[1] for a in anchors)
        for model, gap in gaps.items():
            booked = Counter()
            cum = 0
            for ts, w, session, pdir, project in anchors:
                cum += w  # cumulative rounding: parts add up exactly to the gap
                part = {f: round(gap[f] * cum / weight) - booked[f] for f in GAP_FIELDS}
                booked.update(part)
                if not any(part.values()):
                    continue
                key = f"side|{proc}|{ts}|{model}"
                out[key] = {
                    "key": key, "ts": ts, "session": session, "cwd": "", "sidechain": False,
                    "model": model, "speed": "standard", **part,
                    "project_dir": pdir, "kind": "side", "project": project, "aggregate": True,
                }
    return out


# ---------------------------------------------------------------- GitHub Copilot


def parse_copilot_record(line, session_dir):
    """Return a usage record for one events.jsonl line, or None if it is not a usage record."""
    """Return a usage record for one events.jsonl line, or None if it is not a usage record.

    Malformed numbers (NaN / Infinity, which json.loads accepts) raise ValueError / OverflowError.
    """
    if '"session.usage_record"' not in line:  # anywhere: JSON key order is not guaranteed
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("type") != "session.usage_record":
        return None
    data = d.get("data")
    u = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(u, dict):
        return None
    acc = u.get("accounting") if isinstance(u.get("accounting"), dict) else {}
    # Forked / resumed sessions replay earlier calls: sourceSessionId + sequence names a call once.
    session = _str(acc.get("sourceSessionId")) or session_dir
    seq = acc.get("sequence")
    has_seq = isinstance(seq, int) and not isinstance(seq, bool)
    ident = seq if has_seq else _str(d.get("id"))
    if ident == "":
        return None

    tokens = dict.fromkeys(TOKEN_FIELDS, 0)
    nano_parts, unmapped = {}, {}
    cu = u.get("copilotUsage") if isinstance(u.get("copilotUsage"), dict) else {}
    details = [t for t in (cu.get("tokenDetails") or []) if isinstance(t, dict)]
    for t in details:
        count = _count(t.get("tokenCount"))
        if not count:
            continue
        field = COPILOT_TOKEN_TYPES.get(t.get("tokenType"))
        if field is None:  # not in the token counts; its cost stays in totalNanoAiu
            name = _str(t.get("tokenType")) or "(none)"
            unmapped[name] = unmapped.get(name, 0) + count
            continue
        tokens[field] += count
        batch, per_batch = t.get("batchSize"), t.get("costPerBatch")
        if _num(batch) and batch > 0 and _num(per_batch):
            nano_parts[field] = nano_parts.get(field, 0) + round(count * per_batch / batch)
    if not details:  # no price breakdown: inputTokens includes the cache tokens
        cache_r, cache_w = _count(u.get("cacheReadTokens")), _count(u.get("cacheWriteTokens"))
        tokens.update(input=max(0, _count(u.get("inputTokens")) - cache_r - cache_w),
                      output=_count(u.get("outputTokens")), cache_read=cache_r, cache_write_5m=cache_w)
    nano = cu.get("totalNanoAiu")

    rec = {
        "key": f"copilot|{session}|{ident}", "source": "copilot",
        "ts": _str(d.get("timestamp")), "session": session, "cwd": "",
        "sidechain": u.get("interactionType") == "conversation-subagent",
        "model": _str(u.get("model")) or "unknown", "speed": "standard", "web_search": 0, **tokens,
        "nano_aiu": round(nano) if _num(nano) else None, "nano_parts": nano_parts,
        "kind": "subagent" if (u.get("interactionType") == "conversation-subagent" or u.get("parentToolCallId")) else "main",
        "dir": session_dir,
    }
    if unmapped:
        rec["unmapped"] = unmapped
    if not has_seq:  # keyed by event id: a replayed copy in a fork gets a new one
        rec["no_sequence"] = True
    return rec


def _str(value):
    return value if isinstance(value, str) else ""


def _count(value):
    """A token count: positive int or float (whole part), else 0."""
    return int(value) if _num(value) and value > 0 else 0


def _better_copilot(new, old):
    """Same call in several session folders: prefer the folder it was made in, then the lowest name."""
    pick = lambda r: (r["dir"] != r["session"], r["dir"])
    return pick(new) < pick(old)


def read_workspace_cwd(path):
    """The cwd a Copilot session ran in, from its workspace.yaml ('' if unknown)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.match(r"cwd:\s*(.*?)\s*$", line)
                if m:
                    return m.group(1).strip("'\"")
    except OSError:
        pass
    return ""


def copilot_project(cwd):
    home = os.path.expanduser("~")
    if not cwd:
        return "(unknown)"
    if cwd == home:
        return "~"
    return os.path.relpath(cwd, home) if cwd.startswith(home + os.sep) else cwd


def scan_copilot(root, records, state):
    """Merge Copilot session logs under root into records (key -> record); state works as in scan()."""
    stats = Counter()
    seen = set()
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return stats
    for name in names:
        events = os.path.join(root, name, "events.jsonl")
        if not os.path.isfile(events):
            continue
        stats["files"] += 1
        rel = name + "/events.jsonl"
        seen.add(rel)
        workspace = os.path.join(root, name, "workspace.yaml")
        try:
            st = os.stat(events)
            try:
                ws_mtime = os.stat(workspace).st_mtime_ns
            except OSError:
                ws_mtime = 0
            sig = [st.st_mtime_ns, st.st_size, ws_mtime]
            if state.get(rel) == sig:
                stats["unchanged"] += 1
                continue
            fh = open(events, encoding="utf-8", errors="replace")
        except OSError:
            stats["unreadable"] += 1
            continue
        stats["read"] += 1
        cwd = read_workspace_cwd(workspace)
        try:
            with fh:
                for line in fh:
                    try:
                        rec = parse_copilot_record(line, name)
                    except (ValueError, TypeError, OverflowError):
                        stats["malformed"] += 1
                        continue
                    if rec is None:
                        continue
                    stats["entries"] += 1
                    rec["cwd"] = cwd
                    rec["project_dir"] = cwd or "(unknown)"
                    old = records.get(rec["key"])
                    # Same folder re-read (e.g. workspace.yaml changed): the new copy has the current cwd.
                    if old is None or old["dir"] == rec["dir"] or _better_copilot(rec, old):
                        records[rec["key"]] = rec
        except OSError:  # read error mid-file: keep what was read, try the whole file again next run
            stats["unreadable"] += 1
            continue
        state[rel] = sig
    for rel in set(state) - seen:
        del state[rel]
        stats["gone"] += 1
    for r in records.values():
        r["project"] = copilot_project(r["cwd"])
    stats["unique"] = len(records)
    return stats


def load_copilot_store(out, root):
    """Return (records, state) saved in out/; empty ones when there is no Copilot store yet."""
    usage_path, state_path = os.path.join(out, COPILOT_FILE), os.path.join(out, COPILOT_STATE_FILE)
    if not os.path.exists(usage_path):
        return {}, {}
    records = {r["key"]: r for r in _read_jsonl(usage_path, ("key", "ts", "session", "cwd", "model", "kind",
                                                             "project_dir", "dir", "nano_aiu", "nano_parts") + TOKEN_FIELDS)}
    for r in records.values():
        r["source"] = "copilot"
        r["project"] = copilot_project(r["cwd"])
    state = {}
    if os.path.exists(state_path):
        state = _read_state(state_path, out, root, "Copilot sessions", "Use --copilot-root / --out to match.")
    return records, state


def save_copilot_store(out, root, records, state):
    os.makedirs(out, exist_ok=True)
    derived = ("project",)  # recomputed on every run
    recs = sorted(records.values(), key=lambda r: (r["ts"], r["key"]))
    _write_atomic(os.path.join(out, COPILOT_FILE), "".join(
        json.dumps({k: v for k, v in r.items() if k not in derived}, sort_keys=True) + "\n" for r in recs))
    _write_atomic(os.path.join(out, COPILOT_STATE_FILE), json.dumps(
        {"version": STORE_VERSION, "root": root, "files": dict(sorted(state.items()))}, indent=1) + "\n")


# ---------------------------------------------------------------- pricing


def _num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_pricing(path=PRICING_PATH):
    """Load pricing.json (USD per million tokens). Raises ValueError on a malformed file."""
    with open(path, encoding="utf-8") as fh:
        pricing = json.load(fh)
    for key in ("multiplier", "fast_mode_multiplier"):
        if not _num(pricing.get(key)):
            raise ValueError(f"{path}: '{key}' must be a number")
    models = pricing.get("models")
    if not isinstance(models, dict):
        raise ValueError(f"{path}: 'models' must be an object")
    for name, rates in models.items():
        missing = [f for f in TOKEN_FIELDS if not _num(rates.get(f))]
        if missing:
            raise ValueError(f"{path}: model '{name}' missing rates: {', '.join(missing)}")
        lc = rates.get("long_context")
        if lc is not None and not (_num(lc.get("threshold")) and _num(lc.get("input")) and rates["input"] > 0):
            raise ValueError(f"{path}: model '{name}' long_context needs numeric 'threshold' and 'input'")
    return pricing


def model_rates(model, models):
    """Exact match first, then strip region / vendor prefixes one at a time."""
    name = model
    while name not in models:
        prefix = next((p for p in MODEL_PREFIXES if name.startswith(p)), None)
        if prefix is None:
            return None
        name = name[len(prefix):]
    return models[name]


def prompt_tokens(rec):
    """Total input side of one request: uncached input + cache writes + cache reads."""
    return rec["input"] + rec["cache_write_5m"] + rec["cache_write_1h"] + rec["cache_read"]


def _request_rates(rec, pricing):
    """USD per MTok per token field for this request, or None when its model is unpriced."""
    rates = model_rates(rec["model"], pricing["models"])
    if rates is None:
        return None
    lc = rates.get("long_context")
    # Aggregates (side calls) sum many requests, so their size says nothing about one prompt.
    if lc and not rec.get("aggregate") and prompt_tokens(rec) > lc["threshold"]:
        # Long-context tier: explicit rates win; others (cache) scale like input.
        ratio = lc["input"] / rates["input"]
        rates = {f: lc[f] if _num(lc.get(f)) else rates[f] * ratio for f in TOKEN_FIELDS}
    return rates


def record_cost(rec, pricing):
    """Estimated USD for one request, or None when its model is not in pricing.json.

    Copilot records carry the cost GitHub metered for the call (AI credits); pricing.json is not used.
    """
    if source_of(rec) == "copilot":
        return None if rec["nano_aiu"] is None else rec["nano_aiu"] / NANO_PER_USD
    rates = _request_rates(rec, pricing)
    if rates is None:
        return None
    usd = sum(rec[f] * rates[f] for f in TOKEN_FIELDS) / 1e6
    if rec["speed"] == "fast":
        usd *= pricing["fast_mode_multiplier"]
    return usd * pricing["multiplier"]


def record_cost_parts(rec, pricing):
    """Estimated USD per token field (same rules as record_cost), or None when unpriced."""
    if source_of(rec) == "copilot":
        if rec["nano_aiu"] is None:
            return None
        return {f: rec["nano_parts"].get(f, 0) / NANO_PER_USD for f in TOKEN_FIELDS}
    rates = _request_rates(rec, pricing)
    if rates is None:
        return None
    k = (pricing["fast_mode_multiplier"] if rec["speed"] == "fast" else 1) * pricing["multiplier"] / 1e6
    return {f: rec[f] * rates[f] * k for f in TOKEN_FIELDS}


# ---------------------------------------------------------------- reporting


def _fixed(x, places):
    """Round half up on the float's exact value, like JS toFixed (dashboard numbers must match)."""
    return Decimal(x).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def fmt_tokens(n):
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= size:
            return f"{_fixed(n / size, 2)}{unit}"
    return str(n)


def fmt_usd(x):
    return f"${_fixed(x, 2):,}"


def fmt_pct(part, whole):
    return f"{_fixed(100 * part / whole, 1)}%" if whole else "-"


def local_day(ts):
    """ISO UTC timestamp -> date in the local timezone (None if unparseable)."""
    if isinstance(ts, str) and ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"  # Python < 3.11 can't parse a trailing Z (macOS ships 3.9)
    try:
        return datetime.fromisoformat(ts).astimezone().date()
    except (TypeError, ValueError):
        return None


def tally(rows):
    """Sum requests, tokens and priced cost over (record, cost) rows."""
    t = Counter()
    for rec, cost in rows:
        t["records"] += 1
        if not rec.get("aggregate"):
            t["requests"] += 1
        for f in TOKEN_FIELDS:
            t[f] += rec[f]
        if cost is None:
            t["unpriced"] += 1
        else:
            t["cost"] += cost
    t["tokens"] = sum(t[f] for f in TOKEN_FIELDS)
    return t


def print_table(title, header, rows):
    """Plain-text table: first column left-aligned, rest right-aligned. None row = separator."""
    cells = [header] + [r for r in rows if r is not None]
    widths = [max(len(c[i]) for c in cells) for i in range(len(header))]

    def line(row):
        return "  ".join(c.ljust(w) if i == 0 else c.rjust(w) for i, (c, w) in enumerate(zip(row, widths)))

    print(title)
    print(line(header))
    rule = "-" * len(line(header))
    print(rule)
    for r in rows:
        print(rule if r is None else line(r))
    print()


def print_summary(records, stats, pricing, today=None):
    today = today or datetime.now().astimezone().date()
    week_start = today - timedelta(days=6)
    month_start = today.replace(day=1)
    rows = [(r, record_cost(r, pricing), local_day(r["ts"])) for r in records.values()]

    def within(start):
        return [(r, c) for r, c, d in rows if d is not None and start <= d <= today]

    everything = [(r, c) for r, c, _ in rows]
    month = within(month_start)

    stamps = sorted(r["ts"] for r in records.values() if r["ts"])
    span = f"{stamps[0][:10]} -> {stamps[-1][:10]}" if stamps else "no data"
    tz = datetime.now().astimezone().tzname()
    gone = f", {stats['gone']:,} gone (kept in store)" if stats["gone"] else ""
    print(f"Transcripts: {stats['files']:,} files ({stats['read']:,} read, {stats['unchanged']:,} unchanged{gone})."
          f"  Store: {stats['unique']:,} requests (+{stats['new']:,} new), {stats['processes']:,} processes  ({span})")
    if stats["unreadable"]:
        print(f"Unreadable files skipped: {stats['unreadable']}")
    print(f"Estimate = list price x multiplier {pricing['multiplier']:g}, not your actual bill. Dates in local time ({tz}).")
    side_usd = sum(c for r, c in everything if r["kind"] == "side" and c is not None)
    all_usd = sum(c for _, c in everything if c is not None)
    print(f"Includes side calls Claude Code bills but never logs as requests (gap to its saved /usage totals,"
          f" {stats['processes']:,} processes): {fmt_usd(side_usd)} = {fmt_pct(side_usd, all_usd)} of all-time.")
    if stats["no_snapshot"]:
        print(f"{stats['no_snapshot']:,} session(s) have no saved /usage total yet (e.g. still running): logged requests only.")
    print()

    # Periods
    periods = (
        (f"today {today}", within(today)),
        (f"last 7 days {week_start}..{today:%m-%d}", within(week_start)),
        (f"month-to-date {month_start}..{today:%m-%d}", month),
        ("all-time", everything),
    )
    out = []
    for label, sel in periods:
        t = tally(sel)
        out.append([label, f"{t['requests']:,}", fmt_usd(t["cost"]), fmt_tokens(t["tokens"]),
                    fmt_tokens(t["input"]), fmt_tokens(t["output"]),
                    fmt_tokens(t["cache_write_5m"] + t["cache_write_1h"]), fmt_tokens(t["cache_read"])])
    print_table("Cost by period",
                ["period", "requests", "cost", "tokens", "input", "output", "cache write", "cache read"], out)

    print_top_projects("Top 5 projects", month)

    # Main session vs subagent / workflow
    def by_kind(sel):
        t = {k: tally([(r, c) for r, c in sel if r["kind"] == k]) for k in KINDS}
        return t, tally(sel)["cost"]

    mk, m_total = by_kind(month)
    ak, a_total = by_kind(everything)
    out = [[KIND_LABELS.get(k, k), fmt_usd(mk[k]["cost"]), fmt_pct(mk[k]["cost"], m_total),
            fmt_usd(ak[k]["cost"]), fmt_pct(ak[k]["cost"], a_total)] for k in KINDS]
    m_nested = mk["subagent"]["cost"] + mk["workflow"]["cost"]
    a_nested = ak["subagent"]["cost"] + ak["workflow"]["cost"]
    out += [None, ["subagent + workflow", fmt_usd(m_nested), fmt_pct(m_nested, m_total),
                   fmt_usd(a_nested), fmt_pct(a_nested, a_total)]]
    print_table("Main session vs subagent / workflow (side calls = unlogged helper calls)",
                ["kind", "month-to-date", "share", "all-time", "share"], out)

    # Per model, all-time
    by_model = defaultdict(list)
    for r, c in everything:
        by_model[r["model"]].append((r, c))
    model_tallies = sorted(((m, tally(sel)) for m, sel in by_model.items()),
                           key=lambda mt: (-mt[1]["requests"], mt[0]))

    def model_row(name, t):
        cost = "unpriced" if t["unpriced"] == t["records"] else fmt_usd(t["cost"])
        reqs = "-" if t["requests"] == 0 and t["records"] else f"{t['requests']:,}"  # side calls only
        return [name, reqs] + [fmt_tokens(t[f]) for f in TOKEN_FIELDS] + [cost]

    total = tally(everything)
    out = [model_row(m, t) for m, t in model_tallies] + [None, model_row("total", total)]
    print_table("By model, all-time", ["model", "requests"] + list(TOKEN_FIELDS) + ["cost"], out)

    # Unknown models: tokens are in every table above, cost is not.
    unpriced = [(m, t) for m, t in model_tallies if t["unpriced"]]
    if unpriced:
        names = ", ".join(f"{m} ({fmt_tokens(t['tokens'])} tokens)" for m, t in unpriced)
        print(f"WARNING: unpriced models (not in pricing.json): {names}.")
        print("Their tokens are counted; their cost is left out of every $ figure. Add them to pricing.json.")


def print_top_projects(title, month):
    """Top 5 projects of month's (record, cost) rows, plus one '(N more)' row so shares add up."""
    month_total = tally(month)
    by_project = defaultdict(list)
    for r, c in month:
        by_project[r["project"]].append((r, c))
    ranked = sorted(((p, tally(sel)) for p, sel in by_project.items()),
                    key=lambda pt: (-pt[1]["cost"], -pt[1]["tokens"], pt[0]))
    out = [[p, f"{t['requests']:,}", fmt_tokens(t["tokens"]), fmt_usd(t["cost"]),
            fmt_pct(t["cost"], month_total["cost"])] for p, t in ranked[:5]]
    if len(ranked) > 5:
        rest = Counter()
        for _, t in ranked[5:]:
            rest.update(t)
        out.append([f"({len(ranked) - 5} more)", f"{rest['requests']:,}", fmt_tokens(rest["tokens"]),
                    fmt_usd(rest["cost"]), fmt_pct(rest["cost"], month_total["cost"])])
    print_table(f"{title}, month-to-date ({len(ranked)} active)",
                ["project", "requests", "tokens", "cost", "share"], out or [["(no usage this month)", "", "", "", ""]])


def print_copilot_summary(records, stats, pricing, today=None):
    """Terminal summary for GitHub Copilot: periods, top projects, per model."""
    today = today or datetime.now().astimezone().date()
    week_start = today - timedelta(days=6)
    month_start = today.replace(day=1)
    rows = [(r, record_cost(r, pricing), local_day(r["ts"])) for r in records.values()]

    def within(start):
        return [(r, c) for r, c, d in rows if d is not None and start <= d <= today]

    everything = [(r, c) for r, c, _ in rows]
    month = within(month_start)
    stamps = sorted(r["ts"] for r in records.values() if r["ts"])
    span = f"{stamps[0][:10]} -> {stamps[-1][:10]}" if stamps else "no data"
    gone = f", {stats['gone']:,} gone (kept in store)" if stats["gone"] else ""
    print("=" * 100)
    print(f"GitHub Copilot CLI: {stats['files']:,} session logs ({stats['read']:,} read, {stats['unchanged']:,} unchanged{gone})."
          f"  Store: {stats['unique']:,} requests (+{stats['new']:,} new)  ({span})")
    if stats["missing"]:
        print("Copilot sessions folder not found: showing the stored history only.")
    if stats["unreadable"]:
        print(f"Unreadable Copilot logs skipped: {stats['unreadable']}")
    if stats["malformed"]:
        print(f"Malformed Copilot usage lines skipped: {stats['malformed']}")
    print("Cost = what GitHub metered per call (AI credits, 1 credit = $0.01), not your Copilot invoice or seat price.")
    print()

    periods = ((f"today {today}", within(today)), (f"last 7 days {week_start}..{today:%m-%d}", within(week_start)),
               (f"month-to-date {month_start}..{today:%m-%d}", month), ("all-time", everything))
    out = []
    for label, sel in periods:
        t = tally(sel)
        out.append([label, f"{t['requests']:,}", fmt_usd(t["cost"]), fmt_tokens(t["tokens"]),
                    fmt_tokens(t["input"]), fmt_tokens(t["output"]),
                    fmt_tokens(t["cache_write_5m"] + t["cache_write_1h"]), fmt_tokens(t["cache_read"])])
    print_table("Copilot cost by period",
                ["period", "requests", "cost", "tokens", "input", "output", "cache write", "cache read"], out)

    print_top_projects("Copilot top 5 projects", month)

    by_model = defaultdict(list)
    for r, c in everything:
        by_model[r["model"]].append((r, c))
    model_tallies = sorted(((m, tally(sel)) for m, sel in by_model.items()), key=lambda mt: (-mt[1]["cost"], mt[0]))

    def model_row(name, t):
        cost = "unpriced" if t["unpriced"] == t["records"] else fmt_usd(t["cost"])  # same rule as the dashboard
        return [name, f"{t['requests']:,}", fmt_tokens(t["input"]), fmt_tokens(t["output"]),
                fmt_tokens(t["cache_write_5m"]), fmt_tokens(t["cache_read"]), cost]

    out = [model_row(m, t) for m, t in model_tallies] + [None, model_row("total", tally(everything))]
    print_table("Copilot by model, all-time", ["model", "requests", "input", "output", "cache_write", "cache_read", "cost"], out)
    unpriced = sum(1 for _, c in everything if c is None)
    if unpriced:
        print(f"WARNING: {unpriced:,} Copilot request(s) have no metered cost; their tokens are counted, their cost is not.")
    unmapped = Counter()
    for r in records.values():
        unmapped.update(r.get("unmapped") or {})
    if unmapped:
        names = ", ".join(f"{k} ({fmt_tokens(v)} tokens)" for k, v in sorted(unmapped.items()))
        print(f"WARNING: unknown Copilot token types: {names}. They are not in the token counts; their cost is in"
              " every $ figure (\"Unallocated\" in the dashboard's token-type card).")
    no_seq = sum(1 for r in records.values() if r.get("no_sequence"))
    if no_seq:
        print(f"WARNING: {no_seq:,} Copilot call(s) have no accounting.sequence; calls replayed into forked or"
              " resumed sessions may be counted twice.")


# ---------------------------------------------------------------- dashboard


COST_TYPES = (("input", ("input",)), ("output", ("output",)),
              ("cache_write", ("cache_write_5m", "cache_write_1h")), ("cache_read", ("cache_read",)))
DATA_COLUMNS = (("day", "project", "model", "kind", "session", "requests", "records", "unpriced")
                + TOKEN_FIELDS + ("cost",) + tuple("cost_" + name for name, _ in COST_TYPES) + ("source",))


def dashboard_data(records, stats, pricing, now):
    """Compact, priced rows for the page: one per (local day, project, model, kind, session)."""
    projects, models, sessions, agg = {}, {}, {}, {}
    n_tok, n_types = len(TOKEN_FIELDS), len(COST_TYPES)
    for r in records.values():
        day = local_day(r["ts"])
        cost = record_cost(r, pricing)
        parts = record_cost_parts(r, pricing) or {}
        key = (day.isoformat() if day else None,
               projects.setdefault(r["project"], len(projects)),
               models.setdefault(r["model"], len(models)),
               KINDS.index(r["kind"]),
               sessions.setdefault(r["session"], len(sessions)),
               SOURCES.index(source_of(r)))
        a = agg.get(key)
        if a is None:
            a = agg[key] = [0, 0, 0] + [0] * n_tok + [0.0] + [0.0] * n_types
        a[0] += 0 if r.get("aggregate") else 1
        a[1] += 1
        a[2] += cost is None
        for i, f in enumerate(TOKEN_FIELDS):
            a[3 + i] += r[f]
        a[3 + n_tok] += cost or 0.0
        for i, (_, fields) in enumerate(COST_TYPES):
            a[4 + n_tok + i] += sum(parts.get(f, 0.0) for f in fields)
    rows = sorted((list(k[:5]) + v + [k[5]] for k, v in agg.items()),  # source goes last: columns keep their place
                  key=lambda row: (row[0] is None, row[0] or "", row[1], row[2], row[3], row[4], row[-1]))
    days = [row[0] for row in rows if row[0]]
    names = lambda d: [name for name, _ in sorted(d.items(), key=lambda kv: kv[1])]
    return {
        "generated": now.strftime("%Y-%m-%d %H:%M"),
        "tz": now.tzname(),
        "today": now.date().isoformat(),
        "first_day": min(days) if days else None,
        "multiplier": pricing["multiplier"],
        "currency": pricing.get("currency", "USD"),
        "columns": list(DATA_COLUMNS),
        "projects": names(projects),
        "models": names(models),
        "kinds": [KIND_LABELS.get(k, k) for k in KINDS],
        "sources": [SOURCE_LABELS[s] for s in SOURCES],
        "sessions": names(sessions),
        "processes": stats["processes"],
        "no_snapshot": stats["no_snapshot"],
        "rows": rows,
    }


def write_dashboard(path, data):
    """Fill the template with the data (as JSON with no '<', so it can't close the script tag)."""
    with open(TEMPLATE_PATH, encoding="utf-8") as fh:
        template = fh.read()
    if template.count("__USAGE_DATA__") != 1:
        raise ValueError(f"{TEMPLATE_PATH}: expected one __USAGE_DATA__ placeholder")
    blob = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
    _write_atomic(path, template.replace("__USAGE_DATA__", blob))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Claude Code + GitHub Copilot usage collector")
    ap.add_argument("--root", default=DEFAULT_ROOT, help="transcripts folder (default ~/.claude/projects)")
    ap.add_argument("--out", default=DEFAULT_OUT, help="store folder (default data/ next to collect.py)")
    ap.add_argument("--copilot-root", default=None,
                    help="Copilot CLI sessions folder (default ~/.copilot/session-state; skipped when --root is given)")
    ap.add_argument("--no-copilot", action="store_true", help="leave GitHub Copilot out")
    ap.add_argument("--no-html", action="store_true", help="don't write dashboard.html (written next to the store folder)")
    args = ap.parse_args(argv)

    root, out = os.path.realpath(args.root), os.path.abspath(args.out)
    default_root = root == os.path.realpath(DEFAULT_ROOT)
    # A custom --root means a test run: don't mix in the real Copilot logs unless asked to.
    copilot_arg = args.copilot_root or (COPILOT_ROOT if default_root else None)
    copilot_root = None if args.no_copilot or copilot_arg is None else os.path.realpath(copilot_arg)
    copilot_found = copilot_root is not None and os.path.isdir(copilot_root)
    if args.copilot_root and copilot_root and not copilot_found:
        print(f"Copilot folder not found: {copilot_root}", file=sys.stderr)
        return 1
    claude_found = os.path.isdir(root)
    # Only the default folder may be missing (a machine with just Copilot CLI); a given --root must exist.
    if not claude_found and not (default_root and copilot_found):
        print(f"Transcripts folder not found: {root}", file=sys.stderr)
        return 1
    try:
        pricing = load_pricing()
    except (OSError, ValueError) as e:
        print(f"Cannot load pricing: {e}", file=sys.stderr)
        return 1
    try:
        records, snapshots, state = load_store(out, root)
    except (OSError, StoreError) as e:
        print(f"Cannot load store: {e}", file=sys.stderr)
        return 1

    before = len(records)
    records, snapshots, stats = scan(root, records, snapshots, state)
    stats["new"] = len(records) - before
    status = 0
    if claude_found:
        try:
            save_store(out, root, records, snapshots, state)
        except OSError as e:
            print(f"WARNING: store not saved ({e}); numbers below are still complete for this run.", file=sys.stderr)
            status = 1

    copilot, copilot_stats = {}, Counter()
    if copilot_root:
        try:
            copilot, c_state = load_copilot_store(out, copilot_root)
        except (OSError, StoreError) as e:
            print(f"WARNING: GitHub Copilot skipped, cannot load its store: {e}", file=sys.stderr)
            status = 1
        else:
            if copilot_found:
                c_before = len(copilot)
                copilot_stats = scan_copilot(copilot_root, copilot, c_state)
                copilot_stats["new"] = len(copilot) - c_before
                try:
                    save_copilot_store(out, copilot_root, copilot, c_state)
                except OSError as e:
                    print(f"WARNING: Copilot store not saved ({e}); numbers below are still complete for this run.",
                          file=sys.stderr)
                    status = 1
            else:  # Copilot CLI gone: show the stored history, like the Claude store
                copilot_stats = Counter(missing=1, unique=len(copilot))

    covered = set().union(*(s["sessions"] for s in snapshots.values()))
    stats["no_snapshot"] = len({r["session"] for r in records.values()} - covered)
    everything = {**records, **side_records(records, snapshots)}
    now = datetime.now().astimezone()
    if everything or not copilot:
        print_summary(everything, stats, pricing, today=now.date())
    if copilot:
        print_copilot_summary(copilot, copilot_stats, pricing, today=now.date())

    if not args.no_html:
        html_path = os.path.join(os.path.dirname(out), "dashboard.html")
        try:
            write_dashboard(html_path, dashboard_data({**everything, **copilot}, stats, pricing, now))
            print(f"Dashboard: {html_path}")
        except (OSError, ValueError) as e:
            print(f"WARNING: dashboard not written ({e})", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
