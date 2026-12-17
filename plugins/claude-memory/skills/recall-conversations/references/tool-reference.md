# Tool Reference

`recent_chats.py` and `search_conversations.py` share a common flag taxonomy. Default scope: **current project, auto-detected from CWD**. Use `--project NAME[,NAME]` to override, or `--all-projects` to widen scope.

## Output budget

Both scripts print at most about 6,500 tokens, sized to stay under the 30,000 bytes Claude Code shows inline from one Bash call (`--budget N` changes the target; `--full`, or a budget of 0 or less, removes it). Size is the markdown rendering, chars / 4; JSON output is reduced the same way and reports `budget: {tokens, reduced}`. The budget is a target: with a small `--budget` and many sessions the one-line-per-session floor can pass it.

| Asked for | When too large | `reduced` |
|---|---|---|
| Transcripts (`recent_chats.py`, `--session`) | One digest per session, each with an equal share: size, stored summary (clipped, marked `[… clipped]`), outline of typed turns with message ids if room is left, zoom commands. With many sessions a digest is its topic line and one command. | `digest` |
| `--summary` | Same digests, asked for directly | `null` |
| `--timeline` | Titles dropped, then the first rows that fit plus the command for the next window (JSON: `more: {left, command, full}`; the cut is fitted to the printed output, so a JSON window holds fewer rows). If the cut falls among sessions with no start time, the command is the same timeline with `--full` | — |
| Search passages | Neighbouring messages dropped (`no_context`), then one passage per session (`one_passage`), then the lowest-ranked sessions as one line each (`listed`; JSON `listed_sessions: [{uuid, started_at, topic, command}]`) | as named |

Every reduced part prints a command that runs as pasted (absolute script path; `--db`, a non-default `--budget` and `--json` repeated). Messages are addressed as `m<id>`, the database row id: it never changes, whatever a later sync adds to the session.

| Command | Returns |
|---|---|
| `recent_chats.py --around mID` | Messages around `mID`, growing to both sides while the budget holds. A message larger than the whole budget is clipped, with a command that prints it whole |
| `recent_chats.py --from mID` / `--until mID` | A window starting / ending at `mID`. Windows end with `Earlier:` (`--until`) and `Later:` (`--from`) commands that chain with no gap or overlap |
| `recent_chats.py --session ID` | The transcript if it fits, else its digest |
| `recent_chats.py --session ID --full` | The whole transcript |

## recent_chats.py

