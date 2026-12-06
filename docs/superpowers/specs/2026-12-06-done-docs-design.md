# Docs from done work in the sessions popup — design

Date: 2026-12-06. Status: approved.

## Intent

The tmux popup `agops sessions pick` lists live agent panes and open plans only. The pages and
claude.ai Artifacts of finished work cannot be found from tmux. This change lets the user find
and open any page or Artifact of a completed plan or task in a few keys.

## Facts that shape the design

- The hook records Artifacts only for a tool named `Artifact` (`hooks/agops-hook.mjs`).
  Artifacts are published through MCP tools
  (`mcp__claude-artifacts__publish_version`, `publish_files`, `edit_version`), so no Artifact
  link is recorded today.
- Link records are deleted 14 days after their session ends (`prune_links`). They cannot hold
  the Artifact links of done plans.
- Every page registered with `agops page add` carries an `agops-plan` meta tag, and most carry
  `agops-task`.
- `NotesBridge.plan_docs()` over every plan takes more than a second. The popup must not call
  it for done plans.
- The installed hook runs from the main checkout, so a hook change is live at once.

## Goals, non-goals, anti-goals

- Goals: capture every Artifact publish durably with its plan and task; add a docs list to the
  popup; keep the popup start time unchanged.
- Non-goals: recover Artifacts published before this change (except the URLs in task
  evidence); share the index across machines; change the main list or the details view.
- Anti-goals: a slower popup start; a hook defect that breaks an agent session.

## Approaches

| Part | Picked | Not picked |
|---|---|---|
| Documents | Pages and Artifact links | Pages only; also `.html` paths in task evidence |
| Popup | A flat docs list on a new key `d` | A "Done plans" group in the main list (about 120 rows, 3+ keys to a doc); an open/done toggle (a hidden mode) |
| Artifact store | A local append-only JSONL index | Meta tags written into page files (no home for an Artifact without a page); a hub event (more plumbing) |

## Design

### 1. Capture (hook)

- Match `^(?:Artifact|mcp__[\w-]*artifacts?__(?:publish_version|publish_files|edit_version))$`.
  The `action`/`asset` check stays for the `Artifact` tool only.
- The URL comes from the response text:
  `https://claude.ai/(?:code/)?artifacts?/[\w-]+`. Record nothing when there is no URL or the
  response failed.
- Where the HTML comes from:
  - `Artifact`: the file in `file_path`.
  - `publish_files`: the `files[]` entry with `as` equal to `index.html`, else the first
    `.html` entry.
  - `publish_version`: the inline `content`.
  - `edit_version`: no HTML. The title is `title`, else the title of an earlier entry with the
    same URL in the session record, else the URL.
- Plan and task, first match wins:
  1. the `agops-plan` and `agops-task` meta tags of the HTML (`source: "meta"`);
  2. the effective link of the session at publish time (`source: "session"`);
  3. none (`source: null`). The line is stored and hidden in the docs list.
- Writes:
  - The session record's `artifacts` list gets the entry, as before.
  - A permanent index `<state root>/artifacts.jsonl` gets one line per publish. The state
    root is `AGOPS_STATE_DIR`, else `~/.local/state/agops`. Keys are `url`, `title`, `plan`,
    `task`, `source`, `path`, `agent`, `session`, `tool` and `at`.
  - The title is cut to 200 characters.
  - The file mode is `0o600` and the folder mode `0o700`.
  - A failed append never fails the hook.
- The index is never pruned.

### 2. Readers

- `read_artifacts()` merges all lines of one Artifact, keyed by the id at the end of the URL,
  so `/artifact/<id>` and `/code/artifact/<id>` are one Artifact.
  - Each field takes its newest non-empty value. A title equal to the URL counts as empty.
  - The plan and task come from the newest `meta` line, else from the newest line with a plan.
  - So a later edit from an unlinked session never renames, moves or hides an Artifact.
- `NotesBridge.page_index()` scans the pages folder only, reading the first 64 KB of each
  file.
  - Plan: the first `agops-plan` tag, else the plan id that the file name starts with.
  - Date: the file's modification time.
- `done_docs()` joins:
  - the pages,
  - the merged Artifacts,
  - the Artifact URLs in completed tasks' evidence (title: the task title; date: the plan's
    completion time, else its last activity).
- An index row wins over an evidence row for the same Artifact.
- A doc counts as done when its plan is completed or cancelled, or when its task is completed
  in an open plan. Docs with no plan, or an unknown plan, are dropped.
- A page and its published Artifact are two rows.
- Sort: newest first, then by plan id, then by title.

### 3. Popup

- `d` in the main list opens the docs list. It is not tied to the cursor row. `D` (cancel)
  keeps its confirm list.
- The list is built on the first `d` and cached. `r` and `D` clear the cache. It reuses the
  plans and the state that the picker loaded at start, so only the page scan and the index
  read are new. Target: under 300 ms.
- Line: date, kind (`page` or `artifact`), `plan/task` (green when completed, red when
  cancelled) and title. `/` searches every column.
- Docs of cancelled plans are hidden by default. `c` shows or hides them and keeps the cursor
  on the same doc when it is still shown.
  - Border label: ` docs from done work (N) `, or ` docs from done work (N, +M cancelled) `
    while they show.
  - While they are hidden, the footer shows `c show M cancelled`.
- Keys:
  - `enter`, `l` or `o` opens a page in the system opener, or an Artifact in the browser. The
    list then shows again on the same row.
  - `y` copies the path or URL.
  - `n` opens the plan note.
  - `tab` marks rows, for more than one open or copy.
  - `h` or `esc` goes back to the main list.
  - `q` closes the popup.
- Preview:
  - plan (id, status, title);
  - task (id, status, title);
  - kind;
  - the path (plus the vault copy) or the URL;
  - date and source;
  - up to 5 other docs of the same plan.
- With no docs, the popup says "No docs from done work yet" and stays in the main list.

### 4. CLI

- `agops sessions docs [--plan P] [--limit N] [--cancelled]` prints the docs table.
  - `--cancelled` adds the docs of cancelled plans.
  - `--plan P` shows a cancelled plan's docs without the flag.
  - `--json` prints the doc records.
- `sessions pick --dry-run` reports `docs_ms`, the time to build the docs list once.

### 5. Docs

The README command and key tables, and the "tmux session overview" section of
`docs/guide.md`.

## Left to the builder

Column widths, colors, helper names, and the test layout in the existing test files.
