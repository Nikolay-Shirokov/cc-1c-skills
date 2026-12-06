// web-test cli/commands/stop v2.0 — stop the named session's server
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
import { out, die } from '../util.mjs';
import { loadSession, releaseLoadedSession, pidAlive, removeIfUnchanged } from '../session.mjs';

export async function cmdStop(session) {
  const sess = await loadSession(session, {
    allowDisconnected: true,
    allowUnresponsive: true,
    allowDead: true,
    lenientConfig: true,
  });
  // A crash leaves a dead handle; stop is the natural cleanup and must be idempotent.
  if (sess.dead) {
    removeIfUnchanged(sess.__ctx.file, sess.__probe.raw);
    out({
      ok: true,
      message: sess.__probe.kind === 'session-mismatch' ? 'Removed stale session file' : 'Stopped',
    });
    return;
  }
  const headers = sess.token ? { 'x-web-test-token': sess.token } : {};
  try {
    const resp = await fetch(`http://127.0.0.1:${sess.port}/stop`, {
      method: 'POST',
      headers,
      signal: AbortSignal.timeout(30000), // the server bounds its own disconnect at ~20 s
    });
    if (resp.status === 409) {
      // The file points at a different live server; drop the stale handle, not someone else's browser.
      releaseLoadedSession(sess);
      die(`Session "${sess.session}" points at a different live server; removed the stale entry.`);
    }
    const result = await resp.json();
    if (!resp.ok) die(`Stop failed: ${result.error || resp.status}. Session file kept.`);
    out(result);
  } catch {
    // Server may have exited before answering, or be hung. A live process keeps its file:
    // deleting it would lose the only handle to a browser we cannot stop.
    if (pidAlive(sess.pid)) {
      die(`Session "${sess.session}" is held by pid ${sess.pid}, which does not answer. `
        + 'Not deleting a live session file. Inspect or kill it manually.');
    }
    releaseLoadedSession(sess);
    out({ ok: true, message: 'Stopped' });
    return;
  }
  releaseLoadedSession(sess);
}
