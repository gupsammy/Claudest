#!/usr/bin/env python3
"""
Session formatting, time utilities, and project path helpers.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Optional


_KIND_LABELS = {
    "agent_brief": "Agent brief",
    "agent_report": "Agent report",
    "session_message": "Agent message",
    "answer": "Answer",
    "shell": "Shell",
}
COMPACTION_POINTER = "[conversation compacted here]"


def role_label(msg: dict) -> str:
    """Speaker label for a transcript row or excerpt."""
    label = _KIND_LABELS.get(msg.get("kind") or "")
    if label:
        return label
    if msg.get("is_notification"):
        return "Notification"
    return "User" if msg["role"] == "user" else "Assistant"


def fetch_transcript(cursor, branch_db_id: int, include_notifications: bool) -> list[dict]:
    """A branch's rows in order. By default: the search body, with each
    compaction summary reduced to a pointer; every stored row when
    include_notifications."""
    from memory_lib.content import transcript_sql

    clause = "" if include_notifications else f"AND {transcript_sql()}"
    cursor.execute(f"""
        SELECT m.role, m.content, m.timestamp, COALESCE(m.is_notification, 0), m.kind, m.id
        FROM branch_messages bm
        JOIN messages m ON bm.message_id = m.id
        WHERE bm.branch_id = ? {clause}
        ORDER BY m.timestamp ASC, m.id ASC
    """, (branch_db_id,))
    return [
        {"id": mid, "role": r, "timestamp": t, "is_notification": notif, "kind": kind,
         "content": COMPACTION_POINTER if kind == "compact_summary" and not include_notifications else c}
        for r, c, t, notif, kind, mid in cursor.fetchall()
    ]


def format_time(ts_str: Optional[str], fmt: str = "%H:%M") -> str:
    """
    Format ISO timestamp to specified format.
    Default: HH:MM
    """
    if not ts_str:
        return "??:??"
    try:
        dt = datetime.fromisoformat(ts_str.replace('Z', '+00:00'))
        return dt.astimezone().strftime(fmt)
    except Exception:
        return ts_str[:16] if ts_str else "??:??"


def format_time_full(ts_str: Optional[str]) -> str:
    """Format ISO timestamp to YYYY-MM-DD HH:MM."""
    return format_time(ts_str, "%Y-%m-%d %H:%M")


_WORKTREE_MARKER = "/.claude/worktrees/"
_WORKTREE_KEY_MARKER = "--claude-worktrees-"
_CODEX_WORKTREE_MARKER = "/.codex/worktrees/"
# Folderless Claude chats each get a fresh <account>/scratch-workspaces/<id>/<id>/scratch-<date>
# directory. They share one project, so a new folderless chat starts with the others' context.
_SCRATCH_MARKER = "/scratch-workspaces/"
_SCRATCH_KEY_MARKER = "-scratch-workspaces-"
SCRATCH_PROJECT_PATH = "/(scratch)"


def normalize_cwd(cwd: str) -> str:
    """Strip .claude/worktrees/<name> suffix from a raw path, returning the base repo path.

    Any folderless-chat scratch directory maps to SCRATCH_PROJECT_PATH.

    Normalizes backslashes to forward slashes first so Windows paths
    (C:\\Users\\...) match the forward-slash worktree marker.
    """
    cwd = cwd.replace("\\", "/")
    if _SCRATCH_MARKER in cwd:
        return SCRATCH_PROJECT_PATH
    idx = cwd.rfind(_WORKTREE_MARKER)
    return cwd[:idx] if idx != -1 else cwd


def codex_worktree_repo(cwd: str) -> Optional[str]:
    """Return the repo name of a Codex worktree path (~/.codex/worktrees/<id>/<repo>/...), else None.

    Codex worktree paths don't encode the main checkout's location, only its
    directory name; callers resolve that name against known projects.
    """
    cwd = cwd.replace("\\", "/")
    idx = cwd.find(_CODEX_WORKTREE_MARKER)
    if idx == -1:
        return None
    parts = cwd[idx + len(_CODEX_WORKTREE_MARKER):].split("/")
    return parts[1] if len(parts) >= 2 and parts[1] else None


def get_project_key(cwd: str) -> str:
    """Convert working directory to project key format.

    Resolves .claude/worktrees/<name> paths to the base repo path
    so worktree sessions share project context with the main repo.
    """
    return normalize_cwd(cwd).replace("/", "-").replace(":", "-").replace(".", "-")


def normalize_project_key(key: str) -> str:
    """Strip worktree suffix from an already-encoded project key.

    Encoded worktree keys contain '--claude-worktrees-' (from /.claude/worktrees/).
    Folderless-chat keys contain '-scratch-workspaces-' and all map to the scratch project.
    """
    if _SCRATCH_KEY_MARKER in key:
        return get_project_key(SCRATCH_PROJECT_PATH)
    idx = key.rfind(_WORKTREE_KEY_MARKER)
    return key[:idx] if idx != -1 else key


def parse_project_key(key: str) -> str:
    """Convert directory key back to original path (lossy — hyphens in dir names are lost).
    Prefer using session cwd metadata when available.

    Detects Windows-style keys (starting with a drive letter like 'C-') and
    reconstructs with the correct prefix. Unix keys start with '-' (from '/').
    """
    # Detect Windows drive letter: key starts with "<letter>--" (colon+slash both → hyphen)
    if len(key) >= 3 and key[0].isalpha() and key[1:3] == "--":
        parts = key[3:].replace("-", "/")
        return key[0].upper() + ":/" + parts.lstrip("/")
    parts = key.lstrip("-").replace("-", "/")
    return "/" + parts.lstrip("/")


def extract_project_name(path: str) -> str:
    """Extract short project name from path."""
    return Path(path).name


def summary_topic(context_summary: Optional[str]) -> str:
    """Pull the topic out of a rendered summary; its first line is only a date header."""
    for line in (context_summary or "").splitlines():
        if line.startswith("**Topic:**"):
            return line[len("**Topic:**"):].split(" | **Status:**")[0].strip()
    return ""


def _zoom_lines(session: dict) -> list[str]:
    return [f"{c['label']}: `{c['command']}`" for c in session.get("zoom", [])]


def _excerpt_lines(ex: dict) -> list[str]:
    """One search hit: the message before it, the passage with its address, the one after."""
    lines = []
    if ex.get("before"):
        lines.append(f"> {role_label(ex['before'])}: {ex['before']['text']}")
    address = f"m{ex['id']} · " if ex.get("id") is not None else ""
    lines.append(f"**{address}{role_label(ex)}** ({format_time_full(ex.get('timestamp'))}): {ex['text']}")
    if ex.get("after"):
        lines.append(f"> {role_label(ex['after'])}: {ex['after']['text']}")
    lines.append("")
    return lines


def format_markdown_session(session: dict, verbose: bool = False) -> str:
    """Format a single session as markdown."""
    lines = []

    started = format_time_full(session.get("started_at"))
    project = session.get("project", "Unknown")
    lines.append(f"## {project} | {started}")
    size = session.get("size")
    size_note = f"  ({size['messages']} messages, ~{size['tokens']} tokens)" if size else ""
    lines.append(f"Session: {session.get('uuid', 'unknown')[:8]}{size_note}")
    if session.get("topic"):
        lines.append(f"Topic: {session['topic']}")

    if session.get("git_branch"):
        lines.append(f"Branch: {session['git_branch']}")

    if verbose:
        files = session.get("files_modified", [])
        if files:
            lines.append("\n### Files Modified")
            for f in files[-10:]:
                lines.append(f"- `{f}`")
            if len(files) > 10:
                lines.append(f"- ...and {len(files) - 10} more")

        commits = session.get("commits", [])
        if commits:
            lines.append("\n### Commits")
            for c in commits:
                lines.append(f"- {c}")

        tool_counts = session.get("tool_counts", {})
        if tool_counts:
            sorted_tools = sorted(tool_counts.items(), key=lambda x: x[1], reverse=True)
            tools_str = ", ".join(f"{name}: {count}" for name, count in sorted_tools)
            lines.append("\n### Tools Used")
            lines.append(tools_str)

    if session.get("summary") is not None:
        lines.append("\n### Summary\n")
        summ = (session.get("summary") or "").strip()
        uuid_prefix = session.get("uuid", "")[:8]
        lines.append(summ if summ else f"_(summary unavailable — fetch full text with --session {uuid_prefix})_")
        if session.get("outline"):
            lines.append("\n### Typed turns\n")
            lines.extend(f"- m{t['id']}  {format_time(t['timestamp'], '%m-%d %H:%M')}  {t['text']}"
                         for t in session["outline"])
        if session.get("zoom"):
            lines.append("")
            lines.extend(_zoom_lines(session))
        lines.append("\n---\n")
        return "\n".join(lines)

    if session.get("excerpts") is not None:
        lines.append("\n### Excerpts\n")
        for ex in session["excerpts"]:
            lines.extend(_excerpt_lines(ex))
        lines.extend(_zoom_lines(session))
        lines.append("\n---\n" if session.get("zoom") else "---\n")
        return "\n".join(lines)

    lines.append("\n### Conversation\n")

    for msg in session.get("messages", []):
        if msg["content"] == COMPACTION_POINTER:
            lines.append(f"_{COMPACTION_POINTER}_\n")
            continue
        lines.append(f"**{role_label(msg)}:** {msg['content']}\n")

    if session.get("zoom"):
        lines.extend(_zoom_lines(session))
        lines.append("")
    lines.append("---\n")
    return "\n".join(lines)


def format_json_sessions(sessions: list[dict], extra: Optional[dict] = None) -> str:
    """Format sessions as JSON with metadata."""
    output = {
        "sessions": sessions,
        "total_sessions": len(sessions),
    }
    # Summary-mode sessions carry a "summary" string instead of a "messages" list, so
    # total_messages would always be 0 and mislead JSON consumers. Report the matching
    # counter instead.
    if any("summary" in s for s in sessions):
        output["total_summaries"] = sum(1 for s in sessions if "summary" in s)
    elif any("excerpts" in s for s in sessions):
        output["total_excerpts"] = sum(len(s["excerpts"]) for s in sessions if "excerpts" in s)
    else:
        output["total_messages"] = sum(len(s.get("messages", [])) for s in sessions)
    if extra:
        output.update(extra)
    # Escaped, a non-ASCII character prints as six; that would spend the budget on escapes.
    return json.dumps(output, indent=2, ensure_ascii=False)
