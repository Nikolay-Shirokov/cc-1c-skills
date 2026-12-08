// web-test cli/session-store v1.0 — session file layout, state dir, claim/probe/release
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// Pure plumbing: no die()/process.exit(), no dependency on the recording subsystem. Every
// function that touches the environment takes it as an argument, so the offline check can
// drive the whole matrix on temporary trees and fake HTTP servers.
import { existsSync, mkdirSync, readFileSync, readdirSync, renameSync, statSync, unlinkSync, writeFileSync } from 'fs';
import { homedir as osHomedir, uptime as osUptime } from 'os';
import { basename, dirname, isAbsolute, join, resolve } from 'path';
import { fileURLToPath } from 'url';
import { projectRoot as defaultProjectRoot } from '../engine/core/state.mjs';
import { projectConfigPath, readProjectConfigInfo } from '../engine/core/project-config.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));

export const DEFAULT_SESSION = 'default';
export const DEFAULT_PROJECT_ROOT = defaultProjectRoot;
export const DEFAULT_SKILL_ROOT = resolve(__dirname, '..', '..');
export const LEGACY_SESSION_FILE = process.env.WEB_TEST_LEGACY_SESSION
  ? resolve(process.env.WEB_TEST_LEGACY_SESSION)
  : resolve(DEFAULT_SKILL_ROOT, '.browser-session.json');

const NAME_RE = /^[A-Za-z0-9._-]{1,64}$/;
const WIN_DEVICE_RE = /^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?$/i;
const FRESH_MS = 2000;
// A live `starting` handle older than this (monotonic age) is a killed start whose PID was reused.
const STARTING_GRACE_S = 300;
const stripBom = (s) => (s.charCodeAt(0) === 0xFEFF ? s.slice(1) : s);

// `os.uptime()` is monotonic: if the current uptime is below the uptime recorded when the session
// started, the machine has rebooted. Unlike wall-clock arithmetic this survives NTP/snapshot jumps.
function rebootedSince(data, now) {
  if (Number.isFinite(data?.bootUptime)) return osUptime() < data.bootUptime - 5;
  // Legacy records have no bootUptime; best-effort wall-clock fallback for them only.
  const started = Date.parse(data?.startedAt);
  return Number.isFinite(started) && started < now - osUptime() * 1000 - 5000;
}

/** Thrown by takeSessionSlot when the name is held or being started. */
export class SessionBusy extends Error {
  constructor(kind, probe = null) {
    super(`session busy: ${kind}`);
    this.name = 'SessionBusy';
    this.kind = kind;
    this.probe = probe;
  }
}

export function normalizeSessionName(raw, source = '--session') {
  const name = String(raw).trim();
  if (!name) throw new Error(`${source}: session name is empty`);
  if (name === '.' || name === '..') throw new Error(`${source}: invalid session name "${name}"`);
  if (!NAME_RE.test(name)) {
    throw new Error(`${source}: invalid session name "${name}" (letters, digits, ".", "_", "-"; max 64)`);
  }
  if (WIN_DEVICE_RE.test(name)) throw new Error(`${source}: "${name}" is a reserved Windows device name`);
  return name;
}

/** --session=NAME > WEB_TEST_SESSION > default. A bad value is an error, never a silent fallback. */
export function resolveSessionName({ flag, env = process.env } = {}) {
  if (flag !== undefined) return normalizeSessionName(flag, '--session');
  const e = env.WEB_TEST_SESSION;
  if (e !== undefined && String(e).trim() !== '') return normalizeSessionName(e, 'WEB_TEST_SESSION');
  return DEFAULT_SESSION;
}

function expandEnv(raw, platform, env, source) {
  if (platform === 'win32') {
    return raw.replace(/%([^%]+)%/g, (whole, name) => {
      const v = env[name];
      if (v === undefined) throw new Error(`${source}: environment variable %${name}% is not set`);
      return v;
    });
  }
  return raw.replace(/\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))/g, (whole, braced, bare) => {
    const name = braced || bare;
    const v = env[name];
    if (v === undefined) throw new Error(`${source}: environment variable $${name} is not set`);
    return v;
  });
}

/** Lenient path input lives here only; SKILL.md shows the single canonical form. */
function normalizePathValue(raw, { base = null, platform, homedir, env, source }) {
  let p = String(raw).trim();
  if (!p) throw new Error(`${source}: path is empty`);
  if (p === '~' || p.startsWith('~/') || p.startsWith('~\\')) {
    p = p === '~' ? homedir : join(homedir, p.slice(2));
  } else if (p.startsWith('~')) {
    throw new Error(`${source}: "~user" is not supported; use an absolute path`);
  }
  p = expandEnv(p, platform, env, source);
  return base ? resolve(base, p) : p;
}

