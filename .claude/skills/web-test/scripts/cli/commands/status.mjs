// web-test cli/commands/status v2.0 — readiness probe for one named session
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
import { out, die } from '../util.mjs';
import { publicSession, probeMessage } from '../session.mjs';
import {
  DEFAULT_SESSION,
  probeSessionFile,
  removeIfUnchanged,
  resolveSessionContext,
} from '../session-store.mjs';

export async function cmdStatus(session) {
  let ctx;
  try {
    ctx = resolveSessionContext({ flag: session, lenientConfig: true });
  } catch (e) {
    die(e.message);
  }
  if (ctx.configError) {
    process.stderr.write(`warning: ${ctx.configError.message}; using ${ctx.stateDir}\n`);
  }

  let probe = await probeSessionFile(ctx.file, { expectedSession: ctx.name });
  let legacy = false;
  // A stale/missing new-format file must not hide a live old-format default.
  if (ctx.name === DEFAULT_SESSION && ['missing', 'stale', 'invalid'].includes(probe.kind)) {
    const lp = await probeSessionFile(ctx.legacyFile, { expectedSession: DEFAULT_SESSION });
    if (lp.kind !== 'missing') {
      probe = lp;
      legacy = true;
    }
  }

  const base = { session: ctx.name, stateDir: ctx.stateDir, stateDirSource: ctx.stateDirSource };
  const fail = (obj) => {
    out({ ok: false, ready: false, ...obj, ...base });
    process.exit(1);
  };

  switch (probe.kind) {
    case 'running':
      out({ ok: true, ready: true, ...publicSession(probe.data), ...(legacy ? { legacy: true } : {}), ...base });
      return;
    case 'starting-live':
    case 'initializing':
      return fail({ reason: 'starting', message: `Session "${ctx.name}" is starting.` });
    case 'browser-disconnected':
      return fail({ reason: 'browser-disconnected', message: `Run: stop --session=${ctx.name}` });
    case 'unresponsive-live':
      return fail({
        reason: 'server-unresponsive',
        message: `Session "${ctx.name}" is held by pid ${probe.data?.pid}, which does not answer.`,
      });
    case 'session-mismatch':
      return fail({ reason: 'session-mismatch', message: probeMessage(probe, ctx) });
    case 'stale':
    case 'invalid':
      removeIfUnchanged(probe.file, probe.raw);
      return fail({
        reason: 'no-session',
        message: `No active session "${ctx.name}". Run \`sessions\` to list live ones.`,
      });
    default:
      return fail({
        reason: 'no-session',
        message: `No active session "${ctx.name}". Run \`sessions\` to list live ones.`,
      });
  }
}
