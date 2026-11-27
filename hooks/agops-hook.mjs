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
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync, readdirSync } from 'node:fs';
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

async function main() {
  let result = {};
  try {
    result = evaluateHook(await readInput());
  } catch (error) {
    // Never block a session on a hook defect.
    result = { systemMessage: `agops hook error, allowing the event: ${error.message}` };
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
