// web-test _sessions/check v1.0 — offline verdict for named sessions and the state dir
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// Session routing is silent when wrong: exec would drive someone else's browser. Every rule is
// pinned here on throw-away trees and fake HTTP servers — no 1C stand, no Chromium.
//
//   node tests/web-test/_sessions/check.mjs
//
// Exit codes: 0 — session plumbing behaves; 1 — a rule regressed.
import { existsSync, mkdirSync, readFileSync, readdirSync, statSync, utimesSync, writeFileSync } from 'fs';
import http from 'http';
import { dirname, join, resolve } from 'path';
import { fileURLToPath } from 'url';
import { tmpdir, uptime } from 'os';
import { spawn, spawnSync } from 'child_process';
import { removePathSync } from '../../common/fsutil.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO = resolve(__dirname, '../../..');
const SKILL = resolve(REPO, '.claude/skills/web-test');
const RUN = resolve(SKILL, 'scripts/run.mjs');
const load = (p) => import('file:///' + p.replace(/\\/g, '/'));
const STORE = await load(resolve(SKILL, 'scripts/cli/session-store.mjs'));
const SESSION = await load(resolve(SKILL, 'scripts/cli/session.mjs'));
const EXEC_CTX = await load(resolve(SKILL, 'scripts/cli/exec-context.mjs'));

const BASE = resolve(tmpdir(), 'web-test-sessions-check');
removePathSync(BASE);
mkdirSync(BASE, { recursive: true });

let failed = 0;
function check(label, actual, expected) {
  if (actual === expected) { console.log(`  ok   ${label}`); return; }
  console.log(`  FAIL ${label}\n         expected: ${expected}\n         actual:   ${actual}`);
  failed++;
}
function checkThrows(label, fn, re = null) {
  try {
    fn();
    console.log(`  FAIL ${label}: did not throw`);
    failed++;
  } catch (e) {
    if (re && !re.test(e.message)) {
      console.log(`  FAIL ${label}: unexpected error "${e.message}"`);
      failed++;
    } else {
      console.log(`  ok   ${label}`);
    }
  }
}
function mkdirp(p) { mkdirSync(p, { recursive: true }); return p; }
function writeJson(file, obj) { mkdirp(dirname(file)); writeFileSync(file, JSON.stringify(obj, null, 2) + '\n'); return file; }
function readJson(file) { return JSON.parse(readFileSync(file, 'utf8')); }
function project(name, config) {
  const root = mkdirp(join(BASE, name));
  if (config !== undefined) writeJson(join(root, '.v8-project.json'), config);
  return root;
}
function startServer(handler) {
  return new Promise((resolveP) => {
    const srv = http.createServer(handler);
    srv.listen(0, '127.0.0.1', () => resolveP({
      port: srv.address().port,
      close: () => new Promise(r => srv.close(r)),
    }));
  });
}
function jsonStatus(obj) {
  return (req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(obj(req)));
  };
}

console.log('\n# session names');
check('plain name', STORE.normalizeSessionName('orders-1.A_b'), 'orders-1.A_b');
for (const bad of ['', ' ', '.', '..', '../x', 'foo/bar', 'foo\\bar', '/x', 'C:\\x', 'Имя', 'a'.repeat(65),
  'CON', 'con.txt', 'NUL', 'COM1', 'LPT9']) {
  checkThrows(`rejects ${JSON.stringify(bad)}`, () => STORE.normalizeSessionName(bad));
}
check('COM0 allowed', STORE.normalizeSessionName('COM0'), 'COM0');
check('LPT10 allowed', STORE.normalizeSessionName('LPT10'), 'LPT10');

console.log('\n# session name precedence');
check('flag wins', STORE.resolveSessionName({ flag: 'a', env: { WEB_TEST_SESSION: 'b' } }), 'a');
check('env fallback', STORE.resolveSessionName({ env: { WEB_TEST_SESSION: ' b ' } }), 'b');
check('default', STORE.resolveSessionName({ env: {} }), 'default');
check('empty env is unset', STORE.resolveSessionName({ env: { WEB_TEST_SESSION: '  ' } }), 'default');
checkThrows('invalid env', () => STORE.resolveSessionName({ env: { WEB_TEST_SESSION: '../x' } }), /invalid session name/);
checkThrows('empty flag', () => STORE.resolveSessionName({ flag: '' }), /empty/);

