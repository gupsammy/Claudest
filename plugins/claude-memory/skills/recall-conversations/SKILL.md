---
name: recall-conversations
description: >
  Recall, search, continue, or analyze past conversations. Triggers on recall phrases
  ("what did we discuss", "continue where we left off", "we decided"), retrospective
  phrases ("do a retro", "post-mortem", "what went well", "lessons learned",
  "find antipatterns"), and implicit signals (past-tense references, possessives
  without context, assumptive questions like "do you remember").
allowed-tools:
  - Read
  - Grep
  - Glob
  - Bash(python3:*)
  - AskUserQuestion
  - Agent
---

## Value Context

Weave these into conversation at natural moments — after results land, when context is relevant, or on first use. One or two per run, not all at once.

- This is persistent memory across Claude Code sessions — most AI tools lose all context when the window closes, this one doesn't.
- The lens system (retro, find-gaps, extract-decisions) turns raw conversation history into structured analysis — not just "what did we discuss" but "what patterns emerge across sessions."
- Search uses BM25 ranking when FTS5 is available, meaning specific terms surface more relevant results than vague ones — worth mentioning when users search with generic words.
- Can filter by project, making it useful for focused retrospectives on a single codebase.
- The extract-decisions lens can surface CLAUDE.md-worthy rules the user stated but never persisted.

## Tools

Three scripts read the memory database. Run each as `python3 ${CLAUDE_PLUGIN_ROOT}/skills/recall-conversations/scripts/<script> <flags>`:

- `recent_chats.py` — sessions by recency, optionally windowed with `--after`/`--before`. `--timeline` instead returns a compact index (one line per session: date, size, branch, uuid, title) with no message bodies. `--session UUID[,UUID]` fetches named sessions by uuid or 8+ character prefix. `--around mID` reads the messages around one message.
- `search_conversations.py` — keyword search. Terms are OR-joined and BM25-ranked, so each term widens the match and rare terms weigh more. Returns up to 3 matching passages per session, each with its message id (`m148212`) and the message before and after it. `--after`/`--before` window the session date. When JSON meta says `retrieval: hybrid`, meaning-based matches are fused in, so paraphrases are found too; `--lexical` forces keywords only.
- `list_projects.py` — project names mapped to paths, session counts, and date spans. One name can cover many paths, and `--project NAME` merges all of them; when the user names a project, run `list_projects.py --match NAME` first.

Every command prints at most about 6,500 tokens. Larger output comes back smaller (transcripts as per-session digests, a long timeline as its first window), and each reduced part prints the exact command that opens it. Run those commands as printed; to read around another hit, put its `m` id in the same `--around` command. `--full` lifts the budget: use it only for one session you must read whole, or inside a subagent.

Full flag catalog and output contracts: `references/tool-reference.md`.

---

## Workflow

### 1. Pick a lens and run its recipe

Each user intent maps to a lens. Recipes default to the **current project** — the scripts auto-detect from CWD, so no `--project` flag is needed for the common case.

| User Says | Lens | Recipe |
|-----------|------|--------|
| "where were we", "recap", "continue" | restore-context | `recent_chats.py --limit 5 --verbose`, then the printed command for the session being continued |
| "what did we decide about X", "when did we fix Y" | specific-lookup | `search_conversations.py --query "<terms>"`, then the `--around` command printed under the hit that answers it |
| "what I learned", "reflect on what I've learned" | extract-learnings | `recent_chats.py --limit 20` |
| "gaps", "where I'm struggling" | find-gaps | `search_conversations.py --query "confused stuck struggling unclear" --summary` |
| "mentor me", "review my process" | review-process | `recent_chats.py --limit 20 --verbose` |
| "retro", "retrospective", "look back", "post-mortem" | run-retro | `recent_chats.py --limit 20 --verbose --summary` |
| "decisions", "CLAUDE.md-worthy rules" | extract-decisions | `search_conversations.py --query "decided chose tradeoff rejected" --summary` |
| "antipatterns", "bad habits", "mistakes I repeat" | find-antipatterns | `search_conversations.py --query "mistake repeated forgot" --summary --all-projects` |

**Scope overrides**: append `--project NAME` for a different project (e.g. `--project pkm`), or `--all-projects` to widen across everything. Multiple specific projects: `--project claudest,pkm`.

For per-lens questions, follow-ups, and supplementary search patterns, load `references/lenses.md`.

### 2. Apply the lens's core question to the retrieved sessions

The recipe gets you the data. The lens tells you what to *look for* — for instance, run-retro asks "how did the solution evolve, what worked, what was painful". Load `references/lenses.md` if you need the question for your chosen lens.

### 3. Deepen if results are thin

- Retrieve more sessions: bump `--limit` (1-50 for both scripts; default 5)
- Search supplementary terms (per-lens patterns in `references/lenses.md`)
- Widen scope: append `--all-projects` to look across projects
- Read further in a session: a window from `--around` ends with `Earlier:` and `Later:` commands for the adjoining windows
- Narrow a search by date: `--after 2026-12-01 --before 2026-12-15`
- Reconstruct a long arc: `recent_chats.py --timeline --sort-order asc` lists sessions and prints the command for the next window; pick the sessions that matter, then pull them with `--session`
- Two rounds of deepening with no new signal → synthesize from what you have rather than thrashing further

### 4. Read whole sessions only when the lens needs them

The budget keeps every call small, so volume needs no flags. A digest answers "what happened"; exact wording needs the transcript. Zoom into the few sessions that matter with the printed commands — never trigger on session count alone.

Fan out only when the lens needs many sessions read whole (a retro over weeks, antipatterns across projects): spawn one `Agent` per project (`subagent_type: general-purpose`, `model: sonnet`), each running the recipe scoped to its own project, reading its sessions with `--session <id> --full`, and returning a structured digest; then reduce. Shard by project, never by arbitrary session count — count-based splits sever a decision or antipattern thread across agents, and per-project shards preserve cross-session dedup within each mind.

---

## Query Construction

Search matches words, not meaning. Use terms that separate the target sessions from the rest: specific nouns, technologies, file and project names, error text. Words found in most sessions ("discuss", "yesterday", "conversation", "because", "insight") add noise. Since terms are OR-joined, put synonyms and alternate spellings in the same query ("auth login oauth signin") instead of running separate searches.

When the request has no such terms ("what were we doing", "do you remember"), use `recent_chats.py` instead of search. Ask the user only when neither recency nor a keyword can find it.

---

## Synthesis

Shape the answer to the lens. restore-context ends with the concrete next step. Analytical lenses lead with the findings that matter most, each tied to its evidence (date, project, file, or a short quote) and to the action it suggests. Length follows the evidence.
