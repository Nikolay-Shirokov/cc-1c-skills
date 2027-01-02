// web-test _secrets/check v1.0 — offline verdict for `secret://` password references
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// Only `env` and providers registered in the user config are resolved; every other string is
// a literal password. Provider stdout is the value, but failures must never leak it. No 1C,
// no Chromium: the provider fixture is a Node script.
//
//   node tests/web-test/_secrets/check.mjs
//
// Exit codes: 0 — references resolve/validate as documented; 1 — a rule regressed.
import { mkdirSync, utimesSync, writeFileSync } from 'fs';
import { dirname, join, posix as pathPosix, resolve, win32 as pathWin32 } from 'path';
import { fileURLToPath } from 'url';
import { tmpdir } from 'os';
import { removePathSync } from '../../common/fsutil.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO = resolve(__dirname, '../../..');
const SKILL = resolve(REPO, '.claude/skills/web-test');
const load = (p) => import('file:///' + p.replace(/\\/g, '/'));
const SECRETS = await load(resolve(SKILL, 'scripts/engine/core/secrets.mjs'));
const SESSION = await load(resolve(SKILL, 'scripts/engine/core/session.mjs'));
const STATE = await load(resolve(SKILL, 'scripts/engine/core/state.mjs'));

const BASE = resolve(tmpdir(), 'web-test-secrets-check');
removePathSync(BASE);
mkdirSync(BASE, { recursive: true });

const PROVIDER = resolve(__dirname, '../../common/secret-provider.mjs');
const CONFIG = join(BASE, 'secrets.json');
const MISSING = join(BASE, 'missing.json');

let failed = 0;
function say(line) { process.stdout.write(line + '\n'); }
function check(label, actual, expected) {
  if (actual === expected) { say(`  ok   ${label}`); return; }
  say(`  FAIL ${label}\n         expected: ${JSON.stringify(expected)}\n         actual:   ${JSON.stringify(actual)}`);
  failed++;
}
function fail(label, detail) {
  say(`  FAIL ${label}${detail ? `\n         ${detail}` : ''}`);
  failed++;
}
function checkThrows(label, fn, code) {
  try {
    fn();
    fail(label, 'did not throw');
  } catch (e) {
    check(`${label} code`, e.code, code);
  }
}

function providerEntry(mode, args = ['{ref}'], extra = {}) {
  return { command: process.execPath, args: [PROVIDER, mode, ...args], ...extra };
}

function baseConfig() {
  return {
    version: 1,
    fake: providerEntry('ok'),
    lf: providerEntry('lf'),
    crlf: providerEntry('crlf'),
    spaces: providerEntry('spaces'),
    inner: providerEntry('inner'),
    two: providerEntry('two'),
    empty: providerEntry('empty'),
    fail: providerEntry('fail'),
    timeout: providerEntry('timeout'),
    echo: providerEntry('echo'),
    args: providerEntry('args', ['{ref}', 'x{ref}y']),
  };
}
function writeConfig(file, obj) {
  writeFileSync(file, JSON.stringify(obj, null, 2) + '\n');
  SECRETS.clearSecretCache();
}
writeConfig(CONFIG, baseConfig());

async function resolves(value, opts = {}) {
  try {
    return { ok: true, value: await SECRETS.resolveSecret(value, { configPath: CONFIG, ...opts }) };
  } catch (e) {
    return { ok: false, code: e.code, message: e.message };
  }
}
function checkResolved(label, r, expected) {
  if (!r.ok) { fail(label, `threw ${r.code}: ${r.message}`); return; }
  check(label, r.value, expected);
}
function checkError(label, r, code) {
  if (r.ok) { fail(label, `resolved to ${JSON.stringify(r.value)}`); return ''; }
  check(`${label} code`, r.code, code);
  return r.message;
}

console.log('\n# passthrough: anything not a registered reference is a literal');
{
  const noConfig = { configPath: MISSING };
  checkResolved('plain string', await resolves('plain', noConfig), 'plain');
  checkResolved('empty string', await resolves('', noConfig), '');
  checkResolved('undefined', await resolves(undefined, noConfig), undefined);
  checkResolved('null', await resolves(null, noConfig), null);
  checkResolved('bare scheme', await resolves('secret://', noConfig), 'secret://');
  checkResolved('no slash', await resolves('secret://env', noConfig), 'secret://env');
  checkResolved('empty ref', await resolves('secret://env/', noConfig), 'secret://env/');
  checkResolved('unknown provider, no config',
    await resolves('secret://unknown/x', noConfig), 'secret://unknown/x');
  checkResolved('unknown provider, registered config',
    await resolves('secret://unknown/x'), 'secret://unknown/x');
}

console.log('\n# env provider');
{
  checkResolved('env value', await resolves('secret://env/FOO', { env: { FOO: 'v' } }), 'v');
  checkResolved('env empty is a value', await resolves('secret://env/FOO', { env: { FOO: '' } }), '');
  checkError('env missing', await resolves('secret://env/FOO', { env: {} }), 'SECRET_ENV_MISSING');
  checkError('env constructor is not inherited',
    await resolves('secret://env/constructor', { env: {} }), 'SECRET_ENV_MISSING');
  checkResolved('windows env is case-insensitive',
    await resolves('secret://env/PATH', { env: { Path: 'x' }, platform: 'win32' }), 'x');
  checkError('posix env is case-sensitive',
    await resolves('secret://env/PATH', { env: { Path: 'x' }, platform: 'linux' }), 'SECRET_ENV_MISSING');
}