Retrieve recent conversation sessions: transcripts when they fit the budget, digests otherwise.

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/skills/recall-conversations/scripts/recent_chats.py --limit 5
```

| Option                    | Effect                                                              |
| ------------------------- | ------------------------------------------------------------------- |
| `--limit N`, `-n N`       | Number of sessions (1-50, default: 5)                               |
| `--project NAME`          | Filter by project name(s), comma-separated. Default: auto-detected. |
| `--all-projects`          | Widen scope to all projects (overrides auto-detect)                 |
| `--sort-order desc\|asc`  | Sort order (default: desc)                                          |
| `--before DATE`           | Sessions before this datetime (ISO). Under `--timeline` a session with no start time counts as the earliest, so any `--before` includes it. |
| `--after DATE`            | Sessions after this datetime (ISO)                                  |
| `--verbose`, `-v`         | Include files_modified, commits, tool_counts                        |
| `--summary`               | Emit per-session digests instead of transcripts. Reads message sizes and the first words of typed turns, not message bodies. |
| `--budget N` / `--full`   | Output target in tokens (default 6500) / no budget. See Output budget.  |
| `--around mID`, `--from mID`, `--until mID` | Window of one session around, from, or up to a message. Ignores scope, dates and `--limit`. Unknown id exits 1 (`message_not_found`), malformed exits 2. |
| `--timeline`              | Compact index, one line per session: date, exchanges/tool calls, branch, project, uuid, title. No message bodies; ignores `--limit`, `--verbose`, `--summary`. No session cap: over the budget it prints the first window and the command for the next. JSON shape: `{"timeline": [...], "count", "more", "scope"}`. |
| `--session ID[,ID]`       | Fetch sessions by uuid or 8+ char hex prefix (markdown output prints 8). Ignores project scope, `--before`/`--after`, and `--limit`; composes with `--verbose`, `--summary`, `--json`. A prefix matching nothing prints a warning to stderr. Cannot combine with `--timeline`. |
| `--format markdown\|json` | Output format (default: markdown)                                   |
| `--json`                  | Alias for `--format json`                                           |
| `--include-notifications` | Also show harness rows hidden by default: compaction summary text, CI events, interrupts, bare commands. Agent briefs and reports, inter-session messages and question answers are always shown and searched |
| `--db PATH`               | Database path (default: `~/.claude-memory/conversations.db`)        |
| `--cwd PATH`              | Override CWD for project auto-detect                                |
| `--version`               | Print version                                                       |
| `-h, --help`              | Show help with examples                                             |

`--project NAME` matches by name, and one name can belong to several project paths; all of them are merged. Resolve names with `list_projects.py` first.

Use `--verbose` for lenses that need file/commit context (restore-context, review-process, run-retro).

Use `--summary` for broad/multi-session lenses (run-retro, find-gaps, find-antipatterns, extract-decisions). Under `--full`, output above 50,000 characters prints an `INFO: …` signal to stderr; JSON meta always carries `content_chars`, `summary_suggested` and `fanout_suggested`, which only turn true for such unbudgeted pulls. When `--verbose` file, commit and tool lists alone would take half the budget they are dropped with a stderr warning.

`--summary` composes with `--verbose`: you still get the files-modified / commits / tool-counts metadata header, only the conversation body is replaced by the precomputed summary. In JSON, summary mode reports `total_summaries` instead of `total_messages`.

## search_conversations.py

Search for sessions containing keywords using full-text search (FTS5/FTS4/LIKE cascade).

Matching: the query is split on whitespace and FTS special characters are removed from each term. FTS5 OR-joins the terms and ranks by BM25; FTS4 OR-joins and orders by recency; the LIKE fallback requires every term and orders by recency. Each matching session returns its passages with the message before and after each (default), the passages alone with `--excerpts`, its digest with `--summary`, or its whole transcript with `--full`.

With `semantic_search` on in `config.json`, the keyword ranking is fused (reciprocal rank) with a ranking by embedding similarity of each exchange, so paraphrases match. A session found only by meaning has no keyword passage; it shows the message that matched. Exchanges below `semantic_min_score` (0.70, calibrated for the default model) never rank, so no result means no close match, not a missing index. Ollama down → keyword results plus a stderr warning.

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/skills/recall-conversations/scripts/search_conversations.py --query "keyword"
```

| Option                    | Effect                                                              |
| ------------------------- | ------------------------------------------------------------------- |
| `--query TERMS`, `-q`     | Required — substantive keywords                                     |
| `--limit N`, `-n N`       | Number of sessions (1-50, default: 5)                               |
| `--project NAME`          | Filter by project name(s), comma-separated. Default: auto-detected. |
| `--all-projects`          | Widen scope to all projects (overrides auto-detect)                 |
| `--verbose`, `-v`         | Include files_modified, commits                                     |
| `--summary`               | Emit per-session digests (no outline) instead of passages. Reads message sizes, not bodies. |
| `--excerpts`              | Passages without their neighbouring messages. Passages (default and here): up to 3 per session, ~48-token windows cut at 800 characters, hits in `**bold**`, conversation order, same index and stemming as the ranking. Cannot combine with `--summary`. JSON: each session carries `topic`, `zoom` and `excerpts: [{id, role, timestamp, text, before?, after?}]`; the envelope reports `total_excerpts`. |
| `--before DATE`, `--after DATE` | Only sessions started before / after this datetime (ISO). Applies to keyword and semantic matches. |
| `--budget N` / `--full`   | Output target in tokens (default 6500) / whole transcripts with no budget. |
| `--lexical`               | Keyword ranking only, even with semantic search on                  |
| `--format markdown\|json` | Output format (default: markdown)                                   |
| `--json`                  | Alias for `--format json`                                           |
| `--include-notifications` | Also show harness rows hidden by default: compaction summary text, CI events, interrupts, bare commands. Agent briefs and reports, inter-session messages and question answers are always shown and searched |
| `--db PATH`               | Database path (default: `~/.claude-memory/conversations.db`)        |
| `--cwd PATH`              | Override CWD for project auto-detect                                |
| `--version`               | Print version                                                       |
| `-h, --help`              | Show help with examples                                             |