/**
 * Where session files live. Precedence: WEB_TEST_STATE_DIR (absolute) > .v8-project.json
 * "webTest.stateDir" (relative to the config dir) > <project>/.web-test-state > <skill>/.web-test-state.
 */
export function resolveStateDir({
  env = process.env,
  projectRoot = DEFAULT_PROJECT_ROOT,
  skillRoot = DEFAULT_SKILL_ROOT,
  platform = process.platform,
  homedir = osHomedir(),
  lenientConfig = false,
} = {}) {
  let stateDir;
  let stateDirSource;
  let configError = null;
  const configFailure = (err) => {
    configError = err instanceof Error ? err : new Error(err);
    if (!lenientConfig) throw configError;
  };

  const envRaw = env.WEB_TEST_STATE_DIR;
  if (envRaw !== undefined && String(envRaw).trim() !== '') {
    const p = normalizePathValue(envRaw, { platform, homedir, env, source: 'WEB_TEST_STATE_DIR' });
    if (!isAbsolute(p)) throw new Error('WEB_TEST_STATE_DIR must be an absolute path');
    stateDir = resolve(p);
    stateDirSource = 'env';
  } else {
    const info = readProjectConfigInfo(projectRoot);
    if (info.error) {
      // Recovery commands (status/sessions) must survive a config typo; start/exec/shot/stop
      // keep failing loudly so a typo cannot silently move the handle.
      configFailure(`${projectConfigPath(projectRoot)}: ${info.error.message}`);
    }
    const webTest = info.value?.webTest;
    if (webTest !== undefined) {
      if (webTest === null || typeof webTest !== 'object' || Array.isArray(webTest)) {
        configFailure(`${projectConfigPath(projectRoot)}: "webTest" must be an object`);
      } else if (webTest.stateDir !== undefined) {
        if (typeof webTest.stateDir !== 'string') {
          configFailure(`${projectConfigPath(projectRoot)}: "webTest.stateDir" must be a string`);
        } else {
          try {
            stateDir = normalizePathValue(webTest.stateDir, {
              base: projectRoot,
              platform,
              homedir,
              env,
              source: `${projectConfigPath(projectRoot)} "webTest.stateDir"`,
            });
            stateDirSource = 'config';
          } catch (e) {
            configFailure(e);
          }
        }
      }
    }
    if (stateDir === undefined) {
      if (info.exists) {
        stateDir = join(projectRoot, '.web-test-state');
        stateDirSource = 'project-default';
      } else {
        stateDir = join(skillRoot, '.web-test-state');
        stateDirSource = 'skill-default';
      }
    }
  }

  try {
    if (!statSync(stateDir).isDirectory()) {
      throw new Error(`state dir is a file, not a directory: ${stateDir}`);
    }
  } catch (e) {
    if (e.code !== 'ENOENT') throw e;
  }
  return { stateDir, stateDirSource, configError };
}

export function resolveSessionContext({
  flag,
  env = process.env,
  projectRoot = DEFAULT_PROJECT_ROOT,
  skillRoot = DEFAULT_SKILL_ROOT,
  platform = process.platform,
  homedir = osHomedir(),
  lenientConfig = false,
} = {}) {
  const name = resolveSessionName({ flag, env });
  const { stateDir, stateDirSource, configError } = resolveStateDir({
    env, projectRoot, skillRoot, platform, homedir, lenientConfig,
  });
  const sessionsDir = join(stateDir, 'sessions');
  return {
    name,
    stateDir,
    stateDirSource,
    configError,
    sessionsDir,
    file: join(sessionsDir, `${name}.json`),
    legacyFile: env.WEB_TEST_LEGACY_SESSION
      ? resolve(env.WEB_TEST_LEGACY_SESSION)
      : resolve(skillRoot, '.browser-session.json'),
    errorShotDir: join(stateDir, 'error-shots'),
  };
}

// Only our own files may live here; a project directory pointed at via webTest.stateDir is refused
// rather than being made invisible to git by a `*` .gitignore.
function ensurePrivateDir(dir, allowed) {
  if (existsSync(dir)) {
    const foreign = readdirSync(dir).filter(n => !allowed.some(re => re.test(n)));
    if (foreign.length) {
      throw new Error(`state dir is not dedicated: ${dir} contains ${foreign.slice(0, 3).join(', ')}; `
        + 'choose a dedicated webTest.stateDir');
    }
  }
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  try {
    writeFileSync(join(dir, '.gitignore'), '*\n', { flag: 'wx' });
  } catch (e) {
    if (e.code !== 'EEXIST') throw e;
  }
}

