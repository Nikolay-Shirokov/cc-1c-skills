// web-test core/clipboard-lock v1.0 — cross-process serialization for OS-clipboard pastes
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// The OS clipboard is shared by every web-test session on the machine. pasteText() wraps
// save → writeText → Ctrl+V → restore in this lock so two independent agent processes cannot
// interleave and paste each other's text. Pure fs/os/path/crypto — no Playwright or state.
import { closeSync, existsSync, openSync, readFileSync, statSync, unlinkSync, writeFileSync } from 'fs';
import { createHash, randomBytes } from 'crypto';
import { tmpdir as osTmpdir, userInfo } from 'os';
import { dirname, join } from 'path';

export const CLIPBOARD_LOCK_TIMEOUT_CODE = 'EWTCLIPBOARDLOCK';

export class ClipboardLockTimeout extends Error {
  constructor({ path, holderPid = null, waitedMs = 0 } = {}) {
    super(`Timed out after ${waitedMs} ms waiting for the OS clipboard`
      + (holderPid ? ` (held by pid ${holderPid})` : '')
      + '; another web-test session may be pasting. Retry when it finishes.');
    this.name = 'ClipboardLockTimeout';
    this.code = CLIPBOARD_LOCK_TIMEOUT_CODE;
    this.path = path;
    this.holderPid = holderPid;
    this.waitedMs = waitedMs;
  }
}

export function isClipboardLockTimeout(e) {
  return e?.code === CLIPBOARD_LOCK_TIMEOUT_CODE;
}

function safeUsername() {
  try { return userInfo().username || 'unknown'; } catch { /* fall through */ }
  return process.env.USERNAME || process.env.USER || 'unknown';
}

/** Per-user lock in the OS temp dir; a hash keeps non-ASCII/user-name punctuation out of the filename. */
export function lockPath({ tmpdir = osTmpdir(), uid = process.getuid?.(), username } = {}) {
  const key = String(uid ?? username ?? safeUsername());
  const hash = createHash('sha256').update(key).digest('hex').slice(0, 16);
  return join(tmpdir, `web-test-clipboard-${hash}.lock`);
}

function pidAlive(pid, killImpl) {
  const n = Number(pid);
  if (!Number.isInteger(n) || n <= 0) return false;
  try { killImpl(n, 0); return true; } catch (e) { return e.code === 'EPERM'; }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function syncSleep(ms) {
  try { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms); } catch { /* no Atomics */ }
}

// A release that could not unlink (AV/EPERM) must not block the next paste in this process
// forever. Only that exact token may be treated as self-stale.
let lastReleasedToken = null;

function readLock(path) {
  let raw;
  try {
    raw = readFileSync(path, 'utf8');
  } catch (e) {
    if (e.code === 'ENOENT') return { missing: true, raw: null, info: null, mtimeMs: 0 };
    throw e;
  }
  let info = null;
  try { info = JSON.parse(raw); } catch { /* invalid — freshness decides */ }
  let mtimeMs = 0;
  try { mtimeMs = statSync(path).mtimeMs; } catch { /* gone since read; treat as old */ }
  return { missing: false, raw, info, mtimeMs };
}

function isStale({ info, mtimeMs }, now, { freshMs, killImpl }) {
  if (!info || !Number.isInteger(info.pid) || !info.token || !Number.isFinite(info.startedAt)) {
    // A claim opens the file before writing the record; a fresh invalid file is still being written.
    // A future mtime (clock jumped backwards) must not stay fresh until the clock catches up.
    const age = now - mtimeMs;
    return !(age > -freshMs && age < freshMs);
  }
  if (info.pid === process.pid && info.token === lastReleasedToken) return true;
  if (!pidAlive(info.pid, killImpl)) return true;
  // A live holder is never expired by age: stealing a wedged paste would interleave the clipboard.
  return false;
}

function removeIfSame(path, raw) {
  try {
    if (readFileSync(path, 'utf8') !== raw) return false;
    unlinkSync(path);
    return true;
  } catch {
    return false;
  }
}

/**
 * EPERM on create can mean a peer holds the lock file (AV/SMB) or that the directory itself
 * denies creation. Probe the directory to tell a contention timeout from an unusable temp path.
 */
