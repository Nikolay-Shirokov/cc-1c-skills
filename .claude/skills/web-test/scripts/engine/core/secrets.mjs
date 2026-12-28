// web-test core/secrets v1.0 — `secret://` password references and their providers
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// A login password may be a reference: `secret://<provider>/<ref>`. Only the built-in `env`
// provider and providers registered in the user's trusted config are resolved; every other
// string — including a malformed or unknown `secret://` — is a literal password and is returned
// unchanged. The resolved value stays in memory and never reaches logs or error messages.
//
// The provider config lives outside the project (a user config); a project can only carry
// references. See docs/web-test-guide.md for the contract.
import { spawn, spawnSync } from 'child_process';
import { readFileSync, statSync } from 'fs';
import { posix as pathPosix, win32 as pathWin32 } from 'path';
import { homedir as osHomedir } from 'os';

export const SECRET_PREFIX = 'secret://';
export const CONFIG_ENV = 'CC_1C_SKILLS_SECRETS_CONFIG';
export const CONFIG_VERSION = 1;
export const DEFAULT_TIMEOUT_MS = 10000;
export const MAX_STDOUT_BYTES = 1024 * 1024;
const MAX_TIMEOUT_MS = 300000;

export class SecretError extends Error {
  constructor(message, code) {
    super(message);
    this.name = 'SecretError';
    this.code = code;
  }
}

const PROVIDER_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
const REF_TOKEN = '{ref}';
const RESERVED = new Set(['env']);
const PROVIDER_KEYS = new Set(['command', 'args', 'timeoutMs']);

export function isSecretRef(value) {
  return typeof value === 'string' && value.startsWith(SECRET_PREFIX);
}

/**
 * { provider, ref } for a syntactically valid reference, null otherwise. A malformed
 * `secret://` string is not an error here: resolveSecret() treats it as a literal password.
 */
export function parseSecretRef(value) {
  if (!isSecretRef(value)) return null;
  const rest = value.slice(SECRET_PREFIX.length);
  const slash = rest.indexOf('/');
  if (slash <= 0) return null;
  const provider = rest.slice(0, slash);
  const ref = rest.slice(slash + 1);
  if (!PROVIDER_RE.test(provider) || ref === '') return null;
  return { provider, ref };
}

/** A one-line, bounded projection of a ref for error messages — never the value itself. */
function showRef(value) {
  const s = String(value).replace(/\s+/g, ' ').trim();
  return s.length > 200 ? `${s.slice(0, 197)}...` : s;
}

function isPlainObject(v) {
  return v !== null && typeof v === 'object' && !Array.isArray(v);
}

/**
 * Own-property lookup (so `constructor`/`__proto__` never resolve). On Windows env names are
 * case-insensitive; match the OS instead of inventing a stricter rule.
 */
function getEnvValue(env, name, platform) {
  if (Object.prototype.hasOwnProperty.call(env, name)) {
    const v = env[name];
    return v === undefined || v === null ? { exists: false } : { exists: true, value: String(v) };
  }
  if (platform === 'win32') {
    const lower = name.toLowerCase();
    for (const k of Object.keys(env)) {
      if (k.toLowerCase() === lower) {
        const v = env[k];
        return v === undefined || v === null ? { exists: false } : { exists: true, value: String(v) };
      }
    }
  }
  return { exists: false };
}

function safeHome() {
  try { return osHomedir(); } catch { return null; }
}

/** Where the trusted provider config lives. Override: absolute CC_1C_SKILLS_SECRETS_CONFIG. */
export function secretConfigPath({ env = process.env, platform = process.platform, home } = {}) {
  const p = platform === 'win32' ? pathWin32 : pathPosix;
  const override = getEnvValue(env, CONFIG_ENV, platform);
  if (override.exists) {
    if (!override.value || !p.isAbsolute(override.value)) {
      throw new SecretError(`${CONFIG_ENV} must be an absolute path`, 'SECRET_CONFIG');
    }
    return override.value;
  }
  const h = home === undefined ? safeHome() : home;
  if (platform === 'win32') {
    const appData = getEnvValue(env, 'APPDATA', platform);
    const base = appData.exists && appData.value && p.isAbsolute(appData.value)
      ? appData.value
      : (h ? p.join(h, 'AppData', 'Roaming') : null);
    if (!base) throw new SecretError(`cannot determine the user config directory; set ${CONFIG_ENV}`, 'SECRET_CONFIG');
    return p.join(base, 'cc-1c-skills', 'secrets.json');
  }
  const xdg = getEnvValue(env, 'XDG_CONFIG_HOME', platform);
  const base = xdg.exists && xdg.value && p.isAbsolute(xdg.value)
    ? xdg.value
    : (h ? p.join(h, '.config') : null);
  if (!base) throw new SecretError(`cannot determine the user config directory; set ${CONFIG_ENV}`, 'SECRET_CONFIG');
  return p.join(base, 'cc-1c-skills', 'secrets.json');
}