console.log('\n# state dir precedence');
{
  const proj = project('p-default', { v8path: 'x', databases: [] });
  const skill = mkdirp(join(BASE, 'skill-fallback'));
  const r = STORE.resolveStateDir({ env: {}, projectRoot: proj, skillRoot: skill, platform: 'win32', homedir: 'C:\\Users\\me' });
  check('project default path', r.stateDir, join(proj, '.web-test-state'));
  check('project default source', r.stateDirSource, 'project-default');
}
{
  const proj = project('p-config', { webTest: { stateDir: '.state' } });
  const r = STORE.resolveStateDir({ env: {}, projectRoot: proj, skillRoot: 'C:\\skill' });
  check('config relative to project', r.stateDir, join(proj, '.state'));
  check('config source', r.stateDirSource, 'config');
}
{
  const abs = join(BASE, 'absolute-state');
  const proj = project('p-config-abs', { webTest: { stateDir: abs } });
  check('config absolute', STORE.resolveStateDir({ env: {}, projectRoot: proj }).stateDir, abs);
}
{
  const proj = project('p-env', { webTest: { stateDir: '.config-state' } });
  const envState = join(BASE, 'env-state');
  const r = STORE.resolveStateDir({ env: { WEB_TEST_STATE_DIR: envState }, projectRoot: proj });
  check('env wins', r.stateDir, envState);
  check('env source', r.stateDirSource, 'env');
}
{
  const proj = project('p-no-config');
  const skill = mkdirp(join(BASE, 'skill-default'));
  const r = STORE.resolveStateDir({ env: {}, projectRoot: proj, skillRoot: skill });
  check('skill fallback', r.stateDir, join(skill, '.web-test-state'));
  check('skill fallback source', r.stateDirSource, 'skill-default');
}
checkThrows('relative env rejected', () => STORE.resolveStateDir({ env: { WEB_TEST_STATE_DIR: 'state' }, projectRoot: project('p-env-rel'), skillRoot: BASE }), /absolute/);
checkThrows('broken config', () => {
  const proj = mkdirp(join(BASE, 'p-broken'));
  writeFileSync(join(proj, '.v8-project.json'), '{ not json');
  return STORE.resolveStateDir({ env: {}, projectRoot: proj, skillRoot: BASE });
}, /\.v8-project\.json/);
{
  const proj = mkdirp(join(BASE, 'p-lenient-broken'));
  writeFileSync(join(proj, '.v8-project.json'), '{ not json');
  const r = STORE.resolveStateDir({ env: {}, projectRoot: proj, skillRoot: BASE, lenientConfig: true });
  check('lenient broken config falls back', r.stateDir, join(proj, '.web-test-state'));
  check('lenient broken config reports error', r.configError instanceof Error, true);
}
{
  const proj = mkdirp(join(BASE, 'p-lenient-shape'));
  writeJson(join(proj, '.v8-project.json'), { webTest: { stateDir: 1 } });
  const r = STORE.resolveStateDir({ env: {}, projectRoot: proj, skillRoot: BASE, lenientConfig: true });
  check('lenient bad shape falls back', r.stateDir, join(proj, '.web-test-state'));
  check('lenient bad shape reports error', r.configError instanceof Error, true);
  checkThrows('strict bad shape', () => STORE.resolveStateDir({ env: {}, projectRoot: proj, skillRoot: BASE }), /must be a string/);
}
{
  const proj = project('p-lenient-var', { webTest: { stateDir: '%NOPE%\\x' } });
  const r = STORE.resolveStateDir({ env: {}, projectRoot: proj, skillRoot: BASE, platform: 'win32', lenientConfig: true });
  check('lenient bad path falls back', r.stateDir, join(proj, '.web-test-state'));
  check('lenient bad path reports error', r.configError instanceof Error, true);
}
checkThrows('webTest not object', () => STORE.resolveStateDir({ env: {}, projectRoot: project('p-bad-webTest', { webTest: [] }) }), /must be an object/);
checkThrows('stateDir not string', () => STORE.resolveStateDir({ env: {}, projectRoot: project('p-bad-stateDir', { webTest: { stateDir: 1 } }) }), /must be a string/);
checkThrows('empty stateDir', () => STORE.resolveStateDir({ env: {}, projectRoot: project('p-empty-stateDir', { webTest: { stateDir: '   ' } }) }), /path is empty/);
{
  const proj = project('p-file-state', { webTest: { stateDir: 'state-file' } });
  writeFileSync(join(proj, 'state-file'), 'x');
  checkThrows('state dir is a file', () => STORE.resolveStateDir({ env: {}, projectRoot: proj }), /not a directory/);
}

