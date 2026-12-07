// web-test _credentials/check v1.0 — offline verdict for start/run credential sources
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// `start`/`run` accept the login from WEB_TEST_USER / WEB_TEST_PASSWORD; a flag wins per field.
// The pair must be cleared before any child process (Chromium, ffmpeg) inherits it. No 1C, no
// Chromium — the CLI cases die during argument validation.
//
//   node tests/web-test/_credentials/check.mjs
//
// Exit codes: 0 — credentials resolve/validate as documented; 1 — a rule regressed.
import { dirname, resolve } from 'path';
import { fileURLToPath } from 'url';
import { spawnSync } from 'child_process';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO = resolve(__dirname, '../../..');
const SKILL = resolve(REPO, '.claude/skills/web-test');
const RUN = resolve(SKILL, 'scripts/run.mjs');
const load = (p) => import('file:///' + p.replace(/\\/g, '/'));
const CREDS = await load(resolve(SKILL, 'scripts/cli/credentials.mjs'));

let failed = 0;
function check(label, actual, expected) {
  if (actual === expected) { console.log(`  ok   ${label}`); return; }
  console.log(`  FAIL ${label}\n         expected: ${JSON.stringify(expected)}\n         actual:   ${JSON.stringify(actual)}`);
  failed++;
}

// Keep the parent shell from influencing CLI cases; the inheritance test mutates process.env
// only after these are built.
const CLEAN_ENV = { ...process.env };
delete CLEAN_ENV.WEB_TEST_USER;
delete CLEAN_ENV.WEB_TEST_PASSWORD;

console.log('\n# sources and precedence');
{
  const none = CREDS.resolveCredentials({ env: {} });
  check('no user', none.user, undefined);
  check('no password', none.password, undefined);
  check('no user source', none.userSource, null);
  check('no password source', none.passwordSource, null);

  const envOnly = CREDS.resolveCredentials({ env: { WEB_TEST_USER: 'u', WEB_TEST_PASSWORD: 'p' } });
  check('env user', envOnly.user, 'u');
  check('env password', envOnly.password, 'p');
  check('env user source', envOnly.userSource, 'WEB_TEST_USER');
  check('env password source', envOnly.passwordSource, 'WEB_TEST_PASSWORD');

  const flags = CREDS.resolveCredentials({
    user: 'fu', password: 'fp', env: { WEB_TEST_USER: 'eu', WEB_TEST_PASSWORD: 'ep' },
  });
  check('flag user wins', flags.user, 'fu');
  check('flag password wins', flags.password, 'fp');
  check('flag user source', flags.userSource, '--user=');
  check('flag password source', flags.passwordSource, '--password=');

  const mixed = CREDS.resolveCredentials({ user: 'fu', env: { WEB_TEST_PASSWORD: 'ep' } });
  check('mixed user', mixed.user, 'fu');
  check('mixed password', mixed.password, 'ep');
  check('mixed password source', mixed.passwordSource, 'WEB_TEST_PASSWORD');

  check('empty env user is a value',
    CREDS.resolveCredentials({ env: { WEB_TEST_USER: '' } }).user, '');
  check('empty env password is a value',
    CREDS.resolveCredentials({ env: { WEB_TEST_PASSWORD: '' } }).password, '');

  const untouched = { WEB_TEST_USER: 'u', WEB_TEST_PASSWORD: 'p' };
  CREDS.resolveCredentials({ env: untouched });
  check('resolve does not mutate env', untouched.WEB_TEST_USER + untouched.WEB_TEST_PASSWORD, 'up');
}

console.log('\n# clearing');
{
  const env = { WEB_TEST_USER: 'u', WEB_TEST_PASSWORD: 'p', KEEP: '1' };
  CREDS.clearCredentialEnv(env);
  check('clears user', env.WEB_TEST_USER, undefined);
  check('clears password', env.WEB_TEST_PASSWORD, undefined);
  check('keeps other keys', env.KEEP, '1');
}

console.log('\n# CLI validation (dies before any browser)');
{
  const cli = (args, env) => spawnSync(process.execPath, [RUN, ...args], {
    encoding: 'utf8', env: { ...CLEAN_ENV, ...env },
  });

  let r = cli(['start', 'http://127.0.0.1:1/'], { WEB_TEST_PASSWORD: 'x' });
  check('password env without user exit 1', r.status, 1);
  check('password env without user message',
    /WEB_TEST_PASSWORD requires --user= or WEB_TEST_USER/.test(r.stderr), true);

  r = cli(['start', 'http://127.0.0.1:1/'], { WEB_TEST_USER: '' });
  check('empty user env exit 1', r.status, 1);
  check('empty user env message', /WEB_TEST_USER is empty/.test(r.stderr), true);

  r = cli(['start', 'http://127.0.0.1:1/', '--password=x']);
  check('password flag without user exit 1', r.status, 1);
  check('password flag without user message',
    /--password= requires --user= or WEB_TEST_USER/.test(r.stderr), true);

  // No URL means the login block runs, then cmdStart dies with usage — no browser launch.
  r = cli(['start', '--web'], { WEB_TEST_USER: 'u', WEB_TEST_PASSWORD: 'p' });
  check('--web ignores env credentials', /--user= is for 1C/.test(r.stderr), false);
  check('--web still needs a URL', /Usage:.*start/.test(r.stderr), true);

  r = cli(['start', 'http://127.0.0.1:1/', '--web', '--user=x']);
  check('--web still rejects a flag user', /--user= is for 1C/.test(r.stderr), true);

  r = cli(['start', 'http://127.0.0.1:1/', '--web', '--password=x']);
  check('--web password without user exit 1', r.status, 1);
  check('--web password message has no env hint', /WEB_TEST_USER/.test(r.stderr), false);
}

console.log('\n# children do not inherit the pair');
{
  process.env.WEB_TEST_USER = 'u';
  process.env.WEB_TEST_PASSWORD = 'secret';
  CREDS.clearCredentialEnv();
  const child = spawnSync(process.execPath,
    ['-e', 'process.stdout.write(String(process.env.WEB_TEST_PASSWORD))'], { encoding: 'utf8' });
  check('child does not inherit password', child.stdout, 'undefined');
  const childUser = spawnSync(process.execPath,
    ['-e', 'process.stdout.write(String(process.env.WEB_TEST_USER))'], { encoding: 'utf8' });
  check('child does not inherit user', childUser.stdout, 'undefined');
}

console.log(failed === 0 ? '\nOK — credential sources behave.' : `\n${failed} check(s) failed.`);
process.exit(failed ? 1 : 0);