function canCreateIn(dir) {
  const probe = join(dir, `.web-test-lock-probe-${process.pid}-${randomBytes(4).toString('hex')}`);
  try {
    closeSync(openSync(probe, 'wx', 0o600));
    try { unlinkSync(probe); } catch { /* best effort */ }
    return true;
  } catch {
    try { unlinkSync(probe); } catch { /* best effort */ }
    return false;
  }
}

/**
 * Acquire the per-user clipboard lock, or wait for its holder. Returns a release function.
 * Throws ClipboardLockTimeout when another session holds it beyond timeoutMs; other fs errors
 * (unwritable temp, a directory at the path) are for the caller to warn about and proceed.
 */
export async function acquireClipboardLock({
  path = lockPath(),
  timeoutMs = 15000,
  freshMs = 2000,
  pollMs = 50,
  now = Date.now,
  killImpl = process.kill,
} = {}) {
  const token = randomBytes(8).toString('hex');
  const startedAt = now();
  const deadline = startedAt + timeoutMs;
  let probedDir = false;

  for (;;) {
    let fd;
    try {
      fd = openSync(path, 'wx', 0o600);
    } catch (e) {
      if (e.code === 'EEXIST') {
        const current = readLock(path);
        if (current.missing) continue;
        if (isStale(current, now(), { freshMs, killImpl })) {
          if (current.raw !== null) removeIfSame(path, current.raw);
          // An unremovable stale file (permissions/AV) must not spin forever.
          if (now() >= deadline) {
            // A peer/AV lock means a timeout; an unusable directory may degrade instead.
            if (!canCreateIn(dirname(path))) {
              throw new Error(`Clipboard lock path is unusable: ${path}`);
            }
            throw new ClipboardLockTimeout({
              path,
              holderPid: current.info?.pid ?? null,
              waitedMs: now() - startedAt,
            });
          }
          await sleep(pollMs);
          continue;
        }
        if (now() >= deadline) {
          throw new ClipboardLockTimeout({
            path,
            holderPid: current.info?.pid ?? null,
            waitedMs: now() - startedAt,
          });
        }
        await sleep(pollMs + Math.floor(Math.random() * pollMs));
        continue;
      }
      if (['EPERM', 'EBUSY'].includes(e.code)) {
        // Contention on create (AV/SMB) is a wait; an unusable directory is not. Probe on the
        // first failure so a broken temp does not stall every paste for the whole timeout.
        if (!probedDir) {
          probedDir = true;
          if (!existsSync(path) && !canCreateIn(dirname(path))) throw e;
        }
        if (now() >= deadline) {
          if (!existsSync(path) && !canCreateIn(dirname(path))) throw e;
          throw new ClipboardLockTimeout({ path, waitedMs: now() - startedAt });
        }
        await sleep(20);
        continue;
      }
      throw e;
    }

    try {
      writeFileSync(fd, JSON.stringify({ pid: process.pid, token, startedAt }));
    } catch (e) {
      try { closeSync(fd); } catch { /* best effort */ }
      try { unlinkSync(path); } catch { /* our own partial file */ }
      throw e;
    }
    closeSync(fd);
    return () => releaseClipboardLock(path, token);
  }
}

/** Release only our own lock; never throw. False means the file was not removed (changed or locked). */
export function releaseClipboardLock(path, token) {
  let raw;
  try { raw = readFileSync(path, 'utf8'); } catch (e) { return e.code === 'ENOENT'; }
  let info;
  try { info = JSON.parse(raw); } catch { return false; }
  if (info?.token !== token) return false;
  for (let attempt = 0; attempt < 5; attempt++) {
    try {
      unlinkSync(path);
      lastReleasedToken = null;
      return true;
    } catch (e) {
      if (e.code === 'ENOENT') { lastReleasedToken = null; return true; }
      if (!['EPERM', 'EBUSY'].includes(e.code) || attempt === 4) {
        lastReleasedToken = token;
        return false;
      }
      syncSleep(20);
    }
  }
  lastReleasedToken = token;
  return false;
}