console.log('\n# exec provider: value handling');
{
  checkResolved('ok', await resolves('secret://fake/x'), 's3cr3t');
  checkResolved('lf', await resolves('secret://lf/x'), 'v');
  checkResolved('crlf', await resolves('secret://crlf/x'), 'v');
  checkResolved('spaces preserved', await resolves('secret://spaces/x'), '  a b  ');
  checkResolved('inner newlines', await resolves('secret://inner/x'), 'a\nb');
  checkResolved('one trailing newline stripped', await resolves('secret://two/x'), 'a\n');
  checkResolved('echo gets the exact ref', await resolves('secret://echo/hello world'), 'hello world');
  checkResolved('all {ref} occurrences substituted',
    await resolves('secret://args/A B;$&"'), 'A B;$&"|xA B;$&"y');

  checkError('empty stdout', await resolves('secret://empty/x'), 'SECRET_EMPTY');

  const failMsg = checkError('exit code', await resolves('secret://fail/x'), 'SECRET_EXIT');
  check('exit error does not leak stdout', /LEAK/.test(failMsg), false);
  check('exit error does not leak stderr', /LEAK-ERR/.test(failMsg), false);

  const t0 = Date.now();
  const timeoutMsg = checkError('timeout', await resolves('secret://timeout/x', { timeoutMs: 250 }), 'SECRET_TIMEOUT');
  check('timeout bounded', Date.now() - t0 < 5000, true);
  check('timeout error names provider', /timeout/.test(timeoutMsg), true);
}

console.log('\n# config path and validation');
{
  const win = (s) => pathWin32.join(...s);
  const posix = (s) => pathPosix.join(...s);
  check('windows APPDATA',
    SECRETS.secretConfigPath({
      env: { APPDATA: 'C:\\Users\\u\\AppData\\Roaming' }, platform: 'win32', home: 'C:\\Users\\u',
    }),
    win(['C:\\Users\\u\\AppData\\Roaming', 'cc-1c-skills', 'secrets.json']));
  check('windows home fallback',
    SECRETS.secretConfigPath({ env: {}, platform: 'win32', home: 'C:\\Users\\u' }),
    win(['C:\\Users\\u', 'AppData', 'Roaming', 'cc-1c-skills', 'secrets.json']));
  check('posix XDG',
    SECRETS.secretConfigPath({ env: { XDG_CONFIG_HOME: '/x' }, platform: 'linux', home: '/home/u' }),
    posix(['/x', 'cc-1c-skills', 'secrets.json']));
  check('posix home',
    SECRETS.secretConfigPath({ env: {}, platform: 'linux', home: '/home/u' }),
    posix(['/home/u', '.config', 'cc-1c-skills', 'secrets.json']));
  checkThrows('relative override',
    () => SECRETS.secretConfigPath({
      env: { CC_1C_SKILLS_SECRETS_CONFIG: 'relative.json' }, platform: 'linux', home: '/home/u',
    }), 'SECRET_CONFIG');
  checkThrows('missing home',
    () => SECRETS.secretConfigPath({ env: {}, platform: 'linux', home: null }), 'SECRET_CONFIG');

  const bad = (name, body) => {
    const file = join(BASE, name);
    writeFileSync(file, typeof body === 'string' ? body : JSON.stringify(body));
    return file;
  };
  checkThrows('invalid JSON', () => SECRETS.loadSecretProviders(bad('bad-json.json', '{')), 'SECRET_CONFIG');
  checkThrows('top-level array', () => SECRETS.loadSecretProviders(bad('bad-array.json', [])), 'SECRET_CONFIG');
  checkThrows('missing version', () => SECRETS.loadSecretProviders(bad('bad-nover.json', { a: providerEntry('ok') })), 'SECRET_CONFIG');
  checkThrows('wrong version', () => SECRETS.loadSecretProviders(bad('bad-ver.json', { version: 2, a: providerEntry('ok') })), 'SECRET_CONFIG');
  checkThrows('reserved env', () => SECRETS.loadSecretProviders(bad('bad-env.json', { version: 1, env: providerEntry('ok') })), 'SECRET_CONFIG');
  checkThrows('missing command', () => SECRETS.loadSecretProviders(bad('bad-cmd.json', { version: 1, a: { args: ['{ref}'] } })), 'SECRET_CONFIG');
  checkThrows('args not an array', () => SECRETS.loadSecretProviders(bad('bad-args.json', { version: 1, a: { command: 'x', args: '{ref}' } })), 'SECRET_CONFIG');
  checkThrows('args without {ref}', () => SECRETS.loadSecretProviders(bad('bad-ref.json', { version: 1, a: { command: 'x', args: ['show'] } })), 'SECRET_CONFIG');
  checkThrows('unknown provider key', () => SECRETS.loadSecretProviders(bad('bad-key.json', { version: 1, a: { ...providerEntry('ok'), shell: true } })), 'SECRET_CONFIG');
  checkThrows('bad timeoutMs', () => SECRETS.loadSecretProviders(bad('bad-timeout.json', { version: 1, a: providerEntry('ok', ['{ref}'], { timeoutMs: 0 }) })), 'SECRET_CONFIG');

  // An explicit override that points nowhere is a misconfiguration, not "no providers".
  const missingOverride = await resolves('secret://unknown/x', {
    env: { CC_1C_SKILLS_SECRETS_CONFIG: MISSING }, configPath: undefined,
  });
  checkError('missing override config', missingOverride, 'SECRET_CONFIG');

  const trimFile = join(BASE, 'trim.json');
  writeConfig(trimFile, {
    version: 1,
    padded: { command: ` ${process.execPath} `, args: [PROVIDER, 'ok', '{ref}'] },
  });
  checkResolved('command is trimmed', await resolves('secret://padded/x', { configPath: trimFile }), 's3cr3t');

  // A config that exists but is invalid must fail even for an unknown provider name.
  const invalid = join(BASE, 'bad-for-unknown.json');
  writeFileSync(invalid, '{');
  const r = await resolves('secret://unknown/x', { configPath: invalid });
  checkError('invalid config is not a literal', r, 'SECRET_CONFIG');

  // Cache: a hit reuses the parsed file at the same mtime; a new mtime re-reads it.
  const cacheFile = join(BASE, 'cache.json');
  const old = new Date(Date.now() - 60000);
  writeFileSync(cacheFile, JSON.stringify({ version: 1, a: providerEntry('ok') }));
  utimesSync(cacheFile, old, old);
  SECRETS.clearSecretCache();
  check('cache first read', [...SECRETS.loadSecretProviders(cacheFile).providers.keys()].join(','), 'a');

  // Same mtime, broken content: a hit must return the parsed providers, not re-parse.
  writeFileSync(cacheFile, '{');
  utimesSync(cacheFile, old, old);
  check('cache hit by mtime', [...SECRETS.loadSecretProviders(cacheFile).providers.keys()].join(','), 'a');

  // A new mtime re-reads the file.
  const newer = new Date(old.getTime() + 2000);
  writeFileSync(cacheFile, JSON.stringify({ version: 1, b: providerEntry('ok') }));
  utimesSync(cacheFile, newer, newer);
  check('cache invalidated by mtime', [...SECRETS.loadSecretProviders(cacheFile).providers.keys()].join(','), 'b');
}