console.log('\n# lenient paths (code only, one canonical form in docs)');
{
  const proj = project('p-lenient', { webTest: { stateDir: '  .state  ' } });
  check('trim', STORE.resolveStateDir({ env: {}, projectRoot: proj }).stateDir, join(proj, '.state'));
}
{
  const proj = project('p-lenient-dot', { webTest: { stateDir: '.state/sub' } });
  check('subdirectories', STORE.resolveStateDir({ env: {}, projectRoot: proj }).stateDir, join(proj, '.state', 'sub'));
}
{
  const proj = project('p-lenient-dotdot', { webTest: { stateDir: '../sibling' } });
  check('dotdot from config dir', STORE.resolveStateDir({ env: {}, projectRoot: proj }).stateDir, resolve(proj, '..', 'sibling'));
}
if (process.platform === 'win32') {
  const proj = project('p-home', { webTest: { stateDir: '~/state' } });
  check('tilde', STORE.resolveStateDir({ env: {}, projectRoot: proj, platform: 'win32', homedir: 'C:\\Users\\me' }).stateDir,
    join('C:\\Users\\me', 'state'));
}
if (process.platform === 'win32') {
  const proj = project('p-winvar', { webTest: { stateDir: '%LOCALAPPDATA%\\wt' } });
  check('%VAR%', STORE.resolveStateDir({
    env: { LOCALAPPDATA: 'C:\\Users\\me\\AppData\\Local' },
    projectRoot: proj,
    platform: 'win32',
  }).stateDir, join('C:\\Users\\me\\AppData\\Local', 'wt'));
}
{
  const proj = project('p-posixvar', { webTest: { stateDir: '$HOME/wt' } });
  check('$VAR', STORE.resolveStateDir({ env: { HOME: '/home/me' }, projectRoot: proj, platform: 'linux' }).stateDir,
    resolve('/home/me/wt'));
}
{
  const proj = project('p-posixvar2', { webTest: { stateDir: '${HOME}/wt' } });
  check('${VAR}', STORE.resolveStateDir({ env: { HOME: '/home/me' }, projectRoot: proj, platform: 'linux' }).stateDir,
    resolve('/home/me/wt'));
}
checkThrows('unset variable', () => STORE.resolveStateDir({
  env: {}, projectRoot: project('p-var-missing', { webTest: { stateDir: '%NOPE%\\x' } }), platform: 'win32',
}), /%NOPE%/);

console.log('\n# session context');
{
  const proj = project('p-context', { webTest: { stateDir: '.state' } });
  const ctx = STORE.resolveSessionContext({ flag: 'a', env: {}, projectRoot: proj, skillRoot: SKILL });
  check('file', ctx.file, join(proj, '.state', 'sessions', 'a.json'));
  check('legacy', ctx.legacyFile, join(SKILL, '.browser-session.json'));
  check('error shots', ctx.errorShotDir, join(proj, '.state', 'error-shots'));

  const tempSkill = mkdirp(join(BASE, 'skill-context'));
  const isolated = STORE.resolveSessionContext({ flag: 'a', env: {}, projectRoot: proj, skillRoot: tempSkill });
  check('legacy follows skillRoot', isolated.legacyFile, join(tempSkill, '.browser-session.json'));
}

