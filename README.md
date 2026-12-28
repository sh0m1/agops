# agops

agops is a Git-native shared memory and execution ledger for local coding agents. It gives
Codex, Claude Code, Cursor, Gemini CLI, and shell-capable agents one readable source of truth for
knowledge, approved plans, task claims, checkpoints, and completion evidence.

It does not call a model API and does not depend on a particular subscription. Git is the durable
store; a small CLI provides safe state transitions, and a stdio MCP server exposes the same
operations to clients that support MCP.

![Agents reach agops through MCP or the CLI. agops commits each event to the hub Git repository and pushes to an optional remote. agops setup writes the instruction files, and the notes bridge exports to a notes folder.](docs/architecture.svg)

## Install

One command on a machine that already runs Claude Code and/or Codex CLI:

```sh
curl -fsSL https://raw.githubusercontent.com/sh0m1/agops/main/install.sh | sh
```

It installs `uv` if missing, installs `agops` from the current main branch, and runs
`agops setup`, which ends with a summary of what was configured. The memory lives in a local
Git repository at `~/.local/share/agops/repo`; nothing leaves the machine.

To share the memory across machines, give the same command a Git remote — on the first machine
it pushes the existing local memory there, on the others it clones it:

```sh
curl -fsSL https://raw.githubusercontent.com/sh0m1/agops/main/install.sh \
  | sh -s -- --remote git@github.com:you/agops-memory.git
```

To go back to a machine-local memory, `agops setup --local` detaches and forgets the remote
(your local history is kept). Other flags: `--ref <ref>` to pick a tag, branch, or commit,
`--keep-claude-memory` to leave Claude Code's automatic memory on, and `--dry-run` to print
the commands without touching anything. Manual equivalent:
`uv tool install git+https://github.com/sh0m1/agops@main` then
`agops setup [--remote <url> | --local] [--profile NAME]`. Add `--runtime <path>` to keep the
profile's Git clone somewhere other than the default (`~/.local/share/agops/repo`, or
`~/.local/share/agops/<profile>` for a named profile).