/** Create sessions/ and error-shots/ with self-ignoring .gitignore; never touch the state-dir root. */
export function ensureStateDir(stateDir) {
  ensurePrivateDir(join(stateDir, 'sessions'), [/\.json$/, /^\.gitignore$/, /\.tmp$/]);
  ensurePrivateDir(join(stateDir, 'error-shots'), [/\.png$/, /^\.gitignore$/]);
}

export function listSessionFiles(sessionsDir) {
  let names;
  try { names = readdirSync(sessionsDir); } catch { return []; }
  const files = [];
  for (const n of names) {
    if (!n.endsWith('.json')) continue; // .tmp and stray files are not sessions
    const file = join(sessionsDir, n);
    try { normalizeSessionName(basename(n, '.json')); } catch { continue; }
    files.push(file);
  }
  return files;
}

export function readSessionFile(file) {
  let st;
  try {
    st = statSync(file);
  } catch (error) {
    // ENOENT means the handle is gone; other stat errors (EBUSY/EPERM) are transient and must
    // not look like a missing handle to callers that distinguish ownership.
    return error.code === 'ENOENT' ? { exists: false, file } : { exists: false, file, error };
  }
  let raw;
  try {
    raw = readFileSync(file, 'utf8');
  } catch (error) {
    return { exists: true, file, raw: null, data: null, error, mtimeMs: st.mtimeMs };
  }
  try {
    const data = JSON.parse(stripBom(raw));
    return { exists: true, file, raw, data, error: null, mtimeMs: st.mtimeMs };
  } catch (error) {
    return { exists: true, file, raw, data: null, error, mtimeMs: st.mtimeMs };
  }
}

const OWNERSHIP_READ_RETRIES = 10;
const OWNERSHIP_READ_DELAY_MS = 50;

/**
 * Who owns the handle: 'mine' when it carries our token, 'foreign' when it is gone, corrupt,
 * or carries another identity, 'unknown' when it exists but stays unreadable (a transient
 * AV/SMB lock). A start blocked in connect uses this before replacing its record.
 */
export function sessionOwnership(file, token) {
  if (typeof token !== 'string' || token === '') return 'foreign';
  for (let attempt = 0; ; attempt++) {
    const current = readSessionFile(file);
    if (current.exists && current.data) {
      return current.data.token === token ? 'mine' : 'foreign';
    }
    if (current.exists && current.error && !(current.error instanceof SyntaxError)) {
      // Read error (EBUSY/EPERM/EACCES): a transient lock, not a verdict — read again.
    } else if (!current.exists && current.error) {
      // Non-ENOENT stat error: the same class of transient failure, retry it too.
    } else if (current.exists) {
      return 'foreign'; // partially written or corrupt record
    } else {
      return 'foreign'; // gone
    }
    if (attempt >= OWNERSHIP_READ_RETRIES - 1) return 'unknown';
    sleepSync(OWNERSHIP_READ_DELAY_MS);
  }
}

/**
 * Replace the handle with the ready record only while it still carries our token.
 * Returns 'mine' when written, otherwise the ownership verdict ('foreign' | 'unknown').
 */
export function writeSessionIfOwned(file, token, record) {
  const ownership = sessionOwnership(file, token);
  if (ownership !== 'mine') return ownership;
  writeSessionAtomic(file, record);
  return 'mine';
}

/** Atomic no-clobber claim. True when this process created the file. */
export function claimSession(file, record) {
  try {
    writeFileSync(file, JSON.stringify(record, null, 2) + '\n', { flag: 'wx', mode: 0o600 });
    return true;
  } catch (e) {
    if (e.code === 'EEXIST') return false;
    // `wx` did not create the file; do not unlink a path another process may own.
    throw e;
  }
}

function sleepSync(ms) {
  try { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms); } catch { /* no Atomics */ }
}

/** Replace the record; tmp + rename is atomic, and renameSync replaces an existing file on Windows. */
export function writeSessionAtomic(file, record) {
  const tmp = join(dirname(file), `.${basename(file)}.${process.pid}.${Date.now()}.tmp`);
  writeFileSync(tmp, JSON.stringify(record, null, 2) + '\n', { mode: 0o600 });
  for (let attempt = 0; ; attempt++) {
    try {
      renameSync(tmp, file);
      return;
    } catch (e) {
      if (attempt < 5 && ['EPERM', 'EBUSY', 'EACCES'].includes(e.code)) {
        sleepSync(20);
        continue;
      }
      try { unlinkSync(tmp); } catch { /* best effort */ }
      throw e;
    }
  }
}