console.log('\n# claim / atomic / release');
{
  const dir = join(BASE, 'store');
  const file = join(dir, 'sessions', 'a.json');
  STORE.ensureStateDir(dir);
  check('sessions self-ignore', readFileSync(join(dir, 'sessions', '.gitignore'), 'utf8').trim(), '*');
  check('error-shots self-ignore', readFileSync(join(dir, 'error-shots', '.gitignore'), 'utf8').trim(), '*');
  check('no root .gitignore', existsSync(join(dir, '.gitignore')), false);
  const foreign = join(BASE, 'state-foreign');
  mkdirp(join(foreign, 'sessions'));
  writeFileSync(join(foreign, 'sessions', 'keep.txt'), 'x');
  try {
    STORE.ensureStateDir(foreign);
    check('foreign state dir refused', 'did not throw', 'throws');
  } catch (e) {
    check('foreign state dir refused', /not dedicated/.test(e.message), true);
  }
  check('claim first', STORE.claimSession(file, { state: 'starting', session: 'a', pid: process.pid, token: 't' }), true);
  check('claim second', STORE.claimSession(file, { state: 'starting', session: 'a', pid: process.pid, token: 't' }), false);
  check('release wrong token keeps file', STORE.releaseSession({ file }, { token: 'other' }), false);
  check('file still there', existsSync(file), true);
  check('release right token', STORE.releaseSession({ file }, { token: 't' }), true);
  check('file gone', existsSync(file), false);

  STORE.writeSessionAtomic(file, { state: 'ready', session: 'a', pid: process.pid, port: 1, token: 't' });
  check('atomic replaced', readJson(file).state, 'ready');
  check('no tmp leftovers', readdirSync(dirname(file)).filter(n => n.endsWith('.tmp')).length, 0);
  const old = readFileSync(file, 'utf8');
  STORE.writeSessionAtomic(file, { ...readJson(file), port: 2 });
  check('removeIfUnchanged ignores changed', STORE.removeIfUnchanged(file, old), false);
  check('removeIfUnchanged removes same', STORE.removeIfUnchanged(file, readFileSync(file, 'utf8')), true);

  const claim = { state: 'starting', session: 'a', pid: process.pid, token: 't' };
  STORE.writeSessionAtomic(file, claim);
  check('ownership mine', STORE.sessionOwnership(file, 't'), 'mine');
  check('ownership foreign token', STORE.sessionOwnership(file, 'other'), 'foreign');
  check('ownership rejects an empty token', STORE.sessionOwnership(file, ''), 'foreign');
  check('ownership rejects a missing token', STORE.sessionOwnership(file, undefined), 'foreign');

  check('ready write keeps a foreign handle',
    STORE.writeSessionIfOwned(file, 'other', { ...claim, state: 'ready', token: 'other' }), 'foreign');
  check('foreign handle token kept', readJson(file).token, 't');
  check('foreign handle state kept', readJson(file).state, 'starting');

  check('ready write replaces our claim',
    STORE.writeSessionIfOwned(file, 't', { ...claim, state: 'ready' }), 'mine');
  check('our handle is ready', readJson(file).state, 'ready');

  removePathSync(file);
  check('ownership foreign when the handle is gone', STORE.sessionOwnership(file, 't'), 'foreign');
  check('ready write refuses a missing handle',
    STORE.writeSessionIfOwned(file, 't', claim), 'foreign');
  check('missing handle is not recreated', existsSync(file), false);

  writeFileSync(file, '{');
  check('ownership foreign for a corrupt handle', STORE.sessionOwnership(file, 't'), 'foreign');
  removePathSync(file);

  const asDir = join(BASE, 'store-as-dir');
  mkdirp(asDir);
  check('ownership unknown for an unreadable handle', STORE.sessionOwnership(asDir, 't'), 'unknown');
}

console.log('\n# listSessionFiles');
{
  const dir = join(BASE, 'list');
  mkdirp(dir);
  writeJson(join(dir, 'a.json'), {});
  writeJson(join(dir, 'b.json'), {});
  writeFileSync(join(dir, '.a.json.1.tmp'), '');
  writeFileSync(join(dir, 'bad name.json'), '');
  const names = STORE.listSessionFiles(dir).map(f => f.split(/[\\/]/).pop()).sort();
  check('only valid .json files', names.join(','), 'a.json,b.json');
}

