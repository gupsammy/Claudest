"""Message kinds: session content the harness stores outside user/assistant
entries reaches memory, and each kind is searchable or not by its kind."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

HOOKS_DIR = Path(__file__).parent.parent.parent / "plugins" / "claude-memory" / "hooks"
sys.path.insert(0, str(HOOKS_DIR))

import memory_lib.db as db_module
from import_conversations import import_session
from memory_lib.content import classify_stored, classify_user_text
from memory_lib.db import SCHEMA, _migrate_columns, get_db_connection
from memory_lib.formatting import COMPACTION_POINTER, fetch_transcript, format_markdown_session
from sync_current import sync_session

SID = "11111111-2222-3333-4444-555555555555"
PARENT_SID = "99999999-2222-3333-4444-555555555555"
COMPACTION = "This session is being continued from a previous conversation that ran out of context."


def _ts(i: int) -> str:
    return f"2026-12-01T10:{i:02d}:00Z"


def _transcript(session_id: str = SID) -> list[dict]:
    """One turn that delegates, asks a question, takes a mid-turn message and a
    background report, is interrupted, compacts and goes on."""
    chain: list[dict] = []

    def add(entry: dict) -> dict:
        entry["uuid"] = f"e{len(chain)}"
        entry["parentUuid"] = chain[-1]["uuid"] if chain else None
        entry["timestamp"] = _ts(len(chain))
        entry.setdefault("sessionId", session_id)
        chain.append(entry)
        return entry

    def user(content, **extra):
        return add({"type": "user", "message": {"role": "user", "content": content}, **extra})

    def assistant(blocks):
        return add({"type": "assistant", "message": {"role": "assistant", "content": blocks}})

    def queued(prompt, **att):
        return add({"type": "attachment", "attachment": {"type": "queued_command", "prompt": prompt, **att}})

    user("audit the importer")
    assistant([{"type": "text", "text": "Sending a scout."},
               {"type": "tool_use", "id": "tu_fg", "name": "Agent",
                "input": {"subagent_type": "Explore", "description": "Scout parser",
                          "prompt": "List every entry type the zebrafinch parser drops."}}])
    user([{"type": "tool_result", "tool_use_id": "tu_fg",
           "content": [{"type": "text", "text": "The parser drops quokkaline attachments."}]}])
    assistant([{"type": "tool_use", "id": "tu_bg", "name": "Agent",
                "input": {"description": "Background scout", "prompt": "Count the rows."}}])
    user([{"type": "tool_result", "tool_use_id": "tu_bg",
           "content": [{"type": "text", "text": "Async agent launched successfully. agentId: a1"}]}])
    assistant([{"type": "tool_use", "id": "tu_ask", "name": "AskUserQuestion", "input": {"questions": []}}])
    user([{"type": "tool_result", "tool_use_id": "tu_ask",
           "content": 'The user answered: "Which table?"="One table with a wombatkind column"'}])
    queued("also check the narwhalfork case", humanTurn=True, origin={"kind": "human"})
    queued("<task-notification>\n<result>Background scout found 42 axolotlrows.</result>\n</task-notification>",
           origin={"kind": "task-notification"})
    assistant([{"type": "text", "text": "Noted both."}])
    user([{"type": "text", "text": "[Request interrupted by user]"}])
    user(COMPACTION + " Summary: capybarasummary.", isCompactSummary=True)
    user("carry on after the compaction")
    assistant([{"type": "text", "text": "Carrying on."}])
    return chain


def _write(path: Path, entries: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return path


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.executescript(SCHEMA)
    _migrate_columns(c)
    yield c
    c.close()


@pytest.fixture
def synced(conn, tmp_path):
    path = _write(tmp_path / "-test-project" / f"{SID}.jsonl", _transcript())
    sync_session(conn, path, path.parent)
    conn.commit()
    return conn, path


def _rows(conn) -> dict[str, tuple[str, int, str]]:
    """kind -> (role, is_notification, content) for kinds stored once; lists for typed/assistant."""
    out: dict = {}
    for kind, role, notif, content in conn.execute(
            "SELECT kind, role, is_notification, content FROM messages ORDER BY timestamp, id"):
        out.setdefault(kind, []).append((role, notif, content))
    return out


def _active(conn) -> tuple[int, str, int]:
    return conn.execute(
        "SELECT id, aggregated_content, exchange_count FROM branches WHERE is_active = 1").fetchone()


class TestSyncStoresEveryKind:
    def test_mid_turn_message_is_a_typed_turn(self, synced):
        conn, _ = synced
        typed = [c for _, notif, c in _rows(conn)["typed"] if not notif]
        assert "also check the narwhalfork case" in typed
        _, agg, exchanges = _active(conn)
        assert "narwhalfork" in agg
        # audit / mid-turn / carry on: the interrupt and compaction are not turns.
        assert exchanges == 3

    def test_delegated_work_is_stored_and_searchable_but_not_a_turn(self, synced):
        conn, _ = synced
        rows = _rows(conn)
        briefs = rows["agent_brief"]
        assert [r[:2] for r in briefs] == [("assistant", 1), ("assistant", 1)]
        assert briefs[0][2].startswith("[Explore] Scout parser")
        assert "zebrafinch" in briefs[0][2]
        # The foreground report and the background one that arrived mid-turn;
        # the "Async agent launched" pointer is not a report.
        reports = [c for _, _, c in rows["agent_report"]]
        assert len(reports) == 2
        assert any("quokkaline" in c for c in reports) and any("axolotlrows" in c for c in reports)
        assert rows["answer"] == [("user", 1, 'The user answered: "Which table?"="One table with a wombatkind column"')]
        agg = _active(conn)[1]
        for word in ("zebrafinch", "quokkaline", "axolotlrows", "wombatkind"):
            assert word in agg

    def test_fts_finds_an_agent_report(self, synced):
        conn, _ = synced
        try:
            hit = conn.execute(
                "SELECT COUNT(*) FROM branches_fts WHERE branches_fts MATCH 'quokkaline'").fetchone()[0]
        except sqlite3.OperationalError:
            pytest.skip("no FTS in this SQLite build")
        assert hit == 1

    def test_noise_and_compaction_stay_out_of_search(self, synced):
        conn, _ = synced
        rows = _rows(conn)
        assert rows["interrupt"] == [("user", 1, "[Request interrupted by user]")]
        assert rows["compact_summary"][0][1] == 1
        agg = _active(conn)[1]
        assert "capybarasummary" not in agg and "Request interrupted" not in agg

    def test_everything_sits_on_the_one_active_branch(self, synced):
        conn, _ = synced
        assert conn.execute("SELECT COUNT(*) FROM branches").fetchone()[0] == 1
        orphans = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE id NOT IN (SELECT message_id FROM branch_messages)"
        ).fetchone()[0]
        assert orphans == 0

    def test_resync_adds_nothing(self, synced):
        conn, path = synced
        before = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        assert sync_session(conn, path, path.parent) == 0
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == before

    def test_queued_prompt_already_delivered_as_a_turn_is_not_stored_twice(self, conn, tmp_path):
        # Cut after the two queued prompts and the reply: the next typed turn is the delivery.
        entries = _transcript()[:10]
        entries.append({"type": "user", "uuid": "dup", "parentUuid": entries[-1]["uuid"],
                        "timestamp": _ts(len(entries)), "sessionId": SID,
                        "message": {"role": "user", "content": "also check the narwhalfork case"}})
        path = _write(tmp_path / "-test-project" / f"{SID}.jsonl", entries)
        sync_session(conn, path, path.parent)
        assert self._typed(conn, "also check the narwhalfork case") == ["dup"]
        assert _active(conn)[1].count("narwhalfork") == 1

    @staticmethod
    def _typed(conn, content: str) -> list[str]:
        return [r[0] for r in conn.execute(
            "SELECT uuid FROM messages WHERE content = ? AND kind = 'typed' ORDER BY timestamp", (content,))]

    @staticmethod
    def _chain(*specs) -> list[dict]:
        """Entries from (type, payload): user text or blocks, assistant, or a queued human prompt."""
        entries = []
        for i, (kind, payload) in enumerate(specs):
            entry = {"uuid": f"t{i}", "parentUuid": f"t{i - 1}" if i else None,
                     "timestamp": _ts(i), "sessionId": SID}
            if kind == "queued":
                entry.update(type="attachment", attachment={
                    "type": "queued_command", "prompt": payload, "humanTurn": True, "origin": {"kind": "human"}})
            else:
                content = [{"type": "text", "text": payload}] if kind == "assistant" else payload
                entry.update(type=kind, message={"role": kind, "content": content})
            entries.append(entry)
        return entries

    def test_delivery_with_a_context_block_is_not_stored_twice(self, conn, tmp_path):
        ide = {"type": "text", "text": "<ide_opened_file>parser.py</ide_opened_file>"}
        entries = self._chain(
            ("user", "start"), ("queued", "fix the tests"), ("queued", "then lint"), ("assistant", "Working."),
            ("user", [ide, {"type": "text", "text": "fix the tests"}]), ("assistant", "Fixed."),
            ("user", [{"type": "text", "text": "then lint"}, ide]))
        path = _write(tmp_path / "-test-project" / f"{SID}.jsonl", entries)
        sync_session(conn, path, path.parent)
        assert self._typed(conn, "fix the tests") == []  # only inside t4, with its context block
        assert self._typed(conn, "then lint") == []
        body = _active(conn)[1]
        assert body.count("fix the tests") == 1 and body.count("then lint") == 1

    def test_image_only_turn_ends_the_wait_for_a_delivery(self, conn, tmp_path):
        image = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}]
        entries = self._chain(("user", "start"), ("queued", "continue"), ("assistant", "Working."),
                              ("user", image), ("assistant", "Seen."), ("user", "continue"))
        path = _write(tmp_path / "-test-project" / f"{SID}.jsonl", entries)
        sync_session(conn, path, path.parent)
        assert self._typed(conn, "continue") == ["t1", "t5"]

    @pytest.mark.parametrize("shape", ["meta_image", "meta_text", "tool_result_with_image",
                                       "tool_result_with_text"])
    def test_entry_that_is_not_a_turn_does_not_end_the_wait(self, conn, tmp_path, shape):
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}
        between = {
            "meta_image": [image],
            "meta_text": "Base directory for this skill: /tmp/skill",
            "tool_result_with_image": [{"type": "tool_result", "tool_use_id": "tu_x", "content": "ok"}, image],
            "tool_result_with_text": [{"type": "tool_result", "tool_use_id": "tu_x", "content": "ok"},
                                      {"type": "text", "text": "note from a hook"}],
        }[shape]
        entries = self._chain(("user", "start"), ("queued", "fix it"), ("assistant", "Working."),
                              ("user", between), ("assistant", "Seen."), ("user", "fix it"))
        if shape.startswith("meta"):
            entries[3]["isMeta"] = True
        path = _write(tmp_path / "-test-project" / f"{SID}.jsonl", entries)
        sync_session(conn, path, path.parent)
        assert self._typed(conn, "fix it") == ["t5"]

    def test_prompt_stored_by_a_sync_before_its_delivery_is_hidden_after(self, conn, tmp_path):
        entries = self._chain(("user", "start"), ("queued", "fix the tests"), ("assistant", "Working."),
                              ("user", "fix the tests"), ("assistant", "Fixed."))
        path = _write(tmp_path / "-test-project" / f"{SID}.jsonl", entries[:3])
        sync_session(conn, path, path.parent)
        assert self._typed(conn, "fix the tests") == ["t1"]
        _write(path, entries)
        sync_session(conn, path, path.parent)
        assert self._typed(conn, "fix the tests") == ["t3"]
        _, body, exchanges = _active(conn)
        assert body.count("fix the tests") == 1
        assert exchanges == 2

    def test_mid_turn_message_repeating_an_earlier_turn_is_kept(self, conn, tmp_path):
        def entry(i, kind, **body):
            return {"type": kind, "uuid": f"r{i}", "parentUuid": f"r{i - 1}" if i else None,
                    "timestamp": _ts(i), "sessionId": SID, **body}

        said = {"message": {"role": "user", "content": "continue"}}
        queued = {"attachment": {"type": "queued_command", "prompt": "continue",
                                 "humanTurn": True, "origin": {"kind": "human"}}}
        reply = {"message": {"role": "assistant", "content": [{"type": "text", "text": "Working."}]}}
        entries = [entry(0, "user", **said), entry(1, "assistant", **reply),
                   entry(2, "attachment", **queued), entry(3, "assistant", **reply),
                   # two more queued, only one of them delivered later as a normal turn
                   entry(4, "attachment", **queued), entry(5, "attachment", **queued),
                   entry(6, "assistant", **reply), entry(7, "user", **said)]
        path = _write(tmp_path / "-test-project" / f"{SID}.jsonl", entries)
        sync_session(conn, path, path.parent)
        stored = [r[0] for r in conn.execute(
            "SELECT uuid FROM messages WHERE content = 'continue' AND kind = 'typed' ORDER BY timestamp")]
        # r7 absorbs the nearest prompt before it (r5); r2 and r4 were mid-turn.
        assert stored == ["r0", "r2", "r4", "r7"]

    def test_mid_turn_message_typed_again_after_another_turn_is_kept(self, conn, tmp_path):
        def entry(i, kind, **body):
            return {"type": kind, "uuid": f"s{i}", "parentUuid": f"s{i - 1}" if i else None,
                    "timestamp": _ts(i), "sessionId": SID, **body}

        def said(text):
            return {"message": {"role": "user", "content": text}}

        reply = {"message": {"role": "assistant", "content": [{"type": "text", "text": "Working."}]}}
        entries = [entry(0, "user", **said("start")),
                   entry(1, "attachment", attachment={"type": "queued_command", "prompt": "continue",
                                                      "humanTurn": True, "origin": {"kind": "human"}}),
                   entry(2, "assistant", **reply), entry(3, "user", **said("something else")),
                   entry(4, "assistant", **reply), entry(5, "user", **said("continue"))]
        path = _write(tmp_path / "-test-project" / f"{SID}.jsonl", entries)
        sync_session(conn, path, path.parent)
        stored = [r[0] for r in conn.execute(
            "SELECT uuid FROM messages WHERE content = 'continue' AND kind = 'typed' ORDER BY timestamp")]
        assert stored == ["s1", "s5"]

    def test_sync_corrects_a_row_stored_under_the_old_rules(self, synced):
        conn, path = synced
        conn.execute("UPDATE messages SET kind = NULL, is_notification = 0 WHERE content LIKE '[Request interrupted%'")
        sync_session(conn, path, path.parent)
        assert conn.execute(
            "SELECT kind, is_notification FROM messages WHERE content LIKE '[Request interrupted%'"
        ).fetchone() == ("interrupt", 1)


class TestBulkImportMatchesSync:
    def test_same_rows_by_either_path(self, synced, tmp_path):
        conn, path = synced
        other = sqlite3.connect(":memory:")
        other.executescript(SCHEMA)
        _migrate_columns(other)
        other.execute("INSERT INTO projects (path, key, name) VALUES ('/test/project', '-test-project', 'project')")
        import_session(other, path, 1)
        query = "SELECT uuid, kind, is_notification, content FROM messages ORDER BY uuid"
        assert other.execute(query).fetchall() == conn.execute(query).fetchall()
        assert _active(other)[1:] == _active(conn)[1:]
        other.close()


class TestTranscript:
    def test_default_shows_delegated_work_and_a_compaction_pointer(self, synced):
        conn, _ = synced
        msgs = fetch_transcript(conn.cursor(), _active(conn)[0], include_notifications=False)
        kinds = [m["kind"] for m in msgs]
        assert "interrupt" not in kinds
        pointer = [m for m in msgs if m["kind"] == "compact_summary"]
        assert [m["content"] for m in pointer] == [COMPACTION_POINTER]
        # The pointer sits where the session compacted.
        assert msgs[msgs.index(pointer[0]) + 1]["content"] == "carry on after the compaction"
        text = format_markdown_session({"uuid": SID, "messages": msgs})
        assert "**Agent report:** The parser drops quokkaline" in text
        assert "**Answer:**" in text and "**Agent brief:**" in text
        assert f"_{COMPACTION_POINTER}_" in text and "capybarasummary" not in text

    def test_include_notifications_shows_every_row(self, synced):
        conn, _ = synced
        msgs = fetch_transcript(conn.cursor(), _active(conn)[0], include_notifications=True)
        assert len(msgs) == conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        assert any("capybarasummary" in m["content"] for m in msgs)


class TestForkLink:
    def test_fork_records_its_parent(self, conn, tmp_path):
        entries = _transcript(session_id=PARENT_SID)
        entries.append({"type": "user", "uuid": "own", "parentUuid": entries[-1]["uuid"],
                        "timestamp": _ts(len(entries)), "sessionId": SID,
                        "message": {"role": "user", "content": "continue in the fork"}})
        path = _write(tmp_path / "-test-project" / f"{SID}.jsonl", entries)
        sync_session(conn, path, path.parent)
        assert conn.execute("SELECT forked_from FROM sessions WHERE uuid = ?", (SID,)).fetchone() == (PARENT_SID,)

    def test_subagent_transcript_is_not_a_fork(self, conn, tmp_path):
        entries = _transcript(session_id=PARENT_SID)
        for e in entries:
            e["isSidechain"] = True
        path = _write(tmp_path / "-test-project" / "agent-abc123.jsonl", entries)
        sync_session(conn, path, path.parent)
        assert conn.execute("SELECT forked_from FROM sessions").fetchone() == (None,)

    def test_plain_session_has_no_parent(self, synced):
        conn, _ = synced
        assert conn.execute("SELECT forked_from FROM sessions").fetchone() == (None,)


class TestClassifier:
    @pytest.mark.parametrize("text,expected", [
        ("<task-notification>\n<result>x</result>", ("agent_report", 1)),
        ("Another Claude session sent a message:\n<agent-message from=\"a\">hi", ("session_message", 1)),
        (COMPACTION, ("compact_summary", 1)),
        ("<ci-monitor-event>checks failed", ("harness", 1)),
        ("[Request interrupted by user for tool use]", ("interrupt", 1)),
        ("<bash-input>ls</bash-input><bash-stdout>a</bash-stdout>", ("shell", 1)),
        ("<scheduled-task name=\"daily\">run", ("scheduled", 0)),
        ("please fix the [Request interrupted] bug", ("typed", 0)),
    ])
    def test_user_text(self, text, expected):
        assert classify_user_text(text) == expected

    def test_stored_row_keeps_a_flag_its_text_cannot_explain(self):
        assert classify_stored("user", "/clear", 1) == ("command", 1)
        assert classify_stored("user", "some relayed text", 1) == ("harness", 1)
        assert classify_stored("user", "some typed text", 0) == ("typed", 0)
        assert classify_stored("assistant", "reply", 0) == ("assistant", 0)


def _db_at_v7(db_file: Path, transcript: Path) -> dict[str, int]:
    """v7 DB, rows without kinds: one branch with a typed turn, an agent report,
    an interrupt and a compaction summary; one untouched branch."""
    c = get_db_connection({"db_path": str(db_file)})
    cur = c.cursor()
    cur.execute("INSERT INTO projects (path, key, name) VALUES ('/p', '-p', 'p')")
    pid = cur.lastrowid
    branches = {}
    for name, msgs in {
        "mixed": [("user", "fix the importer", 0), ("assistant", "on it", 0),
                  ("user", "<task-notification>\n<result>found pangolinbug</result>", 1),
                  ("user", "[Request interrupted by user]", 0),
                  ("user", COMPACTION + " okapisummary", 1)],
        "plain": [("user", "add a test", 0), ("assistant", "added", 0)],
    }.items():
        cur.execute("INSERT INTO sessions (uuid, project_id) VALUES (?, ?)", (f"uuid-{name}", pid))
        sid = cur.lastrowid
        cur.execute("""INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count,
                       aggregated_content, summary_version) VALUES (?, 'leaf', 1, 9, 'stale', 1)""", (sid,))
        bid = branches[name] = cur.lastrowid
        for i, (role, content, notif) in enumerate(msgs):
            cur.execute("""INSERT INTO messages (session_id, uuid, role, content, timestamp, is_notification)
                           VALUES (?, ?, ?, ?, ?, ?)""", (sid, f"{name}{i}", role, content, _ts(i), notif))
            cur.execute("INSERT INTO branch_messages VALUES (?, ?)", (bid, cur.lastrowid))
    cur.execute("INSERT INTO import_log (file_path, file_hash) VALUES (?, 'h')", (str(transcript),))
    cur.execute("INSERT INTO import_log (file_path, file_hash) VALUES ('/gone/uuid-plain.jsonl', 'h')")
    c.execute("PRAGMA user_version = 7")
    c.commit()
    c.close()
    return branches


class TestV8Migration:
    @pytest.fixture(autouse=True)
    def _empty_transcript_dirs(self, tmp_path, monkeypatch):
        monkeypatch.setattr(db_module, "DEFAULT_PROJECTS_DIR", tmp_path / "projects")
        monkeypatch.setattr(db_module, "DEFAULT_CODEX_SESSIONS_DIR", tmp_path / "codex")

    def test_names_rows_rebuilds_search_and_queues_transcripts(self, tmp_path):
        db_file = tmp_path / "conversations.db"
        transcript = _write(tmp_path / "uuid-mixed.jsonl", [{}])
        branches = _db_at_v7(db_file, transcript)

        c = get_db_connection({"db_path": str(db_file)})

        assert c.execute("PRAGMA user_version").fetchone()[0] == 8
        assert list(tmp_path.glob("conversations.pre-v8-*.db"))
        assert c.execute("SELECT COUNT(*) FROM messages WHERE kind IS NULL").fetchone()[0] == 0
        kinds = [r[0] for r in c.execute(
            "SELECT kind FROM messages WHERE uuid LIKE 'mixed%' ORDER BY uuid")]
        assert kinds == ["typed", "assistant", "agent_report", "interrupt", "compact_summary"]

        agg, count, version = c.execute(
            "SELECT aggregated_content, exchange_count, summary_version FROM branches WHERE id = ?",
            (branches["mixed"],)).fetchone()
        assert "pangolinbug" in agg and "okapisummary" not in agg and "Request interrupted" not in agg
        assert (count, version) == (1, None)
        # A branch with nothing to reclassify is left as it was.
        assert c.execute("SELECT aggregated_content, summary_version FROM branches WHERE id = ?",
                         (branches["plain"],)).fetchone() == ("stale", 1)

        hashes = dict(c.execute("SELECT file_path, file_hash FROM import_log"))
        assert hashes[str(transcript)] is None
        assert hashes["/gone/uuid-plain.jsonl"] == "h"
        c.close()

    def test_waits_when_backup_fails(self, tmp_path, monkeypatch):
        db_file = tmp_path / "conversations.db"
        _db_at_v7(db_file, tmp_path / "uuid-mixed.jsonl")
        monkeypatch.setattr(db_module, "_backup_db_before_migration", lambda *a, **k: False)

        c = get_db_connection({"db_path": str(db_file)})

        assert c.execute("PRAGMA user_version").fetchone()[0] == 7
        assert c.execute("SELECT COUNT(*) FROM messages WHERE kind IS NOT NULL").fetchone()[0] == 0
        c.close()
