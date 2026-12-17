#!/usr/bin/env python3
"""
Search conversation sessions using full-text search (FTS5/FTS4/LIKE cascade).

Defaults to the current project (auto-detected from CWD). Use --project NAME
to target a specific project, or --all-projects to widen scope.

Returns markdown by default (token-efficient), JSON with --json or --format json.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys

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
from memory_lib.content import sanitize_fts_term, searchable_sql, strip_system_reminders
from memory_lib.db import detect_fts_support, load_settings
from memory_lib.embeddings import (
    QUERY_PROMPT,
    EmbeddingError,
    embed,
    fuse,
    index_size,
    vector_hits,
)
from memory_lib.budget import (
    PASSAGE_MAX_CHARS,
    add_budget_args,
    budget_chars,
    neighbours,
    to_digests,
    transcript_tokens,
    zoom,
)
from memory_lib.formatting import (
    fetch_transcript,
    format_json_sessions,
    format_markdown_session,
    summary_topic,
)


EXAMPLES = """
EXAMPLES
  Find decisions in current project:
    search_conversations.py -q "decided chose trade-off" --limit 10 --verbose

  Find antipatterns across all projects:
    search_conversations.py -q "again same mistake" --all-projects

  JSON output for downstream tooling:
    search_conversations.py -q "FTS5" --json | jq '.sessions[].uuid'

  Override project (auto-detect doesn't apply):
    search_conversations.py -q "auth" --project pkm

  Default output is the matching passages, each with its message id and the
  message before and after it. Read on from any hit:
    search_conversations.py -q "worktree backup"
    recent_chats.py --around m148212

  Only sessions from a date window:
    search_conversations.py -q "migration" --after 2026-12-01 --before 2026-12-15

  Whole transcripts of the matching sessions, whatever their size:
    search_conversations.py -q "worktree backup" --full
"""

EXCERPTS_PER_SESSION = 3
# FTS5 caps snippet() at 64 tokens; 48 keeps each excerpt to a few sentences.
SNIPPET_TOKENS = 48
LIKE_WINDOW_CHARS = 150
# Candidates each ranker contributes before rank fusion trims to --limit.
HYBRID_POOL_MIN = 25
EXCHANGE_EXCERPT_CHARS = 400


def fetch_excerpts(
    cursor: sqlite3.Cursor,
    branch_db_id: int,
    fts_level: str | None,
    fts_query: str | None,
    terms: list[str],
    include_notifications: bool,
) -> list[dict]:
    """Return the best-matching passages of one session, in conversation order.

    Uses the message-level index with the same query and tokenizer that ranked the
    session, so an excerpt exists exactly when the session matched on that message.
    """
    notif_clause = "" if include_notifications else f"AND {searchable_sql()}"
    if fts_level == "fts5":
        cursor.execute(f"""
            SELECT m.role, m.timestamp,
                   snippet(messages_fts, 0, '**', '**', '…', {SNIPPET_TOKENS}), m.kind, m.id
            FROM messages_fts
            JOIN messages m ON messages_fts.rowid = m.id
            JOIN branch_messages bm ON bm.message_id = m.id
            WHERE messages_fts MATCH ? AND bm.branch_id = ? {notif_clause}
            ORDER BY bm25(messages_fts) LIMIT ?
        """, (fts_query, branch_db_id, EXCERPTS_PER_SESSION))
        rows = cursor.fetchall()
    elif fts_level == "fts4":
        cursor.execute(f"""
            SELECT m.role, m.timestamp,
                   snippet(messages_fts, '**', '**', '…', -1, {SNIPPET_TOKENS}), m.kind, m.id
            FROM messages_fts
            JOIN messages m ON messages_fts.rowid = m.id
            JOIN branch_messages bm ON bm.message_id = m.id
            WHERE messages_fts MATCH ? AND bm.branch_id = ? {notif_clause}
            ORDER BY m.timestamp LIMIT ?
        """, (fts_query, branch_db_id, EXCERPTS_PER_SESSION))
        rows = cursor.fetchall()
    else:
        like = " OR ".join("m.content LIKE ?" for _ in terms)
        cursor.execute(f"""
            SELECT m.role, m.timestamp, m.content, m.kind, m.id
            FROM branch_messages bm
            JOIN messages m ON bm.message_id = m.id
            WHERE bm.branch_id = ? AND ({like}) {notif_clause}
            ORDER BY m.timestamp LIMIT ?
        """, (branch_db_id, *(f"%{t}%" for t in terms), EXCERPTS_PER_SESSION))
        rows = [(role, ts, _like_window(content or "", terms), kind, mid)
                for role, ts, content, kind, mid in cursor.fetchall()]

    rows.sort(key=lambda r: r[1] or "")
    return [{"id": mid, "role": role, "timestamp": ts, "kind": kind, "text": _cut_passage(text)}
            for role, ts, text, kind, mid in rows]


def _cut_passage(text: str) -> str:
    """Cut an oversized passage, closing a highlight the cut left open."""
    if len(text) <= PASSAGE_MAX_CHARS:
        return text
    cut = text[:PASSAGE_MAX_CHARS].rstrip("*")
    return cut + ("**" if cut.count("**") % 2 else "") + "…"


def _like_window(content: str, terms: list[str]) -> str:
    """Cut a window around the first term hit, for the no-FTS fallback."""
    lowered = content.lower()
    hits = [i for i in (lowered.find(t.lower()) for t in terms) if i != -1]
    if not hits:
        return content[: 2 * LIKE_WINDOW_CHARS]
    start = max(0, min(hits) - LIKE_WINDOW_CHARS)
    end = min(len(content), min(hits) + LIKE_WINDOW_CHARS)
    return ("…" if start else "") + content[start:end] + ("…" if end < len(content) else "")


def search_sessions(
    conn: sqlite3.Connection,
    query: str,
    fts_level: str | None,
    limit: int,
    scope: ScopeFilter | None,
    verbose: bool,
    include_notifications: bool,
    summary: bool = False,
    excerpts: bool = False,
    vector: list[tuple[int, float, int]] | None = None,
    before: str | None = None,
    after: str | None = None,
    context: bool = False,
) -> list[dict]:
    """Search sessions via FTS5/FTS4 (BM25-ranked when available) or LIKE fallback.

    With `vector` (branch_id, similarity, message_id hits from semantic search),
    keyword and vector rankings are fused by reciprocal rank.
    Each session carries one body: its summary, its matching excerpts, or every message.
    before/after window the session start, for both rankers. With `context`, each
    excerpt also carries the message before and after it.
    """
    cursor = conn.cursor()

    # context_summary is optional: an unmigrated DB may lack it. Gate the read so a
    # normal search never fails with "no such column" on an old database.
    cursor.execute("PRAGMA table_info(branches)")
    has_context_summary = "context_summary" in {row[1] for row in cursor.fetchall()}
    context_summary_col = ", b.context_summary" if has_context_summary else ""

    terms = query.split()
    if not terms:
        return []

    date_sql, date_params = "", []
    if before:
        date_sql += " AND b.started_at < ?"
        date_params.append(before)
    if after:
        date_sql += " AND b.started_at > ?"
        date_params.append(after)

    params: list = []
    fts_query = None
    pool = max(limit * 5, HYBRID_POOL_MIN) if vector is not None else limit
    columns = f"""s.id, s.uuid, b.started_at, b.ended_at, b.files_modified,
                   b.commits, s.git_branch, p.name as project, b.id as branch_db_id{context_summary_col}"""

    if fts_level in ("fts5", "fts4"):
        sanitized_terms = [sanitize_fts_term(term) for term in terms]
        sanitized_terms = [t for t in sanitized_terms if t]
        if not sanitized_terms:
            return []
        fts_query = " OR ".join(f'"{term}"' for term in sanitized_terms)

        sql = f"""
            SELECT {columns}
            FROM branches_fts
            JOIN branches b ON branches_fts.rowid = b.id
            JOIN sessions s ON b.session_id = s.id
            JOIN projects p ON s.project_id = p.id
            WHERE b.is_active = 1
              AND branches_fts MATCH ?
        """
        params.append(fts_query)

        if scope and scope.values:
            placeholders = ",".join("?" * len(scope.values))
            sql += f" AND p.{scope.column} IN ({placeholders})"
            params.extend(scope.values)
        sql += date_sql
        params.extend(date_params)

        if fts_level == "fts5":
            sql += " ORDER BY bm25(branches_fts) LIMIT ?"
        else:
            sql += " ORDER BY b.ended_at DESC LIMIT ?"
        params.append(pool)

    else:
        like_clauses = " AND ".join("b.aggregated_content LIKE ?" for _ in terms)
        sql = f"""
            SELECT {columns}
            FROM branches b
            JOIN sessions s ON b.session_id = s.id
            JOIN projects p ON s.project_id = p.id
            WHERE b.is_active = 1
              AND {like_clauses}
        """
        params.extend(f"%{term}%" for term in terms)

        if scope and scope.values:
            placeholders = ",".join("?" * len(scope.values))
            sql += f" AND p.{scope.column} IN ({placeholders})"
            params.extend(scope.values)
        sql += date_sql
        params.extend(date_params)

        sql += " ORDER BY b.ended_at DESC LIMIT ?"
        params.append(pool)

    cursor.execute(sql, params)
    sessions = cursor.fetchall()

    matched_exchange: dict[int, int] = {}
    if vector is not None:
        if date_sql and vector:
            ids = [bid for bid, _s, _m in vector]
            cursor.execute(
                f"SELECT b.id FROM branches b WHERE b.id IN ({','.join('?' * len(ids))}){date_sql}",
                ids + date_params)
            in_window = {row[0] for row in cursor.fetchall()}
            vector = [hit for hit in vector if hit[0] in in_window]
        by_branch = {row[8]: row for row in sessions}
        matched_exchange = {bid: mid for bid, _score, mid in vector}
        fused = fuse(list(by_branch), [bid for bid, _s, _m in vector], limit)
        missing = [bid for bid in fused if bid not in by_branch]
        if missing:
            cursor.execute(f"""
                SELECT {columns}
                FROM branches b
                JOIN sessions s ON b.session_id = s.id
                JOIN projects p ON s.project_id = p.id
                WHERE b.id IN ({",".join("?" * len(missing))})
            """, missing)
            by_branch.update((row[8], row) for row in cursor.fetchall())
        sessions = [by_branch[bid] for bid in fused if bid in by_branch]

    results = []
    for session in sessions:
        (_session_id, uuid, started_at, ended_at, files_json, commits_json,
         git_branch, project, branch_db_id) = session[:9]
        context_summary = session[9] if has_context_summary else None

        session_data = {
            "uuid": uuid,
            "project": project,
            "started_at": started_at,
            "ended_at": ended_at,
            "git_branch": git_branch,
        }

        if summary:
            session_data["summary"] = context_summary or ""
        elif excerpts:
            session_data["excerpts"] = fetch_excerpts(
                cursor, branch_db_id, fts_level, fts_query, terms, include_notifications
            )
            if not session_data["excerpts"] and branch_db_id in matched_exchange:
                session_data["excerpts"] = exchange_excerpt(cursor, matched_exchange[branch_db_id])
            hits = session_data["excerpts"]
            if context:
                for hit in hits:
                    hit["before"], hit["after"] = neighbours(
                        cursor, branch_db_id, hit["id"], include_notifications)
            session_data["topic"] = summary_topic(context_summary)[:120]
            size = transcript_tokens(cursor, branch_db_id, include_notifications)
            session_data["zoom"] = [
                {"label": "Read around a hit",
                 "command": zoom("recent_chats.py", "--around", f"m{hits[0]['id']}")},
            ] if hits else []
            session_data["zoom"].append(
                {"label": f"Whole session (~{size} tokens)",
                 "command": zoom("recent_chats.py", "--session", uuid[:8])})
        else:
            session_data["messages"] = fetch_transcript(cursor, branch_db_id, include_notifications)

        if verbose:
            session_data["files_modified"] = json.loads(files_json) if files_json else []
            session_data["commits"] = json.loads(commits_json) if commits_json else []

        results.append(session_data)

    return results


def exchange_excerpt(cursor: sqlite3.Cursor, message_id: int) -> list[dict]:
    """The human turn a semantic hit matched, for sessions with no keyword passage."""
    row = cursor.execute("SELECT role, timestamp, content FROM messages WHERE id = ?",
                         (message_id,)).fetchone()
    if not row:
        return []
    text = strip_system_reminders(row[2] or "")
    if len(text) > EXCHANGE_EXCERPT_CHARS:
        text = text[:EXCHANGE_EXCERPT_CHARS] + "…"
    return [{"id": message_id, "role": row[0], "timestamp": row[1], "text": text}]


def semantic_hits(
    conn: sqlite3.Connection,
    query: str,
    settings: dict,
    scope: ScopeFilter | None,
    include_notifications: bool,
    limit: int,
) -> list[tuple[int, float, int]] | None:
    """Vector hits for the query, or None when the index holds nothing for the model.

    Raises EmbeddingError when Ollama cannot embed the query.
    """
    model = settings["embedding_model"]
    if not index_size(conn, model):
        return None
    query_vec = embed([QUERY_PROMPT.format(query)], model, settings["ollama_url"], timeout=10.0)[0]
    pool = max(limit * 5, HYBRID_POOL_MIN)
    return vector_hits(conn, query_vec, model, scope, include_notifications, pool,
                       min_score=float(settings["semantic_min_score"]))


def _listed_row(session: dict) -> str:
    return f"- {(session['started_at'] or '')[:10]}  {session['uuid'][:8]}  {session.get('topic', '')}"


def format_markdown(
    sessions: list[dict], query: str, verbose: bool = False, listed: list[dict] | None = None,
) -> str:
    if not sessions and not listed:
        return f"No sessions found for query: {query}"
    total = len(sessions) + len(listed or [])
    lines = [f"# Search Results: \"{query}\" ({total} sessions)\n"]
    for session in sessions:
        lines.append(format_markdown_session(session, verbose=verbose))
    if listed:
        lines.append(f"{len(listed)} more matching sessions, best first. Read one: "
                     f"`{zoom('recent_chats.py', '--session', listed[0]['uuid'][:8])}`\n")
        lines.extend(_listed_row(s) for s in listed)
    return "\n".join(lines)


def list_overflow(sessions: list[dict], budget: int, verbose: bool) -> list[dict]:
    """Cut the lowest-ranked sessions that do not fit down to one line each.

    Removes them from `sessions` and returns them.
    """
    sizes = [len(format_markdown_session(s, verbose=verbose)) + 1 for s in sessions]
    rows = [len(_listed_row(s)) + 1 for s in sessions]
    keep = len(sessions)
    while keep > 1 and 400 + sum(sizes[:keep]) + sum(rows[keep:]) > budget:
        keep -= 1
    listed = sessions[keep:]
    del sessions[keep:]
    return listed


def main():
    safe_stdout()
    parser = argparse.ArgumentParser(
        description="Search conversation sessions by keyword (defaults to current project).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EXAMPLES,
    )
    parser.add_argument("--query", "-q", type=str, required=True,
                        help="Search keywords (BM25-ranked when FTS5 is available).")
    add_common_args(parser, default_limit=5)
    add_budget_args(parser)
    parser.add_argument("--before", type=str, help="Sessions started before this datetime (ISO).")
    parser.add_argument("--after", type=str, help="Sessions started after this datetime (ISO).")
    parser.add_argument("--excerpts", action="store_true",
                        help=f"Matching passages only (up to {EXCERPTS_PER_SESSION} per session), "
                             "without the message before and after each. The default adds "
                             "those; --full returns whole transcripts.")
    parser.add_argument("--lexical", action="store_true",
                        help="Keyword ranking only, even when semantic_search is enabled.")

    args = parser.parse_args()
    if args.excerpts and args.summary:
        emit_error("invalid_args", "--excerpts and --summary are mutually exclusive",
                   "drop one of the two flags", resolve_format(args))
        sys.exit(2)
    fmt = resolve_format(args)
    limit = validate_limit(args, fmt)
    budget = budget_chars(args)
    budget_meta = {"tokens": None if budget is None else args.budget, "reduced": None}
    # One body per session: summary, passages (the default), or with --full every message.
    passages = not args.summary and (args.excerpts or not args.full)
    listed: list[dict] = []

    settings = load_settings()
    conn = open_db_or_exit(args.db, fmt)
    try:
        scope, auto_detected = resolve_scope(args, conn, fmt)
        fts_level = detect_fts_support(conn)
        # retrieval stays None when semantic search is off, so output is unchanged.
        retrieval = vector = None
        if settings.get("semantic_search"):
            retrieval = "lexical"
            if not args.lexical:
                try:
                    vector = semantic_hits(conn, args.query, settings, scope,
                                           args.include_notifications, limit)
                except EmbeddingError as e:
                    emit_warning(f"semantic search unavailable ({e}); using keyword search", fmt)
                if vector is not None:
                    retrieval = "hybrid"
        sessions = search_sessions(
            conn,
            query=args.query,
            fts_level=fts_level,
            limit=limit,
            scope=scope,
            verbose=args.verbose,
            include_notifications=args.include_notifications,
            summary=args.summary,
            excerpts=passages,
            vector=vector,
            before=args.before,
            after=args.after,
            context=passages and not args.excerpts,
        )
        if args.summary and sessions:
            to_digests(conn.cursor(), sessions, budget, args.include_notifications, outline=False)
        elif passages and budget is not None:
            # Too large: drop the neighbouring messages, then keep one passage a session.
            def too_large() -> bool:
                return len(format_markdown(sessions, args.query, verbose=args.verbose)) > budget
            if too_large():
                budget_meta["reduced"] = "no_context"
                for s in sessions:
                    for hit in s["excerpts"]:
                        hit.pop("before", None)
                        hit.pop("after", None)
            if too_large():
                budget_meta["reduced"] = "one_passage"
                for s in sessions:
                    del s["excerpts"][1:]
            if too_large():
                budget_meta["reduced"] = "listed"
                listed = list_overflow(sessions, budget, args.verbose)
    except Exception as e:
        emit_error("query_failed", str(e), None, fmt)
        sys.exit(1)
    finally:
        conn.close()

    content_chars = sum(
        len(s.get("summary") or "")
        + sum(len(m.get("content") or "") for m in s.get("messages", []))
        + sum(len(e["text"] or "") for e in s.get("excerpts", []))
        for s in sessions
    )

    if fmt == "json":
        meta = {
            "query": args.query,
            "scope": {
                "projects": scope.values if scope else None,
                "auto_detected": auto_detected,
            },
            "has_more": len(sessions) + len(listed) == limit,
            "budget": budget_meta,
            "listed_sessions": [
                {"uuid": s["uuid"], "started_at": s["started_at"], "topic": s.get("topic", ""),
                 "command": zoom("recent_chats.py", "--session", s["uuid"][:8])}
                for s in listed
            ],
            **volume_flags(content_chars, args.summary),
        }
        if retrieval:
            meta["retrieval"] = retrieval
        print(format_json_sessions(sessions, meta))
    else:
        print(format_markdown(sessions, args.query, verbose=args.verbose, listed=listed))
        emit_volume_signal(content_chars, len(sessions), args.summary, fmt)


if __name__ == "__main__":
    main()
