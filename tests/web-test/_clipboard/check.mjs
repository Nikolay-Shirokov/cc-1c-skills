// web-test _clipboard/check v1.0 — offline verdict for the cross-process clipboard lock
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// Two independent agent sessions share one OS clipboard. Every rule of the lock that prevents
// them from interleaving save/write/Ctrl+V/restore is pinned here on temp files and child
// processes — no 1C stand, no Chromium.
//
//   node tests/web-test/_clipboard/check.mjs
//
// Exit codes: 0 — lock behaves; 1 — a rule regressed.
import { existsSync, mkdirSync, readFileSync, statSync, utimesSync, writeFileSync } from 'fs';
import { spawn } from 'child_process';
import { dirname, join, resolve } from 'path';
import { fileURLToPath } from 'url';
import { tmpdir } from 'os';
import { removePathSync } from '../../common/fsutil.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO = resolve(__dirname, '../../..');
const HOLDER = resolve(__dirname, 'holder.mjs');
const STORE = await import(
  'file:///' + resolve(REPO, '.claude/skills/web-test/scripts/engine/core/clipboard-lock.mjs').replace(/\\/g, '/')
);

const BASE = resolve(tmpdir(), 'web-test-clipboard-check');
removePathSync(BASE);
mkdirSync(BASE, { recursive: true });

let failed = 0;
function check(label, actual, expected) {
  if (actual === expected) { console.log(`  ok   ${label}`); return; }
  console.log(`  FAIL ${label}\n         expected: ${expected}\n         actual:   ${actual}`);
  failed++;
}
async function checkRejects(label, fn, code) {
  try {
    await fn();
    console.log(`  FAIL ${label}: did not reject`);
    failed++;
  } catch (e) {
    if (code && e.code !== code) {
      console.log(`  FAIL ${label}: wrong code ${e.code} (${e.message})`);
      failed++;
    } else {
      console.log(`  ok   ${label}`);
    }
  }
}