const configCache = new Map(); // resolved path → { mtime, providers }

export function clearSecretCache() {
  configCache.clear();
}

function configError(path, message) {
  return new SecretError(`${path}: ${message}`, 'SECRET_CONFIG');
}

function validateProvider(path, name, entry) {
  if (!PROVIDER_RE.test(name)) throw configError(path, `invalid provider name "${name}"`);
  if (RESERVED.has(name)) throw configError(path, `provider name "${name}" is reserved`);
  if (!isPlainObject(entry)) throw configError(path, `provider "${name}" must be an object`);
  for (const k of Object.keys(entry)) {
    if (!PROVIDER_KEYS.has(k)) throw configError(path, `provider "${name}": unknown key "${k}"`);
  }
  if (typeof entry.command !== 'string' || entry.command.trim() === '') {
    throw configError(path, `provider "${name}": "command" must be a non-empty string`);
  }
  if (!Array.isArray(entry.args) || entry.args.some(a => typeof a !== 'string')) {
    throw configError(path, `provider "${name}": "args" must be an array of strings`);
  }
  if (!entry.args.some(a => a.includes(REF_TOKEN))) {
    throw configError(path, `provider "${name}": "args" must contain "${REF_TOKEN}"`);
  }
  if (entry.timeoutMs !== undefined
    && (!Number.isInteger(entry.timeoutMs) || entry.timeoutMs <= 0 || entry.timeoutMs > MAX_TIMEOUT_MS)) {
    throw configError(path, `provider "${name}": "timeoutMs" must be a positive integer ≤ ${MAX_TIMEOUT_MS}`);
  }
  return { command: entry.command.trim(), args: entry.args.slice(), timeoutMs: entry.timeoutMs };
}

/**
 * Parsed provider registry, cached by mtime. A missing file is not cached, so creating it later
 * is picked up. `env`/`literal` are not in the registry: `env` is built in.
 */
export function loadSecretProviders(path) {
  let st;
  try {
    st = statSync(path);
  } catch (e) {
    if (e.code === 'ENOENT') return { path, exists: false, providers: new Map() };
    throw configError(path, `cannot read the config (${e.code || e.message})`);
  }
  const hit = configCache.get(path);
  if (hit && hit.mtime === st.mtimeMs) return { path, exists: true, providers: hit.providers };

  let raw;
  try {
    raw = readFileSync(path, 'utf8');
  } catch (e) {
    if (e.code === 'ENOENT') return { path, exists: false, providers: new Map() };
    throw configError(path, `cannot read the config (${e.code || e.message})`);
  }
  if (raw.charCodeAt(0) === 0xFEFF) raw = raw.slice(1);
  let value;
  try {
    value = JSON.parse(raw);
  } catch {
    // V8 syntax messages can echo a snippet of the file (which may contain a hardcoded secret).
    throw configError(path, 'not valid JSON');
  }
  if (!isPlainObject(value)) throw configError(path, 'the top level must be an object');
  if (value.version !== CONFIG_VERSION) {
    throw configError(path, value.version === undefined
      ? `"version": ${CONFIG_VERSION} is required (this is not a cc-1c-skills secrets config)`
      : `unsupported "version": ${JSON.stringify(value.version)} (expected ${CONFIG_VERSION})`);
  }
  const providers = new Map();
  for (const [name, entry] of Object.entries(value)) {
    if (name === 'version') continue;
    providers.set(name, validateProvider(path, name, entry));
  }
  configCache.set(path, { mtime: st.mtimeMs, providers });
  return { path, exists: true, providers };
}

function normalizeTimeout(ms) {
  return Number.isFinite(ms) && ms > 0 ? Math.min(Math.round(ms), MAX_TIMEOUT_MS) : DEFAULT_TIMEOUT_MS;
}

function killTree(child) {
  if (!child || !child.pid) return;
  if (process.platform === 'win32') {
    try {
      spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], {
        timeout: 5000, stdio: 'ignore', windowsHide: true,
      });
    } catch { /* best effort */ }
    try { child.kill(); } catch { /* already gone */ }
    return;
  }
  try { process.kill(-child.pid, 'SIGKILL'); } catch { /* no group */ }
  try { child.kill('SIGKILL'); } catch { /* already gone */ }
}

