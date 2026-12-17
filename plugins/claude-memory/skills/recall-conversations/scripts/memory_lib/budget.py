"""
Output budget for the recall tools.

Every recall command prints about DEFAULT_BUDGET_TOKENS unless told otherwise.
Larger output is replaced by a smaller form of the same answer (a digest, or a
window of a transcript), and each smaller form carries the exact command that
opens what it left out. Messages are addressed as m<messages.id>: sync updates
rows in place and never deletes them, so the id keeps naming the same message.
"""

from __future__ import annotations

import argparse
import re
import shlex
import sqlite3
from pathlib import Path
from typing import Optional

from .content import transcript_sql
from .db import DEFAULT_DB_PATH
from .formatting import COMPACTION_POINTER, summary_topic

# Claude Code saves Bash output over 30,000 bytes to a file and shows a 2 KB
# preview. 6,500 tokens is 26,000 characters, which leaves room for multi-byte text.
DEFAULT_BUDGET_TOKENS = 6500
CHARS_PER_TOKEN = 4
# Plain header, section headings and zoom labels of one digest; the commands are measured.
DIGEST_OVERHEAD_CHARS = 350
DIGEST_MIN_BODY_CHARS = 200
# Below this share a digest is its topic line and one command.
DIGEST_TIGHT_SHARE_CHARS = 900
OUTLINE_MAX_LINES = 40
OUTLINE_LINE_CHARS = 100
CONTEXT_CHARS = 300
# A search passage is ~48 tokens, but one unbroken token (base64, minified JSON) can be any size.
PASSAGE_MAX_CHARS = 800
CLIPPED = "[… clipped]"

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
# Flags every printed command repeats (set by budget_chars).
_carry: list[str] = []
_carry_budget: list[str] = []
_MESSAGE_ID_RE = re.compile(r"^m?(\d+)$")
# The summarizer ends each summary with a nudge written for session-start context.
_SUMMARY_FOOTER_RE = re.compile(r"\n*\[[^\n]*proactively use /recall-conversations[^\n]*\]\s*$")


def add_budget_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--budget", type=int, default=DEFAULT_BUDGET_TOKENS,
        help=f"Target output size in tokens (default: {DEFAULT_BUDGET_TOKENS}). Larger "
             "output is reduced to digests that print the commands to read more.")
    group.add_argument("--full", action="store_true",
                       help="No budget: print everything asked for, whatever its size.")


def budget_chars(args: argparse.Namespace) -> Optional[int]:
    """The budget in characters, or None when there is none.

    Also notes a non-default --db, --budget and JSON output, so the printed
    commands read the same database at the same size in the same format.
    """
    _carry[:] = ["--db", shlex.quote(str(args.db))] if Path(args.db) != DEFAULT_DB_PATH else []
    if getattr(args, "json", False) or args.format == "json":
        _carry.append("--json")
    _carry_budget[:] = (["--budget", str(args.budget)]
                        if not args.full and 0 < args.budget != DEFAULT_BUDGET_TOKENS else [])
    if args.full or args.budget <= 0:
        return None
    return args.budget * CHARS_PER_TOKEN


def tokens(chars: int) -> int:
    return chars // CHARS_PER_TOKEN


def zoom(script: str, *parts: str) -> str:
    """A command line that runs as pasted."""
    # A command that sets its own size keeps it.
    size = [] if "--budget" in parts or "--full" in parts else _carry_budget
    return " ".join(["python3", shlex.quote(str(_SCRIPTS_DIR / script)), *parts, *size, *_carry])


def parse_message_id(raw: str) -> Optional[int]:
    """'m123' or '123' -> 123; None for anything else."""
    match = _MESSAGE_ID_RE.match(raw.strip())
    return int(match.group(1)) if match else None


def clip(text: str, max_chars: int) -> str:
    """Cut text to max_chars at a line break where one is near, and say so."""
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    newline = cut.rfind("\n")
    if newline > max_chars // 2:
        cut = cut[:newline]
    return cut.rstrip() + "\n" + CLIPPED


def one_line(text: str, max_chars: int) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= max_chars else flat[:max_chars].rstrip() + "…"


def active_branch_id(cursor: sqlite3.Cursor, session_uuid: str) -> Optional[int]:
    row = cursor.execute(
        """SELECT b.id FROM branches b JOIN sessions s ON b.session_id = s.id
           WHERE s.uuid = ? AND b.is_active = 1""", (session_uuid,)).fetchone()
    return row[0] if row else None


def _visible(include_notifications: bool) -> str:
    return "1=1" if include_notifications else transcript_sql()


def _size_sql(include_notifications: bool) -> str:
    """A row's size as it prints: a hidden compaction summary shows as a pointer."""
    if include_notifications:
        return "LENGTH(m.content)"
    return (f"CASE WHEN m.kind = 'compact_summary' THEN {len(COMPACTION_POINTER)} "
            "ELSE LENGTH(m.content) END")


