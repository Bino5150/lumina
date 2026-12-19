# Tools Reference

The full built-in tool catalog, generated from the live registry — 105
tool names in the maximal case (owner session, Subagents and Background
Tasks enabled, Browser Companion installed and paired). A default
install without those optional pieces sees roughly 90.

This list is kept in sync with the live registry by
`tests/test_docs_tool_catalog_sync.py`, which fails the build if a tool is
registered without a corresponding row here, or if a row here names a
tool that no longer exists. If you're reading this and a tool you expect
is missing, that test should have caught it — open an issue.

Availability notes: **owner-only** = structurally absent from a non-owner
session (see [Security & Authority](security.md)); **flag-gated** = off by
default, enabled via `SUBAGENTS_ENABLED`/`BACKGROUND_TASKS_ENABLED`;
**paired-only** = only registers if Browser Companion is installed and
paired for this data directory.

## Result delivery and execution evidence

Tool results have a runtime-generated delivery envelope before the untrusted
TOOL_OUTPUT body. `delivery=complete` means the entire string reaching that
context boundary was kept; `source=unknown` means the producer may already
have limited its output. Neither status proves that an action succeeded.
Partial results report original, delivered and omitted Python-character counts.
Omitted text can change the conclusion. Oversize structured results and
success-shaped critical receipts are withheld whole; failure-first text keeps
its failure prefix when that prefix fits. An impossibly small budget makes
receipt evidence unavailable. Never automatically repeat a consequential call
because its output was partial or withheld.

TOOL_RESULT_MAX_CHARS remains a **body** character cap. The provenance wrapper
and deterministic envelope are additional context content; complete envelopes
add 54 characters, partial envelopes at most 512. Existing producer cursors,
markers and fitting bodies remain intact. There is no general saved-result
archive or new readback reference. An underlying file, process buffer or
producer artifact may remain independently readable under its existing rules.

`run_command` and `run_python` return measured exit status first, or an explicit
timeout/spawn failure, followed by stdout/stderr with per-stream character
counts and omissions. The streams share the available body budget; long stdout
cannot hide the measured failure status at normal budgets. Status is evidence
for the reader; this does not replace the agent's existing outcome classifier.

`read_file` uses byte offsets and positive byte limits. Its header reports the
actual delivered_bytes and next_byte after fitting the header and decoded text.
Continue with the returned next_byte as start. EOF describes the bytes actually
delivered, not just those initially read. A page with insufficient room reports
no progress. UTF-8 replacement decoding preserves CRLF; malformed bytes and
explicit mid-codepoint request boundaries may display replacement characters.
Internally selected page boundaries avoid splitting valid codepoints. Reads
between pages are not a file snapshot and can observe intervening changes.

## Coding, Git & Review

| Tool | Purpose |
|---|---|
| `git_status` | Structured Git status of the working tree. |
| `git_diff` | Structured diff (staged/unstaged/untracked). |
| `git_log` | Commit history. |
| `git_branches` | Branch listing/state. |
| `diff_texts` | Compare two text blocks. |
| `diff_files` | Compare two files. |
| `apply_patch` | Apply a unified diff/patch. |
| `edit_file` | Targeted, surgical file edit. |
| `search_code` | Recursive source search, literal or regex. |
| `review_changes` | Structured review of repository changes. |
| `review_file_diff` | Inspect a unified diff for one file. |
| `read_coding_checkpoint` | Read a saved coding checkpoint's state. |
| `save_coding_checkpoint` | Record repository identity/state/evidence for later freshness checks. |
| `run_tests` | Run pytest through the managed execution path, capturing real pass/fail. |
| `create_worktree` | Create an isolated, verified Git worktree. |
| `list_worktrees` | List managed worktrees. |
| `remove_worktree` | Safely remove a managed worktree. |
| `run_command` | Shell access for builds, package managers, Git, and other CLI tools (gated by Tier-1/Tier-2 guardrails — see [Security & Authority](security.md)). |

## Persistent Processes

| Tool | Purpose |
|---|---|
| `start_process` | Start a long-running program. |
| `read_process` | Read a running process's output incrementally. |
| `send_process_input` | Send input to a running process. |
| `stop_process` | Stop a running process. |
| `list_processes` | List active managed processes. |

## Sandboxed Execution

| Tool | Purpose |
|---|---|
| `run_python` | Execute Python and inspect the result. |

## Filesystem

| Tool | Purpose |
|---|---|
| `read_file` | Read a file. |
| `write_file` | Write a file. |
| `list_dir` | List a directory. |
| `search_files` | Search file contents/names. |

There is no copy, move, rename, or delete-file tool in the registry.

## Web

| Tool | Purpose |
|---|---|
| `web_search` | General web search. |
| `get_website` | Lightweight HTTP fetch of a static page (requests + BeautifulSoup). |
| `get_wikipedia` | Wikipedia lookup. |

