#!/usr/bin/env python3
"""
JSONL parsing, branch detection, and metadata extraction.
"""

from __future__ import annotations

import json
import sqlite3
import uuid as uuidlib
from pathlib import Path
from typing import Generator

from memory_lib.content import (
    classify_entry,
    classify_user_text,
    extract_commits,
    extract_files_modified,
    extract_text_content,
    is_tool_result,
    parse_origin,
    searchable_sql,
)


def parse_jsonl_file(filepath: Path) -> Generator[dict, None, None]:
    """Parse JSONL file, yielding user/assistant entries for import."""
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if obj.get("isMeta") and not obj.get("origin"):
                    continue
                if obj.get("type") in ("user", "assistant"):
                    yield obj
            except json.JSONDecodeError:
                pass


def parse_all_with_uuids(filepath: Path) -> Generator[dict, None, None]:
    """
    Parse JSONL file yielding ALL entries with UUIDs.
    Used for building the parentUuid chain to find branches.
    """
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if obj.get("uuid"):
                    yield obj
            except json.JSONDecodeError:
                pass


_AGENT_TOOLS = ("Agent", "Task")
# A foreground result that only points at a report delivered another way.
_REPORT_POINTERS = ("Async agent launched", "This agent's report was delivered")


def _block_text(content) -> str:
    """Text of a tool_result's content: a string or a list of text blocks."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
    return ""


def _synthetic(session_uuid: str, tag: str, key: str, anchor: dict, role: str, kind: str, text: str) -> dict:
    return {
        "uuid": str(uuidlib.uuid5(uuidlib.NAMESPACE_URL, f"claude:{session_uuid}:{tag}:{key}")),
        "parentUuid": anchor.get("uuid"),
        "anchorUuid": anchor.get("uuid"),
        "type": role,
        "timestamp": anchor.get("timestamp"),
        "message": {"role": role, "content": [{"type": "text", "text": text}]},
        "memoryKind": kind,
    }


def synthesize_entries(filepath: Path, session_uuid: str) -> list[dict]:
    """Message-shaped entries for session content the harness stores in other shapes.

    Mid-turn messages (queued_command attachments), delegation briefs and
    foreground reports (Agent/Task tool calls) and AskUserQuestion answers.
    Each carries memoryKind and anchorUuid, the transcript entry it came from;
    attach_synthetic puts it on every branch that holds the anchor.
    """
    out: list[dict] = []
    queued: list[dict] = []
    pending: list[dict] = []  # queued prompts no typed turn has followed yet
    delivered: set[str] = set()

    def typed_turn(texts: list[str], wordless: bool = False) -> None:
        # A queued prompt that is not absorbed mid-turn is delivered as the
        # next typed turn, so that turn is its only possible copy. Any other
        # typed turn, one with no text (an image) included, means the prompts
        # still pending were absorbed. One user entry is one turn, whatever
        # context blocks ride along with it.
        # Known limit: a mid-turn prompt typed again as the very next turn
        # reads as delivered and is hidden; the transcript cannot tell them apart.
        typed = [t for t in texts if not classify_user_text(t)[1]]
        if wordless and not typed:
            pending.clear()
            return
        matched = False
        for text in typed:
            for obj in reversed(pending):
                if _block_text(obj["attachment"]["prompt"]) == text:
                    pending.remove(obj)
                    delivered.add(obj["uuid"])
                    matched = True
                    break
        if typed and not matched:
            pending.clear()
    tool_names: dict[str, str] = {}

    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"queued_command"' not in line and '"tool_' not in line and '"user"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            entry_type = obj.get("type")
            if not obj.get("uuid"):
                continue

            if entry_type == "attachment":
                att = obj.get("attachment") or {}
                if att.get("type") == "queued_command" and att.get("prompt"):
                    queued.append(obj)
                    pending.append(obj)
                continue

            content = (obj.get("message") or {}).get("content")
            if entry_type == "assistant" and isinstance(content, list):
                for block in content:
                    if not (isinstance(block, dict) and block.get("type") == "tool_use"):
                        continue
                    tool_names[block.get("id", "")] = block.get("name", "")
                    if block.get("name") in _AGENT_TOOLS:
                        inp = block.get("input") or {}
                        head = " ".join(
                            p for p in (f"[{inp.get('subagent_type')}]" if inp.get("subagent_type") else "",
                                        inp.get("description") or "") if p)
                        text = "\n\n".join(p for p in (head, inp.get("prompt") or "") if p)
                        if text:
                            out.append(_synthetic(session_uuid, "brief", block.get("id", ""),
                                                  obj, "assistant", "agent_brief", text))
            elif entry_type == "user":
                # parse_jsonl_file never stores a meta entry, so it is no turn.
                is_turn = not (obj.get("isMeta") and not obj.get("origin"))
                if isinstance(content, str):
                    if is_turn:
                        typed_turn([content.strip()])
                    continue
                if not isinstance(content, list):
                    continue
                kinds = [b.get("type") for b in content if isinstance(b, dict)]
                # Nor is an entry that returns a tool result, whatever rides along.
                if is_turn and "tool_result" not in kinds:
                    typed_turn([b.get("text", "").strip() for b in content
                                if isinstance(b, dict) and b.get("type") == "text"],
                               wordless=any(k != "text" for k in kinds))
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") != "tool_result" or block.get("is_error"):
                        continue
                    name = tool_names.get(block.get("tool_use_id", ""))
                    text = _block_text(block.get("content"))
                    if not text:
                        continue
                    if name in _AGENT_TOOLS and not text.startswith(_REPORT_POINTERS):
                        out.append(_synthetic(session_uuid, "report", block["tool_use_id"],
                                              obj, "user", "agent_report", text))
                    elif name == "AskUserQuestion":
                        out.append(_synthetic(session_uuid, "answer", block["tool_use_id"],
                                              obj, "user", "answer", text))

    for obj in queued:
        att = obj["attachment"]
        prompt = att["prompt"]
        if obj["uuid"] in delivered:
            # Stored hidden, not skipped: a sync that ran before the delivery
            # stored this prompt as a typed turn, and only a row can correct it.
            kind = "harness"
        elif att.get("humanTurn") or (att.get("origin") or {}).get("kind") == "human":
            kind = "typed"
        else:
            kind = classify_user_text(prompt)[0]
            if kind in ("typed", "scheduled"):
                kind = "harness"
        out.append({
            "uuid": obj["uuid"],
            "parentUuid": obj.get("parentUuid"),
            "anchorUuid": obj["uuid"],
            "type": "user",
            "timestamp": obj.get("timestamp"),
            "message": {"role": "user", "content": prompt},
            "memoryKind": kind,
        })
    return out


def attach_synthetic(branches: list[dict], extras: list[dict]) -> None:
    """Put each synthesized entry on every branch that holds its anchor."""
    for branch in branches:
        uuids = branch["uuids"]
        uuids.update(e["uuid"] for e in extras if e["anchorUuid"] in uuids)


def forked_from(all_entries: list[dict], session_uuid: str) -> str | None:
    """Parent session of a forked or resumed transcript: the sessionId its copied entries carry."""
    counts: dict[str, int] = {}
    for entry in all_entries:
        # A subagent transcript carries its parent's sessionId; it is not a fork.
        if entry.get("isSidechain"):
            continue
        sid = entry.get("sessionId")
        if sid and sid != session_uuid:
            counts[sid] = counts.get(sid, 0) + 1
    return max(counts, key=lambda k: counts[k]) if counts else None


def extract_session_metadata(entries: list[dict]) -> dict:
    """Extract session metadata from entries."""
    metadata = {
        "started_at": None,
        "ended_at": None,
        "git_branch": None,
        "cwd": None,
    }

    for entry in entries:
        ts = entry.get("timestamp")
        if ts:
            if metadata["started_at"] is None or ts < metadata["started_at"]:
                metadata["started_at"] = ts
            if metadata["ended_at"] is None or ts > metadata["ended_at"]:
                metadata["ended_at"] = ts

        if not metadata["git_branch"]:
            metadata["git_branch"] = entry.get("gitBranch")
        if not metadata["cwd"]:
            metadata["cwd"] = entry.get("cwd")

    return metadata


def find_all_branches(all_entries: list[dict]) -> list[dict]:
    """
    Find all conversation branches (from rewinds).

    Returns list of branches, each with:
      - leaf_uuid: UUID of the last message in this branch
      - uuids: set of all UUIDs on this branch path
      - is_active: True if this is the current active branch
      - fork_point_uuid: UUID where this branch diverged (None for active)

    Algorithm:
    1. Find active branch (trace from latest message back to root)
    2. Find fork points on the active path where non-active children
       lead to subtrees with user messages (actual rewinds, not tree noise)
    3. For each rewind fork, collect the abandoned subtree + common prefix
    """
    uuid_to_entry: dict[str, dict] = {}
    uuid_to_parent: dict[str, str | None] = {}

    for entry in all_entries:
        uuid = entry.get("uuid")
        if not uuid:
            continue
        uuid_to_entry[uuid] = entry
        # A compaction boundary starts a fresh parent chain and points back
        # through logicalParentUuid; follow it or every compaction cuts the
        # active branch down to the text after it.
        uuid_to_parent[uuid] = entry.get("parentUuid") or entry.get("logicalParentUuid")

    if not uuid_to_entry:
        return []

    # One edge per distinct uuid. Transcripts can repeat a line many times; an
    # edge per line turns each repeat into a fork, and walks over those forks
    # grow exponentially with chain depth (issue #81).
    children: dict[str, list[str]] = {}
    for uuid, parent in uuid_to_parent.items():
        if parent:
            children.setdefault(parent, []).append(uuid)

    def ancestors(uuid: str) -> set[str]:
        """uuid and every ancestor; stops at a repeat so a corrupt cycle ends."""
        result: set[str] = set()
        current: str | None = uuid
        while current and current not in result:
            result.add(current)
            current = uuid_to_parent.get(current)
        return result

    def collect_subtree(uuid: str) -> set[str]:
        result: set[str] = set()
        stack = [uuid]
        while stack:
            node = stack.pop()
            if node in result:
                continue
            result.add(node)
            stack.extend(children.get(node, []))
        return result

    # Step 1: Find active branch (latest -> root)
    latest = max(uuid_to_entry.values(), key=lambda e: e.get("timestamp") or "")
    active_uuids = ancestors(latest["uuid"])

    branches: list[dict] = [
        {"leaf_uuid": latest["uuid"], "uuids": active_uuids, "is_active": True, "fork_point_uuid": None}
    ]

    # Step 2: Find rewind forks on the active path. Only a typed turn marks a
    # rewind: parallel tool calls also fork, with user-type tool results below.
    def is_typed_turn(entry: dict) -> bool:
        return entry.get("type") == "user" and not is_tool_result(
            (entry.get("message") or {}).get("content")
        )

    def has_user_descendant(uuid: str) -> bool:
        return any(
            is_typed_turn(uuid_to_entry.get(node, {})) for node in collect_subtree(uuid)
        )

    for uuid in active_uuids:
        kids = children.get(uuid, [])
        if len(kids) <= 1:
            continue

        for kid in kids:
            if kid in active_uuids:
                continue
            if not has_user_descendant(kid):
                continue

            # Real rewind fork — build the abandoned branch
            # Common prefix: fork point back to root
            prefix = ancestors(uuid)

            subtree = collect_subtree(kid)
            branch_uuids = prefix | subtree

            subtree_entries = [uuid_to_entry[u] for u in subtree if u in uuid_to_entry]
            if not subtree_entries:
                continue
            leaf = max(subtree_entries, key=lambda e: e.get("timestamp") or "")

            branches.append({
                "leaf_uuid": leaf["uuid"],
                "uuids": branch_uuids,
                "is_active": False,
                "fork_point_uuid": uuid,
            })

    return branches


def compute_branch_metadata(entries: list[dict]) -> tuple[int, list[str], list[str], dict[str, int]]:
    """
    Compute metadata for a branch's entries in one pass.
    Returns: (exchange_count, files_modified, commits, tool_counts)
    """
    exchange_count = 0
    all_files = []
    all_commits = []
    tool_counts: dict[str, int] = {}
    has_user = False

    for entry in entries:
        entry_type = entry.get("type")
        if entry_type not in ("user", "assistant"):
            continue

        message = entry.get("message", {})
        content = message.get("content", "")

        if entry_type == "user" and is_tool_result(content):
            continue

        if classify_entry(entry)[1]:
            continue

        if entry_type == "user":
            if has_user:
                exchange_count += 1
            has_user = True

        if entry_type == "assistant":
            all_files.extend(extract_files_modified(content))
            all_commits.extend(extract_commits(content))
            # Count tool usage from all assistant entries (including tool-only ones)
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "tool_use":
                        tool_name = item.get("name", "")
                        if tool_name:
                            tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1

    if has_user:
        exchange_count += 1

    # Deduplicate files preserving order
    seen = {}
    unique_files = []
    for f in all_files:
        if f not in seen:
            seen[f] = True
            unique_files.append(f)

    return exchange_count, unique_files, all_commits, tool_counts


def insert_messages(cursor: sqlite3.Cursor, session_id: int, messages: list[dict], valid_uuids: set[str]) -> int:
    """Store a session's entries that sit on a branch; returns the number added.

    Rows are never rewritten or deleted, with one exception: kind and
    is_notification follow the parser, so a classification fix reaches rows
    stored before it.
    """
    cursor.execute(
        "SELECT uuid, kind, COALESCE(is_notification, 0) FROM messages "
        "WHERE session_id = ? AND uuid IS NOT NULL", (session_id,))
    existing = {row[0]: (row[1], row[2]) for row in cursor.fetchall()}

    new_count = 0
    for entry in messages:
        entry_type = entry.get("type")
        if entry_type not in ("user", "assistant"):
            continue
        content = (entry.get("message") or {}).get("content", "")
        if entry_type == "user" and is_tool_result(content):
            continue
        uuid = entry.get("uuid")
        if not uuid or uuid not in valid_uuids:
            continue

        tags = classify_entry(entry)
        if uuid in existing:
            if existing[uuid] != tags:
                cursor.execute(
                    "UPDATE messages SET kind = ?, is_notification = ? WHERE session_id = ? AND uuid = ?",
                    (*tags, session_id, uuid))
                existing[uuid] = tags
            continue

        text, has_tool_use, has_thinking, tool_summary = extract_text_content(content)
        if not text:
            continue
        cursor.execute("""
            INSERT INTO messages (session_id, uuid, parent_uuid, timestamp, role, content, tool_summary,
                                  has_tool_use, has_thinking, is_notification, origin, kind)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, uuid) DO NOTHING
        """, (
            session_id, uuid, entry.get("parentUuid"), entry.get("timestamp"), entry_type, text,
            tool_summary, has_tool_use, has_thinking, tags[1], parse_origin(entry), tags[0],
        ))
        if cursor.rowcount > 0:
            new_count += 1
            existing[uuid] = tags
    return new_count


def aggregate_branch_content(cursor: sqlite3.Cursor, branch_db_id: int) -> str:
    """Concatenate a branch's search body (see searchable_sql) in timestamp order."""
    cursor.execute(f"""
        SELECT m.content FROM branch_messages bm
        JOIN messages m ON bm.message_id = m.id
        WHERE bm.branch_id = ? AND {searchable_sql()}
        ORDER BY m.timestamp ASC, m.id ASC
    """, (branch_db_id,))
    return "\n".join(row[0] for row in cursor.fetchall())


def prune_stale_branches(cursor: sqlite3.Cursor, session_id: int, leaf_uuids: set[str]) -> None:
    """Drop branch rows a fresh parse of the whole transcript no longer yields.

    Each sync used to leave its previous active leaf behind as an extra branch.
    Branches are derived from the transcript, so the current parse is the truth;
    messages are untouched.
    """
    cursor.execute("SELECT id, leaf_uuid FROM branches WHERE session_id = ?", (session_id,))
    stale = [bid for bid, leaf in cursor.fetchall() if leaf not in leaf_uuids]
    for i in range(0, len(stale), 500):
        chunk = stale[i:i + 500]
        ph = ",".join("?" * len(chunk))
        cursor.execute(f"DELETE FROM branch_messages WHERE branch_id IN ({ph})", chunk)
        cursor.execute(f"DELETE FROM branches WHERE id IN ({ph})", chunk)
