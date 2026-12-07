// web-test _exec-busy/check v1.0 — offline verdict for the one-exec-per-session guard
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// Two concurrent execs in one session would interleave page actions and swap the global
// console collector (executeScript replaces console.log). The server must answer the second
// with 409 session-busy while /status stays reachable. No 1C, no Chromium:
//
//   node tests/web-test/_exec-busy/check.mjs
//
// Exit codes: 0 — the guard holds; 1 — a rule regressed.
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'fs';
import http from 'http';
import { dirname, join, resolve } from 'path';
import { fileURLToPath } from 'url';
import { tmpdir, uptime } from 'os';
import { spawn } from 'child_process';
import { removePathSync } from '../../common/fsutil.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO = resolve(__dirname, '../../..');
const SKILL = resolve(REPO, '.claude/skills/web-test');
const RUN = resolve(SKILL, 'scripts/run.mjs');
const load = (p) => import('file:///' + p.replace(/\\/g, '/'));
const { createHandler } = await load(resolve(SKILL, 'scripts/cli/server.mjs'));
const EXEC_CTX = await load(resolve(SKILL, 'scripts/cli/exec-context.mjs'));

// executeScript swaps the global console; all progress must bypass it.
const say = (s) => process.stdout.write(s + '\n');
let failed = 0;
function ok(label) { say(`  ok   ${label}`); }
function fail(label, detail) {
  say(`  FAIL ${label}${detail ? `\n         ${detail}` : ''}`);
  failed++;
}
function check(label, actual, expected) {
  if (actual === expected) ok(label);
  else fail(label, `expected: ${JSON.stringify(expected)}, actual: ${JSON.stringify(actual)}`);
}
function jsPath(p) { return JSON.stringify(p.replace(/\\/g, '/')); }
const delay = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitFor(pred, ms, label) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    if (pred()) return;
    await delay(25);
  }
  throw new Error(`timeout waiting for ${label}`);
}

function withTimeout(p, ms, label) {
  let timer;
  const guard = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`timeout waiting for ${label}`)), ms);
  });
  return Promise.race([p, guard]).finally(() => clearTimeout(timer));
}

function postExec(port, token, code) {
  return new Promise((resolveP, reject) => {
    const req = http.request({
      hostname: '127.0.0.1', port, path: '/exec', method: 'POST',
      headers: { 'x-web-test-token': token },
    }, (res) => {
      let data = '';
      res.setEncoding('utf8');
      res.on('data', (d) => { data += d; });
      res.on('end', () => resolveP({ status: res.statusCode, body: data }));
    });
    req.on('error', reject);
    req.end(code);
  });
}

function getStatus(port, token) {
  return new Promise((resolveP, reject) => {
    const req = http.request({
      hostname: '127.0.0.1', port, path: '/status', method: 'GET',
      headers: { 'x-web-test-token': token },
    }, (res) => {
      let data = '';
      res.setEncoding('utf8');
      res.on('data', (d) => { data += d; });
      res.on('end', () => resolveP({ status: res.statusCode, body: data }));
    });
    req.on('error', reject);
    req.end();
  });
}

const BASE = resolve(tmpdir(), 'web-test-exec-busy-check');
removePathSync(BASE);
mkdirSync(BASE, { recursive: true });
const STATE = join(BASE, 'state');
mkdirSync(join(STATE, 'sessions'), { recursive: true });

const session = 'busy';
const token = 'tok-exec-busy';
const marker = join(BASE, 'a-started');
const gate = join(BASE, 'a-gate');
const rawRan = join(BASE, 'raw-ran');
const bRan = join(BASE, 'b-ran');
const scriptA = join(BASE, 'a.js');
const scriptB = join(BASE, 'b.js');

// A proves it is inside executeScript, then parks until the test opens the gate.
writeFileSync(scriptA, `
writeFileSync(${jsPath(marker)}, '1');
for (let i = 0; i < 1200; i++) {
  let g = '';
  try { g = readFileSync(${jsPath(gate)}, 'utf8'); } catch {}
  if (g === 'go') break;
  await new Promise((r) => setTimeout(r, 50));
}
console.log('A-DONE');
`);
writeFileSync(scriptB, `
writeFileSync(${jsPath(bRan)}, '1');
console.log('B-DONE');
`);

// No 1C error screenshots from these throw-away scripts.
EXEC_CTX.setErrorShotsDisabled(true);

const env = {
  ...process.env,
  WEB_TEST_STATE_DIR: STATE,
  WEB_TEST_SESSION: '',
  WEB_TEST_LEGACY_SESSION: join(BASE, 'no-legacy.json'),
};