## list_projects.py

Map project names to paths. Names are not unique: one basename can belong to many paths.

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/skills/recall-conversations/scripts/list_projects.py --match NAME
```

| Option                    | Effect                                                              |
| ------------------------- | ------------------------------------------------------------------- |
| `--match TOKEN`           | Substring filter over project name or path (case-insensitive)       |
| `--format markdown\|json` | Output format (default: markdown)                                   |
| `--json`                  | Alias for `--format json`                                           |
| `--db PATH`               | Database path (default: `~/.claude-memory/conversations.db`)        |

Each row: name, path, key (transcript-directory name), session count, first and last seen. JSON shape: `{"projects": [...], "count", "match"}`. Ordered most recently active first.

## Output contract

### Markdown (default)

A transcript, and a digest of a session too large to print:

```
## myproject | 2026-02-01 10:00
Session: abc12345

### Conversation

**User:** ...
**Assistant:** ...
```

```
## myproject | 2026-02-01 10:00
Session: abc12345  (412 messages, ~29000 tokens)

### Summary
...
### Typed turns
- m148201  02-01 10:00  first words of the turn…

Read around a turn: `python3 /…/recent_chats.py --around m148201`
Read it all (~29000 tokens): `python3 /…/recent_chats.py --session abc12345 --full`
```

A search hit: `> ` lines are the messages before and after the passage.

```
> User: ...
**m148212 · Assistant** (2026-02-01 10:04): …the **matching** passage…
> User: ...

Read around a hit: `python3 /…/recent_chats.py --around m148212`
Whole session (~29000 tokens): `python3 /…/recent_chats.py --session abc12345`
```

JSON carries the same data: digests have `size`, `summary`, `outline`, `zoom: [{label, command}]`; transcript and window messages carry `id`.

### JSON (--json or --format json)

Single envelope object:

```json
{
  "sessions": [...],
  "total_sessions": N,
  "total_messages": M,
  "scope": {"projects": ["claudest"], "auto_detected": true},
  "has_more": false,
  "query": "..."   // search_conversations only
}
```

- `scope.auto_detected: true` means the project was inferred from CWD; `false` means it was explicitly passed (or scope is unfiltered).
- `has_more: true` indicates the result set hit the limit; more sessions may exist.
- `retrieval` (search only, present when semantic search is on): `hybrid` when vectors ranked the results, `lexical` with `--lexical`, an empty index, or Ollama down.

## Error contract

Errors and warnings are emitted to **stderr** (not stdout). In JSON mode, structured shape:

```json
{"error": "<snake_case_code>", "message": "...", "hint": "<exact command or null>"}
```

Common error codes:
- `db_not_found` — database file missing; hint suggests checking `~/.claude-memory/`
- `invalid_limit` — `--limit` outside [1, 50]
- `invalid_session` — a `--session` entry is not 8+ hex/dash characters
- `invalid_message_id`, `message_not_found` — bad or unknown id for `--around`/`--from`/`--until`
- `query_failed` — runtime error during DB query

In markdown mode, errors are plain text: `Error: <message>` followed by `Hint: <command>`.

## Exit codes

| Code | Meaning                                       |
| ---- | --------------------------------------------- |
| `0`  | Success (including zero results)              |
| `1`  | Runtime error (DB unreadable, FTS error)      |
| `2`  | Invalid arguments (mutex conflict, bad limit) |

## Project auto-detection

When `--project` and `--all-projects` are both omitted, scope is resolved by:

1. Walk up from CWD (`os.getcwd()` or `--cwd PATH`) looking for a path match in `projects.path`
2. If no path match, try `basename(CWD)` against `projects.name`
3. If both miss, emit a `WARN` to stderr and proceed with no project filter

The `--cwd PATH` flag is useful for testing and for agents running in non-standard working directories.