/** Remove the file only if its content is still what the caller saw. */
export function removeIfUnchanged(file, expectedRaw) {
  if (expectedRaw === null || expectedRaw === undefined) return false;
  let current;
  try { current = readFileSync(file, 'utf8'); } catch { return false; }
  if (current !== expectedRaw) return false;
  try { unlinkSync(file); return true; } catch { return false; }
}

/**
 * Delete the file this process owns. Identity is checked against the file content (token or raw),
 * so a successor that took the same name is never deleted.
 */
export function releaseSession(ctx, { token, raw } = {}) {
  if (token === undefined && raw === undefined) return false;
  const file = typeof ctx === 'string' ? ctx : ctx.file;
  let current;
  try { current = readFileSync(file, 'utf8'); } catch { return true; } // already gone
  let data;
  try { data = JSON.parse(stripBom(current)); } catch { return false; }
  if (token !== undefined && data?.token !== token) return false;
  if (raw !== undefined && raw !== null && current !== raw) return false;
  try { unlinkSync(file); return true; } catch { return false; }
}

export function pidAlive(pid, killImpl = process.kill) {
  const n = Number(pid);
  if (!Number.isInteger(n) || n <= 0) return false;
  try {
    killImpl(n, 0);
    return true;
  } catch (e) {
    return e.code === 'EPERM'; // alive but inaccessible; ESRCH/EINVAL mean gone
  }
}

function mismatch(kind, file, data, raw, body, alive, legacy) {
  return { kind, file, data, raw, body, pidAlive: alive, legacy };
}

/**
 * Classify a session file by probing /status. Never throws on network errors.
 * Kinds: missing | invalid | initializing | starting-live | running |
 *        browser-disconnected | unresponsive-live | session-mismatch | stale.
 */
