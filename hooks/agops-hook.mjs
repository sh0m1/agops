#!/usr/bin/env node
// Reminds a CLI agent to record durable state in the agops hub before it stops, and
// delivers hub preferences mid-session.
//
// Registered for SessionStart, PostToolUse, Stop, SessionEnd and UserPromptSubmit. It
// tracks whether a session edited files in a registered project, and blocks the first
// Stop that follows such an edit without either a hub commit or an explicit no-impact
// statement. On UserPromptSubmit it injects the preferences whose scope covers the
// session, and only when their digest changed.
//
// Ported from the agent-knowledge hook: the session state machine and single-retry
// loop guard are unchanged; routing now resolves through the hub's registered projects
// instead of a catalog file, and "did the agent record anything" is a hub commit rather
// than a knowledge-store push.

import { execFileSync } from 'node:child_process';
import { appendFileSync, existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync, readdirSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import path from 'node:path';

const HOME = process.env.HOME || homedir();
const STATE_ROOT = path.resolve(
  process.env.AGOPS_HOOK_STATE_DIR || path.join(tmpdir(), 'agops-hook-state'),
);

function hubRoot() {
  if (process.env.AGOPS_REPO) return path.resolve(process.env.AGOPS_REPO);
  const config = path.join(process.env.XDG_CONFIG_HOME || path.join(HOME, '.config'), 'agops', 'config.json');
  try {
    const data = JSON.parse(readFileSync(config, 'utf8'));
    const name = process.env.AGOPS_PROFILE || data.default || 'default';
    const entry = data.profiles?.[name] || (data.repo ? { repo: data.repo } : null);
    if (entry?.repo) return path.resolve(entry.repo.replace(/^~/, HOME));
  } catch {
    // fall through to the documented default
  }
  return path.join(HOME, '.local', 'share', 'agops', 'repo');
}

const HUB_ROOT = hubRoot();

function statePath(sessionId) {
  return path.join(STATE_ROOT, `${sessionId.replace(/[^A-Za-z0-9_-]/g, '_')}.json`);
}

function loadState(sessionId) {
  try {
    return JSON.parse(readFileSync(statePath(sessionId), 'utf8'));
  } catch {
    return null;
  }
}

function saveState(sessionId, state) {
  mkdirSync(STATE_ROOT, { recursive: true });
  writeFileSync(statePath(sessionId), JSON.stringify(state), 'utf8');
}

function deleteState(sessionId) {
  try {
    rmSync(statePath(sessionId));
  } catch {
    // absent state is fine
  }
}

function gitText(cwd, args) {
  try {
    return execFileSync('git', ['-C', cwd, ...args], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim();
  } catch {
    return '';
  }
}

// Normalized the same way agops derives a project id, so the two agree on identity.
export function normalizeRemote(url) {
  if (!url) return '';
  let value = url.trim().replace(/\.git$/, '');
  value = value.replace(/^git@([^:]+):/, 'https://$1/');
  value = value.replace(/^ssh:\/\//, 'https://');
  value = value.replace(/^https?:\/\/[^@/]+@/, 'https://');
  value = value.replace(/^https?:\/\//, '');
  return value.replace(/^\/+|\/+$/g, '').toLowerCase();
}

function registeredProjects() {
  const dir = path.join(HUB_ROOT, 'memory', 'projects');
  const byRemote = new Map();
  let names = [];
  try {
    names = readdirSync(dir).filter((name) => name.endsWith('.yaml'));
  } catch {
    return byRemote;
  }
  for (const name of names) {
    let text = '';
    try {
      text = readFileSync(path.join(dir, name), 'utf8');
    } catch {
      continue;
    }
    const remote = /^remote:\s*(.+)$/m.exec(text)?.[1]?.trim().replace(/^['"]|['"]$/g, '');
    const id = /^id:\s*(.+)$/m.exec(text)?.[1]?.trim().replace(/^['"]|['"]$/g, '');
    const workspace = /^workspace:\s*(.+)$/m.exec(text)?.[1]?.trim().replace(/^['"]|['"]$/g, '');
    if (remote && id) byRemote.set(normalizeRemote(remote), { id, workspace });
  }
  return byRemote;
}

function projectForPath(absolutePath, projects) {
  const start = existsSync(absolutePath) ? absolutePath : path.dirname(absolutePath);
  const top = gitText(start, ['rev-parse', '--show-toplevel']);
  if (!top) return null;
  const remote = normalizeRemote(gitText(top, ['config', '--get', 'remote.origin.url']));
  if (!remote) return null;
  return projects.get(remote) || null;
}

function repositoryFingerprint(cwd) {
  const top = gitText(cwd, ['rev-parse', '--show-toplevel']);
  if (!top) return null;
  const head = gitText(top, ['rev-parse', 'HEAD']);
  const status = gitText(top, ['status', '--porcelain']);
  return { top, digest: `${head}:${status}` };
}

function hubHead() {
  return gitText(HUB_ROOT, ['rev-parse', 'HEAD']);
}

// A hub commit since the mark means the agent recorded knowledge, a checkpoint, or a
// task transition. Any of those count as having written durable state.
function hubRecordedSince(mark) {
  const head = hubHead();
  if (!head) return false;
  if (!mark) return Boolean(head);
  return head !== mark;
}

// Replay task events to find live claims owned by this session, independent of hub commits.
function sessionClaims(session) {
  const root = path.join(HUB_ROOT, 'memory', 'events');
  const files = [];
  const now = Date.now();
  for (const date of new Set([new Date(now), new Date(now - 3600000)].map(
    (value) => value.toISOString().slice(0, 10).replaceAll('-', path.sep),
   ))) {
    const dir = path.join(root, date);
    try {
      for (const name of readdirSync(dir)) if (name.endsWith('.json')) files.push(path.join(dir, name));
    } catch { /* No events for this day. */ }
  }
  const claims = new Map();
  for (const file of files.sort()) {
    let event;
    try { event = JSON.parse(readFileSync(file, 'utf8')); } catch { continue; }
    const plan = event.plan_id;
    const task = event.task_id;
    if (!plan) continue;
    if (event.type === 'plan_cancelled' || event.type === 'plan_completed') {
      for (const [key, claim] of claims) if (claim.plan === plan) claims.delete(key);
      continue;
    }
    if (!task) continue;
    const key = `${plan}/${task}`;
    if (['task_claimed', 'task_heartbeat', 'task_checkpoint'].includes(event.type)) {
      claims.set(key, { plan, session: event.session, lease: event.payload?.lease_until });
    } else if (['task_released', 'task_blocked', 'task_completed'].includes(event.type)) {
      claims.delete(key);
    }
  }
  return [...claims].filter(([, claim]) => session.includes(claim.session) && Date.parse(claim.lease) > Date.now())
    .map(([key]) => key).sort();
}

function absoluteToolPaths(input, cwd) {
  const candidates = [input?.file_path, input?.path, input?.notebook_path]
    .filter((value) => typeof value === 'string')
    .map((value) => (path.isAbsolute(value) ? path.resolve(value) : path.resolve(cwd, value)));
  const command = typeof input?.command === 'string' ? input.command : '';
  for (const match of command.matchAll(/^\*\*\* (?:Add|Update|Delete) File: (.+)$/gm)) {
    const value = match[1].trim();
    candidates.push(path.isAbsolute(value) ? path.resolve(value) : path.resolve(cwd, value));
  }
  return [...new Set(candidates)];
}

function addProject(state, absolutePath, projects) {
  const matched = projectForPath(absolutePath, projects);
  if (!matched) return false;
  state.project = matched.id;
  if (matched.workspace) state.workspace = matched.workspace;
  return true;
}

// Active preference-kind knowledge entries whose scope covers this session, newest revision
// each. Read straight off disk on every call, so `agops knowledge add` lands on the next
// prompt without restarting the client.
function activePreferences(state) {
  const root = path.join(HUB_ROOT, 'memory', 'knowledge');
  const wanted = new Set(['global']);
  if (state.workspace) wanted.add(path.join('workspace', state.workspace));
  if (state.project) wanted.add(path.join('project', state.project));

  const out = [];
  const walk = (dir) => {
    let entries = [];
    try {
      entries = readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    const revisions = entries
      .filter((e) => e.isFile() && e.name.endsWith('.md'))
      .map((e) => e.name)
      .sort();
    if (revisions.length) {
      const scope = path.relative(root, path.dirname(dir));
      if (wanted.has(scope)) {
        let text = '';
        try {
          text = readFileSync(path.join(dir, revisions[revisions.length - 1]), 'utf8');
        } catch {
          text = '';
        }
        const meta = text.startsWith('---') ? text.slice(3).split('---')[0] : '';
        const field = (name) =>
          new RegExp(`^${name}:\\s*(.+)$`, 'm').exec(meta)?.[1]?.trim().replace(/^['"]|['"]$/g, '');
        if (field('kind') === 'preference' && (field('status') || 'active') === 'active') {
          const body = text.startsWith('---') ? text.split('---').slice(2).join('---').trim() : text.trim();
          if (body) out.push({ key: field('key') || path.basename(dir), scope, body });
        }
      }
    }
    for (const e of entries) if (e.isDirectory()) walk(path.join(dir, e.name));
  };
  walk(root);
  return out.sort((a, b) => a.key.localeCompare(b.key));
}

function collapse(text) {
  return text.split(/\s+/).join(' ').trim();
}

// The CLAUDE.md files Claude Code loads for this cwd: the user file, then every
// CLAUDE.md, .claude/CLAUDE.md and CLAUDE.local.md from the cwd up to the root.
function instructionText(cwd) {
  const files = [path.join(HOME, '.claude', 'CLAUDE.md')];
  for (let dir = cwd; ; dir = path.dirname(dir)) {
    files.push(
      path.join(dir, 'CLAUDE.md'),
      path.join(dir, '.claude', 'CLAUDE.md'),
      path.join(dir, 'CLAUDE.local.md'),
    );
    if (path.dirname(dir) === dir) break;
  }
  const texts = [];
  for (const file of files) {
    try {
      texts.push(readFileSync(file, 'utf8'));
    } catch {
      // absent or unreadable files load nothing
    }
  }
  return collapse(texts.join('\n'));
}

function preferenceDigest(preferences) {
  return preferences.map((p) => `${p.scope}/${p.key}:${p.body.length}:${p.body}`).join(' ');
}

function checkpoint(state, cwd) {
  state.dirty = false;
  state.attempts = 0;
  state.repository = repositoryFingerprint(cwd);
  state.hubHead = hubHead();
}

function freshState(cwd) {
  return {
    version: 1,
    cwd,
    dirty: false,
    attempts: 0,
    project: null,
    workspace: null,
    repository: repositoryFingerprint(cwd),
    hubHead: hubHead(),
  };
}

// Link records: one local file per agent session that `agops sessions` joins with the live
// tmux panes. The format follows src/agops/sessions.py; keep the two in step. Capture never
// stores prompt text, and any failure is silent so it cannot disturb the session.

const LINK_SOURCES = ['manual', 'claim', 'page'];
const LINK_LIST_LIMIT = 20;
const LINK_SESSION_OPTION = '@agops_link_session';
const LINK_LABEL_OPTION = '@agops_link';
const TASK_TOOL = /(?:^|__)hub_(?:claim|checkpoint|complete|heartbeat)_task$/;
const PAGE_TOOL = /(?:^|__)hub_add_page$/;
const TASK_COMMAND = /\bagops\b[^\n|;&]*?\btask\s+(?:claim|checkpoint|complete|heartbeat)\s+([\w.-]+)\s+([\w.-]+)/g;
const PAGE_COMMAND = /\bagops\b[^\n|;&]*?\bpage\s+add\s+("[^"]+"|'[^']+'|\S+)([^\n|;&]*)/g;
const ARTIFACT_TOOL = /^(?:Artifact|mcp__[\w-]*artifacts?__(?:publish_version|publish_files|edit_version))$/;
const ARTIFACT_URL = /https:\/\/claude\.ai\/(?:code\/)?artifacts?\/[\w-]+/;
// A path that still holds shell syntax, such as `$f` in a loop, is not a file name.
const SHELL_SYNTAX = /[$`]/;
const CLIP_LINE = /^[ \t]*`?clip[ \t]+(\/[^`\n]+?)`?[ \t]*$/gm;
const PAGE_TITLE = /<title[^>]*>([\s\S]*?)<\/title>/i;
const FAILED_RESPONSE = /\\?"ok\\?"\s*:\s*false|\\?"isError\\?"\s*:\s*true|(?:^|\\n|")agops: /;

function linkRoot() {
  const configured = process.env.AGOPS_STATE_DIR;
  const base = configured
    ? path.resolve(configured.replace(/^~(?=$|\/)/, HOME))
    : path.join(HOME, '.local', 'state', 'agops');
  return path.join(base, 'links');
}

function artifactIndexFile() {
  return path.join(path.dirname(linkRoot()), 'artifacts.jsonl');
}

export function appendArtifactIndex(entry) {
  try {
    const file = artifactIndexFile();
    mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
    appendFileSync(file, `${JSON.stringify(entry)}\n`, { encoding: 'utf8', mode: 0o600 });
  } catch {
    // Capture must never interrupt the session.
  }
}

const safeName = (value) => String(value).replace(/[^A-Za-z0-9_-]/g, '_') || 'session';

function linkFile(agent, session) {
  return path.join(linkRoot(), `${safeName(agent)}-${safeName(session)}.json`);
}

function nowIso() {
  return new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
}

function readLink(agent, session) {
  try {
    const data = JSON.parse(readFileSync(linkFile(agent, session), 'utf8'));
    return data?.agent === agent && data?.session === session ? data : null;
  } catch {
    return null;
  }
}

function writeLink(record) {
  const file = linkFile(record.agent, record.session);
  mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  const temp = path.join(path.dirname(file), `.${path.basename(file, '.json')}.${process.pid}.tmp`);
  writeFileSync(temp, `${JSON.stringify(record, null, 2)}\n`, { encoding: 'utf8', mode: 0o600 });
  renameSync(temp, file);
}

export function newLink(agent, session) {
  const now = nowIso();
  return {
    version: 1,
    agent,
    session,
    cwd: null,
    project: null,
    tmux: null,
    plan: null,
    task: null,
    source: null,
    sources: {},
    pages: [],
    artifacts: [],
    files: [],
    jira: [],
    started_at: now,
    updated_at: now,
    ended_at: null,
  };
}

export function resolveLink(record) {
  record.plan = record.task = record.source = null;
  for (const source of LINK_SOURCES) {
    const entry = record.sources?.[source];
    if (entry?.plan) {
      record.plan = entry.plan;
      record.task = entry.task || null;
      record.source = source;
      break;
    }
  }
  return record;
}

function setLinkSource(record, source, plan, task) {
  record.sources = { ...(record.sources || {}), [source]: { plan, task: task || null, at: nowIso() } };
  return resolveLink(record);
}

function pushNewest(list, entry, identity) {
  const kept = (list || []).filter((item) => item?.[identity] !== entry[identity]);
  return [entry, ...kept].slice(0, LINK_LIST_LIMIT);
}

function addJiraKeys(record, keys, source) {
  const at = nowIso();
  for (const key of [...keys].reverse()) record.jira = pushNewest(record.jira, { key, source, at }, 'key');
}

export function linkLabel(record) {
  if (!record?.plan) return '';
  let text = record.task ? `${record.plan}/${record.task}` : record.plan;
  const key = record.jira?.find((item) => item?.key)?.key;
  if (key) text += ` · ${key}`;
  return text;
}

// Claude Code and Codex both keep transcripts under their own home folder.
export function agentOf(input) {
  const transcript = String(input?.transcript_path || '');
  if (/[\\/]\.codex[\\/]/.test(transcript)) return 'codex';
  if (/[\\/]\.claude[\\/]/.test(transcript)) return 'claude';
  if (process.env.CLAUDE_PROJECT_DIR) return 'claude';
  return input?.tool_name === 'apply_patch' ? 'codex' : 'claude';
}

function hubPlanIds() {
  try {
    return readdirSync(path.join(HUB_ROOT, 'memory', 'plans'), { withFileTypes: true })
      .filter((entry) => entry.isDirectory())
      .map((entry) => entry.name);
  } catch {
    return [];
  }
}

// Jira projects come from the agops profile (`jira.projects`). Without them no key matches,
// so task ids such as TASK-14 never pass for Jira keys.
function configuredJiraProjects() {
  const config = path.join(process.env.XDG_CONFIG_HOME || path.join(HOME, '.config'), 'agops', 'config.json');
  try {
    const data = JSON.parse(readFileSync(config, 'utf8'));
    const name = process.env.AGOPS_PROFILE || data.default || 'default';
    const projects = data.profiles?.[name]?.jira?.projects || data.jira?.projects || [];
    return projects.filter((project) => typeof project === 'string' && /^[A-Z][A-Z0-9]{1,19}$/.test(project));
  } catch {
    return [];
  }
}

export function jiraKeys(text, projects) {
  if (!text || !projects?.length) return [];
  const pattern = new RegExp(`\\b(?:${projects.join('|')})-\\d+\\b`, 'g');
  return [...new Set(String(text).match(pattern) || [])];
}

// Keys from the `acli jira` parts of a shell command only. Other parts of the same
// command line, such as `echo OPS-1` after `&&`, do not add keys.
export function acliJiraKeys(command, projects) {
  const parts = String(command || '').split(/&&|\|\||[;|\n]/);
  return [...new Set(parts.filter((part) => /\bacli\s+jira\b/.test(part)).flatMap((part) => jiraKeys(part, projects)))];
}

// The plan a page belongs to: an agops-plan meta tag that names a known plan, else the
// longest known plan id that the file name starts with.
export function pagePlan(file, text, planIds) {
  const known = new Set(planIds);
  for (const match of String(text || '').matchAll(/<meta\s+name=["']agops-plan["']\s+content=["']([^"']+)["']/gi)) {
    if (known.has(match[1])) return match[1];
  }
  const stem = path.basename(file).replace(/\.html?$/i, '');
  const named = planIds.filter((id) => stem === id || stem.startsWith(`${id}-`));
  return named.sort((a, b) => b.length - a.length)[0] || null;
}

function readPage(file, readText) {
  let text = null;
  try {
    text = readText(file).slice(0, 65536);
  } catch {
    text = null;
  }
  const title = PAGE_TITLE.exec(text || '')?.[1]?.replace(/\s+/g, ' ').trim() || path.basename(file);
  return { entry: { path: file, title, at: nowIso() }, text };
}

// Drops heredoc bodies and keeps the rest of the line that opens each heredoc.
export function withoutHeredocs(command) {
  return command.replace(/<<-?[ \t]*(['"]?)(\w+)\1([^\n]*)\n[\s\S]*?(?:\n[ \t]*\2[ \t]*(?=\n|$)|$)/g, ' $3');
}

function unquote(value) {
  return value.replace(/^(["'])(.*)\1$/, '$2');
}

// A path argument as the shell sees it: an unquoted `~` and an unquoted or double-quoted
// `$HOME` become the home folder. A relative path resolves against the session cwd.
function shellPath(value, cwd) {
  const plain = value
    .replace(/^~(?=$|\/)/, HOME)
    .replace(/^("?)\$(?:HOME|\{HOME\})(?=$|\/|")/, (_, quote) => quote + HOME);
  return path.resolve(cwd, unquote(plain));
}

function responseText(response) {
  if (typeof response === 'string') return response;
  try {
    return JSON.stringify(response ?? '');
  } catch {
    return '';
  }
}

function responseSession(value) {
  if (typeof value === 'string') {
    try { return responseSession(JSON.parse(value)); } catch { return null; }
  }
  if (!value || typeof value !== 'object') return null;
  if (typeof value.session === 'string') return value.session;
  for (const child of Object.values(value)) {
    const found = responseSession(child);
    if (found) return found;
  }
  return null;
}

function tmuxRun(args) {
  try {
    return execFileSync('tmux', args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], timeout: 2000 }).trim();
  } catch {
    return '';
  }
}

// Print and SDK mode (`claude -p`) set an entrypoint other than `cli`; interactive Claude Code sets `cli`.
export function isHeadless(env) {
  const entrypoint = env?.CLAUDE_CODE_ENTRYPOINT;
  return typeof entrypoint === 'string' && entrypoint !== '' && entrypoint !== 'cli';
}

// The tmux pane id when this session owns its pane, else null. A headless Claude child or a
// `codex exec` worker inherits TMUX_PANE from the agent that started it and must not claim it.
function ownedPane(agent, env, tmux) {
  if (!env.TMUX || !env.TMUX_PANE) return null;
  if (agent === 'claude') return isHeadless(env) ? null : env.TMUX_PANE;
  if (agent === 'codex') {
    return tmux(['display-message', '-p', '-t', env.TMUX_PANE, '#{pane_current_command}']) === 'codex' ? env.TMUX_PANE : null;
  }
  return null;
}

// Update the link record from one hook event. Returns the record when it changed.
export function captureLink(input, event, cwd, dependencies = {}) {
  const sessionId = input?.session_id;
  if (!sessionId || !event) return null;
  const agent = dependencies.agent || agentOf(input);
  const read = dependencies.readLink || readLink;
  const write = dependencies.writeLink || writeLink;
  const appendIndex = dependencies.appendIndex || appendArtifactIndex;
  const tmux = dependencies.tmux || tmuxRun;
  const readText = dependencies.readText || ((file) => readFileSync(file, 'utf8'));
  const planIds = dependencies.planIds || hubPlanIds;
  const jiraProjects = dependencies.jiraProjects || configuredJiraProjects;
  const env = dependencies.env || process.env;
  // A session that owns its pane (interactive Claude, or Codex running as the pane command) gets
  // the pane marker and stores record.tmux. Only Claude panes get labels from the hook;
  // `agops sessions labels` covers Codex. A headless child leaves the pane alone.
  const pane = ownedPane(agent, env, tmux);

  const existing = read(agent, sessionId);
  let record = existing ? structuredClone(existing) : null;
  const before = linkLabel(record);
  let changed = false;
  const ensure = () => {
    record ||= newLink(agent, sessionId);
    changed = true;
    return record;
  };
  const addPage = (file, plan, task) => {
    const { entry, text } = readPage(file, readText);
    ensure().pages = pushNewest(record.pages, entry, 'path');
    const target = plan === undefined ? pagePlan(file, text, planIds()) : plan;
    if (!target) return;
    const kept = record.sources?.page?.plan === target ? record.sources.page.task : null;
    setLinkSource(record, 'page', target, task || kept);
  };

  if (event === 'SessionStart') {
    ensure();
    record.cwd = cwd;
    record.ended_at = null;
    if (dependencies.project !== undefined) record.project = dependencies.project;
    if (pane) record.tmux = { socket: String(env.TMUX).split(',')[0], pane };
    // After /clear the same pane starts a new session: keep its plan, task and Jira keys.
    if (input.source === 'clear' && pane && !existing) {
      const [previousAgent, previousSession] = tmux(['show-options', '-pqv', '-t', pane, LINK_SESSION_OPTION]).split(':');
      const carried = previousAgent === agent && previousSession && previousSession !== sessionId
        ? read(agent, previousSession)
        : null;
      if (carried) {
        record.sources = { ...(carried.sources || {}) };
        record.jira = [...(carried.jira || [])];
        resolveLink(record);
      }
    }
  } else if (event === 'SessionEnd') {
    if (!record) return null;
    ensure().ended_at = nowIso();
  } else if (event === 'UserPromptSubmit') {
    const keys = jiraKeys(input.prompt, jiraProjects());
    if (keys.length) addJiraKeys(ensure(), keys, 'prompt');
    // An old session, started before the hook existed, shows up after its next prompt.
    if (pane && record?.tmux?.pane !== pane) ensure();
  } else if (event === 'PostToolUse') {
    const tool = String(input.tool_name || '');
    const toolInput = input.tool_input || {};
    const ok = !FAILED_RESPONSE.test(responseText(input.tool_response));
    if (TASK_TOOL.test(tool)) {
      if (ok && toolInput.plan_id && toolInput.task_id) {
        setLinkSource(ensure(), 'claim', String(toolInput.plan_id), String(toolInput.task_id));
      }
    } else if (PAGE_TOOL.test(tool)) {
      if (ok && toolInput.plan_id && typeof toolInput.file_path === 'string') {
        addPage(path.resolve(cwd, toolInput.file_path), String(toolInput.plan_id), toolInput.task_id ? String(toolInput.task_id) : null);
      }
    } else if (tool === 'Bash' && typeof toolInput.command === 'string') {
      // A heredoc body is data, such as a test file, and a parsed plan must exist in the hub.
      const command = withoutHeredocs(toolInput.command);
      if (ok && /\bagops\b/.test(command)) {
        const known = new Set(planIds());
        for (const match of command.matchAll(TASK_COMMAND)) {
          if (known.has(match[1])) setLinkSource(ensure(), 'claim', match[1], match[2]);
        }
        for (const match of command.matchAll(PAGE_COMMAND)) {
          const plan = unquote(/--plan[ =](\S+)/.exec(match[2])?.[1] || '');
          const task = /--task[ =](\S+)/.exec(match[2])?.[1];
          if (!known.has(plan)) continue;
          const file = shellPath(match[1], cwd);
          // A loop variable or an unexpanded `$W` gives no real path, and the hook cannot
          // expand it; skip it and any path that is not a file.
          if (SHELL_SYNTAX.test(file) || readPage(file, readText).text === null) continue;
          addPage(file, plan, task ? unquote(task) : null);
        }
      }
      const keys = acliJiraKeys(command, jiraProjects());
      if (keys.length) addJiraKeys(ensure(), keys, 'acli');
    } else if (ARTIFACT_TOOL.test(tool)) {
      const url = ARTIFACT_URL.exec(responseText(input.tool_response))?.[0];
      const permitted = tool !== 'Artifact' || ((toolInput.action || 'publish') === 'publish' && !toolInput.asset);
      if (ok && url && permitted) {
        const kind = tool.split('__').at(-1);
        let file = null;
        let html = null;
        if (tool === 'Artifact' && typeof toolInput.file_path === 'string') {
          file = path.resolve(cwd, toolInput.file_path);
        } else if (kind === 'publish_files' && Array.isArray(toolInput.files)) {
          const selected = toolInput.files.find((item) => item?.as === 'index.html')
            || toolInput.files.find((item) => /\.html?$/i.test(item?.as || item?.path || ''));
          if (typeof selected?.path === 'string') file = path.resolve(cwd, selected.path);
        } else if (kind === 'publish_version' && typeof toolInput.content === 'string') {
          html = toolInput.content.slice(0, 65536);
        }
        if (file) html = readPage(file, readText).text;
        const previous = record?.artifacts?.find((entry) => entry.url === url);
        const title = String(PAGE_TITLE.exec(html || '')?.[1]?.replace(/\s+/g, ' ').trim()
          || toolInput.title || previous?.title || url).slice(0, 200);
        const current = ensure();
        resolveLink(current);
        const knownPlans = new Set(planIds());
        const metaPlan = [...(html || '').matchAll(/<meta\s+name=["']agops-plan["']\s+content=["']([^"']+)["']/gi)]
          .map((match) => match[1]).find((plan) => knownPlans.has(plan));
        const metaTask = /<meta\s+name=["']agops-task["']\s+content=["']([^"']+)["']/i.exec(html || '')?.[1];
        const tagged = Boolean(metaPlan);
        const at = nowIso();
        current.artifacts = pushNewest(current.artifacts, { url, title, path: file || previous?.path || null, at }, 'url');
        try {
          appendIndex({ url, title, plan: tagged ? metaPlan : current.plan,
            task: tagged ? (metaTask || null) : current.task,
            source: tagged ? 'meta' : (current.plan ? 'session' : null),
            path: file, agent, session: sessionId, tool: kind, at });
        } catch {
          // Injected appenders must not interrupt capture either.
        }
      }
    } else if (/^(?:Edit|Write|MultiEdit|apply_patch)$/.test(tool)) {
      for (const file of absoluteToolPaths(toolInput, cwd).filter((value) => /\.html?$/i.test(value))) {
        if (readPage(file, readText).text !== null) addPage(file, undefined, null);
      }
    }
  } else if (event === 'Stop') {
    // A file the session hands over ends its reply with `clip <absolute path>`. Record each one
    // that exists, however the session made it (a script, a heredoc or a Write).
    for (const match of String(input.last_assistant_message || '').matchAll(CLIP_LINE)) {
      const file = path.resolve(match[1].trim());
      if (SHELL_SYNTAX.test(file) || readPage(file, readText).text === null) continue;
      ensure().files = pushNewest(record.files, { path: file, title: path.basename(file), at: nowIso() }, 'path');
    }
  }

  // Any event repairs a missing or stale pane marker: an older session, an ended headless run
  // that wrote the marker, or a resumed session in a new pane. No tmux call when the pane matches.
  const repaired = Boolean(pane && record && event !== 'SessionEnd' && record.tmux?.pane !== pane);
  if (repaired) {
    record.tmux = { socket: String(env.TMUX).split(',')[0], pane };
    changed = true;
  }
  if (!changed || !record) return null;
  record.updated_at = nowIso();
  write(record);
  if (pane) {
    const label = linkLabel(record);
    if (event === 'SessionStart' || repaired) tmux(['set-option', '-p', '-t', pane, LINK_SESSION_OPTION, `${agent}:${sessionId}`]);
    if (agent !== 'claude') return record;
    if (event === 'SessionEnd' && input.reason !== 'clear') {
      tmux(['set-option', '-pu', '-t', pane, LINK_LABEL_OPTION]);
    } else if (label !== before || event === 'SessionStart' || repaired) {
      tmux(label ? ['set-option', '-p', '-t', pane, LINK_LABEL_OPTION, label] : ['set-option', '-pu', '-t', pane, LINK_LABEL_OPTION]);
    }
  }
  return record;
}

export function evaluateHook(input, dependencies = {}) {
  const projects = dependencies.projects || registeredProjects();
  const getState = dependencies.loadState || loadState;
  const putState = dependencies.saveState || saveState;
  const removeState = dependencies.deleteState || deleteState;
  const fingerprint = dependencies.repositoryFingerprint || repositoryFingerprint;
  const recorded = dependencies.hubRecordedSince || hubRecordedSince;
  const head = dependencies.hubHead || hubHead;
  const sessionId = input?.session_id;
  const event = input?.hook_event_name;
  const cwd = path.resolve(input?.cwd || process.cwd());
  if (!sessionId || !event) {
    return { systemMessage: 'agops hook received incomplete input and allowed the event.' };
  }

  if (event === 'SessionEnd') {
    removeState(sessionId);
    return {};
  }

  let state = getState(sessionId);
  if (event === 'SessionStart') {
    const compacted = input.source === 'compact';
    if (!state || (!compacted && input.source !== 'resume')) {
      state = { ...freshState(cwd), repository: fingerprint(cwd), hubHead: head() };
      addProject(state, cwd, projects);
    }
    if (compacted) delete state.preferenceDigest;
    putState(sessionId, state);
    if (compacted) {
      return {
        hookSpecificOutput: {
          hookEventName: 'SessionStart',
          additionalContext: 'Context compacted. Read the hub brief with your current model ID. If you have a claimed task, read its latest checkpoint.',
        },
      };
    }
    return {};
  }

  state ||= { ...freshState(cwd), repository: fingerprint(cwd), hubHead: head() };

  // Push hub preferences into context on the next prompt after they change, so
  // `agops knowledge add` takes effect without restarting the client. Re-injecting
  // unchanged text every turn would just burn tokens, so gate on a digest. A preference
  // that `agops setup` already rendered into a loaded CLAUDE.md is in context once; skip it.
  if (event === 'UserPromptSubmit') {
    if (!state.project && !state.workspace) addProject(state, cwd, projects);
    const loaded = (dependencies.instructionText || instructionText)(cwd);
    const preferences = (dependencies.activePreferences || activePreferences)(state).filter(
      (p) => !loaded.includes(collapse(p.body)),
    );
    const digest = preferenceDigest(preferences);
    if (!preferences.length || digest === state.preferenceDigest) {
      putState(sessionId, state);
      return {};
    }
    state.preferenceDigest = digest;
    putState(sessionId, state);
    const body = preferences
      .map((p) => `- (${p.scope}) ${p.body.replace(/\s*\n\s*/g, ' ')}`)
      .join('\n');
    return {
      hookSpecificOutput: {
        hookEventName: 'UserPromptSubmit',
        additionalContext: `Standing preferences recorded in the agops hub. Follow them for the rest of this session unless the user overrides them:\n${body}`,
      },
    };
  }

  if (event === 'PostToolUse') {
    const tool = input.tool_name || '';
    const response = responseText(input.tool_response);
    if (!FAILED_RESPONSE.test(response)) {
      let claimSession = null;
      if (/(?:^|__)hub_claim_task$/.test(tool)) {
        claimSession = responseSession(input.tool_response);
      } else {
        const command = input.tool_input?.command || '';
        if (/\bagops\b[^\n|;&]*\btask\s+claim\b/.test(command)) {
          claimSession = /\bAGOPS_SESSION=(?:[\"']?)([\w.-]+)/.exec(command)?.[1]
            || /--session\s+([\w.-]+)/.exec(command)?.[1];
        }
      }
      if (claimSession) state.claimSessions = [...new Set([...(state.claimSessions || []), claimSession])];
    }
    const paths = absoluteToolPaths(input.tool_input, cwd);
    const editTool = /^(?:Edit|Write|MultiEdit|NotebookEdit|apply_patch)$/.test(tool);
    let watchedEdit = false;
    for (const candidate of paths) {
      // Edits inside the hub itself are the recording, not work that needs recording.
      if (candidate === HUB_ROOT || candidate.startsWith(`${HUB_ROOT}${path.sep}`)) continue;
      watchedEdit = addProject(state, candidate, projects) || watchedEdit;
    }
    if (editTool && paths.length === 0) watchedEdit = addProject(state, cwd, projects) || watchedEdit;
    const current = fingerprint(cwd);
    if (current && state.repository && current.digest !== state.repository.digest) watchedEdit = true;
    if (watchedEdit) state.dirty = true;
    putState(sessionId, state);
    return {};
  }

  if (event !== 'Stop') return {};
  const claims = (dependencies.sessionClaims || sessionClaims)([...(state.claimSessions || []), process.env.AGOPS_SESSION || sessionId]);
  const claimKey = claims.join(',');
  if (!claimKey) delete state.warnedClaims;
  if (claimKey && state.warnedClaims === claimKey && input.stop_hook_active) {
    checkpoint(state, cwd);
    putState(sessionId, state);
    return {};
  }
  if (claimKey && state.warnedClaims !== claimKey) {
    state.warnedClaims = claimKey;
    putState(sessionId, state);
    return {
      decision: 'block',
      reason: `Unresolved claims: ${claims.join(', ')}. Before handoff, complete with evidence, block with a reason, or checkpoint and release.`,
    };
  }
  const current = fingerprint(cwd);
  if (current && state.repository && current.digest !== state.repository.digest) state.dirty = true;
  if (!state.dirty) {
    checkpoint(state, cwd);
    putState(sessionId, state);
    return {};
  }

  const finalMessage = input.last_assistant_message || '';
  const noImpact = /^Hub impact: none — \S.+$/m.test(finalMessage);
  if (noImpact || recorded(state.hubHead)) {
    checkpoint(state, cwd);
    putState(sessionId, state);
    return {};
  }

  if (input.stop_hook_active && state.attempts >= 1) {
    checkpoint(state, cwd);
    putState(sessionId, state);
    return {
      systemMessage: 'agops hub review was not acknowledged after one continuation; allowing stop to avoid a loop.',
    };
  }

  state.attempts += 1;
  putState(sessionId, state);
  const scope = state.workspace
    ? `workspace:${state.workspace}`
    : state.project
      ? `project:${state.project}`
      : 'global';
  const where = state.project ? ` in ${state.project}` : '';
  return {
    decision: 'block',
    reason: [
      `Record durable state in the agops hub before stopping, because this session changed files${where}.`,
      `Read the brief first if you have not: agops brief --cwd "${cwd}".`,
      `If a durable fact changed, add it: agops knowledge add --scope ${scope} --key <key> --title <title> --body-file <file>. Keep entries under 500 characters so they survive excerpting.`,
      'If you advanced a claimed task, checkpoint or complete it with evidence instead.',
      'If nothing durable changed, finish with exactly: Hub impact: none — <reason>',
    ].join(' '),
  };
}

async function readInput() {
  let text = '';
  for await (const chunk of process.stdin) text += chunk;
  return text ? JSON.parse(text) : {};
}

// Runs apart from evaluateHook, so a capture defect never changes the guard's result.
function captureFromHook(input, projects) {
  const event = input?.hook_event_name;
  if (!input?.session_id || !event) return;
  const cwd = path.resolve(input.cwd || process.cwd());
  const dependencies = {};
  if (event === 'SessionStart') dependencies.project = projectForPath(cwd, projects || registeredProjects())?.id ?? null;
  captureLink(input, event, cwd, dependencies);
}

async function main() {
  let result = {};
  let input = null;
  let projects = null;
  try {
    input = await readInput();
    projects = registeredProjects();
    result = evaluateHook(input, { projects });
  } catch (error) {
    // Never block a session on a hook defect.
    result = { systemMessage: `agops hook error, allowing the event: ${error.message}` };
  }
  try {
    captureFromHook(input, projects);
  } catch {
    // Link capture is best effort.
  }
  if (result.decision === 'block') {
    process.stdout.write(JSON.stringify({ decision: 'block', reason: result.reason }));
  } else if (result.hookSpecificOutput) {
    process.stdout.write(JSON.stringify({ hookSpecificOutput: result.hookSpecificOutput }));
  } else if (result.systemMessage) {
    process.stdout.write(JSON.stringify({ systemMessage: result.systemMessage }));
  }
  process.exit(0);
}

if (import.meta.url === `file://${process.argv[1]}`) await main();
