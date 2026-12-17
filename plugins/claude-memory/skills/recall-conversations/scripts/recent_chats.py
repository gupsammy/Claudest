#!/usr/bin/env python3
"""
Retrieve recent conversation sessions from the memory database.

Defaults to the current project (auto-detected from CWD). Use --project NAME
to target a specific project, or --all-projects to widen scope.

Returns markdown by default (token-efficient), JSON with --json or --format json.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sqlite3
import sys
from typing import Callable

from memory_lib.cli_common import (
    ScopeFilter,
    add_common_args,
    emit_error,
    emit_volume_signal,
    emit_warning,
    open_db_or_exit,
    resolve_format,
    resolve_scope,
    safe_stdout,
    validate_limit,
    volume_flags,
)
from memory_lib.budget import (
    add_budget_args,
    budget_chars,
    parse_message_id,
    to_digests,
    window_around,
    zoom,
)
from memory_lib.formatting import (
    fetch_transcript,
    format_json_sessions,
    format_markdown_session,
    summary_topic,
)

# Hex and dashes only: the prefixes go into a LIKE pattern, so % and _ must never pass.
_SESSION_PREFIX_RE = re.compile(r"^[0-9a-fA-F-]{8,}$")


def parse_session_prefixes(raw: str, fmt: str) -> list[str]:
    """Split --session into uuid prefixes; exit 2 on any malformed entry."""
    prefixes = [p.strip().lower() for p in raw.split(",") if p.strip()]
    bad = [p for p in prefixes if not _SESSION_PREFIX_RE.match(p)]
    if not prefixes or bad:
        emit_error(
            "invalid_session",
            f"--session takes session uuids or 8+ char prefixes, got {bad or raw!r}",
            "--session 1c634ac2  (prefix shown in timeline or search output)",
            fmt,
        )
        sys.exit(2)
    return prefixes


EXAMPLES = """
EXAMPLES
  Last 5 sessions in current project (auto-detected). Output over the budget
  (6500 tokens) comes back as digests, each with the commands to read more:
    recent_chats.py --limit 5 --verbose

  Read around one message (ids are printed by digests and search hits):
    recent_chats.py --around m148212

  One whole session, whatever its size:
    recent_chats.py --session 1c634ac2 --full

  Run-retro on current project:
    recent_chats.py --limit 20 --verbose

  Cross-project recap:
    recent_chats.py --limit 10 --all-projects

  Time-bounded retrieval:
    recent_chats.py --after 2026-04-01 --before 2026-04-15

  Full uncapped arc of a project, oldest-first (triage index, no message bodies):
    recent_chats.py --project PKM --timeline --sort-order asc

  Fetch specific sessions by uuid or 8+ char prefix (from --timeline or search output):
    recent_chats.py --session 1c634ac2,9054064f --verbose

  JSON output for downstream tooling:
    recent_chats.py --limit 20 --json | jq '.sessions[].project'

  Override project (auto-detect doesn't apply):
    recent_chats.py --project claudest,pkm
"""


def get_recent_sessions(
    conn: sqlite3.Connection,
    limit: int,
    sort_order: str,
    before: str | None,
    after: str | None,
    scope: ScopeFilter | None,
    verbose: bool,
    include_notifications: bool,
    summary: bool = False,
    session_prefixes: list[str] | None = None,
) -> list[dict]:
    """Get recent sessions with their messages (or precomputed summaries if summary=True).

    session_prefixes selects sessions by uuid prefix instead of by recency; every
    match is returned, so `limit` does not apply.
    """
    cursor = conn.cursor()

    cursor.execute("PRAGMA table_info(branches)")
    branch_columns = {row[1] for row in cursor.fetchall()}
    has_tool_counts = "tool_counts" in branch_columns
    has_context_summary = "context_summary" in branch_columns

    # Both columns are optional: an unmigrated DB (opened before _migrate_columns
    # ran via the import/sync path) may lack either. Gate each read on its own probe
    # so a normal recall never fails with "no such column" on an old database.
    context_summary_col = ", b.context_summary" if has_context_summary else ""
    tool_counts_col = ", b.tool_counts" if has_tool_counts else ""
    sql = f"""
        SELECT s.id, s.uuid, b.started_at, b.ended_at, b.exchange_count,
               b.files_modified, b.commits, s.git_branch,
               p.name as project, p.path as project_path,
               b.id as branch_db_id{context_summary_col}{tool_counts_col}
        FROM sessions s
        JOIN branches b ON b.session_id = s.id AND b.is_active = 1
        JOIN projects p ON s.project_id = p.id
        WHERE 1=1
    """
    params: list = []

    if before:
        sql += " AND b.started_at < ?"
        params.append(before)
    if after:
        sql += " AND b.started_at > ?"
        params.append(after)
    if scope and scope.values:
        placeholders = ",".join("?" * len(scope.values))
        sql += f" AND p.{scope.column} IN ({placeholders})"
        params.extend(scope.values)
    if session_prefixes:
        # Prefixes are validated as hex/dash in main(), so no LIKE wildcard can leak in.
        sql += " AND (" + " OR ".join("s.uuid LIKE ?" for _ in session_prefixes) + ")"
        params.extend(f"{p}%" for p in session_prefixes)

    order = "DESC" if sort_order == "desc" else "ASC"
    sql += f" ORDER BY b.ended_at {order}"
    if not session_prefixes:
        sql += " LIMIT ?"
        params.append(limit)

    cursor.execute(sql, params)
    sessions = cursor.fetchall()

    results = []
    for session in sessions:
        # Fixed columns first, then the optional columns in SELECT order
        # (context_summary, then tool_counts) — index-based to handle any combination.
        (_session_id, uuid, started_at, ended_at, _exchange_count,
         files_json, commits_json, git_branch, project, _project_path,
         branch_db_id) = session[:11]
        col = 11
        context_summary = None
        if has_context_summary:
            context_summary = session[col]
            col += 1
        tool_counts_json = session[col] if has_tool_counts else None

        session_data = {
            "uuid": uuid,
            "project": project,
            "started_at": started_at,
            "ended_at": ended_at,
            "git_branch": git_branch,
        }

        if summary:
            session_data["summary"] = context_summary or ""
        else:
            session_data["messages"] = fetch_transcript(cursor, branch_db_id, include_notifications)

        if verbose:
            session_data["files_modified"] = json.loads(files_json) if files_json else []
            session_data["commits"] = json.loads(commits_json) if commits_json else []
            session_data["tool_counts"] = json.loads(tool_counts_json) if tool_counts_json else {}

        results.append(session_data)

    return results


def format_markdown(sessions: list[dict], verbose: bool = False) -> str:
    if not sessions:
        return "No sessions found."
    lines = [f"# Recent Conversations ({len(sessions)} sessions)\n"]
    for session in sessions:
        lines.append(format_markdown_session(session, verbose=verbose))
    return "\n".join(lines)


def get_timeline(
    conn: sqlite3.Connection,
    sort_order: str,
    before: str | None,
    after: str | None,
    scope: ScopeFilter | None,
) -> list[dict]:
    """Compact, UNCAPPED session index — one row per session, no message bodies.

    The triage primitive for reconstructing a project's full arc: a single cheap
    call returns every session ordered by time, so a miner can see the whole shape
    before deep-reading the dense ones. Carries project_path so ambiguous names
    (two projects sharing a basename) stay distinguishable per-row.
    """
    cursor = conn.cursor()

    cursor.execute("PRAGMA table_info(branches)")
    branch_columns = {row[1] for row in cursor.fetchall()}
    has_tool_counts = "tool_counts" in branch_columns
    has_context_summary = "context_summary" in branch_columns
    context_summary_col = ", b.context_summary" if has_context_summary else ""
    tool_counts_col = ", b.tool_counts" if has_tool_counts else ""

    sql = f"""
        SELECT s.uuid, p.name as project, p.path as project_path,
               s.git_branch, b.started_at, b.ended_at,
               b.exchange_count{context_summary_col}{tool_counts_col}
        FROM sessions s
        JOIN branches b ON b.session_id = s.id AND b.is_active = 1
        JOIN projects p ON s.project_id = p.id
        WHERE 1=1
    """
    params: list = []
    # An undated session sorts and compares as the earliest, so paging reaches it.
    if before:
        sql += " AND COALESCE(b.started_at, '') < ?"
        params.append(before)
    if after:
        sql += " AND COALESCE(b.started_at, '') > ?"
        params.append(after)
    if scope and scope.values:
        placeholders = ",".join("?" * len(scope.values))
        sql += f" AND p.{scope.column} IN ({placeholders})"
        params.extend(scope.values)

    order = "DESC" if sort_order == "desc" else "ASC"
    sql += f" ORDER BY b.started_at {order}"  # no LIMIT — the whole arc, by design

    cursor.execute(sql, params)

    # Stream rows straight off the cursor instead of fetchall() — the no-LIMIT
    # design means a large store could return thousands of rows, and we only ever
    # build the compact `results` list, so materialising the raw tuples too just
    # doubles peak memory. --before/--after remain the way to window the range.
    results = []
    for row in cursor:
        uuid, project, project_path, git_branch, started_at, ended_at, exchange_count = row[:7]
        col = 7
        context_summary = None
        if has_context_summary:
            context_summary = row[col]
            col += 1
        tool_counts_json = row[col] if has_tool_counts else None

        tools = 0
        if tool_counts_json:
            try:
                tools = sum(json.loads(tool_counts_json).values())
            except (ValueError, TypeError, AttributeError):
                tools = 0
        title = summary_topic(context_summary)[:120]

        results.append({
            "uuid": uuid,
            "project": project,
            "project_path": project_path,
            "git_branch": git_branch,
            "started_at": started_at,
            "ended_at": ended_at,
            "exchanges": exchange_count,
            "tools": tools,
            "title": title,
        })
    return results


def _timeline_row(r: dict) -> str:
    date = (r["started_at"] or "")[:10]
    branch = r["git_branch"] or "-"
    row = f"- {date}  [{r['exchanges']}ex/{r['tools']}t]  ({branch})  {r['project']}  {r['uuid']}"
    return f"{row}\n    {r['title']}" if r["title"] else row


def format_timeline_markdown(rows: list[dict], more: dict | None = None) -> str:
    if not rows:
        return "No sessions found."
    lines = [f"# Session Timeline ({len(rows)} sessions)\n"]
    lines.extend(_timeline_row(r) for r in rows)
    if more:
        what = "Every session, these included" if more["full"] else "Next"
        lines.append(f"\n{more['left']} more sessions. {what}: `{more['command']}`")
    return "\n".join(lines)


def fit_timeline(rows: list[dict], budget: int | None, args: argparse.Namespace, render) -> dict | None:
    """Shrink the timeline in place to the budget: titles go first, then the
    rows that do not fit. Returns {left, command, full} for the rows cut, else None.

    render(rows, more) is the text that will be printed. Every candidate cut is
    measured on it, so the fit holds for any format, path length or flag set.
    """
    def fits(shown: list[dict], more: dict | None) -> bool:
        return len(render(shown, more)) + 1 <= budget

    if budget is None or fits(rows, None):
        return None
    for r in rows:
        r["title"] = ""
    # Below two rows there is nothing to cut.
    if len(rows) < 2 or fits(rows, None):
        return None

    def next_window(last: str | None) -> str:
        """The command for the rows past `last`; with no `last`, this same timeline in full."""
        parts = ["--timeline", "--sort-order", args.sort_order]
        before, after = args.before, args.after
        if last and args.sort_order == "desc":
            before = last
        elif last:
            after = last
        parts += ["--before", shlex.quote(before)] if before else []
        parts += ["--after", shlex.quote(after)] if after else []
        if not last:
            parts.append("--full")
        if args.all_projects:
            parts.append("--all-projects")
        elif args.project:
            parts += ["--project", shlex.quote(args.project)]
        if args.cwd:
            parts += ["--cwd", shlex.quote(args.cwd)]
        return zoom("recent_chats.py", *parts)

    def cut_at(keep: int) -> tuple[int, dict]:
        """A cut after `keep` rows, moved back so rows sharing a start time stay
        together: the next window starts strictly past the last row shown."""
        tied = keep
        while tied > 1 and rows[tied - 1]["started_at"] == rows[keep]["started_at"]:
            tied -= 1
        if rows[tied - 1]["started_at"] != rows[keep]["started_at"]:
            keep = tied
        # With no timestamp to continue from (the cut falls among undated
        # sessions) the command is this same timeline in full.
        last = rows[keep - 1]["started_at"]
        return keep, {"left": len(rows) - keep, "command": next_window(last), "full": not last}

    # The largest cut whose printed page fits; one row is the floor.
    low, high = 1, len(rows) - 1
    while low < high:
        middle = (low + high + 1) // 2
        keep, more = cut_at(middle)
        if fits(rows[:keep], more):
            low = middle
        else:
            high = middle - 1
    keep, more = cut_at(low)
    del rows[keep:]
    return more


def get_window(
    conn: sqlite3.Connection, message_id: int, budget: int | None,
    include_notifications: bool, grow: str, render: Callable[[dict, str], str],
) -> tuple[dict, str] | None:
    """One session holding the messages around message_id, plus a heading.

    render(session, heading) is the page as printed. Each message prints more
    than its body (a header, JSON keys), so that cost is measured on the page
    and charged per message until the page fits. Charging it per message drops
    neighbours first; the anchor is clipped only when it cannot fit alone.
    """
    # Leave room for the header and up to three zoom lines, measured on the longest.
    room = None if budget is None else max(budget - 250 - 3 * len(
        zoom("recent_chats.py", "--around", f"m{message_id}", "--budget", "9999999")), 1)
    per_message = 0
    while True:
        found = _window_page(conn, message_id, room, include_notifications, grow, per_message)
        if not found or budget is None:
            return found
        page = len(render(*found)) + 1
        if page <= budget or per_message >= room:
            return found
        shown = found[0]["messages"]
        # What this page spends per message beyond bodies and the reserved room.
        # Charging only the overflow moves in steps too small to drop a message.
        measured = -(-(page - (budget - room) - sum(len(m["content"]) for m in shown)) // len(shown))
        per_message = max(per_message + -(-(page - budget) // len(shown)), measured)


def _window_page(
    conn: sqlite3.Connection, message_id: int, room: int | None,
    include_notifications: bool, grow: str, per_message: int,
) -> tuple[dict, str] | None:
    cursor = conn.cursor()
    window = window_around(cursor, message_id, room, include_notifications, grow, per_message)
    if not window:
        return None
    project, started_at, ended_at, git_branch = cursor.execute("""
        SELECT p.name, b.started_at, b.ended_at, s.git_branch
        FROM branches b JOIN sessions s ON b.session_id = s.id
        JOIN projects p ON s.project_id = p.id WHERE b.id = ?
    """, (window["branch_id"],)).fetchone()
    commands = []
    if window["clipped"]:
        commands.append({"label": f"m{message_id} is clipped; read it whole",
                         "command": zoom("recent_chats.py", "--around", f"m{message_id}",
                                         "--budget", str(window["clipped"]))})
    if window["earlier"] is not None:
        commands.append({"label": "Earlier",
                         "command": zoom("recent_chats.py", "--until", f"m{window['earlier']}")})
    if window["later"] is not None:
        commands.append({"label": "Later",
                         "command": zoom("recent_chats.py", "--from", f"m{window['later']}")})
    first, last, total = window["position"]
    session = {
        "uuid": window["uuid"], "project": project, "started_at": started_at,
        "ended_at": ended_at, "git_branch": git_branch,
        "messages": window["messages"], "zoom": commands,
    }
    return session, f"# Messages {first}-{last} of {total} (m{message_id})\n"


def main():
    safe_stdout()
    parser = argparse.ArgumentParser(
        description="Retrieve recent conversation sessions (defaults to current project).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EXAMPLES,
    )
    add_common_args(parser, default_limit=5)
    add_budget_args(parser)
    parser.add_argument("--sort-order", choices=["desc", "asc"], default="desc",
                        help="Sort order (default: desc).")
    parser.add_argument("--before", type=str,
                        help="Sessions before this datetime (ISO).")
    parser.add_argument("--after", type=str,
                        help="Sessions after this datetime (ISO).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--timeline", action="store_true",
                      help="Compact UNCAPPED session index (no message bodies, no 50-limit) — "
                           "the triage primitive for reconstructing a project's full arc. "
                           "Pair with --sort-order asc for oldest-first. "
                           "Note: --verbose and --summary are ignored in timeline mode.")
    mode.add_argument("--session", type=str, default=None,
                      help="Fetch specific sessions by uuid or 8+ char prefix, comma-separated. "
                           "Ignores project scope, --before/--after, and --limit.")
    mode.add_argument("--around", type=str, default=None, metavar="mID",
                      help="Messages around one message, as many as the budget holds. "
                           "Ids are printed by digests and by search hits.")
    mode.add_argument("--from", dest="start_at", type=str, default=None, metavar="mID",
                      help="Like --around, but the window starts at the message.")
    mode.add_argument("--until", dest="end_at", type=str, default=None, metavar="mID",
                      help="Like --around, but the window ends at the message.")

    args = parser.parse_args()
    fmt = resolve_format(args)
    budget = budget_chars(args)
    budget_meta = {"tokens": None if budget is None else args.budget, "reduced": None}

    for raw, grow in ((args.around, "both"), (args.start_at, "forward"), (args.end_at, "back")):
        if raw is None:
            continue
        message_id = parse_message_id(raw)
        if message_id is None:
            emit_error("invalid_message_id", f"expected a message id like m148212, got {raw!r}",
                       "--around m148212  (ids are printed by digests and search hits)", fmt)
            sys.exit(2)
        def render(session: dict, heading: str) -> str:
            if fmt == "json":
                return format_json_sessions([session], {"budget": budget_meta})
            return heading + "\n" + format_markdown_session(session, verbose=False)

        conn = open_db_or_exit(args.db, fmt)
        try:
            found = get_window(conn, message_id, budget, args.include_notifications, grow, render)
        except Exception as e:
            emit_error("query_failed", str(e), None, fmt)
            sys.exit(1)
        finally:
            conn.close()
        if not found:
            emit_error("message_not_found", f"no message m{message_id}", None, fmt)
            sys.exit(1)
        print(render(*found))
        return

    if args.timeline:
        conn = open_db_or_exit(args.db, fmt)
        try:
            scope, auto_detected = resolve_scope(args, conn, fmt)
            rows = get_timeline(conn, args.sort_order, args.before, args.after, scope)

            def render(shown: list[dict], more: dict | None) -> str:
                if fmt != "json":
                    return format_timeline_markdown(shown, more)
                return json.dumps({
                    "timeline": shown,
                    "count": len(shown),
                    "more": more,
                    "scope": {"projects": scope.values if scope else None,
                              "auto_detected": auto_detected},
                }, indent=2, ensure_ascii=False)

            more = fit_timeline(rows, budget, args, render)
        except Exception as e:
            emit_error("query_failed", str(e), None, fmt)
            sys.exit(1)
        finally:
            conn.close()
        print(render(rows, more))
        return

    limit = validate_limit(args, fmt)
    prefixes = parse_session_prefixes(args.session, fmt) if args.session else None

    conn = open_db_or_exit(args.db, fmt)
    try:
        # A uuid already names its session, so --session bypasses scope and dates.
        if prefixes:
            scope, auto_detected = None, False
        else:
            scope, auto_detected = resolve_scope(args, conn, fmt)
        sessions = get_recent_sessions(
            conn,
            limit=limit,
            sort_order=args.sort_order,
            before=None if prefixes else args.before,
            after=None if prefixes else args.after,
            scope=scope,
            verbose=args.verbose,
            include_notifications=args.include_notifications,
            summary=args.summary,
            session_prefixes=prefixes,
        )
        # Summaries are digests already; transcripts become digests when too large.
        too_large = (not args.summary and budget is not None
                     and len(format_markdown(sessions, verbose=args.verbose)) > budget)
        if sessions and (args.summary or too_large):
            headers = [
                len(format_markdown_session({**s, "messages": [], "summary": None}, verbose=True))
                for s in sessions
            ] if args.verbose else None
            # File, commit and tool lists alone can pass the budget; they go first.
            if headers and budget is not None and sum(headers) > budget // 2:
                for s in sessions:
                    for key in ("files_modified", "commits", "tool_counts"):
                        s.pop(key, None)
                headers, args.verbose = None, False
                emit_warning("--verbose details dropped to fit the budget; "
                             "ask for fewer sessions or pass --full", fmt)
            to_digests(conn.cursor(), sessions, budget, args.include_notifications,
                       header_chars=headers)
            budget_meta["reduced"] = "digest" if too_large else None
    except Exception as e:
        emit_error("query_failed", str(e), None, fmt)
        sys.exit(1)
    finally:
        conn.close()

    if prefixes:
        missing = [p for p in prefixes if not any(s["uuid"].startswith(p) for s in sessions)]
        if missing:
            emit_warning(f"No session matches: {', '.join(missing)}", fmt)

    content_chars = sum(
        len(s.get("summary") or "")
        + sum(len(m.get("content") or "") for m in s.get("messages", []))
        for s in sessions
    )

    if fmt == "json":
        meta = {
            "scope": {
                "projects": scope.values if scope else None,
                "auto_detected": auto_detected,
            },
            "has_more": not prefixes and len(sessions) == limit,
            "budget": budget_meta,
            **volume_flags(content_chars, args.summary),
        }
        print(format_json_sessions(sessions, meta))
    else:
        print(format_markdown(sessions, verbose=args.verbose))
        emit_volume_signal(content_chars, len(sessions), args.summary, fmt)


if __name__ == "__main__":
    main()