function runCli(args) {
  const child = spawn(process.execPath, [RUN, ...args], { env });
  let stdout = '';
  let stderr = '';
  child.stdout.on('data', (d) => { stdout += d; });
  child.stderr.on('data', (d) => { stderr += d; });
  const done = new Promise((res) => child.on('exit', (status) => res({ status, stdout, stderr })));
  return { child, done };
}

const children = [];
const real = createHandler({ session, token, onStop() { /* not exercised here */ } });
const server = http.createServer((req, res) => {
  // The real /status asks the browser; this fixture has no browser.
  if (req.method === 'GET' && req.url === '/status') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({
      ok: true,
      connected: true,
      session,
      tokenOk: req.headers['x-web-test-token'] === token,
    }));
    return;
  }
  // /stop would process.exit; it is out of scope for this guard.
  if (req.url === '/stop') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ ok: true, message: 'Stopping' }));
    return;
  }
  return real(req, res);
});

try {
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const port = server.address().port;

  writeFileSync(join(STATE, 'sessions', `${session}.json`), JSON.stringify({
    state: 'ready',
    session,
    pid: process.pid,
    port,
    token,
    url: 'http://127.0.0.1:1/',
    cwd: BASE,
    startedAt: new Date().toISOString(),
    bootUptime: uptime(),
  }, null, 2) + '\n');

  say('\n# first exec owns the session');
  const a = runCli(['exec', scriptA, '--session=' + session]);
  children.push(a.child);
  await waitFor(() => existsSync(marker), 15000, 'the first exec to enter executeScript');
  ok('first exec is inside executeScript');

  say('\n# second exec is refused while the first runs');
  const raw = await postExec(port, token, `writeFileSync(${jsPath(rawRan)}, '1');`);
  check('raw exec gets 409', raw.status, 409);
  let rawJson = {};
  try { rawJson = JSON.parse(raw.body); } catch { /* asserted below */ }
  check('raw error is session-busy', rawJson.error, 'session-busy');
  check('raw error names the session', rawJson.session, session);
  check('raw response does not suggest stop', /\bstop\b/i.test(raw.body), false);
  check('raw script body did not run', existsSync(rawRan), false);

  const st = await getStatus(port, token);
  check('status still answers during exec', st.status, 200);
  check('status still reports connected', JSON.parse(st.body).connected, true);

  const b1 = await runCli(['exec', scriptB, '--session=' + session]).done;
  check('second exec exits 1', b1.status, 1);
  let b1Json = {};
  try { b1Json = JSON.parse(b1.stdout); } catch { /* asserted below */ }
  check('second exec reports session-busy', b1Json.error, 'session-busy');
  check('second exec hint names another session or retry',
    /another --session|retry/.test(b1Json.hint || ''), true);
  check('second exec does not suggest stop',
    /\bstop\b/i.test([b1Json.hint, b1Json.error, b1Json.message].filter(Boolean).join(' ')), false);
  check('second exec code did not run', existsSync(bRan), false);

  say('\n# the flag clears when the first exec finishes');
  writeFileSync(gate, 'go');
  const aRes = await withTimeout(a.done, 20000, 'the first exec to finish');
  check('first exec exits 0', aRes.status, 0);
  let aJson = {};
  try { aJson = JSON.parse(aRes.stdout); } catch { /* asserted below */ }
  check('first exec reports ok', aJson.ok, true);
  check('first exec ran to completion', /A-DONE/.test(aJson.output || ''), true);

  const b2 = await runCli(['exec', scriptB, '--session=' + session]).done;
  check('retry exits 0', b2.status, 0);
  let b2Json = {};
  try { b2Json = JSON.parse(b2.stdout); } catch { /* asserted below */ }
  check('retry reports ok', b2Json.ok, true);
  check('retry ran its code', existsSync(bRan), true);
  check('retry output', /B-DONE/.test(b2Json.output || ''), true);
} catch (e) {
  fail('fixture completed', e.message);
} finally {
  try { writeFileSync(gate, 'go'); } catch { /* BASE may be gone */ }
  for (const child of children) { try { child.kill(); } catch { /* already gone */ } }
  try { server.closeAllConnections?.(); } catch { /* older Node */ }
  await new Promise((r) => server.close(r));
  removePathSync(BASE);
}

say(failed === 0 ? '\nOK — one exec per session holds.' : `\n${failed} check(s) failed.`);
process.exit(failed ? 1 : 0);