console.log('\n# probe matrix');
{
  const dir = join(BASE, 'probe');
  mkdirp(join(dir, 'sessions'));
  const file = join(dir, 'sessions', 'a.json');
  const write = (obj) => writeJson(file, obj);

  let srv = await startServer(jsonStatus(() => ({ ok: true, connected: true, session: 'a', tokenOk: true })));
  write({ state: 'ready', session: 'a', pid: process.pid, port: srv.port, token: 't', url: 'http://x' });
  check('running', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'running');
  await srv.close();

  srv = await startServer(jsonStatus(() => ({ ok: true, connected: false, session: 'a', tokenOk: true })));
  write({ state: 'ready', session: 'a', pid: process.pid, port: srv.port, token: 't' });
  check('browser-disconnected', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'browser-disconnected');
  await srv.close();

  srv = await startServer(jsonStatus(() => ({ ok: true, connected: true, session: 'a', tokenOk: false })));
  write({ state: 'ready', session: 'a', pid: process.pid, port: srv.port, token: 't' });
  check('wrong token', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'session-mismatch');
  await srv.close();

  srv = await startServer(jsonStatus(() => ({ ok: true, connected: true, session: 'b', tokenOk: true })));
  write({ state: 'ready', session: 'a', pid: process.pid, port: srv.port, token: 't' });
  check('wrong session', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'session-mismatch');
  await srv.close();

  srv = await startServer(jsonStatus(() => ({ ok: true, connected: true }))); // old server
  write({ state: 'ready', session: 'a', pid: process.pid, port: srv.port, token: 't' });
  check('new file, old server', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'session-mismatch');
  await srv.close();

  srv = await startServer(jsonStatus(() => ({ ok: true, connected: true, session: 'a', tokenOk: true })));
  write({ state: 'ready', session: 'a', pid: process.pid, port: srv.port }); // no token
  check('new file without token', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'invalid');
  await srv.close();

  const legacyFile = join(dir, 'legacy.json');
  srv = await startServer(jsonStatus(() => ({ ok: true, connected: true })));
  writeJson(legacyFile, { port: srv.port, url: 'http://x', pid: process.pid, startedAt: 'x' });
  const legacyProbe = await STORE.probeSessionFile(legacyFile, { expectedSession: 'default' });
  check('legacy running', legacyProbe.kind, 'running');
  check('legacy flag', legacyProbe.legacy, true);
  check('legacy is not a new file', legacyProbe.data.token, undefined);
  await srv.close();

  srv = await startServer(jsonStatus(() => ({ ok: true, connected: true, session: 'default', tokenOk: false })));
  writeJson(legacyFile, { port: srv.port, url: 'http://x', pid: process.pid, startedAt: 'x' });
  check('legacy file, new server', (await STORE.probeSessionFile(legacyFile, { expectedSession: 'default' })).kind, 'session-mismatch');
  await srv.close();

  write({ state: 'starting', session: 'a', pid: process.pid });
  check('starting-live', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'starting-live');
  write({ state: 'starting', session: 'a', pid: process.pid, bootUptime: uptime() - 1000 });
  check('old starting is stale', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'stale');
  write({ state: 'starting', session: 'a', pid: process.pid, bootUptime: uptime() });
  check('fresh starting is starting-live', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'starting-live');
  write({ state: 'starting', session: 'a', pid: 999999999 });
  check('starting dead pid is stale', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'stale');

  write({ state: 'ready', session: 'a', pid: process.pid, port: 1, token: 't' });
  check('closed port + live pid', (await STORE.probeSessionFile(file, { expectedSession: 'a', timeoutMs: 200 })).kind, 'unresponsive-live');
  write({ state: 'ready', session: 'a', pid: 999999999, port: 1, token: 't' });
  check('closed port + dead pid', (await STORE.probeSessionFile(file, { expectedSession: 'a', timeoutMs: 200 })).kind, 'stale');

  writeFileSync(file, '{ broken');
  check('fresh invalid is initializing', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'initializing');
  utimesSync(file, new Date(0), new Date(0));
  check('old invalid is invalid', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'invalid');
  const future = new Date(Date.now() + 3600000);
  utimesSync(file, future, future);
  check('future invalid is invalid', (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'invalid');

  write({ state: 'ready', session: 'A', pid: process.pid, port: 1, token: 't' });
  const caseProbe = await STORE.probeSessionFile(file, { expectedSession: 'a', platform: 'win32' });
  check('case-only mismatch', caseProbe.kind, 'session-mismatch');
  check('case-only marked', caseProbe.caseOnly, true);

  write({ state: 'ready', session: 'B', pid: 999999999, port: 1, token: 't' });
  check('dead mismatched handle is stale',
    (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'stale');

  write({ state: 'ready', session: 'a', pid: process.pid, port: 1, token: 't', bootUptime: uptime() + 1000 });
  check('handle from a previous boot is stale',
    (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'stale');
  write({ state: 'starting', session: 'a', pid: process.pid, bootUptime: uptime() + 1000 });
  check('starting handle from a previous boot is stale',
    (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'stale');

  write({ port: 1, url: 'x', pid: process.pid, startedAt: '2000-01-01T00:00:00.000Z' });
  check('legacy pre-boot is stale',
    (await STORE.probeSessionFile(file, { expectedSession: 'a' })).kind, 'stale');
}

console.log('\n# takeSessionSlot');
{
  const dir = join(BASE, 'slot');
  const file = join(dir, 'sessions', 'a.json');
  const ctx = { name: 'a', stateDir: dir, file, legacyFile: join(BASE, 'slot-skill', '.browser-session.json') };

  const srv = await startServer(jsonStatus(() => ({ ok: true, connected: true, session: 'a', tokenOk: true })));
  writeJson(file, { state: 'ready', session: 'a', pid: process.pid, port: srv.port, token: 't' });
  try {
    await STORE.takeSessionSlot(ctx, { token: 'new' });
    check('live name refused', 'did not throw', 'throws');
  } catch (e) {
    check('live name refused', e.name, 'SessionBusy');
    check('busy kind', e.kind, 'running');
  }
  await srv.close();
  // The server is gone: a dead pid makes the record provably stale, so takeover is allowed.
  writeJson(file, { state: 'ready', session: 'a', pid: 999999999, port: srv.port, token: 't' });

  const record = await STORE.takeSessionSlot(ctx, { token: 'new' });
  check('stale name claimed', record.state, 'starting');
  check('record session', readJson(file).session, 'a');
  check('record token', readJson(file).token, 'new');
  check('record bootUptime', Number.isFinite(readJson(file).bootUptime), true);
  STORE.releaseSession(ctx, { token: 'new' });

  const legacyCtx = { ...ctx, name: 'default', file: join(dir, 'sessions', 'default.json'), legacyFile: join(BASE, 'slot-legacy', '.browser-session.json') };
  const legacySrv = await startServer(jsonStatus(() => ({ ok: true, connected: true })));
  writeJson(legacyCtx.legacyFile, { port: legacySrv.port, url: 'http://x', pid: process.pid, startedAt: 'x' });
  try {
    await STORE.takeSessionSlot(legacyCtx, { token: 'new' });
    check('live legacy refused', 'did not throw', 'throws');
  } catch (e) {
    check('live legacy refused', e.kind, 'legacy-live');
  }
  await legacySrv.close();

  // An old-version start caught mid-write must not be shadowed by a new default.
  writeFileSync(legacyCtx.legacyFile, '');
  try {
    await STORE.takeSessionSlot(legacyCtx, { token: 'new' });
    check('initializing legacy refused', 'did not throw', 'throws');
  } catch (e) {
    check('initializing legacy refused', e.kind, 'initializing');
  }

  // A case typo must not take over the live session's file (on Windows it is the same file).
  writeJson(file, { state: 'ready', session: 'A', pid: process.pid, port: 1, token: 't' });
  const caseRaw = readFileSync(file, 'utf8');
  try {
    await STORE.takeSessionSlot(ctx, { token: 'new', probeOpts: { platform: 'win32' } });
    check('case-only takeover refused', 'did not throw', 'throws');
  } catch (e) {
    check('case-only takeover refused', e.kind, 'session-mismatch');
  }
  check('case-only file kept', readFileSync(file, 'utf8'), caseRaw);
}

console.log('\n# error-shot names');
{
  const shots = join(BASE, 'shots');
  EXEC_CTX.setErrorShotDir(shots);
  check('test dir first', EXEC_CTX.nextErrorShotPath('step'), join(shots, 'onec-error-1-step.png'));
  check('test dir second', EXEC_CTX.nextErrorShotPath('step'), join(shots, 'onec-error-2-step.png'));
  check('dir created lazily', statSync(shots).isDirectory(), true);

  const scoped = join(BASE, 'shots-scoped');
  EXEC_CTX.setErrorShotScope({ dir: scoped, prefix: 'a' });
  check('scoped', EXEC_CTX.nextErrorShotPath('step'), join(scoped, 'error-a-1-step.png'));
  check('scoped dir created lazily', existsSync(scoped), true);

  const fallback = join(SKILL, 'error-shot.png');
  EXEC_CTX.setErrorShotScope({});
  check('default fallback', EXEC_CTX.nextErrorShotPath('x'), fallback);
  EXEC_CTX.setErrorShotsDisabled(true);
  check('disabled shots return null', EXEC_CTX.nextErrorShotPath('x'), null);
  EXEC_CTX.setErrorShotDir(null);
  check('setErrorShotDir re-enables', EXEC_CTX.nextErrorShotPath('x'), fallback);
}

console.log('\n# runtime messages never suggest stopping a session');
{
  const ctx = { name: 'x', stateDir: join(BASE, 'state') };
  const messages = [
    ['probe browser-disconnected', SESSION.probeMessage({ kind: 'browser-disconnected' }, ctx)],
    ['probe session-mismatch', SESSION.probeMessage({ kind: 'session-mismatch' }, ctx)],
    ['busy case-only', SESSION.busyMessage(
      { kind: 'session-mismatch', caseOnly: true, body: { session: 'X' }, data: { session: 'X' } }, ctx)],
    ['busy legacy-live', SESSION.busyMessage({ kind: 'legacy-live', data: { pid: 1 } }, ctx)],
    ['busy running', SESSION.busyMessage(
      { kind: 'running', data: { pid: 1, url: 'http://x', startedAt: 'y' } }, ctx)],
    ['busy browser-disconnected', SESSION.busyMessage({ kind: 'browser-disconnected' }, ctx)],
  ];
  for (const [label, msg] of messages) {
    check(`${label} has no stop hint`, /\bstop\b/i.test(msg), false);
  }
  check('case-only keeps the diagnosis', /differs only by case/.test(messages[2][1]), true);
}

console.log('\n# CLI smoke (no browser)');
{
  const empty = mkdirp(join(BASE, 'cli-empty'));
  const env = {
    ...process.env,
    WEB_TEST_STATE_DIR: empty,
    WEB_TEST_SESSION: '',
    WEB_TEST_LEGACY_SESSION: join(BASE, 'no-legacy.json'),
  };
  const cli = (args, input) => spawnSync(process.execPath, [RUN, ...args], { encoding: 'utf8', env, input });
  // Async variant for cases backed by an HTTP server in this process: spawnSync would block
  // the event loop and the child's /status probe would never get an answer.
  const cliAsync = (args, input = '') => new Promise((resolveP) => {
    const child = spawn(process.execPath, [RUN, ...args], { env });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (d) => { stdout += d; });
    child.stderr.on('data', (d) => { stderr += d; });
    child.on('exit', (status) => resolveP({ status, stdout, stderr }));
    child.stdin.end(input);
  });

  let r = cli(['sessions']);
  check('sessions exit 0', r.status, 0);
  check('sessions empty', JSON.parse(r.stdout).sessions.length, 0);

  const initFile = join(empty, 'sessions', 'init.json');
  mkdirp(join(empty, 'sessions'));
  writeFileSync(initFile, '{');
  utimesSync(initFile, new Date(), new Date()); // keep it inside FRESH_MS for the spawned probe
  r = cli(['sessions']);
  check('sessions survives a mid-write file', r.status, 0);
  const initEntry = JSON.parse(r.stdout).sessions.find(s => s.session === 'init');
  check('mid-write listed as starting', initEntry?.state, 'starting');
  removePathSync(initFile);

  const staleFile = join(empty, 'sessions', 'stale.json');
  writeJson(staleFile, { state: 'ready', session: 'stale', pid: 999999999, port: 1, token: 't' });
  r = cli(['stop', '--session=stale']);
  check('stop stale exit 0', r.status, 0);
  check('stop stale removed', existsSync(staleFile), false);

  if (process.platform === 'win32' || process.platform === 'darwin') {
    const caseFile = join(empty, 'sessions', 'a.json');
    writeJson(caseFile, { state: 'ready', session: 'A', pid: process.pid, port: 1, token: 't' });
    r = cli(['stop', '--session=a']);
    check('stop case-only exit 1', r.status, 1);
    check('stop case-only hint', /differs only by case/.test(r.stderr), true);
    check('stop case-only keeps file', existsSync(caseFile), true);

    r = cli(['status', '--session=a']);
    check('status case-only exit 1', r.status, 1);
    check('status case-only hint', /differs only by case/.test(r.stdout), true);

    r = cli(['sessions']);
    const listed = JSON.parse(r.stdout).sessions.find(s => s.session === 'a');
    check('sessions uses session key', listed?.session, 'a');
    check('sessions records the conflicting identity', listed?.recordedSession, 'A');
    check('sessions omits port', listed?.port, undefined);
    check('sessions omits connected', listed?.connected, undefined);
    check('sessions omits legacy:false', listed?.legacy, undefined);
  }

  const badSrv = await startServer((req, res) => {
    if (req.url === '/status') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        ok: true, connected: true, session: 'badbody',
        tokenOk: req.headers['x-web-test-token'] === 't',
      }));
    } else {
      res.writeHead(200, { 'Content-Type': 'text/html' });
      res.end('<html>proxy</html>');
    }
  });
  const badFile = join(empty, 'sessions', 'badbody.json');
  writeJson(badFile, {
    state: 'ready', session: 'badbody', pid: process.pid, port: badSrv.port,
    token: 't', startedAt: new Date().toISOString(), bootUptime: uptime(),
  });
  r = await cliAsync(['stop', '--session=badbody']);
  check('stop non-JSON exit 1', r.status, 1);
  check('stop non-JSON message', /non-JSON/.test(r.stderr), true);
  check('stop non-JSON keeps file', existsSync(badFile), true);
  await badSrv.close();

  const disSrv = await startServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({
      ok: true, connected: false, session: 'dis',
      tokenOk: req.headers['x-web-test-token'] === 't',
    }));
  });
  const disFile = join(empty, 'sessions', 'dis.json');
  writeJson(disFile, {
    state: 'ready', session: 'dis', pid: process.pid, port: disSrv.port,
    token: 't', startedAt: new Date().toISOString(), bootUptime: uptime(),
  });
  r = await cliAsync(['status', '--session=dis']);
  check('status disconnected exit 1', r.status, 1);
  const disOut = JSON.parse(r.stdout);
  check('status disconnected reason', disOut.reason, 'browser-disconnected');
  check('status disconnected message has no stop hint', /\bstop\b/i.test(disOut.message || ''), false);
  await disSrv.close();

  r = cli(['status']);
  check('status exit 1', r.status, 1);
  const statusOut = JSON.parse(r.stdout);
  check('status names the dir', statusOut.stateDir, empty);
  check('status points at sessions', /sessions/.test(statusOut.message), true);

  r = cli(['status', '--session=../x']);
  check('bad name exit 1', r.status, 1);
  check('bad name message', /invalid session name/.test(r.stderr), true);

  r = cli(['exec', '-'], '');
  check('exec without session exit 1', r.status, 1);
  check('exec message', /No active session/.test(r.stderr), true);

  r = cli(['stop', 'orders']);
  check('stop positional rejected', r.status, 1);
  check('stop positional hint', /use --session=/.test(r.stderr), true);

  r = cli(['status', 'orders']);
  check('status positional rejected', r.status, 1);

  r = cli(['exec', 'x.js', 'orders'], '');
  check('exec positional rejected', r.status, 1);

  r = cli(['sessions', 'orders']);
  check('sessions positional rejected', r.status, 1);

  r = cli(['stop', '--session']);
  check('bare --session rejected', r.status, 1);
  check('bare --session hint', /requires a name/.test(r.stderr), true);

  r = cli(['status', '--sesion=orders']);
  check('unknown option rejected', r.status, 1);
  check('unknown option hint', /Unknown option/.test(r.stderr), true);

  r = cli(['run', 'http://127.0.0.1:1/', '-', '--session=a'], '');
  check('run rejects --session', r.status, 1);
  check('run rejection message', /is accepted only by/.test(r.stderr), true);

  r = cli(['test', '.', '--session=a']);
  check('test rejects --session', r.status, 1);
  check('test rejection message', /is accepted only by/.test(r.stderr), true);

  r = cli(['test', 'no-such-tests-dir', '--', '--session=main']);
  check('test hook --session is not parsed', /is accepted only by/.test(r.stderr), false);
}

removePathSync(BASE);
console.log(failed === 0 ? '\nOK — session plumbing behaves.' : `\n${failed} check(s) failed.`);
process.exit(failed ? 1 : 0);