`setup` adds bounded managed blocks to the Codex and Claude user instruction files and registers
the MCP server with whichever of `codex` and `claude` are on `PATH` (others are reported as
skipped, not errors). Existing configuration is preserved and backed up before it is changed.
Re-run the one-liner to upgrade. The remote is remembered. `agops setup` configures the installed
version. See [update an existing installation](#update-an-existing-installation) for `uv tool` updates.
`agops doctor` and `agops scan` remain available for later health checks; `--json` gives
machine-readable output.

The remote URL is stored verbatim in `~/.config/agops/config.json` and echoed by `--dry-run`;
prefer SSH or a credential helper over embedding a token in the URL.

Add repository-level instructions for tools that do not load the user configuration:

```sh
agops adapter install /path/to/project --tools agents,claude,gemini,cursor,copilot
```

Only a marked managed block is added or replaced; existing project instructions are preserved.

## Standing preferences

House style, wording rules, and other standing instructions are recorded in the hub rather than
hand-edited into each client's instruction file:

```sh
agops knowledge add --scope global --kind preference \
  --key response-style --title "Response style" --body-file style.md
agops setup                 # regenerates the managed block from the hub
```

`setup` renders every active `preference` entry at `global` scope into the managed block of the
Codex and Claude instruction files, so the hub is the single source of truth and the files are
generated. After that, each change to a global entry re-renders the block at once in the files
that already have it (`~/.codex/AGENTS.md` is often a symlink to `~/.claude/CLAUDE.md`; the
shared file is written once). Only the hub that the profile config names does this, so a
scratch hub never touches your files. `agops adapter install` writes the same preferences into
a repository's `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, Copilot and Cursor files. Retiring the
entry removes it in the same way:

```sh
agops knowledge retire --scope global --key response-style --reason "superseded"
```

Only `global` scope is rendered. Those files are loaded for every session whatever directory it
starts in, so a `workspace:` or `project:` preference would leak into unrelated work; scoped
preferences reach agents through the brief and the hook below, which resolve scope per session.

Keep an entry under 500 characters — the brief excerpts longer bodies, and `agops knowledge add`
(and `hub_add_knowledge`) warns when a body is over 500 bytes. The brief leaves global
preferences to the instruction files and only counts them. Outside a registered project it lists
one line of task counts per active plan and knowledge titles without bodies, so a session started
in a home folder does not load every plan's task history.

## Hook

`hooks/agops-hook.mjs` reminds an agent to record durable state before it stops, and delivers
preferences mid-session. Register it with the events your client supports, pointing at the file in
this checkout — for Claude Code in `~/.claude/settings.json` under `hooks`, for Codex in
`~/.codex/hooks.json`:

```json
{ "type": "command", "command": "node \"$HOME/path/to/agops/hooks/agops-hook.mjs\"", "timeout": 10 }
```

Register it for `SessionStart`, `PostToolUse`, `Stop`, `SessionEnd`, and `UserPromptSubmit`.
The `PostToolUse` matcher must include the agops tools and, for Claude, the `Artifact` tool and the
artifacts MCP tools (`publish_files`, `publish_version`, `edit_version`):

- Claude Code: `Edit|Write|MultiEdit|NotebookEdit|apply_patch|Bash|Artifact|mcp__agops__.*|mcp__claude-artifacts__.*`
- Codex: `Edit|Write|MultiEdit|NotebookEdit|apply_patch|Bash|mcp__agops__.*`

The hook records task claims (`mcp__agops__*`), registered pages, and Artifact URLs for each agent
session. `agops sessions` reads these records. Without the extra matcher entries, the session
overview shows no pages, no Artifacts, and no claims for the session. On
`Stop` it blocks once when the session edited files in a registered project without recording
anything in the hub, and releases after one continuation so it cannot loop; an agent that has
nothing durable to record ends its message with `Hub impact: none — <reason>`. On
`UserPromptSubmit` it injects the preferences whose scope covers the session, gated on a digest so
unchanged text is not re-sent every turn. It skips a preference whose text is already in a
`CLAUDE.md` that the session loads, so a preference rendered by `agops setup` is in context once.
Preferences are read from disk per event, so `agops knowledge add` reaches the next prompt
without restarting the client.

Routing resolves through the hub's registered projects, so run `agops project register <path>
[--workspace NAME]` for the repositories you want watched. A hook defect never blocks a session:
errors are reported and the event is allowed. `AGOPS_HOOK_STATE_DIR` overrides where per-session
state is kept.

## Update an existing installation

For an existing `uv tool` installation, update agops on each machine.

```sh
uv tool install --force --refresh git+https://github.com/sh0m1/agops@main
agops sessions pick --dry-run
```

Install `tmux` and `fzf`. Then run `agops sessions pick` inside tmux. The update leaves your hub
configuration in place. Pins and live panes stay local to each machine.

## tmux session overview

Open the picker with `agops sessions pick` inside tmux. The left pane lists live Claude Code
and Codex sessions and open plans without a live pane. The right pane shows the
selected plan's progress, tasks, and pull requests. A linked session marks its task as
`[current]` and adds its branch PR and session links.

![The session picker showing synthetic Jira issues, blocked tasks, and plan approvals.](docs/session-picker.png)

*The picker with synthetic Jira issues, blockers, and approvals.*

`agops sessions` shows every Claude and Codex pane in tmux with its plan, task, Jira keys, pages,
and Artifacts. The hook (see above) captures the data per agent session. It also marks each agent
pane with the tmux pane option `@agops_link_session` (`claude:<id>` or `codex:<id>`), and the picker
finds panes by that marker. `tmux-agent-status` is optional: its `@claude_session` and
`@codex_session` options are used when present. A headless child session (such as `claude -p`)
does not take over the pane of its parent. A session that started before the hook gets its
marker at its next prompt. The Codex hook often cannot name its pane: Codex can run hooks in a
background server with the environment of another pane. So `agops sessions` marks a pane that runs
`codex` from the newest open Codex record with the same folder. Two Codex panes in one folder
cannot be told apart: they still show, marked `no session id`, but have no link. Add `session-id`
to `tui.terminal_title` (below) so each Codex pane names its own session.

| Command | Use |
|---|---|
| `agops sessions list` | One line per agent pane. `--json` adds the full documents. |
| `agops sessions docs [--plan P] [--limit N] [--cancelled]` | List pages and Artifacts from done work. |
| `agops sessions show [TARGET]` | Details of one pane. `TARGET` is a pane id (`%21`), a target (`0:5`), or a session id. Default: this pane. |
| `agops sessions pick [--pane P] [--dry-run]` | Two-pane picker for a tmux popup. The cursor starts on the pane under the popup, or on `--pane`. `--dry-run` builds the previews and prints the time without opening the picker. |
| `agops sessions link [PLAN] [--task T] [--jira KEY ...] [--clear] [--pane P] [--agent claude\|codex --session ID]` | Link the pane to a plan, task, or Jira keys. A manual link wins over claims. `--clear` removes it. |
| `agops sessions labels` | Set the `@agops_link` pane option on every agent pane. |

Install `tmux` and `fzf`. Optional integrations use `gh` for pull requests and `acli` for Jira.
For a popup on `prefix a`, add this binding to `~/.tmux.conf` (tmux 3.3 or later):

```tmux
bind a display-popup -E -w 90% -h 85% -T " agent sessions " "agops sessions pick"
```

The picker opens in normal mode, so plain letters are commands, as in vim. `/` or `i` starts a
search. In a search, letters type text and `esc` returns to normal mode with the filter kept. A
second `esc` clears the filter, and a third `esc` (or `q`) closes the picker.
The picker restores the filter and selected row when you refresh or come back from a detail view.

The Codex row shows its run state and conversation title. Add the `activity` item to
`tui.terminal_title` in your Codex config to show live prompts for your input.

```toml
[tui]
terminal_title = ["app-name", "run-state", "task-progress", "thread-name", "activity", "project-name", "session-id"]
```

The header counts all rows by status. **Needs you** includes Claude and Codex input prompts,
plan approvals, and blocked tasks. **Working** includes active sessions, including Claude shell
commands. **Idle** includes ready sessions and sessions without verified state. **Plans** lists
standalone plans; **Review idle** lists older inactive plans. The details mark unverified state.
Rows in each group show the most recent activity first. Press `a` to
filter Needs you and `esc` to return. Approval and blocker rows appear inline, even when a plan
has a linked pane. A row shows time since its last recorded update or checkpoint when available.

Press `P` to pin a session or plan locally. Press `ctrl-g` to cycle status, project, and default
grouping. Pinned rows stay at the top. Press `?` for the shortcut map, or `F1` even during search. Tab switches its sections. The picker checks local panes, links,
and plan events every two seconds. Press `r` to refresh Jira and pull requests. If a pane jump
fails, the picker reports the failure and stays open. When curses is unavailable, the fzf fallback has a separate attention list and no live polling.

The cursor starts on the pane under the popup, or on `--pane`. Press `enter` to jump to a pane
or open a plan note. The details show checkpoints and evidence.

| Key | Action |
|---|---|
| `j` / `k`, `g` / `G` | Move down or up, go to the first or last pane (`ctrl-j` / `ctrl-k` also work in a search) |
| `enter` | Jump to the pane |
| `l` or `o` | Move into the details on the right |
| `J` | Open the most recently saved URL, or open Jira if there is no saved URL |
| `n` | Open the plan note in Obsidian |
| `L` | Link a plan, task, or Jira keys. To save a web link, paste its URL and press Enter. |
| `a` | Toggle the Needs you filter |
| `P` | Pin or unpin a session or plan |
| `ctrl-g` | Cycle grouping by status, project, or default |
| `?` | Show help |
| `tab` / `shift-tab` | Mark or unmark the row (panes and plans) and move down or up; the group line does not count |
| `D` | Cancel the plan of the marked rows, or of the row under the cursor (asks first) |
| `d` | Show docs from done work |
| `r` | Refresh Jira and pull requests |
| `/` or `i` | Search |
| `ctrl-d` / `ctrl-u`, `ctrl-e` / `ctrl-y` | Scroll the preview by half a page or by one line |
| `esc`, `q` | Back, close |

Park work that should leave the active list: `agops plan park ID --reason "why; next step"`.
Use `agops plan resume ID` to bring it back. In the session picker, select or mark
plans and press `s` to park them. Press `S` to browse parked plans, then `s` to
resume selected plans. The picker groups plans idle for seven days under Review idle.
Plans with live claims stay out of that group. Workers release outstanding claims
when they exit; the stop hook reminds you once about unresolved claims.

`D` cancels the plan of the selected row; it does not delete it. A small list asks first, with the
cursor on `keep`; `esc` or `q` also keeps the plan. The list names the live claims of the plan, and
the cancel ends them in the same hub event. A cancelled plan leaves the active plans, the brief,
and the picker. Its history and note stay. If the plan of a pane is only a guess, the list says so.
With marks, `D` cancels the plans of all marked rows after one confirm list (`cancel N plans`;
it names the first 12 plans, then "and N more"). A row without a plan is skipped and named in the
message. One plan that fails does not stop the rest; the message says `Cancelled N plans` and
`; failed: <id>: <reason>` for each failure. `enter` and the other keys still act on the row under
the cursor only. Marks clear when the list reloads.
`D` is refused inside an agent session (`AGOPS_AGENT_SESSION`), the same as `agops plan cancel`.

In the Documents view, press `1` for agops, `2` for Confluence, `3` for GitHub, or `4` for all.
Use `r` to refresh GitHub in the background. Confluence uses an agent-synced local index.
Favorites appear first, followed by the last seven days and folded
months. Each row shows the title and date. A unique page and Artifact with the same plan, task,
and title share a row. Search includes folded months.

| Key | Action |
|---|---|
| `enter`, `l`, `o` | Open the local page first, or the Artifact; Enter folds a group |
| `l`, `j` on a month | Expand the month; `j` also selects its first document |
| `A` | Open the Artifact |
| `y`, `n` | Copy the default path or URL; open the plan note |
| `P`, `x`, `X` | Toggle favorite; hide or restore locally; toggle hidden view |
| `tab`, `shift-tab`, `u` | Mark rows for bulk actions; clear marks |
| `c`, `r` | Toggle cancelled plans; reload |
| `/`, `i`, `esc` | Search all documents; stop or clear search, then go back |
| `h`, `q` | Back to sessions; close the picker |

Press `l` to focus the right pane and `h` to return to the left. Both panes keep their selections,
scroll positions, and filters when focus changes. In the right pane, the cursor
stops on the lines that open something: the plan and task, the `cwd` line (the pane), Jira keys,
pages, Artifacts, plan docs, and todos. It skips headings, blank lines, and titles. The left side
shows the session list. **Selected**, at the bottom right, shows the full text of the detail row.
Use `ctrl-e` and `ctrl-y` to scroll that text when the right pane has focus.

**Pull requests** shows the current branch's PR and PRs linked in saved URLs, task evidence,
and plan todos. Known URLs appear at once. The picker uses `gh` in the background to check
the branch and fill in titles and states. Press `r` to refresh these results and Jira.

| Key | Action |
|---|---|
| `j` / `k`, `g` / `G` | Move between rows or jump to the first or last row |
| `t` | Fold or unfold the plan's task list |
| `T` | Show or hide completed tasks |
| `ctrl-d` / `ctrl-u` | Jump down or up by half a pane |
| `[` / `]` | Jump to the previous or next visible section |
| `p` | Jump to the first visible pull request |
| `enter` or `o` | Open the selected row |
| `tab` | Mark rows, so that `enter` or `y` uses all of them |
| `y` | Copy the path, URL, Jira key, folder, or todo text (`pbcopy` and a tmux buffer) |
| `/` or `i` | Search the rows |
| `h`, `esc` | Back to the session list, on the same pane |
| `q` | Close the picker |

Set `NO_COLOR` to turn off picker colors. See the [session picker guide](docs/guide.md#tmux-session-overview)
for details on searching, marking rows, and opening completed work.

To show the link in the pane border, append `#{?@agops_link, · #{qh:@agops_link},}` to your pane
label format. Refresh the label when a pane gets focus:

```tmux
set -g focus-events on
set-hook -g pane-focus-in 'run-shell -b "agops sessions labels >/dev/null 2>&1"'
```

Jira status comes from a cache in `~/.cache/agops/jira`. When the picker opens, it refreshes
entries older than 15 minutes in the background through `acli`. If `acli` is missing or logged
out, the preview shows a short hint. Set the Jira site and
project keys in the profile (`~/.config/agops/config.json`):

```json
{ "jira": { "site": "example.atlassian.net", "projects": ["ABC", "XYZ"] } }
```

## Team hub and private sessions

A machine can hold several hubs, called profiles. A typical pair is a `team` hub shared through
a remote and a `private` hub that never leaves the machine:

```sh
agops setup --profile team --remote git@github.com:you/team-memory.git --default
agops setup --profile private --local
```

Sessions use the default profile unless the terminal says otherwise:

```sh
AGOPS_PROFILE=private claude     # this session reads and writes only the private hub
claude                               # this one uses the team hub
```

The variable reaches the MCP server that Claude Code or Codex starts, so it applies to agent
sessions, not only to shell commands. The brief's header always names the hub
(`Hub: private · local only`). An unknown profile is an error rather than a fallback to the
default, and if `AGOPS_REPO` is also set the brief warns that it overrides the profile.
`agops profile list` shows the profiles, the default, and the one the current terminal
resolves to; `agops profile default NAME` changes the default.

Upgrading from an earlier version: re-run `agops setup` once so the MCP registration stops
pinning a hub path; `agops doctor` reports `mcp_pinned` until you do. An install made before
the tool had its current name is migrated by the same `setup` run. It moves the old config,
data and state directories, rewrites the managed blocks, and removes the old MCP registration.
It deletes no data: if an old and a new path both exist, it leaves both untouched and warns.
`agops doctor` reports `legacy_install` until nothing is left to move.

## Everyday workflow

With Claude Code or Codex there is nothing to type. The managed instruction block tells the agent
to call `hub_get_brief` at session start, claim a task before writing, checkpoint progress, and
complete with evidence — all through the MCP server that `setup` registered. You approve plans
and edit the tier policy; the agents do the rest.

From a shell — for humans, or for agents without MCP — the same contract is a few commands. The
session id defaults to one stable for the terminal, so nothing needs exporting. A worker that
only needs to declare its model (a claim needs one) can skip the brief:

```sh
agops session --model gpt-5.6-terra   # declare the model and tier; no brief needed
agops brief --cwd "$PWD" --model gpt-5.6-terra
agops task claim PLAN TASK --cwd "$PWD"
agops task checkpoint PLAN TASK --summary "Implemented parser" --evidence "pytest: 12 passed"
agops task complete PLAN TASK --evidence "commit: abc123" --evidence "pytest: 12 passed"
```

![Task life cycle: a human approves a draft plan; a claim checks the tier and takes a 60-minute lease; checkpoints renew it; completion needs evidence; block, unblock, release and lease expiry return a task to ready.](docs/task-lifecycle.svg)

`agops plan list` and `agops task ready [--tier NAME]` show what is available, and
`agops plan show PLAN [--revision N] [--task TASK] [--full]` prints one plan. The default is
compact: the goal cut to 300 characters, a `Completed: N of M task(s)` line, then one line per
open task with its status and tier and its acceptance bullets. Completed tasks appear only in
that count. `--task TASK` prints one task in full (completed ones too) with its status, owner and
latest summary; `--full` prints the whole definition.

The shell prints short text: `task ready` is one `PLAN/TASK · tier · title` line per task, and
`claim`, `checkpoint`, `complete` and the other task commands, `page add` and `knowledge add`
print one line. For scripts, put `--json` before the command to get the full JSON, for example
`agops --json task ready` or `agops --json plan show PLAN`. The MCP `hub_read_plan` and
`hub_list_ready_tasks` are compact the same way (`hub_read_plan` lists open tasks plus
`completed` and `total` counts, and takes `task_id` and `full`).
The other task transitions:

```sh
agops task block PLAN TASK --reason "Waiting for VPC peering"  # owner stops; task is blocked
agops task unblock PLAN TASK --resolution "Peering approved"   # task is ready again
agops task release PLAN TASK                                   # owner gives the claim back
```

Set `AGOPS_ACTOR` to name the agent and `AGOPS_SESSION` to pin a session id explicitly;
`agops session` prints a new id (`--value` prints the id only). `agops session --model ID
[--session ID] [--actor NAME]` declares the model for `--session`, else `AGOPS_SESSION`, else a new
id. `AGOPS_MODEL`, when set, takes precedence over `--model` for `brief`, `session` and `run`. Per-session records, such as the declared
model, are kept in `~/.local/state/agops/sessions`; `AGOPS_STATE_DIR` moves the parent directory.

`agops search words` ranks the knowledge entries, archives included, by how often the words
appear in them. `agops migrate-remember PATH --project ID` imports the Markdown files of an old
`.remember` journal into one `archive` entry of that project. A second import supersedes the
first.

Tasks carry a `tier` (default `standard`); `memory/policy/tiers.yaml` maps model ids to tiers.
Frontier models plan and review, cheaper models execute, and the hub rejects claims that cross
tiers. The shipped patterns lead with a wildcard so they also match the prefixed ids that provider
routes report (Bedrock sends `us.anthropic.claude-opus-5[1m]`); a model no pattern matches resolves
to the `unknown` tier, which rejects every claim, and the brief says so in its header.
`agops policy show` prints the tiers and the tier of the current session; `agops policy validate`
only checks the file. A human can bypass the tier check with
`agops task claim PLAN TASK --allow-tier-mismatch`. It asks for the task id, and it is refused under
`agops run`, in non-interactive terminals, and through MCP. See
[docs/protocol.md](docs/protocol.md#execution-tiers).

To launch a tool with a task already claimed and the lease renewed while it runs, use the managed
wrapper. Its options precede the tool name:

```sh
agops run --plan PLAN --task TASK --cwd /path/to/worktree --model gpt-5.6-terra codex
```

Plans are drafted from YAML and become executable only after interactive approval:

```sh
agops plan draft plan.yaml
agops plan approve my-plan
```

`agops plan cancel my-plan --reason "..."` retires a plan, active or still a draft; it is
interactive like approval. It fails while a task has a live claim; `--release-claims` ends those
claims in the same event. Add `--superseded-by other-plan` when a newer plan replaces it: the old
note then links the new plan, and the new note has a `Replaces:` line. Two optional task fields only change how notes read: `summary`, a
one-line gist shown first when the task is unfolded (otherwise the first sentences of `notes`
or `instructions` are), and `phase`, which groups a plan note's tasks into sections in the order the
phases first appear.

## Notes apps (Obsidian, Logseq, or any Markdown folder)

Connect one dedicated folder to a hub profile. The folder contains ordinary portable Markdown, so
Obsidian discovers it immediately and another notes app can use it too:

```sh
agops notes connect ~/Notes/agops
agops notes status
agops notes sync
```

The folder holds the whole working picture: `Home.md`, `Plans.md` and the plan notes
(`plans/active/<id>.md` while a plan is open, `plans/archive/<workspace>/<id>.md` once it is
completed or cancelled; agops moves a note only when it has no unsynced edit),
`knowledge/<scope>/<key>.md` with a `Knowledge.md` index for the knowledge entries, `Projects.md`
for the repositories that have plans or knowledge (the rest folded), `Activity.md` for who has
claimed what, what is blocked, what is ready next, and the last 30 days of events, and `Docs.md`
for long-form documents mirrored from folders you choose. Only plans are two-way; knowledge,
projects, activity, and docs are a read-only mirror, so change knowledge with
`agops knowledge add` rather than in the vault. Personal notes (the "My notes" section) are
preserved in every note.

A plan note reads top-down: the goal's lead sentences (the full goal folds below), links to its docs
and projects, what needs you (a pending revision lists the tasks it adds, removes, or changes), then
the tasks once each, grouped by `phase` or else by where they stand (in progress, blocked, next,
waiting on other tasks, done). Each task is a folded Obsidian callout coloured by status (`todo`
open, `tip` in progress, `failure` blocked, `done` complete); unfold it for the gist, then the rest
of its text, the done-when line, project, tier and dependencies, and the latest checkpoint. Below
come acceptance criteria, related knowledge (entries linked to the plan or mentioning it), and the
plan-level details. The plan definition itself lives in a hidden file,
`plans/.definitions/<id>.yaml`; edit that, not the note. Agops owns these plain frontmatter keys and
rewrites them on every export: plan notes `tags`, `status`, `health`, `workspace`, `progress`,
`last_activity`, `topics`; knowledge notes `tags`, `kind`, `scope`, `updated`, `plan`, `project`,
`topics`. Your own keys and tags (such as `keep: true`) are kept; `topic/*` tags are agops-owned.
Inside an Obsidian vault the `plan` property is a full-path link, so a mirrored doc with the same
file name never captures it. Ids, revisions and hashes are in `.agops-notes.json`. Notes from the
older layout (an `agops_*` frontmatter and a YAML block in the note) are converted on the next sync;
an unsynced edit in the old block moves to the `.yaml` file.

Agops exports after successful hub changes and after `agops sync`. Editing a plan definition is safe
but intentional: `agops notes sync` validates `plans/.definitions/<id>.yaml` and creates a new
**unapproved** plan revision. Personal notes and your own frontmatter are retained and never
imported. Finished or cancelled plans are history only. If agops and a note changed the same
definition, resolve it deliberately: `agops notes resolve PLAN --take notes|agops` (type the plan
id, or add `--yes`). `agops notes disconnect` only forgets the folder; it never deletes notes.

The sidecar is bound to its hub, so a folder belonging to another profile cannot be connected by
mistake. A notes write failure is an additive `notes_warning`: the hub event still succeeds and the
next sync retries it. When a newer revision is awaiting approval, the note lists the tasks of the
approved revision and says "Revision N is waiting for approval"; the `.yaml` file holds the newer
definition.

`Home.md` is the overview, in this order:

- A one-line tally.
- **Needs you:** pending approvals, blocked tasks, stalled plans, one line with all the drafts to
  approve or cancel, todos that link finished plans, and the Inbox count.
- **Current work:** one section for each topic in `notes.yaml` that has open work. Each section has
  a table of its open plans (status, linked todos done/total, tasks done/total, the next task,
  last activity). Then a line with the todos that link no plan, by `ALL.md` heading, and the 3
  newest open todos. A plan goes to the topic whose keyword is in its title or id, else to the
  topic that matches the most of its projects, else to the first in `notes.yaml`. A todo goes to
  its plan's topic, else to the topic of its headings and tags, else to that of its own words.
  Work that matches no topic is under `other`. With no topics configured, plans are grouped by
  workspace.
- **Achieved:** a table of the last 4 weeks (todos ticked, tasks done, plans done, pages), the
  todos ticked in the last 14 days, and the tasks and plans done in that time.
- **Recent:** the last 7 days of events, the newest pages and the newest knowledge, in folded
  callouts. Every plan note and `Plans.md` carry a computed `health` (`live`,
`waiting`, `blocked`, `stalled` after 7 idle days, `done`, `cancelled`, or `draft`), plus its
workspace and progress, so the vault sorts and filters instead of just listing. `agops.base` is an
Obsidian Bases file with ready-made views (open plans including drafts, stalled, by workspace,
recently completed, knowledge, decisions and preferences, plan-linked facts) that filter on the
`agops/plan` and `agops/knowledge` tags; agops writes it once and never overwrites your edits (an
untouched earlier default is upgraded; a copy that still uses the old `agops_*` properties is kept
as `agops.old.base` and replaced by the new default).

`notes.yaml` in the folder is yours: agops writes a commented template once and only reads it after
that. `docs:` lists folders whose Markdown and images are copied read-only into `docs/<name>/` on
every sync, so vault search and plan notes reach long-form documents. `docs:` is a list of
folders, each named after the folder itself, or a mapping of name to folder
(`projecta: ~/work/a/docs`). The mapping chooses the names, which you need when two folders are
called the same, such as two repositories that both keep their documents in `docs`; a list with
two same-named folders warns and merges them. HTML files are mirrored too,
as pages: an agent's web page with diagrams sits beside the docs, keeps its name, takes its title
from `<title>`, and opens in the browser from Obsidian. Images and `.drawio` files are diagrams.
A plan links the docs, pages and diagrams named `<plan-id>.*` or `<plan-id>-*` (a name goes to
the longest plan id it starts with), any whose path its definition mentions, and any page with
`<meta name="agops-plan" content="<plan-id>">`. They show on separate `Docs:`, `Pages:` and
`Diagrams:` lines; `Home.md` lists the newest pages. A page with
`<meta name="agops-task" content="<task-id>">` also shows on that task's callout.
`agops page add <file> --plan <id> [--task <id>] [--title T] [--slug S]` (MCP `hub_add_page`)
stores a page as `<pages dir>/<plan-id>-<slug>.html`, sets both meta tags, rejects non-HTML,
oversize and credential-like files, warns about remote scripts, runs a notes sync and prints
the vault path. The pages dir is the first `docs:` entry named `pages` (a folder called
`pages`, or the name `pages` in a mapping), else `~/.local/share/agops/pages` (list it under
`docs:` so sync mirrors it). `agops brief` lists
up to 5 newest pages per active plan. Use `agops page list [--plan <id>]` to find recent pages,
including pages for completed plans. Interactive output prints file URLs. In macOS Terminal,
hold Command and double-click the URL. Piped output and JSON keep the filesystem paths.
Each Markdown copy carries its folder in its name
(`workstreams/x.md` becomes `workstreams/x (workstreams).md`, with links between the docs
rewritten), so a doc named after a plan never captures a `[[plan-id]]` link. Dot files, symlinks,
and files matching credential patterns are skipped, and a copy edited in the vault is kept and no
longer refreshed. `topics:` maps a topic name to project-id globs and keywords; a note gets
`topic/<name>` when one of its projects matches or its title or key has a keyword, and
`Knowledge.md` groups entries by topic (untagged ones by scope). Files an earlier layout generated
(`views/*.base` on `agops_*` properties, `projects/*.md` notes with `agops_type: project`) are
removed on sync; a project note with personal notes is kept and reported. `agops notes review`
prints a read-only JSON triage report - stale or blocked plans and which knowledge entries are safe
to retire - for a human or the `agops-notes` skill to act on. Add `keep: true` to a knowledge note's
frontmatter to mark it kept; `agops notes review` then reports it as `keep` instead of flagging it
again.

`todos:` names one Markdown todo list in the vault, for example `todos: {file: Todo/ALL.md}` (the
path is relative to the folder with `.obsidian`). It is the only file outside the notes folder
that agops reads, and agops never writes it or stores its text: the sidecar keeps only counts, a
hash, and first-seen dates keyed by hashes of the item text. An item links a plan with a bare wikilink such as `[[network-isolation]]`, and a link on a
heading, a tag-only group line (`#release #docs`), a label line or a parent item applies to
the items below it; the nearest link wins. Each item has a date: the first date in its source
link (a dated meeting note or a `Team weekly#2026-10-05` section), else its parent's, else its
heading's, else the day agops first saw it. Each plan note then gets a `## Todos` section after
"Needs you" with the open items that link it, newest first with their dates, as plain bullets
with a link back to their heading (never checkboxes, so you tick only in the todo file). An item's
own links to pages and diagrams (`[flow](../agops/docs/x/flow.html)` or `[[flow.html]]`) are
linked again after it, from the plan note's path; a link whose file is missing is left out.
agops dates a ticked item on the first sync that sees it ticked, and keeps only the item's text
hash, that date and its plan ids in the sidecar (`done_seen`). The first sync dates no item, so
old ticks do not show as new. A ticked item that you delete from the file still counts in the
weekly table for 8 weeks. Plan notes carry `todos: done/total` in their frontmatter. `Home.md` shows the counts, `agops notes
status` reports `todos.stale` when the file changed after the last render, `agops notes review`
lists the Inbox (`inbox:`, default `Inbox`) and open items that link finished plans, and
`agops brief` lists up to 10 open items that link open plans (the current project's plans
first, then newest first), read live and labelled as the user's data. The section refreshes on each hub change and on `agops notes sync`. An unreadable
or invalid file is a warning, never a failed render.

## Skills

`agops setup` installs `agops-notes` for Claude Code (`~/.claude/skills/`) and Codex
(`~/.codex/skills/`). The skill reviews and organizes the notes vault.
See [Notes apps](#notes-apps-obsidian-logseq-or-any-markdown-folder).
With `todos:` set, it triages the Inbox and proposes moving stray open checkboxes into it.
It changes the todo file only after you confirm.

Install either optional skill by name.

- `agops skills install design-page` adds guidance for standalone HTML plans, architecture
  diagrams, reviews, and multi-step investigations.
- `agops skills install infra-rollout-review` adds a read-only review workflow for Terraform
  and GitOps rollouts across repositories or environments.

To install both, run `agops skills install design-page infra-rollout-review`.
Run `agops skills install` with no names to install the default skill and refresh existing
managed copies in each client. `agops setup` follows the same rule.
The installer preserves an existing `SKILL.md` without the `managed-by: agops` marker
and reports `skipped (unmanaged)`.

## Tool access order

The managed instruction block tells agents to try a CLI or MCP tool first for any external system,
and to fall back to a browser only when no CLI or MCP route exists, it is scoped wrong, it fails, or
it cannot answer the question. The browser stays allowed; it is just not the first choice, and the
agent should say why it fell back.

See [docs/protocol.md](docs/protocol.md) for schemas, state transitions, concurrency semantics, and
the generic agent integration contract.