## Browser Automation (Playwright)

| Tool | Purpose |
|---|---|
| `browser_navigate` | Navigate to a URL. |
| `browser_click` | Click an element. |
| `browser_type` | Type into a field. |
| `browser_screenshot` | Capture a screenshot. |
| `browser_extract` | Extract selected page content. |
| `browser_scroll` | Scroll the page. |
| `browser_get_links` | Enumerate links. |
| `browser_current_url` | Read the current URL/title. |
| `browser_close` | Close browser resources. |

Headless by default (`LUMINA_BROWSER_HEADLESS=0` to watch). Entirely
separate from Browser Companion below — neither falls back to the other.

## Browser Companion (owner-only, paired-only)

| Tool | Purpose |
|---|---|
| `chrome_status` | Companion connection/pairing status. |
| `chrome_list_tabs` | List tabs in your own paired Chrome profile. |
| `chrome_get_active_tab` | Read the active tab. |
| `chrome_get_url_title` | Read one tab's URL/title. |
| `chrome_extract_visible_text` | Read bounded visible text from an allowed site. |
| `chrome_get_links` | Enumerate links on an allowed site. |
| `chrome_open_owner_url` | Open a URL *you* typed this turn — see [Browser Companion](browser-companion.md). |
| `chrome_switch_tab` | Switch to an already-open tab by exact identity. |
| `chrome_follow_link` | Follow one link delivered by `chrome_get_links` on that exact document and verified again before navigation — see [Browser Companion](browser-companion.md). |
| `chrome_observe` | See an allowed page's visible links, buttons, fields and toggles with stable references, headings and scroll position; optional name filter, scroll, and "only new since" — works on any site. |
| `chrome_navigate` | Follow an observed link reference, open an address, or go back/forward while carrying out your own request, within the sites you allowed or named — see [Browser Companion](browser-companion.md#generic-browsing-within-your-request). |
| `chrome_interact` | Focus, set a native checkbox or expand/collapse a disclosure on an explicitly owner-approved inert loopback fixture only. Requires a separate popup grant, fixture mission and fresh exact ref/gen/document binding. No ordinary-site interaction, typing or submission — see [F0 contract](browser-companion.md#inert-fixture-interactions-f0). |

## Memory

| Tool | Purpose |
|---|---|
| `save_memory` | Save a flat memory entry. |
| `search_memory` | Bounded literal flat-memory search with exact label narrowing. Call `palace_recall` explicitly for the Palace. |
| `get_recent_memories` | Bounded recent flat memories; integer limit clamps to 1..50. |
| `delete_memory` | Delete a memory and the MemPalace copies saved with it (staged — Tier-2 approval gate). |

## MemPalace

| Tool | Purpose |
|---|---|
| `palace_remember` | Write into the Wings/Rooms/Closets/Drawers hierarchy. Layers 0/1 are owner-granted only: asking for one stores at Layer 2 and stages a promotion request for you to review in Pending Actions. |
| `palace_hall` | Store a cross-cutting fact in a Hall (facts/events/preferences/advice/discoveries). Layers 0/1 follow the same rule as `palace_remember`. |
| `palace_recall` | Literal Drawer search, wing narrowing, default 5/max 20; source IDs and explicit provenance, excluding withheld/ineligible records. With a *ref* argument instead of *query*, reads one record exactly (`drawer:<id>`, `palace:drawer/<id>`, closet segment references) in bounded pages from *offset*, with provenance and later entries of the same closet; withheld, missing and stale references return no content. |
| `palace_status` | MemPalace state/summary. |
| `palace_review_writes` | List flagged/reviewable writes. |
| `palace_undo_write` | Undo a single dream or compaction write in the nightstand (provenance-stamped by this version); refuses anything else. |

## Knowledge Base

| Tool | Purpose |
|---|---|
| `save_knowledge` | Save non-whitespace reference text in full, up to 4,000 Python Unicode characters; otherwise refuse before writing. Success reports stable ID, exact saved character/UTF-8 byte counts and storage completeness. Split larger text into separate entries or use the Knowledge Base UI. Insert-only: retries can create duplicates. |
| `search_knowledge` | Literal title/content search, category narrowing, at most ten bounded excerpts with IDs for `read_knowledge`. |
| `list_knowledge` | List entries by category. |
| `read_knowledge` | Read one entry in full. |
| `delete_knowledge` | Delete an entry (staged — Tier-2 approval gate). |
| `save_person` | Save a person's info to the people directory. |
| `search_people` | Search the people directory. |

## Chat History

| Tool | Purpose |
|---|---|
| `search_chat_history` | Bounded OR-keyword/quoted-phrase search, newest first, default 8/max 20. FTS requires startup source parity and read-only runtime checks; unready/empty/error source fallback is explicitly degraded. |
| `get_chat_session` | One exact chat, default/max 50 messages/page; continue with `after_message_id=M`. Read `chat_row:C:M` with `chat_id=C, message_id=M`, then `content_offset=N` for further excerpt chunks. |
| `list_recent_chats` | Bounded recent sessions with message counts; default 20/max 50. |

Search/page output is capped at 8,192 UTF-8 bytes including notices, so pages
may contain fewer rows. Queries are capped at 256 characters and 32 terms;
wildcards are literal. Invalid, degraded, incomplete and unavailable statuses
remain explicit. See [retrieval limits and readback](memory.md#chat-history-search).

## Skills

| Tool | Purpose |
|---|---|
| `save_skill` | Write a procedural skill document. |
| `list_skills` | List known skills. |
| `recall_skill` | Retrieve a skill by name/topic. |

## Projects

| Tool | Purpose |
|---|---|
| `create_project` | Create a new Project. |
| `load_project` | Load a Project's context. |
| `update_project` | Update `project.md`. |
| `refresh_codebase_index` | Rebuild a Project's `codebase.md` map. |
| `load_codebase` | Load a Project's codebase map. |
| `link_chat` | Associate a chat with a Project. |
| `get_project_chats` | List chats linked to a Project. |
| `set_project_root` | Bind a Project's execution root on this machine. |
| `activate_project` | Make a Project the active execution frame. |
| `get_active_project` | Read the currently active Project. |
| `clear_active_project` | Clear the active Project. |

## Multimodal

| Tool | Purpose |
|---|---|
| `view_image` | Confirm a path is a valid image — never loads pixel data (see [Multimodal](multimodal.md)). |
| `estimate_image_generation` | Stage an image-generation draft with a cost estimate (owner-only). |
| `generate_image` | Consume a staged draft and generate the image (owner-only). |

## Meta & Runtime Introspection

| Tool | Purpose |
|---|---|
| `get_time` | Current date/time. |
| `list_tools` | List the currently available tools. |
| `view_prompt` | View the current system prompt. |
| `edit_prompt` | Edit the system prompt (staged — Tier-2 approval gate). |
| `reset_chat` | Reset the current chat (staged — Tier-2 approval gate). |

## Toolmaker (owner-only)

| Tool | Purpose |
|---|---|
| `create_tool` | Generate a new custom tool implementation. |
| `list_pending_tools` | List tools awaiting approval. |
| `show_pending_tool_source` | Show a pending tool's source before approving it. |
| `reject_pending_tool` | Reject a staged tool. |
| `list_custom_tools` | List approved custom tools. |
| `delete_tool` | Delete a custom tool. |

## Subagents & Background/Scheduled Tasks (flag-gated, off by default)

| Tool | Purpose |
|---|---|
| `spawn_subagent` | Delegate a task to a child agent with its own isolated context and explicit tool surface. |
| `run_background_subagent` | Run delegated work in the background. |
| `schedule_background_subagent` | Schedule delegated work to run later. |
| `check_background_task` | Check a background/scheduled task's result. |

How delegated work is bounded and reported:

- **Depth.** The subagent depth limit (default 2, set in Settings → Tools) applies to every way of delegating — synchronous, background and scheduled. A child is always one level below whoever dispatched it, and an agent already at the limit is never given the dispatch tools.
- **Failures are reported as failures — by the runtime, not by the wording.** A child whose turn ends in a provider or transport error, a budget or Pulse refusal, a lane refusal or an unconfirmed completion is reported as failed, with a bounded failure class and its own text kept as evidence, never as completed work. That verdict is stamped where the runtime decides the turn failed, never inferred from the reply: a successful answer that merely quotes error phrases ("timed out waiting for a response") stays a success. A child that was stopped while running is reported as stopped.
- **Budget.** A background or scheduled child shares the Pulse mission (chat) of the turn that dispatched it; it does not receive a budget of its own.
- **Stopping.** `/stop` reaches the children the stopped turn dispatched and that are still running. Scheduled tasks, earlier turns' tasks and `/btw` are not stopped by it.
- **Scheduling.** The run time given to `schedule_background_subagent` must be a finite Unix timestamp in seconds; anything else is refused with an error rather than queued.
- **Persistence.** The task queue lives in memory only: pending scheduled tasks and task results do not survive a restart.

## PIN & Telegram

| Tool | Purpose |
|---|---|
| `submit_pin` | Submit a PIN to unlock sensitive-tier tools for this session. |
| `send_telegram_message` | Send a message via the Telegram bridge. |
| `send_telegram_file` | Send a file via the Telegram bridge. |

## Other

| Tool | Purpose |
|---|---|
| `check_for_updates` | Check for a newer release. |
| `get_weather` | Example custom tool — only reachable after being approved through the Toolmaker pipeline; not statically registered. |
