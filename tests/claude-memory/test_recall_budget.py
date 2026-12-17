"""Tests for the recall output budget and the zoom commands it prints.

Coverage:
1. recent_chats.py — large output comes back as digests under the budget; --full
   restores every message; every printed command runs and returns its part.
2. --around / --from / --until — windows hold the anchor, respect the budget, and
   chain through Earlier/Later with no gap and no overlap.
3. --timeline — cut to the budget; the continuation commands reach every session once.
4. search_conversations.py — passages carry message ids and neighbours by default,
   reduce under the budget, and honour --after/--before for both rankers.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import recent_chats
import search_conversations
from memory_lib.budget import CHARS_PER_TOKEN, CLIPPED, DEFAULT_BUDGET_TOKENS, clip, window_around
from memory_lib.db import SCHEMA, _migrate_columns
from search_conversations import search_sessions

RECENT = Path(recent_chats.__file__)
SEARCH = Path(search_conversations.__file__)
BUDGET_CHARS = DEFAULT_BUDGET_TOKENS * CHARS_PER_TOKEN


def _session(conn: sqlite3.Connection, n: int, bodies: list[str], summary: str | None = None,
             day: int = 1) -> tuple[str, int, list[int]]:
    """Add session n with alternating user/assistant `bodies`; returns (uuid, branch id, message ids)."""
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO projects (path, key, name) VALUES ('/p', '-p', 'p')")
    pid = cur.execute("SELECT id FROM projects WHERE path = '/p'").fetchone()[0]
    uuid = f"{n:08x}-0000-4000-8000-000000000000"
    cur.execute("INSERT INTO sessions (uuid, project_id) VALUES (?, ?)", (uuid, pid))
    sid = cur.lastrowid
    stamp = f"2026-01-{day:02d}T{n // 60 % 24:02d}:{n % 60:02d}"
    cur.execute(
        """INSERT INTO branches (session_id, leaf_uuid, is_active, exchange_count,
               started_at, ended_at, context_summary, aggregated_content)
           VALUES (?, ?, 1, ?, ?, ?, ?, ?)""",
        (sid, f"leaf-{n}", len(bodies) // 2, f"{stamp}:00Z", f"{stamp}:59Z", summary, " ".join(bodies)),
    )
    bid = cur.lastrowid
    ids = []
    for i, body in enumerate(bodies):
        cur.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, kind) VALUES (?, ?, ?, ?, ?)",
            (sid, "assistant" if i % 2 else "user", body, f"{stamp}:{i % 60:02d}.{i:04d}Z",
             "assistant" if i % 2 else "typed"),
        )
        ids.append(cur.lastrowid)
        cur.execute("INSERT INTO branch_messages (branch_id, message_id) VALUES (?, ?)", (bid, ids[-1]))
    conn.commit()
    return uuid, bid, ids


def _bodies(tag: str, count: int, size: int) -> list[str]:
    return [f"{tag}-{i:03d} " + "x" * size for i in range(count)]


@pytest.fixture
def db(tmp_path: Path):
    path = tmp_path / "conversations.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    _migrate_columns(conn)
    yield conn, path
    conn.close()


def _run(script: Path, path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script), "--db", str(path), "--all-projects", *args],
        capture_output=True, text=True, cwd=script.parent,
    )


def _printed_commands(text: str) -> list[list[str]]:
    return [shlex.split(c) for c in re.findall(r"`(python3 [^`]+)`", text)]


def _follow(command: list[str], *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *command[1:], *extra], capture_output=True, text=True)


class TestRecentBudget:
    def test_large_output_becomes_digests_under_budget(self, db):
        conn, path = db
        for n in range(3):
            _session(conn, n, _bodies(f"s{n}", 30, 2000), summary=f"**Topic:** work {n}")
        proc = _run(RECENT, path, "--limit", "3")
        assert proc.returncode == 0, proc.stderr
        assert len(proc.stdout) <= BUDGET_CHARS
        assert "s0-001" not in proc.stdout  # no assistant bodies: the outline lists typed turns only
        assert all(f"work {n}" in proc.stdout for n in range(3))
        assert "(30 messages, ~15" in proc.stdout

    def test_small_output_stays_a_transcript(self, db):
        conn, path = db
        _session(conn, 0, _bodies("s0", 4, 100), summary="**Topic:** tiny")
        out = _run(RECENT, path).stdout
        assert all(f"s0-{i:03d}" in out for i in range(4))
        assert "python3" not in out

    def test_full_restores_every_message(self, db):
        conn, path = db
        for n in range(3):
            _session(conn, n, _bodies(f"s{n}", 30, 2000))
        out = _run(RECENT, path, "--limit", "3", "--full").stdout
        assert all(f"s{n}-{i:03d}" in out for n in range(3) for i in range(30))

    def test_printed_commands_run_and_return_their_part(self, db):
        conn, path = db
        _, _, ids = _session(conn, 0, _bodies("s0", 30, 2000))
        _session(conn, 1, _bodies("s1", 30, 2000))
        digest = _run(RECENT, path, "--limit", "2").stdout
        commands = _printed_commands(digest)
        assert len(commands) == 4  # around + all, per session
        around = next(c for c in commands if f"m{ids[0]}" in c)
        proc = _follow(around)
        assert proc.returncode == 0, proc.stderr
        assert "s0-000" in proc.stdout and "s1-" not in proc.stdout
        whole = next(c for c in commands if "--full" in c and "00000000" in c)
        out = _follow(whole).stdout
        assert all(f"s0-{i:03d}" in out for i in range(30))

    def test_long_summary_is_clipped_to_its_share(self, db):
        conn, path = db
        for n in range(4):
            _session(conn, n, _bodies(f"s{n}", 2, 10), summary="line of summary\n" * 4000)
        out = _run(RECENT, path, "--limit", "4", "--summary").stdout
        assert len(out) <= BUDGET_CHARS
        assert out.count(CLIPPED) == 4

    def test_many_sessions_shrink_to_a_topic_line_and_one_command_each(self, db):
        conn, path = db
        for n in range(50):
            _session(conn, n, _bodies(f"s{n}", 4, 3000),
                     summary=f"### Session\n\n**Topic:** topic {n} | **Status:** DONE\n" + "detail\n" * 500)
        proc = _run(RECENT, path, "--limit", "50", "--verbose")
        assert len(proc.stdout) <= BUDGET_CHARS
        assert all(f"**Topic:** topic {n}\n" in proc.stdout for n in range(50))
        assert "detail" not in proc.stdout
        commands = _printed_commands(proc.stdout)
        assert len(commands) == 50
        assert "s7-000" in _follow(next(c for c in commands if "00000007" in c)).stdout

    def test_outline_lists_typed_turns_with_ids(self, db):
        conn, path = db
        _, _, ids = _session(conn, 0, _bodies("s0", 30, 2000), summary="**Topic:** t")
        out = json.loads(_run(RECENT, path, "--json").stdout)
        assert out["budget"] == {"tokens": DEFAULT_BUDGET_TOKENS, "reduced": "digest"}
        outline = out["sessions"][0]["outline"]
        assert [t["id"] for t in outline] == ids[0::2]  # user turns only
        assert outline[0]["text"].startswith("s0-000")


def test_clip_cuts_at_a_line_and_says_so():
    assert clip("short", 100) == "short"
    out = clip("aaaa\nbbbb\ncccc\ndddd", 12)
    assert out == "aaaa\nbbbb\n" + CLIPPED


class TestWindows:
    def _ids(self, proc: subprocess.CompletedProcess) -> list[int]:
        assert proc.returncode == 0, proc.stderr
        return [m["id"] for m in json.loads(proc.stdout)["sessions"][0]["messages"]]

    def test_around_holds_the_anchor_and_both_sides_within_budget(self, db):
        conn, path = db
        _, _, ids = _session(conn, 0, _bodies("s0", 40, 1000))
        proc = _run(RECENT, path, "--around", f"m{ids[20]}", "--budget", "2000")
        assert len(proc.stdout) <= 2000 * CHARS_PER_TOKEN
        got = self._ids(_run(RECENT, path, "--around", f"m{ids[20]}", "--budget", "2000", "--json"))
        assert ids[20] in got and got[0] < ids[20] < got[-1]
        assert got == ids[ids.index(got[0]):ids.index(got[-1]) + 1]  # contiguous
        assert len(got) >= 5

    @pytest.mark.parametrize("fmt", [(), ("--json",)])
    def test_a_window_of_many_short_messages_fits_the_budget(self, db, fmt):
        """Per-message headers outweigh short bodies, so the page is what must fit."""
        conn, path = db
        _, _, ids = _session(conn, 0, _bodies("s0", 2000, 20))
        proc = _run(RECENT, path, "--around", f"m{ids[1000]}", *fmt)
        assert proc.returncode == 0, proc.stderr
        assert len(proc.stdout) <= BUDGET_CHARS
        assert len(re.findall(r"s0-\d{3}", proc.stdout)) >= 100  # still a real window

    @pytest.mark.parametrize("fmt,anchor,count,size", [
        ((), 18000, 3000, 1), (("--json",), 15000, 400, 20), (("--json",), 6000, 400, 20),
    ])
    def test_short_neighbours_never_clip_an_anchor_that_fits(self, db, fmt, anchor, count, size):
        """Neighbours are dropped to fit the page; the anchor stays whole and keeps company."""
        conn, path = db
        bodies = _bodies("s0", count, size)
        bodies[count // 2] = "ANCHOR " + "y" * anchor
        _, _, ids = _session(conn, 0, bodies)
        proc = _run(RECENT, path, "--around", f"m{ids[count // 2]}", *fmt)
        assert proc.returncode == 0, proc.stderr
        assert len(proc.stdout) <= BUDGET_CHARS
        assert "y" * anchor in proc.stdout and "is clipped" not in proc.stdout
        assert len(re.findall(r"s0-\d{3}", proc.stdout)) >= 10
        assert len(proc.stdout) >= BUDGET_CHARS * 0.8  # the shrink does not overshoot

    @pytest.mark.parametrize("fmt,count,size,anchor", [
        (("--json",), 128, 1, 0), (("--json",), 50, 15, 15000), ((), 1700, 1, 0),
    ])
    def test_a_page_just_over_the_budget_is_still_cut_to_fit(self, db, fmt, count, size, anchor):
        """Bodies far below the budget, page just above it: small steps must not run out."""
        conn, path = db
        bodies = ["x" * size] * count
        if anchor:
            bodies[count // 2] = "y" * anchor
        _, _, ids = _session(conn, 0, bodies)
        proc = _run(RECENT, path, "--around", f"m{ids[count // 2]}", *fmt)
        assert proc.returncode == 0, proc.stderr
        assert BUDGET_CHARS * 0.8 <= len(proc.stdout) <= BUDGET_CHARS
        assert "is clipped" not in proc.stdout

    @pytest.mark.parametrize("fmt", [(), ("--json",)])
    def test_a_non_ascii_anchor_prints_whole_with_neighbours(self, db, fmt):
        """JSON must not escape non-ASCII text: escapes cost six characters each."""
        conn, path = db
        bodies = _bodies("s0", 40, 20)
        bodies[20] = "中" * 5000
        _, _, ids = _session(conn, 0, bodies)
        proc = _run(RECENT, path, "--around", f"m{ids[20]}", *fmt)
        assert proc.returncode == 0, proc.stderr
        assert "中" * 5000 in proc.stdout and "is clipped" not in proc.stdout
        assert len(re.findall(r"s0-\d{3}", proc.stdout)) == 39
        assert len(proc.stdout) <= BUDGET_CHARS

    @pytest.mark.parametrize("flag,label,start", [("--from", "Later", 0), ("--until", "Earlier", -1)])
    def test_windows_chain_without_gap_or_overlap(self, db, flag, label, start):
        conn, path = db
        _, _, ids = _session(conn, 0, _bodies("s0", 40, 1000))
        seen: list[int] = []
        proc = _run(RECENT, path, flag, f"m{ids[start]}", "--budget", "2000")
        for _ in range(40):
            assert proc.returncode == 0, proc.stderr
            page = [int(i) for i in re.findall(r"s0-(\d{3})", proc.stdout)]
            seen.extend(page if label == "Later" else reversed(page))
            nxt = [c for c in _printed_commands(proc.stdout) if (flag in c)]
            if not nxt:
                break
            proc = _follow(nxt[0], "--budget", "2000")
        expected = list(range(40)) if label == "Later" else list(range(39, -1, -1))
        assert seen == expected

    def test_window_reads_an_inactive_branch_when_the_message_is_only_there(self, memory_db):
        _, bid, ids = _session(memory_db, 0, _bodies("s0", 4, 10))
        memory_db.execute("UPDATE branches SET is_active = 0 WHERE id = ?", (bid,))
        window = window_around(memory_db.cursor(), ids[1], None, False)
        assert [m["id"] for m in window["messages"]] == ids

    def test_hidden_rows_stay_out_of_a_window(self, memory_db):
        _, _, ids = _session(memory_db, 0, _bodies("s0", 6, 10))
        memory_db.execute("UPDATE messages SET kind = 'harness', is_notification = 1 WHERE id = ?",
                          (ids[2],))
        window = window_around(memory_db.cursor(), ids[3], None, False)
        assert [m["id"] for m in window["messages"]] == [i for i in ids if i != ids[2]]

    def test_message_larger_than_the_budget_is_clipped_with_a_way_to_read_it(self, db):
        conn, path = db
        _, _, ids = _session(conn, 0, ["ask", "HEAD " + "y" * 200_000 + " TAIL", "bye"])
        proc = _run(RECENT, path, "--around", f"m{ids[1]}")
        assert len(proc.stdout) <= BUDGET_CHARS
        assert "HEAD" in proc.stdout and "TAIL" not in proc.stdout and CLIPPED in proc.stdout
        whole = next(c for c in _printed_commands(proc.stdout) if "--budget" in c)
        assert "TAIL" in _follow(whole).stdout

    def test_budget_smaller_than_the_overhead_still_limits_the_window(self, db):
        conn, path = db
        _, _, ids = _session(conn, 0, _bodies("s0", 40, 1000))
        out = _run(RECENT, path, "--around", f"m{ids[20]}", "--budget", "175").stdout
        assert "# Messages 21-21 of 40" in out and len(out) < 2000

    def test_compaction_pointer_counts_at_its_printed_size(self, db):
        conn, path = db
        _, _, ids = _session(conn, 0, ["ask", "S" * 50_000, "bye"])
        conn.execute("UPDATE messages SET kind = 'compact_summary', is_notification = 1 WHERE id = ?",
                     (ids[1],))
        conn.commit()
        out = _run(RECENT, path, "--around", f"m{ids[1]}").stdout
        assert "ask" in out and "bye" in out and "compacted here" in out
        assert "clipped" not in out and "SSSS" not in out
        digest = json.loads(_run(RECENT, path, "--summary", "--json").stdout)
        assert digest["sessions"][0]["size"]["tokens"] < 20

    def test_a_chosen_budget_is_carried_into_the_printed_commands(self, db):
        conn, path = db
        _, _, ids = _session(conn, 0, ["ask", "HEAD " + "y" * 30_000 + " TAIL"] + _bodies("s0", 30, 1000))
        page = _run(RECENT, path, "--from", f"m{ids[2]}", "--budget", "2000").stdout
        later = next(c for c in _printed_commands(page) if "--from" in c)
        assert later[later.index("--budget") + 1] == "2000"
        assert len(_follow(later).stdout) <= 2000 * CHARS_PER_TOKEN
        # Commands that set their own size keep it: one flag, and they still run.
        clipped = _run(RECENT, path, "--around", f"m{ids[1]}", "--budget", "2000").stdout
        whole = next(c for c in _printed_commands(clipped) if "clipped" not in c and "--around" in c)
        assert whole.count("--budget") == 1 and "TAIL" in _follow(whole).stdout
        digest = _run(RECENT, path, "--budget", "2000").stdout
        full = next(c for c in _printed_commands(digest) if "--full" in c)
        assert "--budget" not in full and "TAIL" in _follow(full).stdout

    def test_unknown_or_malformed_id_fails_cleanly(self, db):
        _conn, path = db
        assert _run(RECENT, path, "--around", "m999").returncode == 1
        assert _run(RECENT, path, "--around", "abc").returncode == 2


class TestTimelineBudget:
    @pytest.mark.parametrize("order", ["desc", "asc"])
    def test_continuation_reaches_every_session_once(self, db, order):
        conn, path = db
        for n in range(700):
            _session(conn, n, ["hi"], summary=f"**Topic:** topic {n}", day=1 + n % 28)
        seen: list[str] = []
        proc = _run(RECENT, path, "--timeline", "--sort-order", order)
        for _ in range(10):
            assert proc.returncode == 0, proc.stderr
            assert len(proc.stdout) <= BUDGET_CHARS
            seen.extend(re.findall(r"([0-9a-f]{8})-0000-4000", proc.stdout))
            nxt = _printed_commands(proc.stdout)
            if not nxt:
                break
            assert "--all-projects" in nxt[0]
            proc = _follow(nxt[0])
        assert len(seen) == 700 and len(set(seen)) == 700

    def test_json_windows_fit_the_budget_and_reach_every_session(self, db):
        conn, path = db
        for n in range(700):
            _session(conn, n, ["hi"], summary=f"**Topic:** topic {n}", day=1 + n % 28)
        seen: list[str] = []
        proc = _run(RECENT, path, "--timeline", "--json")
        for _ in range(30):
            assert proc.returncode == 0, proc.stderr
            assert len(proc.stdout) <= BUDGET_CHARS
            out = json.loads(proc.stdout)
            seen.extend(r["uuid"] for r in out["timeline"])
            if not out["more"]:
                break
            assert out["more"]["full"] is False
            proc = _follow(shlex.split(out["more"]["command"]))  # the command carries --json
        assert len(seen) == 700 and len(set(seen)) == 700

    @pytest.mark.parametrize("fmt", [[], ["--json"]])
    def test_fit_holds_whatever_the_length_of_the_database_path(self, tmp_path, fmt):
        deep = tmp_path / ("d" * 120) / ("e" * 120)
        deep.mkdir(parents=True)
        path = deep / "conversations.db"
        conn = sqlite3.connect(path)
        conn.executescript(SCHEMA)
        _migrate_columns(conn)
        for n in range(700):
            _session(conn, n, ["hi"], day=1 + n % 28)
        conn.close()
        out = _run(RECENT, path, "--timeline", *fmt).stdout
        assert BUDGET_CHARS - 600 < len(out) <= BUDGET_CHARS  # full, never over


@pytest.mark.parametrize("sessions", [0, 1])
@pytest.mark.parametrize("fmt", [[], ["--json"]])
def test_timeline_too_short_to_cut_prints_at_a_tiny_budget(db, sessions, fmt):
    conn, path = db
    conn.execute("INSERT INTO projects (path, key, name) VALUES ('/p', '-p', 'p')")
    conn.commit()
    for n in range(sessions):
        _session(conn, n, ["hi"])
    proc = _run(RECENT, path, "--timeline", "--budget", "1", *fmt)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.count("-0000-4000") == sessions


def test_timeline_cut_never_splits_sessions_that_start_together(db):
    conn, path = db
    for n in range(700):
        _session(conn, n, ["hi"])
    conn.execute("UPDATE branches SET started_at = '2026-01-01T00:00:' || printf('%02d', id / 12) || 'Z'")
    conn.commit()
    seen: list[str] = []
    proc = _run(RECENT, path, "--timeline")
    for _ in range(10):
        seen.extend(re.findall(r"([0-9a-f]{8})-0000-4000", proc.stdout))
        nxt = _printed_commands(proc.stdout)
        if not nxt:
            break
        proc = _follow(nxt[0])
    assert len(seen) == 700 and len(set(seen)) == 700


@pytest.mark.parametrize("order", ["desc", "asc"])
def test_timeline_pages_reach_undated_sessions_or_print_them_all(db, order):
    conn, path = db
    for n in range(700):
        _session(conn, n, ["hi"])
    conn.execute("UPDATE branches SET started_at = NULL WHERE id > 100")
    conn.commit()
    seen: set[str] = set()
    proc = _run(RECENT, path, "--timeline", "--sort-order", order)
    for _ in range(10):
        seen.update(re.findall(r"([0-9a-f]{8})-0000-4000", proc.stdout))
        nxt = _printed_commands(proc.stdout)
        if not nxt:
            break
        # Every budgeted page fits; only the --full fallback may be larger.
        assert len(proc.stdout) <= BUDGET_CHARS
        proc = _follow(nxt[0])
    assert "--full" in proc.args
    assert len(seen) == 700
    conn.execute("UPDATE branches SET started_at = NULL")
    conn.commit()
    undated = json.loads(_run(RECENT, path, "--timeline", "--sort-order", order, "--json").stdout)
    assert undated["more"]["full"] is True and "--full" in undated["more"]["command"]


class TestSearchPassages:
    def test_default_carries_ids_and_neighbours(self, db):
        conn, path = db
        _, _, ids = _session(conn, 0, ["first question", "the zebra answer", "thanks", "bye"],
                             summary="**Topic:** animals")
        out = json.loads(_run(SEARCH, path, "-q", "zebra", "--lexical", "--json").stdout)
        (hit,) = out["sessions"][0]["excerpts"]
        assert hit["id"] == ids[1]
        assert hit["before"]["text"] == "first question" and hit["after"]["text"] == "thanks"
        assert out["sessions"][0]["topic"] == "animals"
        text = _run(SEARCH, path, "-q", "zebra", "--lexical").stdout
        assert f"m{ids[1]}" in text and "bye" not in text
        around = next(c for c in _printed_commands(text) if "--around" in c)
        assert f"m{ids[1]}" in around
        assert "bye" in _follow(around).stdout

    def test_excerpts_flag_leaves_neighbours_out(self, db):
        conn, path = db
        _session(conn, 0, ["first question", "the zebra answer", "thanks"])
        text = _run(SEARCH, path, "-q", "zebra", "--lexical", "--excerpts").stdout
        assert "zebra" in text and "first question" not in text

    def test_full_returns_whole_transcripts(self, db):
        conn, path = db
        _session(conn, 0, ["first question", "the zebra answer"] + _bodies("s0", 30, 2000))
        text = _run(SEARCH, path, "-q", "zebra", "--lexical", "--full").stdout
        assert all(f"s0-{i:03d}" in text for i in range(30))

    def test_many_matches_reduce_to_the_budget_and_lose_no_session(self, db):
        conn, path = db
        for n in range(50):
            _session(conn, n, ["q " + "pad " * 80, "zebra " + "word " * 300, "after " + "pad " * 80],
                     summary=f"**Topic:** topic {n}")
        proc = _run(SEARCH, path, "-q", "zebra", "--lexical", "--limit", "50")
        assert proc.returncode == 0, proc.stderr
        assert len(proc.stdout) <= BUDGET_CHARS
        out = json.loads(_run(SEARCH, path, "-q", "zebra", "--lexical", "--limit", "50", "--json").stdout)
        assert out["budget"]["reduced"] == "listed"
        assert len(out["sessions"]) + len(out["listed_sessions"]) == 50
        assert out["listed_sessions"] and out["sessions"]
        assert out["has_more"] is True  # the limit was reached, wherever the sessions are shown
        assert set(out["listed_sessions"][0]) == {"uuid", "started_at", "topic", "command"}
        assert "pad" not in json.dumps(out["listed_sessions"])

    def test_passage_over_one_huge_token_is_cut(self, memory_db):
        _session(memory_db, 0, ["zebra " + "A" * 50_000])
        (found,) = search_sessions(memory_db, "zebra", "fts5", 5, None, False, False, excerpts=True)
        assert len(found["excerpts"][0]["text"]) < 1000

    def test_passage_cut_closes_an_open_highlight(self):
        cut = search_conversations._cut_passage("x" * 795 + " **zebra** tail")
        assert cut.count("**") % 2 == 0 and cut.endswith("…")

    def _two_dated(self, conn):
        _, old, old_ids = _session(conn, 1, ["zebra old"], day=1)
        _, new, new_ids = _session(conn, 2, ["zebra new"], day=20)
        return (old, old_ids[0]), (new, new_ids[0])

    def _search(self, conn, **kwargs) -> list[str]:
        found = search_sessions(conn, "zebra", "fts5", 5, None, False, False, excerpts=True, **kwargs)
        return [s["excerpts"][0]["text"].replace("*", "") for s in found]

    def test_date_window_filters_keyword_matches(self, memory_db):
        self._two_dated(memory_db)
        assert sorted(self._search(memory_db)) == ["zebra new", "zebra old"]
        assert self._search(memory_db, after="2026-01-10") == ["zebra new"]
        assert self._search(memory_db, before="2026-01-10") == ["zebra old"]

    def test_date_window_filters_vector_matches(self, memory_db):
        (old, old_id), (new, new_id) = self._two_dated(memory_db)
        memory_db.execute("UPDATE branches SET aggregated_content = 'nothing'")
        memory_db.execute("UPDATE messages SET content = 'nothing ' || content")
        memory_db.execute("INSERT INTO branches_fts(branches_fts) VALUES ('rebuild')")
        vector = [(old, 0.9, old_id), (new, 0.8, new_id)]
        found = search_sessions(memory_db, "unmatched", "fts5", 5, None, False, False,
                                excerpts=True, vector=vector, after="2026-01-10")
        assert [s["excerpts"][0]["id"] for s in found] == [new_id]


def test_default_budget_stays_inline_in_claude_code():
    """Claude Code saves Bash output over 30,000 bytes to a file; leave room for multi-byte text."""
    assert BUDGET_CHARS * 1.1 <= 30000


@pytest.mark.parametrize("odd", ["\u4e2d\u6587", "\U0001f600", "\x81"])
@pytest.mark.parametrize("script,args", [
    (RECENT, ("--around",)), (RECENT, ("--json", "--around")), (SEARCH, ("--json", "--query", "caf")),
])
def test_text_the_console_cannot_encode_is_escaped_not_fatal(db, script, args, odd):
    """A stdout in a legacy codepage (piped Python on Windows) must not crash recall,
    and what it prints for --json must still parse back to the text."""
    conn, path = db
    body = f"caf {odd} question"
    _, _, ids = _session(conn, 0, [body, "caf answer"])
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
    conn.commit()
    tail = (f"m{ids[0]}",) if args[-1] == "--around" else ()
    proc = subprocess.run(
        [sys.executable, str(script), "--db", str(path), "--all-projects", *args, *tail],
        capture_output=True, cwd=script.parent, env={**os.environ, "PYTHONIOENCODING": "cp1252"},
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.decode("cp1252")
    if "--json" in args:
        assert body in json.dumps(json.loads(out), ensure_ascii=False)
    else:
        assert "caf \\u" in out
