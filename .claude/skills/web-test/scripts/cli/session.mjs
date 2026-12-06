// web-test cli/session v2.0 — CLI-facing session helpers (load, diagnose, release)
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
import { die } from './util.mjs';
import {
  DEFAULT_SESSION,
  LEGACY_SESSION_FILE,
  listSessionFiles,
  pidAlive,
  probeSessionFile,
  releaseSession,
  resolveSessionContext,
  resolveSessionName,
  resolveStateDir,
} from './session-store.mjs';

export {
  DEFAULT_SESSION,
  LEGACY_SESSION_FILE,
  listSessionFiles,
  pidAlive,
  probeSessionFile,
  releaseSession,
  resolveSessionContext,
  resolveSessionName,
  resolveStateDir,
};

const where = (ctx) => `State dir: ${ctx.stateDir}. Run \`sessions\` to list live ones.`;

/** Public session fields for CLI output: never the token, never internal handles. */
export function publicSession(data = {}) {
  const out = {};
  for (const k of ['url', 'port', 'pid', 'cwd', 'startedAt', 'user']) {
    if (data[k] !== undefined) out[k] = data[k];
  }
  return out;
}

export function probeMessage(probe, ctx) {
  const data = probe?.data || {};
  const pid = data.pid !== undefined ? `pid ${data.pid}` : 'unknown pid';
  switch (probe?.kind) {
    case 'starting-live':
    case 'initializing':
      return `Session "${ctx.name}" is still starting (${pid}). Wait until status is ready.`;
    case 'browser-disconnected':
      return `Session "${ctx.name}" is running, but its browser is disconnected. Run: stop --session=${ctx.name}`;
    case 'unresponsive-live':
      return `Session "${ctx.name}" is held by ${pid}, which does not answer on port ${data.port}. `
        + `Inspect or stop it manually. File: ${probe.file}`;
    case 'session-mismatch':
      return `Session "${ctx.name}" points at a different live server (session-mismatch). ${where(ctx)}`;
    case 'missing':
    case 'stale':
    case 'invalid':
      return `No active session "${ctx.name}". ${where(ctx)}`;
    default:
      return `Session "${ctx.name}" is not usable (${probe?.kind || 'unknown'}). ${where(ctx)}`;
  }
}

export function busyMessage(probe, ctx) {
  const data = probe?.data || {};
  switch (probe?.kind) {
    case 'legacy-live':
      return `An older-version session "${DEFAULT_SESSION}" is still running (pid ${data.pid}). `
        + `Run: stop --session=${DEFAULT_SESSION}`;
    case 'running':
      return `Session "${ctx.name}" is already running (pid ${data.pid}, ${data.url}, started ${data.startedAt}). `
        + `Pass --session=<name> for a parallel session, or stop it first.`;
    case 'starting-live':
    case 'initializing':
      return `Session "${ctx.name}" is already starting (${data.pid !== undefined ? `pid ${data.pid}` : 'another process'}). `
        + 'Wait for status to become ready.';
    case 'browser-disconnected':
      return `Session "${ctx.name}" exists but its browser is disconnected. Run: stop --session=${ctx.name}`;
    case 'unresponsive-live':
      return `Session "${ctx.name}" is held by pid ${data.pid}, which does not answer. `
        + `Inspect or stop it manually. File: ${probe.file}`;
    case 'contention':
      return `Could not claim session "${ctx.name}" — another start is racing it. Retry.`;
    default:
      return probeMessage(probe, ctx);
  }
}

/**
 * Resolve the request to a live session and return its public fields plus private handles.
 * Read-only: never deletes a file. `status`/`sessions` own pruning.
 */
export async function loadSession(flag, { allowDisconnected = false, allowUnresponsive = false } = {}) {
  let ctx;
  try {
    ctx = resolveSessionContext({ flag });
  } catch (e) {
    die(e.message);
  }

  let probe = await probeSessionFile(ctx.file, { expectedSession: ctx.name });
  let legacy = false;

  // A stale/missing new-format file must not hide a live old-format default.
  if (ctx.name === DEFAULT_SESSION && ['missing', 'stale', 'invalid'].includes(probe.kind)) {
    const lp = await probeSessionFile(ctx.legacyFile, { expectedSession: DEFAULT_SESSION });
    if (!['missing', 'stale', 'invalid'].includes(lp.kind)) {
      probe = lp;
      legacy = true;
    }
  }

  const usable = probe.kind === 'running'
    || (probe.kind === 'browser-disconnected' && allowDisconnected)
    || (probe.kind === 'unresponsive-live' && allowUnresponsive);
  if (!usable) die(probeMessage(probe, { ...ctx, legacy }));

  return {
    ...probe.data,
    session: ctx.name,
    legacy,
    __ctx: legacy ? { ...ctx, file: ctx.legacyFile } : ctx,
    __probe: probe,
  };
}

/** Release the handle this process loaded. Identity-checked; safe if the server already cleaned up. */
export function releaseLoadedSession(sess) {
  if (!sess) return false;
  if (sess.legacy) return releaseSession({ file: sess.__ctx.file }, { raw: sess.__probe.raw });
  return releaseSession(sess.__ctx, { token: sess.token });
}