const children = [];
function spawnHolder(lockPath, holdMs, mode) {
  const child = spawn(process.execPath, [HOLDER, lockPath, String(holdMs), mode || 'hold'], {
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  children.push(child);
  let out = '';
  let err = '';
  child.stderr.on('data', (d) => { err += d; });
  const held = new Promise((resolveP, reject) => {
    const timer = setTimeout(() => reject(new Error(`holder did not acquire: ${out}${err}`)), 5000);
    child.stdout.on('data', (d) => {
      out += d;
      if (out.includes('held')) { clearTimeout(timer); resolveP(); }
    });
    child.on('exit', (code) => {
      if (!out.includes('held')) { clearTimeout(timer); reject(new Error(`holder exited ${code}: ${err}`)); }
    });
  });
  const exit = new Promise((resolveP) => child.on('exit', resolveP));
  return { child, held, exit };
}

console.log('\n# lock path');
{
  const p = STORE.lockPath({ tmpdir: BASE, uid: 42 });
  check('under tmpdir', p.startsWith(BASE), true);
  check('hashed name', /web-test-clipboard-[0-9a-f]{16}\.lock$/.test(p), true);
  check('different users differ', STORE.lockPath({ tmpdir: BASE, uid: 1 }) !== STORE.lockPath({ tmpdir: BASE, uid: 2 }), true);
  check('unicode username is hashed', STORE.lockPath({ tmpdir: BASE, username: 'Иван' }).includes('Иван'), false);
}

console.log('\n# claim / release');
{
  const lock = join(BASE, 'basic.lock');
  const release = await STORE.acquireClipboardLock({ path: lock });
  check('file exists', existsSync(lock), true);
  const rec = JSON.parse(readFileSync(lock, 'utf8'));
  check('record pid', rec.pid, process.pid);
  check('record token', typeof rec.token, 'string');
  check('record startedAt', Number.isFinite(rec.startedAt), true);
  if (process.platform !== 'win32') check('mode 0600', statSync(lock).mode & 0o777, 0o600);

  await checkRejects('same-process reentrant waits', () =>
    STORE.acquireClipboardLock({ path: lock, timeoutMs: 300 }), 'EWTCLIPBOARDLOCK');
  release();
  check('release removes', existsSync(lock), false);

  const again = await STORE.acquireClipboardLock({ path: lock });
  again();
  check('re-acquire works', existsSync(lock), false);
}

console.log('\n# fresh vs stale invalid');
{
  const fresh = join(BASE, 'fresh-invalid.lock');
  writeFileSync(fresh, '');
  await checkRejects('fresh empty not stolen', () =>
    STORE.acquireClipboardLock({ path: fresh, timeoutMs: 300 }), 'EWTCLIPBOARDLOCK');

  utimesSync(fresh, new Date(0), new Date(0));
  const release = await STORE.acquireClipboardLock({ path: fresh, timeoutMs: 1000 });
  release();
  check('old invalid broken', existsSync(fresh), false);

  const future = join(BASE, 'future-invalid.lock');
  writeFileSync(future, '');
  const f = new Date(Date.now() + 3600000);
  utimesSync(future, f, f);
  const relFuture = await STORE.acquireClipboardLock({ path: future, timeoutMs: 1000 });
  relFuture();
  check('future mtime invalid broken', existsSync(future), false);
}

console.log('\n# stale records');
{
  const live = join(BASE, 'live-holder.lock');
  writeFileSync(live, JSON.stringify({ pid: process.pid, token: 'x', startedAt: Date.now() - 120000 }));
  await checkRejects('live holder is not expired', () =>
    STORE.acquireClipboardLock({ path: live, timeoutMs: 300 }), 'EWTCLIPBOARDLOCK');
  check('live holder file kept', existsSync(live), true);
  removePathSync(live);

  const dead = join(BASE, 'dead.lock');
  writeFileSync(dead, JSON.stringify({ pid: 999999999, token: 'x', startedAt: Date.now() }));
  const relDead = await STORE.acquireClipboardLock({ path: dead, timeoutMs: 1000 });
  relDead();
  check('dead-pid record broken', existsSync(dead), false);
}

console.log('\n# release identity');
{
  const ident = join(BASE, 'identity.lock');
  await STORE.acquireClipboardLock({ path: ident });
  const rec = JSON.parse(readFileSync(ident, 'utf8'));
  writeFileSync(ident, JSON.stringify({ ...rec, token: 'other' }));
  check('wrong token keeps file', STORE.releaseClipboardLock(ident, rec.token), false);
  check('file still there', existsSync(ident), true);
  check('right token removes', STORE.releaseClipboardLock(ident, 'other'), true);
  check('file gone', existsSync(ident), false);
}

console.log('\n# cross-process contention');
{
  const shared = join(BASE, 'shared.lock');
  const holder = spawnHolder(shared, 1200, 'hold');
  await holder.held;
  await checkRejects('second process times out', () =>
    STORE.acquireClipboardLock({ path: shared, timeoutMs: 300 }), 'EWTCLIPBOARDLOCK');
  await holder.exit;
  const release = await STORE.acquireClipboardLock({ path: shared, timeoutMs: 2000 });
  release();
  check('acquired after holder exits', existsSync(shared), false);
}

console.log('\n# crash recovery');
{
  const crash = join(BASE, 'crash.lock');
  const holder = spawnHolder(crash, 0, 'crash');
  await holder.held;
  await holder.exit;
  check('crash left the file', existsSync(crash), true);
  const release = await STORE.acquireClipboardLock({ path: crash, timeoutMs: 1000 });
  release();
  check('dead pid broken', existsSync(crash), false);
}

console.log('\n# cyrillic path');
{
  const dir = join(BASE, 'кириллица');
  mkdirSync(dir, { recursive: true });
  const cyr = join(dir, 'clip.lock');
  const release = await STORE.acquireClipboardLock({ path: cyr });
  release();
  check('cyrillic path works', existsSync(cyr), false);
}

for (const child of children) {
  try { child.kill(); } catch { /* already gone */ }
}
removePathSync(BASE);
console.log(failed === 0 ? '\nOK — clipboard lock behaves.' : `\n${failed} check(s) failed.`);
process.exit(failed ? 1 : 0);
