// web-test cli/commands/stop v2.0 — stop the named session's server
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
import { existsSync } from 'fs';
import { out, die } from '../util.mjs';
import { loadSession, releaseLoadedSession, pidAlive, removeIfUnchanged } from '../session.mjs';

export async function cmdStop(session) {
  const sess = await loadSession(session, {
    allowDisconnected: true,
    allowUnresponsive: true,
    allowDead: true,
  });
  // A crash leaves a dead handle; stop is the natural cleanup and must be idempotent.
  if (sess.dead) {
    const removed = removeIfUnchanged(sess.__ctx.file, sess.__probe.raw);
    if (!removed && existsSync(sess.__ctx.file)) {
      out({ ok: false, error: 'session handle changed while stopping; it was not removed', session: sess.session });
      process.exit(1);
    }
    out({
      ok: true,
      message: sess.__probe.kind === 'session-mismatch' ? 'Removed stale session file' : 'Stopped',
    });
    return;
  }
  const headers = sess.token ? { 'x-web-test-token': sess.token } : {};
  let resp;
  try {
    resp = await fetch(`http://127.0.0.1:${sess.port}/stop`, {
      method: 'POST',
      headers,
      signal: AbortSignal.timeout(30000), // the server bounds its own disconnect at ~20 s
    });
  } catch {
    // Server may have exited before answering, or be hung. A live process keeps its file:
    // deleting it would lose the only handle to a browser we cannot stop.
    if (pidAlive(sess.pid)) {
      die(`Session "${sess.session}" is held by pid ${sess.pid}, which does not answer. `
        + 'Not deleting a live session file. Inspect the recorded process or remove the file manually; '
        + 'the PID may have been reused.');
    }
    const removed = releaseLoadedSession(sess);
    if (!removed && existsSync(sess.__ctx.file)) {
      die(`Session "${sess.session}": the handle changed while stopping; it was not removed.`);
    }
    out({ ok: true, message: 'Stopped' });
    return;
  }

  if (resp.status === 409) {
    // The file points at a different live server; drop the stale handle, not someone else's browser.
    const removed = releaseLoadedSession(sess);
    if (!removed && existsSync(sess.__ctx.file)) {
      die(`Session "${sess.session}": the handle changed while stopping; it was not removed.`);
    }
    die(`Session "${sess.session}" points at a different live server; `
      + (removed ? 'removed the stale entry.' : 'the stale handle is already gone.'));
  }

  let result;
  try {
    result = await resp.json();
  } catch {
    die(`Stop failed: server answered with a non-JSON body (HTTP ${resp.status}). Session file kept.`);
  }
  if (!resp.ok) die(`Stop failed: ${result.error || resp.status}. Session file kept.`);
  out(result);
  releaseLoadedSession(sess);
}
