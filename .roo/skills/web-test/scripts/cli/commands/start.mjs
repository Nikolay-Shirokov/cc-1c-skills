// web-test cli/commands/start v2.0 — claim a named session, connect, serve requests
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
import http from 'http';
import { randomBytes } from 'crypto';
import * as browser from '../../browser.mjs';
import { out, die, softDeadline } from '../util.mjs';
import {
  resolveSessionContext, takeSessionSlot, releaseSession, writeSessionIfOwned, SessionBusy,
} from '../session-store.mjs';
import { busyMessage } from '../session.mjs';
import { createHandler } from '../server.mjs';
import { connectWeb } from '../../engine/web/pages.mjs';
import { setErrorShotScope } from '../exec-context.mjs';

export async function cmdStart(url, { user, password, session } = {}, web = null) {
  if (!url) die('Usage: node src/run.mjs start <url> [--session=<name>] [--user=<name> [--password=<pwd>]]');

  let ctx;
  try {
    ctx = resolveSessionContext({ flag: session });
  } catch (e) {
    die(e.message);
  }

  const token = randomBytes(16).toString('hex');
  let slot;
  try {
    // Claim before connect: a second start must fail fast, not after 30-60 s of 1C startup.
    slot = await takeSessionSlot(ctx, { token });
  } catch (e) {
    if (e instanceof SessionBusy) die(busyMessage({ ...(e.probe || {}), kind: e.kind }, ctx));
    die(e.message);
  }

  let exiting = false;
  const shutdown = async (code) => {
    if (exiting) return;
    exiting = true;
    await softDeadline(browser.disconnect(), 20000, 'disconnect');
    releaseSession(ctx, { token });
    process.exit(code);
  };
  process.once('SIGINT', () => { void shutdown(0); });
  process.once('SIGTERM', () => { void shutdown(0); });
  // A crash (or a normal exit after /stop) must not leave a handle nobody can use.
  process.on('exit', () => { releaseSession(ctx, { token }); });

  // A startup blocker (no free 1C licence, publication asking for credentials) is a diagnosis,
  // not a crash — connect() already released the seance and closed the browser, so print the
  // message and leave instead of dumping a stack trace that reads like an engine failure.
  let state;
  try {
    state = web ? await connectWeb(url, web) : await browser.connect(url, { user, password });
  } catch (e) {
    releaseSession(ctx, { token });
    die(e.message);
  }

  setErrorShotScope({ dir: ctx.errorShotDir, prefix: ctx.name });

  const httpServer = http.createServer(createHandler({
    session: ctx.name,
    token,
    onStop: () => releaseSession(ctx, { token }),
  }));
  httpServer.on('error', (e) => {
    void (async () => {
      await softDeadline(browser.disconnect(), 20000, 'disconnect');
      releaseSession(ctx, { token });
      die(e.message);
    })();
  });

  httpServer.listen(0, '127.0.0.1', () => {
    const port = httpServer.address().port;
    const record = { ...slot, state: 'ready', port, url, ...(user ? { user } : {}) };
    // The claim must still be ours. A slow connect can outlive a starting record that was
    // removed or taken over; replacing the successor's handle would point the name at this
    // browser and orphan that one. The check and the rename are not one atomic step: a start
    // that claims in between loses its handle and exits at its own check, so the final file
    // stays consistent at the cost of one wasted start.
    let written;
    try {
      written = writeSessionIfOwned(ctx.file, token, record);
    } catch (e) {
      void (async () => {
        await softDeadline(browser.disconnect(), 20000, 'disconnect');
        releaseSession(ctx, { token });
        die(e.message);
      })();
      return;
    }
    if (written !== 'mine') {
      void (async () => {
        await softDeadline(browser.disconnect(), 20000, 'disconnect');
        releaseSession(ctx, { token }); // no-op when the file belongs to someone else
        die(written === 'unknown'
          ? `Session "${ctx.name}": the handle is unreadable; not overwriting it.`
          : `Session "${ctx.name}" is no longer claimed by this start; not overwriting its handle.`);
      })();
      return;
    }
    // This reply carries the user, never the password or the token. The session file
    // carries the token for exec/stop and is written owner-only.
    out({ ok: true, message: 'Browser ready', port, ...(user ? { user } : {}), ...state, session: ctx.name });
  });
}