export async function probeSessionFile(file, {
  expectedSession,
  fetchImpl = globalThis.fetch,
  killImpl = process.kill,
  timeoutMs = 2000,
  freshMs = FRESH_MS,
  now = Date.now(),
  platform = process.platform,
} = {}) {
  const read = readSessionFile(file);
  if (!read.exists) return mismatch('missing', file, null, null, null, false, false);
  if (read.error || !read.data || typeof read.data !== 'object') {
    // A future mtime (clock jumped backwards) must not stay "fresh" until the clock catches up.
    const age = read.mtimeMs !== undefined ? now - read.mtimeMs : NaN;
    // A just-written file may have a sub-millisecond future mtime; a real clock jump is far future.
    const fresh = age > -freshMs && age < freshMs;
    return mismatch(fresh ? 'initializing' : 'invalid', file, null, read.raw, null, false, false);
  }
  const data = read.data;
  const legacy = data.state === undefined && data.token === undefined && data.session === undefined;
  const alive = pidAlive(data.pid, killImpl);
  // Windows (and default macOS) filesystems are case-insensitive: `a.json` and `A.json` are the
  // same file. On those, a case typo must never look like a safe takeover.
  const caseInsensitiveFs = platform === 'win32' || platform === 'darwin';

  // A recorded PID may have been reused after a reboot; monotonic uptime proves the boot changed.
  if (rebootedSince(data, now)) {
    return mismatch('stale', file, data, read.raw, null, false, legacy);
  }

  if (!legacy && data.state === 'starting') {
    if (!alive) return mismatch('stale', file, data, read.raw, null, false, false);
    // A hard-killed start whose PID was reused must not stay "starting" forever.
    const age = Number.isFinite(data.bootUptime) ? osUptime() - data.bootUptime : NaN;
    if (Number.isFinite(age) && age > STARTING_GRACE_S) {
      return mismatch('stale', file, data, read.raw, null, alive, false);
    }
    return mismatch('starting-live', file, data, read.raw, null, alive, false);
  }
  if (!legacy && data.state !== undefined && data.state !== 'ready') {
    return mismatch('invalid', file, data, read.raw, null, alive, false);
  }
  if (!legacy && data.session !== expectedSession) {
    // A renamed/copied handle whose process is gone is stale, not a live stranger.
    if (!alive) return mismatch('stale', file, data, read.raw, null, false, false);
    const out = mismatch('session-mismatch', file, data, read.raw, null, alive, false);
    // On Windows `a.json` and `A.json` are the same file: a case typo must not look like
    // "another live server" and must never trigger a takeover that orphans the real session.
    if (caseInsensitiveFs && typeof data.session === 'string' && typeof expectedSession === 'string'
      && data.session.toLowerCase() === expectedSession.toLowerCase()) out.caseOnly = true;
    return out;
  }
  // A new-format handle without a token cannot be identity-checked; never trust it.
  if (!legacy && !data.token) {
    return mismatch('invalid', file, data, read.raw, null, alive, false);
  }

  const port = Number(data.port);
  if (!Number.isInteger(port) || port <= 0 || port > 65535) {
    return mismatch('stale', file, data, read.raw, null, alive, legacy);
  }

  const headers = {};
  const token = data.token;
  if (!legacy && token) headers['x-web-test-token'] = token;

  let body = null;
  try {
    const resp = await fetchImpl(`http://127.0.0.1:${port}/status`, {
      headers,
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (resp.ok) body = await resp.json();
  } catch { /* unreachable or non-JSON */ }

  if (!body || typeof body !== 'object') {
    return mismatch(alive ? 'unresponsive-live' : 'stale', file, data, read.raw, null, alive, legacy);
  }

  if (legacy) {
    // An old server has no session/tokenOk. A new one on this port is not the legacy server.
    if (body.session !== undefined || body.tokenOk !== undefined) {
      return mismatch('session-mismatch', file, data, read.raw, body, alive, true);
    }
  } else {
    if (body.session !== expectedSession) {
      const out = mismatch('session-mismatch', file, data, read.raw, body, alive, false);
      if (caseInsensitiveFs && typeof body.session === 'string' && typeof expectedSession === 'string'
        && body.session.toLowerCase() === expectedSession.toLowerCase()) out.caseOnly = true;
      return out;
    }
    if (token && body.tokenOk !== true) {
      return mismatch('session-mismatch', file, data, read.raw, body, alive, false);
    }
  }

  if (body.connected === true) return mismatch('running', file, data, read.raw, body, alive, legacy);
  if (body.connected === false) return mismatch('browser-disconnected', file, data, read.raw, body, alive, legacy);
  return mismatch(alive ? 'unresponsive-live' : 'stale', file, data, read.raw, body, alive, legacy);
}

/**
 * Claim the name for this process, or throw SessionBusy. The legacy default is checked first:
 * an old live session must not be hidden by a new default file.
 */
export async function takeSessionSlot(ctx, { token, probeOpts = {} } = {}) {
  if (ctx.name === DEFAULT_SESSION && existsSync(ctx.legacyFile)) {
    const legacy = await probeSessionFile(ctx.legacyFile, { ...probeOpts, expectedSession: DEFAULT_SESSION });
    if (['running', 'browser-disconnected', 'unresponsive-live'].includes(legacy.kind)) {
      throw new SessionBusy('legacy-live', legacy);
    }
    // An old-version start can be caught mid-write; claiming a second default would race it.
    if (['initializing', 'starting-live'].includes(legacy.kind)) {
      throw new SessionBusy(legacy.kind, legacy);
    }
    if (['stale', 'invalid', 'session-mismatch'].includes(legacy.kind)) {
      const removed = removeIfUnchanged(ctx.legacyFile, legacy.raw);
      if (!removed && existsSync(ctx.legacyFile)) {
        const current = readSessionFile(ctx.legacyFile);
        if (current.exists && current.raw === legacy.raw) throw new SessionBusy('remove-failed', legacy);
      }
    }
  }

  const record = {
    state: 'starting',
    session: ctx.name,
    pid: process.pid,
    cwd: process.cwd(),
    startedAt: new Date().toISOString(),
    bootUptime: osUptime(),
    token,
  };

  for (let attempt = 0; attempt < 3; attempt++) {
    const probe = await probeSessionFile(ctx.file, { ...probeOpts, expectedSession: ctx.name });
    if (probe.kind === 'missing') {
      ensureStateDir(ctx.stateDir); // no directory until a claim is actually possible
      if (claimSession(ctx.file, record)) return record;
      continue;
    }
    if (['stale', 'invalid'].includes(probe.kind)) {
      const removed = removeIfUnchanged(ctx.file, probe.raw);
      if (!removed && existsSync(ctx.file)) {
        const current = readSessionFile(ctx.file);
        if (current.exists && current.raw === probe.raw) throw new SessionBusy('remove-failed', probe);
      }
      continue;
    }
    // A session-mismatch means a live server with a different identity. Removing its file
    // could orphan that server, so refuse and let the caller resolve the name (or use another).
    throw new SessionBusy(probe.kind, probe);
  }
  throw new SessionBusy('contention');
}
