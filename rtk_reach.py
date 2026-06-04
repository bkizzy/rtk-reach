#!/usr/bin/env python3
"""
rtk_reach.py — measure what fraction of Claude Code's input context
actually flows through RTK.

`rtk discover` already tells you which Bash commands RTK can compress.
This goes one step further: it answers "what % of the LLM's input tokens
are under RTK's reach in the first place?"

How it works
------------
Claude Code persists every session as JSONL at:

    ~/.claude/projects/<encoded-cwd>/<session-id>.jsonl

Each line is a typed event. We scan recent sessions and:

1. Walk `assistant` events → record `tool_use` blocks indexed by id, each
   carrying its `name` (Bash / Read / Grep / Glob / WebFetch / Task / etc.)
   and the original `input` (so we can see if a Bash command was rewritten
   to `rtk …`).
2. Walk `user` events → for each `tool_result`, look up the matching
   tool_use id, measure the result's text size, and attribute it to that
   tool name. Bash results are further split into:
     - rtk_wrapped   — command starts with `rtk ` or piped through `rtk`
     - rtk_coverable — RTK has a wrapper for this command but it wasn't used
     - other         — not in RTK's reach
3. Aggregate per session and across all scanned sessions.

Token estimate uses chars / 4 (Anthropic's standard rough approximation).
Where exact counts are available from the assistant's `usage` block, we
report those alongside as a sanity check.

Output is human-readable text by default; pass `--json` for machine output.

Usage
-----
    rtk_reach.py                       # current project, last 7 days
    rtk_reach.py --all                 # every project
    rtk_reach.py --since 30            # last 30 days
    rtk_reach.py --project finance     # filter by cwd substring
    rtk_reach.py --json                # JSON output

Exit codes: 0 on success, 1 if no sessions found.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Commands `rtk discover` already knows how to wrap. Kept in sync (loosely)
# with the rtk Rust source: src/discover.rs / src/registry.rs. Update as RTK
# adds new wrappers.
RTK_COVERED_COMMANDS = {
    "git", "gh", "ls", "tree", "cat", "head", "tail", "grep", "rg", "ripgrep",
    "find", "diff", "wc", "ps", "docker", "brew", "npm", "pnpm", "yarn",
    "jest", "vitest", "playwright", "pytest", "go", "cargo", "rake", "rspec",
    "tsc", "next", "prettier", "eslint", "biome", "ruff", "golangci-lint",
    "rubocop", "curl",
}

# Tool names that go through Claude Code's *Bash* tool — i.e. the surface
# RTK's PreToolUse hook can intercept.
BASH_TOOLS = {"Bash"}

# Tool names that bypass the Bash hook (built-in Claude Code tools that read
# files directly via the SDK rather than spawning shell processes).
HOOK_BYPASS_TOOLS = {"Read", "Grep", "Glob", "WebFetch", "WebSearch"}

# Token estimate: chars per token. Anthropic's rough rule of thumb.
CHARS_PER_TOKEN = 4

DEFAULT_PROJECTS_DIR = Path.home() / ".claude" / "projects"


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class BashBreakdown:
    rtk_wrapped_chars: int = 0       # command went through rtk (or was already `rtk …`)
    rtk_coverable_chars: int = 0     # RTK has a wrapper but it wasn't used
    other_chars: int = 0             # commands RTK doesn't (yet) wrap
    rtk_wrapped_calls: int = 0
    rtk_coverable_calls: int = 0
    other_calls: int = 0


@dataclass
class SessionStats:
    session_id: str
    cwd: str
    started_at: str | None = None
    ended_at: str | None = None
    by_tool_chars: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    by_tool_calls: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    bash: BashBreakdown = field(default_factory=BashBreakdown)
    # Exact token counters from assistant usage blocks (cumulative input)
    last_input_tokens: int = 0
    last_cache_creation_input_tokens: int = 0
    last_cache_read_input_tokens: int = 0
    output_tokens: int = 0


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_RTK_PREFIX = re.compile(r"^\s*(?:[A-Z_]+=\S+\s+)*rtk(\s|$)")

def is_rtk_wrapped(cmd: str) -> bool:
    """True if the executed command went through rtk (anywhere reasonable)."""
    if _RTK_PREFIX.match(cmd or ""):
        return True
    # Pipes: `git log | rtk read` — rare but treat as covered
    if re.search(r"(?:^|[|&;]\s*)rtk(\s|$)", cmd or ""):
        return True
    return False


def base_command(cmd: str) -> str | None:
    """Return the first 'real' command word (skip env-var prefixes)."""
    if not cmd:
        return None
    parts = cmd.strip().split()
    for p in parts:
        if "=" in p and re.match(r"^[A-Z_][A-Z0-9_]*=", p):
            continue
        # Strip leading parens for `(cmd …)` subshells
        return p.lstrip("(").lstrip("\\")
    return None


def extract_text_size(content: Any) -> int:
    """Total character count of a tool_result content payload."""
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    total += len(item.get("text") or "")
                elif "text" in item:
                    total += len(item.get("text") or "")
                # image blocks: skip (we measure text only)
        return total
    if isinstance(content, dict):
        return len(content.get("text") or "")
    return 0


def iter_session_files(
    projects_dir: Path,
    since_days: int,
    only_current_project: bool,
    project_substr: str | None,
) -> Iterable[Path]:
    if not projects_dir.exists():
        return
    cutoff = datetime.now(timezone.utc) - timedelta(days=since_days)
    if only_current_project:
        cwd = Path.cwd().resolve()
        # Claude Code encodes cwd as: replace / with -, drop leading -
        # Example: /Users/foo/bar -> -Users-foo-bar
        encoded = "-" + "-".join(cwd.parts[1:]).replace("/", "-")
        # Match by replacing problematic chars (`:`) with `-`
        encoded = re.sub(r"[^A-Za-z0-9_-]", "-", encoded)
        candidate_dirs = [d for d in projects_dir.iterdir()
                          if d.is_dir() and encoded in d.name]
    else:
        candidate_dirs = [d for d in projects_dir.iterdir() if d.is_dir()]

    for d in candidate_dirs:
        # rglob (not glob) so we also pick up subagent transcripts nested
        # under <session-id>/subagents/*.jsonl — those carry real tool calls.
        for f in d.rglob("*.jsonl"):
            if project_substr and project_substr not in str(f):
                continue
            mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
            if mtime < cutoff:
                continue
            yield f


def parse_session(path: Path) -> SessionStats:
    """One pass over a session JSONL → stats."""
    stats = SessionStats(session_id=path.stem, cwd="")
    # Map tool_use_id -> (tool_name, command_if_bash)
    tool_use_map: dict[str, tuple[str, str | None]] = {}

    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            ev_type = event.get("type")
            ts = event.get("timestamp")
            if ts:
                if not stats.started_at:
                    stats.started_at = ts
                stats.ended_at = ts
            if not stats.cwd and event.get("cwd"):
                stats.cwd = event["cwd"]

            if ev_type == "assistant":
                msg = event.get("message") or {}
                # Capture token usage (last seen wins — usage is cumulative
                # for cache, monotone for input, summed here only as the
                # latest snapshot)
                usage = msg.get("usage") or {}
                if usage:
                    stats.last_input_tokens += int(usage.get("input_tokens") or 0)
                    stats.last_cache_creation_input_tokens += int(
                        usage.get("cache_creation_input_tokens") or 0
                    )
                    stats.last_cache_read_input_tokens += int(
                        usage.get("cache_read_input_tokens") or 0
                    )
                    stats.output_tokens += int(usage.get("output_tokens") or 0)

                content = msg.get("content") or []
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") != "tool_use":
                            continue
                        tu_id = block.get("id")
                        name = block.get("name") or "Unknown"
                        cmd = None
                        inp = block.get("input")
                        if isinstance(inp, dict) and name in BASH_TOOLS:
                            cmd = inp.get("command")
                        if tu_id:
                            tool_use_map[tu_id] = (name, cmd)

            elif ev_type == "user":
                msg = event.get("message") or {}
                content = msg.get("content") or []
                if not isinstance(content, list):
                    continue
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") != "tool_result":
                        continue
                    tu_id = block.get("tool_use_id")
                    name, cmd = tool_use_map.get(tu_id, ("Unknown", None))
                    chars = extract_text_size(block.get("content"))
                    stats.by_tool_chars[name] += chars
                    stats.by_tool_calls[name] += 1

                    if name in BASH_TOOLS and cmd:
                        if is_rtk_wrapped(cmd):
                            stats.bash.rtk_wrapped_chars += chars
                            stats.bash.rtk_wrapped_calls += 1
                        else:
                            base = base_command(cmd)
                            if base in RTK_COVERED_COMMANDS:
                                stats.bash.rtk_coverable_chars += chars
                                stats.bash.rtk_coverable_calls += 1
                            else:
                                stats.bash.other_chars += chars
                                stats.bash.other_calls += 1
    return stats


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def aggregate(sessions: list[SessionStats]) -> dict[str, Any]:
    by_tool_chars: dict[str, int] = defaultdict(int)
    by_tool_calls: dict[str, int] = defaultdict(int)
    bash_total = BashBreakdown()
    total_input_tokens_billed = 0
    total_cache_creation = 0
    total_cache_read = 0
    total_output = 0

    for s in sessions:
        for k, v in s.by_tool_chars.items():
            by_tool_chars[k] += v
        for k, v in s.by_tool_calls.items():
            by_tool_calls[k] += v
        bash_total.rtk_wrapped_chars += s.bash.rtk_wrapped_chars
        bash_total.rtk_coverable_chars += s.bash.rtk_coverable_chars
        bash_total.other_chars += s.bash.other_chars
        bash_total.rtk_wrapped_calls += s.bash.rtk_wrapped_calls
        bash_total.rtk_coverable_calls += s.bash.rtk_coverable_calls
        bash_total.other_calls += s.bash.other_calls
        total_input_tokens_billed += s.last_input_tokens
        total_cache_creation += s.last_cache_creation_input_tokens
        total_cache_read += s.last_cache_read_input_tokens
        total_output += s.output_tokens

    total_tool_chars = sum(by_tool_chars.values())
    bash_chars = by_tool_chars.get("Bash", 0)

    # Headline numbers
    bash_share = (bash_chars / total_tool_chars) if total_tool_chars else 0.0
    rtk_reach_of_bash = (
        (bash_total.rtk_wrapped_chars + bash_total.rtk_coverable_chars) / bash_chars
        if bash_chars else 0.0
    )
    rtk_active_of_bash = (bash_total.rtk_wrapped_chars / bash_chars) if bash_chars else 0.0
    # Effective reach over *all* tool output if RTK's full surface is active
    rtk_reach_of_total_tool_chars = (
        (bash_total.rtk_wrapped_chars + bash_total.rtk_coverable_chars) / total_tool_chars
        if total_tool_chars else 0.0
    )

    return {
        "sessions": len(sessions),
        "by_tool": [
            {"tool": k,
             "chars": v,
             "tokens_est": v // CHARS_PER_TOKEN,
             "calls": by_tool_calls[k],
             "share_of_tool_chars": (v / total_tool_chars) if total_tool_chars else 0.0}
            for k, v in sorted(by_tool_chars.items(), key=lambda kv: -kv[1])
        ],
        "totals": {
            "tool_result_chars": total_tool_chars,
            "tool_result_tokens_est": total_tool_chars // CHARS_PER_TOKEN,
            "input_tokens_billed": total_input_tokens_billed,
            "cache_creation_input_tokens": total_cache_creation,
            "cache_read_input_tokens": total_cache_read,
            "output_tokens": total_output,
        },
        "bash_breakdown": {
            "rtk_wrapped":   {"chars": bash_total.rtk_wrapped_chars,
                              "tokens_est": bash_total.rtk_wrapped_chars // CHARS_PER_TOKEN,
                              "calls": bash_total.rtk_wrapped_calls},
            "rtk_coverable": {"chars": bash_total.rtk_coverable_chars,
                              "tokens_est": bash_total.rtk_coverable_chars // CHARS_PER_TOKEN,
                              "calls": bash_total.rtk_coverable_calls},
            "other":         {"chars": bash_total.other_chars,
                              "tokens_est": bash_total.other_chars // CHARS_PER_TOKEN,
                              "calls": bash_total.other_calls},
        },
        "headline": {
            "bash_share_of_tool_results": bash_share,
            "rtk_active_of_bash": rtk_active_of_bash,
            "rtk_reach_of_bash": rtk_reach_of_bash,
            "rtk_reach_of_all_tool_results": rtk_reach_of_total_tool_chars,
        },
    }


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def fmt_pct(x: float) -> str:
    return f"{x*100:.1f}%"


def fmt_int(n: int) -> str:
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(n)


# UI styling constants — chosen to match `rtk gain`'s look.
_HEAVY_RULE_WIDTH = 60   # double-line title rule
_TABLE_RULE_WIDTH = 71   # single-line table separators
_METER_WIDTH = 24        # main reach meter
_BAR_WIDTH = 10          # per-row impact bars

def _heavy_rule() -> str:
    return "═" * _HEAVY_RULE_WIDTH

def _light_rule(width: int = _TABLE_RULE_WIDTH) -> str:
    return "─" * width

def _bar(fraction: float, width: int = _BAR_WIDTH) -> str:
    fraction = max(0.0, min(1.0, fraction))
    filled = round(fraction * width)
    return "█" * filled + "░" * (width - filled)


def render_text(agg: dict[str, Any], scope: str) -> str:
    lines: list[str] = []
    h = agg["headline"]
    t = agg["totals"]

    # ── Title ────────────────────────────────────────────────────────────
    lines.append(f"RTK Reach Analysis ({scope})")
    lines.append(_heavy_rule())
    lines.append("")

    # ── Summary stats (rtk-gain style: left label, value at col ~22) ─────
    summary = [
        ("Sessions scanned:",   str(agg["sessions"])),
        ("Tool result tokens:", fmt_int(t["tool_result_tokens_est"])),
        ("Billed input:",       fmt_int(t["input_tokens_billed"])),
        ("Cache reads:",        fmt_int(t["cache_read_input_tokens"])),
        ("Cache creations:",    fmt_int(t["cache_creation_input_tokens"])),
        ("Output tokens:",      fmt_int(t["output_tokens"])),
    ]
    label_width = max(len(label) for label, _ in summary) + 2
    for label, value in summary:
        lines.append(f"{label:<{label_width}}{value}")
    lines.append("")

    # ── Headline + reach meter ───────────────────────────────────────────
    lines.append("Reach Headline:")
    lines.append(f"  Bash share of tool results:     {fmt_pct(h['bash_share_of_tool_results'])}")
    lines.append(f"  RTK active on Bash output:      {fmt_pct(h['rtk_active_of_bash'])}")
    lines.append(f"  RTK reachable on Bash output:   {fmt_pct(h['rtk_reach_of_bash'])}")
    lines.append(f"  RTK reachable on all tools:     {fmt_pct(h['rtk_reach_of_all_tool_results'])}")
    lines.append("")
    reach = h["rtk_reach_of_all_tool_results"]
    lines.append(
        f"Reach meter: {_bar(reach, _METER_WIDTH)} "
        f"{fmt_pct(reach)} of total tool-result tokens"
    )
    lines.append("")

    # ── By Tool table ────────────────────────────────────────────────────
    lines.append("By Tool")
    lines.append(_light_rule())
    lines.append(
        f"  {'#':<3}{'Tool':<28}{'Calls':>7}"
        f"{'Tokens':>9}{'Share':>8}{'  Impact':>13}"
    )
    lines.append(_light_rule())
    by_tool = agg["by_tool"]
    if by_tool:
        max_share = max((row["share_of_tool_chars"] for row in by_tool), default=0.0) or 1.0
    for i, row in enumerate(by_tool, start=1):
        # Truncate long tool names (e.g. lengthy MCP-style names)
        name = row["tool"]
        if len(name) > 27:
            name = name[:24] + "..."
        rel = row["share_of_tool_chars"] / max_share
        lines.append(
            f" {i:>2}. {name:<28}"
            f"{row['calls']:>7}"
            f"{fmt_int(row['tokens_est']):>9}"
            f"{fmt_pct(row['share_of_tool_chars']):>8}"
            f"  {_bar(rel)}"
        )
    lines.append(_light_rule())
    lines.append("")

    # ── Bash breakdown table ─────────────────────────────────────────────
    lines.append("Bash Breakdown")
    lines.append(_light_rule())
    lines.append(
        f"  {'#':<3}{'Bucket':<18}{'Calls':>7}"
        f"{'Tokens':>9}{'Share':>8}{'  Status':>14}{'  Bar':>13}"
    )
    lines.append(_light_rule())
    bb = agg["bash_breakdown"]
    bash_total_chars = bb["rtk_wrapped"]["chars"] + bb["rtk_coverable"]["chars"] + bb["other"]["chars"]
    bash_total_chars = bash_total_chars or 1
    rows = [
        ("rtk-wrapped",    bb["rtk_wrapped"],   "active"),
        ("rtk-coverable",  bb["rtk_coverable"], "available"),
        ("other",          bb["other"],         "out-of-scope"),
    ]
    for i, (label, v, status) in enumerate(rows, start=1):
        share = v["chars"] / bash_total_chars
        lines.append(
            f" {i:>2}. {label:<18}"
            f"{v['calls']:>7}"
            f"{fmt_int(v['tokens_est']):>9}"
            f"{fmt_pct(share):>8}"
            f"  {status:<12}"
            f"  {_bar(share)}"
        )
    lines.append(_light_rule())
    lines.append("")

    # ── Notes ────────────────────────────────────────────────────────────
    lines.append("Notes")
    lines.append("  - Token counts estimated as chars / 4.")
    lines.append("  - Read / Grep / Glob bypass the Bash hook (out of RTK's reach).")
    lines.append("  - 'rtk-coverable' = RTK has a wrapper but the call didn't use it.")
    lines.append("  - Run `rtk discover` for command-level missed-opportunity detail.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Measure RTK reach over Claude Code input context.",
    )
    p.add_argument("--projects-dir", type=Path, default=DEFAULT_PROJECTS_DIR,
                   help=f"Claude Code projects dir (default: {DEFAULT_PROJECTS_DIR})")
    p.add_argument("--since", type=int, default=7,
                   help="Only sessions modified within the last N days (default: 7)")
    p.add_argument("--all", action="store_true",
                   help="Scan every project (default: current cwd's project only)")
    p.add_argument("--project", type=str, default=None,
                   help="Filter sessions by file-path substring")
    p.add_argument("--json", action="store_true",
                   help="Emit JSON instead of human-readable text")
    args = p.parse_args(argv)

    files = list(iter_session_files(
        projects_dir=args.projects_dir,
        since_days=args.since,
        only_current_project=not args.all,
        project_substr=args.project,
    ))
    if not files:
        print("No matching session JSONL files found.", file=sys.stderr)
        return 1

    sessions = []
    for f in files:
        try:
            sessions.append(parse_session(f))
        except Exception as exc:  # don't let one bad file kill the run
            print(f"warning: failed to parse {f}: {exc}", file=sys.stderr)

    agg = aggregate(sessions)

    scope_bits = []
    scope_bits.append("all projects" if args.all else "current project")
    scope_bits.append(f"last {args.since}d")
    if args.project:
        scope_bits.append(f"filter={args.project!r}")
    scope = ", ".join(scope_bits)

    if args.json:
        print(json.dumps(agg, indent=2))
    else:
        print(render_text(agg, scope))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