function runProvider(provider, spec, ref, { env, timeoutMs }) {
  const ms = normalizeTimeout(timeoutMs ?? spec.timeoutMs ?? DEFAULT_TIMEOUT_MS);
  const args = spec.args.map(a => a.split(REF_TOKEN).join(ref));
  const label = `secret://${provider}/${showRef(ref)}`;
  return new Promise((resolve, reject) => {
    let child;
    try {
      child = spawn(spec.command, args, {
        shell: false,
        windowsHide: true,
        detached: process.platform !== 'win32',
        stdio: ['ignore', 'pipe', 'ignore'],
        env,
      });
    } catch (e) {
      reject(new SecretError(`${label}: cannot start provider "${provider}": ${e.message}`, 'SECRET_SPAWN'));
      return;
    }

    let done = false;
    let timer = null;
    const chunks = [];
    let size = 0;
    const finish = (fn, arg) => {
      if (done) return;
      done = true;
      if (timer) clearTimeout(timer);
      fn(arg);
    };
    const fail = (code, message) => finish(reject, new SecretError(message, code));

    timer = setTimeout(() => {
      killTree(child);
      fail('SECRET_TIMEOUT', `${label}: provider "${provider}" timed out after ${ms} ms`);
    }, ms);

    child.stdout.on('data', (buf) => {
      if (done) return;
      size += buf.length;
      if (size > MAX_STDOUT_BYTES) {
        killTree(child);
        fail('SECRET_TOO_LARGE', `${label}: provider "${provider}" output exceeded ${MAX_STDOUT_BYTES} bytes`);
        return;
      }
      chunks.push(buf);
    });
    child.on('error', (e) => {
      const hint = /\.(cmd|bat)$/i.test(spec.command)
        ? ' (a Windows .cmd/.bat shim needs an .exe or a Node adapter; shell is disabled)' : '';
      fail('SECRET_SPAWN', `${label}: cannot start provider "${provider}": ${e.message}${hint}`);
    });
    child.on('close', (code, signal) => {
      if (done) return;
      if (code !== 0 || signal) {
        fail('SECRET_EXIT', `${label}: provider "${provider}" failed (${signal ? `signal ${signal}` : `exit ${code}`})`);
        return;
      }
      let value = Buffer.concat(chunks).toString('utf8');
      if (value.endsWith('\r\n')) value = value.slice(0, -2);
      else if (value.endsWith('\n')) value = value.slice(0, -1);
      if (value === '') {
        fail('SECRET_EMPTY', `${label}: provider "${provider}" returned an empty value`);
        return;
      }
      finish(resolve, value);
    });
  });
}

/**
 * Resolve a password. A non-reference, a malformed `secret://`, or a reference to a provider
 * that is not registered is returned unchanged (a literal password). `env` and registered
 * providers are resolved; their failures throw SecretError.
 */
export async function resolveSecret(value, {
  env = process.env, platform = process.platform, home, configPath, timeoutMs,
} = {}) {
  if (!isSecretRef(value)) return value;
  const parsed = parseSecretRef(value);
  if (!parsed) return value;
  const { provider, ref } = parsed;

  if (provider === 'env') {
    const v = getEnvValue(env, ref, platform);
    if (!v.exists) {
      throw new SecretError(
        `secret://env/${showRef(ref)}: environment variable ${showRef(ref)} is not set`,
        'SECRET_ENV_MISSING');
    }
    return v.value; // '' is a legitimate empty password
  }

  const override = getEnvValue(env, CONFIG_ENV, platform);
  const cfgPath = configPath ?? secretConfigPath({ env, platform, home });
  const cfg = loadSecretProviders(cfgPath);
  // An explicit override that points nowhere is a misconfiguration, not "no providers".
  // The default user path may legitimately be absent.
  if (!cfg.exists && configPath === undefined && override.exists) {
    throw new SecretError(`${cfgPath}: secrets config not found (${CONFIG_ENV})`, 'SECRET_CONFIG');
  }
  const spec = cfg.providers.get(provider);
  if (!spec) return value; // not registered — a literal password
  return runProvider(provider, spec, ref, { env, timeoutMs });
}

/** Resolve the password of a login; references are accepted for the password only. */
export async function resolveCreds({ user, password } = {}, opts = {}) {
  if (isSecretRef(user)) {
    throw new SecretError('secret:// references are supported for the password only', 'SECRET_UNSUPPORTED');
  }
  return { user, password: await resolveSecret(password, opts) };
}