def transcript_tokens(cursor: sqlite3.Cursor, branch_id: int, include_notifications: bool) -> int:
    chars = cursor.execute(f"""
        SELECT COALESCE(SUM({_size_sql(include_notifications)}), 0)
        FROM branch_messages bm JOIN messages m ON bm.message_id = m.id
        WHERE bm.branch_id = ? AND {_visible(include_notifications)}
    """, (branch_id,)).fetchone()[0]
    return tokens(chars)


def to_digest(
    cursor: sqlite3.Cursor,
    session: dict,
    share_chars: Optional[int],
    include_notifications: bool,
    outline: bool = True,
    overhead_chars: int = DIGEST_OVERHEAD_CHARS,
) -> None:
    """Turn a session dict into a digest in place.

    Its body becomes the stored summary clipped to the session's share of the
    budget, then an outline of typed turns if room is left, then zoom commands.
    """
    uuid = session["uuid"]
    session.pop("messages", None)
    branch_id = active_branch_id(cursor, uuid)
    summary = session.get("summary")
    if summary is None and branch_id is not None:
        row = cursor.execute("SELECT context_summary FROM branches WHERE id = ?",
                             (branch_id,)).fetchone()
        summary = row[0] if row else ""
    summary = _SUMMARY_FOOTER_RE.sub("", summary or "").strip()

    count, chars, first_id = cursor.execute(f"""
        SELECT COUNT(*), COALESCE(SUM({_size_sql(include_notifications)}), 0), MIN(m.id)
        FROM branch_messages bm JOIN messages m ON bm.message_id = m.id
        WHERE bm.branch_id = ? AND {_visible(include_notifications)}
    """, (branch_id,)).fetchone()
    session["size"] = {"messages": count, "tokens": tokens(chars)}

    room = None
    tight = share_chars is not None and share_chars < DIGEST_TIGHT_SHARE_CHARS
    if tight:
        topic = one_line(summary_topic(summary), 150)
        session["summary"] = f"**Topic:** {topic}" if topic else one_line(summary, 150)
        session["zoom"] = [{"label": f"Read this session (~{tokens(chars)} tokens)",
                            "command": zoom("recent_chats.py", "--session", uuid[:8])}]
        return
    if share_chars is not None:
        commands_chars = 2 * len(zoom("recent_chats.py", "--session", uuid[:8], "--full"))
        room = max(share_chars - overhead_chars - commands_chars, DIGEST_MIN_BODY_CHARS)
        summary = clip(summary, room)
        room -= len(summary)
    session["summary"] = summary

    turns: list[dict] = []
    if outline and (room is None or room >= 3 * OUTLINE_LINE_CHARS):
        lines = OUTLINE_MAX_LINES if room is None else min(OUTLINE_MAX_LINES, room // OUTLINE_LINE_CHARS)
        rows = cursor.execute("""
            SELECT m.id, m.timestamp, SUBSTR(m.content, 1, 400)
            FROM branch_messages bm JOIN messages m ON bm.message_id = m.id
            WHERE bm.branch_id = ? AND m.role = 'user' AND COALESCE(m.is_notification, 0) = 0
            ORDER BY m.timestamp ASC, m.id ASC
        """, (branch_id,)).fetchall()
        if len(rows) > lines:
            rows = [rows[i * len(rows) // lines] for i in range(lines)]
        turns = [{"id": mid, "timestamp": ts, "text": one_line(text, 70)} for mid, ts, text in rows]
    if turns:
        session["outline"] = turns

    commands = []
    if turns:
        commands.append({"label": "Read around a turn",
                         "command": zoom("recent_chats.py", "--around", f"m{turns[0]['id']}")})
    elif first_id is not None:
        commands.append({"label": "Read from the start",
                         "command": zoom("recent_chats.py", "--from", f"m{first_id}")})
    commands.append({"label": f"Read it all (~{tokens(chars)} tokens)",
                     "command": zoom("recent_chats.py", "--session", uuid[:8], "--full")})
    session["zoom"] = commands


def to_digests(
    cursor: sqlite3.Cursor,
    sessions: list[dict],
    budget: Optional[int],
    include_notifications: bool,
    outline: bool = True,
    header_chars: Optional[list[int]] = None,
) -> None:
    """Digest every session, each within an equal share of the budget.

    header_chars: rendered size of each session's header, when the caller's
    header is larger than the plain one (verbose file and commit lists).
    """
    share = budget // len(sessions) if budget is not None and sessions else None
    for i, session in enumerate(sessions):
        overhead = DIGEST_OVERHEAD_CHARS + (header_chars[i] if header_chars else 0)
        to_digest(cursor, session, share, include_notifications, outline, overhead)


def neighbours(
    cursor: sqlite3.Cursor, branch_id: int, message_id: int, include_notifications: bool,
) -> tuple[Optional[dict], Optional[dict]]:
    """The visible messages just before and after one message, clipped to one line."""
    anchor = cursor.execute("SELECT timestamp FROM messages WHERE id = ?", (message_id,)).fetchone()
    if not anchor:
        return None, None
    found = []
    for compare, order in (("<", "DESC"), (">", "ASC")):
        row = cursor.execute(f"""
            SELECT m.id, m.role, m.content, COALESCE(m.is_notification, 0), m.kind
            FROM branch_messages bm JOIN messages m ON bm.message_id = m.id
            WHERE bm.branch_id = ? AND {_visible(include_notifications)}
              AND (m.timestamp, m.id) {compare} (?, ?)
            ORDER BY m.timestamp {order}, m.id {order} LIMIT 1
        """, (branch_id, anchor[0], message_id)).fetchone()
        if row and row[4] == "compact_summary":
            row = None
        found.append(
            {"id": row[0], "role": row[1], "text": one_line(row[2], CONTEXT_CHARS),
             "is_notification": row[3], "kind": row[4]} if row else None)
    return found[0], found[1]


def window_around(
    cursor: sqlite3.Cursor, message_id: int, budget: Optional[int], include_notifications: bool,
    grow: str = "both", per_message: int = 0,
) -> Optional[dict]:
    """The messages around one message, as many as the budget holds.

    per_message is what the page prints for each message beyond its body
    (header, JSON keys); the caller measures it and it counts against the budget.

    grow: "both" spreads to either side, "forward" starts at the message,
    "back" ends at it, so successive windows meet without overlap.

    Returns {uuid, branch_id, messages, earlier, later, clipped}; earlier/later
    are the ids of the nearest messages left out on each side, or None at an
    end. A message larger than the whole budget is cut to it, and `clipped`
    holds the budget in tokens that prints it whole.
    """
    row = cursor.execute("""
        SELECT b.id, s.uuid FROM branch_messages bm
        JOIN branches b ON b.id = bm.branch_id
        JOIN sessions s ON s.id = b.session_id
        WHERE bm.message_id = ?
        ORDER BY b.is_active DESC, b.id DESC LIMIT 1
    """, (message_id,)).fetchone()
    if not row:
        return None
    branch_id, uuid = row
    order = cursor.execute(f"""
        SELECT m.id, {_size_sql(include_notifications)}
        FROM branch_messages bm JOIN messages m ON bm.message_id = m.id
        WHERE bm.branch_id = ? AND ({_visible(include_notifications)} OR m.id = ?)
        ORDER BY m.timestamp ASC, m.id ASC
    """, (branch_id, message_id)).fetchall()
    ids = [r[0] for r in order]
    sizes = [(r[1] or 0) + per_message for r in order]
    at = ids.index(message_id)

    # Grow outwards from the anchor, one message a side in turn, while it fits.
    lo = hi = at
    used = sizes[at]
    grew = True
    while grew:
        grew = False
        for side in {"both": (-1, 1), "forward": (1,), "back": (-1,)}[grow]:
            nxt = lo - 1 if side < 0 else hi + 1
            if 0 <= nxt < len(ids) and (budget is None or used + sizes[nxt] <= budget):
                used += sizes[nxt]
                lo, hi = (nxt, hi) if side < 0 else (lo, nxt)
                grew = True

    chosen = ids[lo:hi + 1]
    rows = cursor.execute(f"""
        SELECT m.id, m.role, m.content, m.timestamp, COALESCE(m.is_notification, 0), m.kind
        FROM messages m WHERE m.id IN ({",".join("?" * len(chosen))})
        ORDER BY m.timestamp ASC, m.id ASC
    """, chosen).fetchall()
    messages = [
        {"id": mid, "role": role, "timestamp": ts, "is_notification": notif, "kind": kind,
         "content": COMPACTION_POINTER if kind == "compact_summary" and not include_notifications else content}
        for mid, role, content, ts, notif, kind in rows
    ]
    clipped = None
    if budget is not None and sizes[at] > budget:
        anchor = next(m for m in messages if m["id"] == message_id)
        anchor["content"] = clip(anchor["content"], max(budget - per_message, 1))
        clipped = tokens(sizes[at]) + 1000  # the message plus header and commands
    return {
        "clipped": clipped,
        "uuid": uuid,
        "branch_id": branch_id,
        "messages": messages,
        "position": (lo + 1, hi + 1, len(ids)),
        "earlier": ids[lo - 1] if lo > 0 else None,
        "later": ids[hi + 1] if hi + 1 < len(ids) else None,
    }