console.log('\n# spawn failure');
{
  const broken = join(BASE, 'broken.json');
  writeConfig(broken, {
    version: 1,
    broken: { command: 'definitely-not-a-command-xyz', args: ['{ref}'] },
  });
  const r = await resolves('secret://broken/x', { configPath: broken });
  const msg = checkError('spawn failure', r, 'SECRET_SPAWN');
  check('spawn error names the command', /definitely-not-a-command-xyz/.test(msg), true);
}

console.log('\n# resolveCreds');
{
  const ok = await SECRETS.resolveCreds({ user: 'u', password: 'secret://env/X' }, { env: { X: 'p' } });
  check('user kept', ok.user, 'u');
  check('password resolved', ok.password, 'p');

  const plain = await SECRETS.resolveCreds({ user: 'u' }, {});
  check('missing password', plain.password, undefined);

  let unsupported = null;
  try {
    await SECRETS.resolveCreds({ user: 'secret://env/X', password: 'p' }, { env: { X: 'p' } });
  } catch (e) { unsupported = e; }
  check('user reference rejected', unsupported?.code, 'SECRET_UNSUPPORTED');
}

console.log('\n# session resolves before launch');
{
  process.env.CC_1C_SKILLS_SECRETS_CONFIG = CONFIG;
  const wasConnected = STATE.isConnected();
  check('starts disconnected', wasConnected, false);

  let connectErr = null;
  try {
    await SESSION.connect('http://127.0.0.1:1/', { user: 'u', password: 'secret://fail/x' });
  } catch (e) { connectErr = e; }
  check('connect rejects', !!connectErr, true);
  check('connect error code', connectErr?.code, 'SECRET_EXIT');
  check('connect did not launch', STATE.isConnected(), false);

  let ctxErr = null;
  try {
    await SESSION.createContext('x', 'http://127.0.0.1:1/', { user: 'u', password: 'secret://fail/x' });
  } catch (e) { ctxErr = e; }
  check('createContext rejects', !!ctxErr, true);
  check('createContext error names the context', /^context "x":/.test(ctxErr?.message || ''), true);
  check('createContext registered nothing', STATE.contexts.size, 0);
  check('createContext did not launch', STATE.isConnected(), false);

  try { await SESSION.disconnect(); } catch { /* nothing was launched */ }
  delete process.env.CC_1C_SKILLS_SECRETS_CONFIG;
}

removePathSync(BASE);
console.log(failed === 0 ? '\nOK — secret references behave.' : `\n${failed} check(s) failed.`);
process.exit(failed ? 1 : 0);
