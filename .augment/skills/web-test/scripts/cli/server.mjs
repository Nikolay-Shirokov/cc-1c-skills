// web-test cli/server v2.0 — HTTP server для exec/shot/stop/status в процессе start
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
import * as browser from '../browser.mjs';
import { json, readBody, softDeadline } from './util.mjs';
import { executeScript } from './exec-context.mjs';

const TOKEN_HEADER = 'x-web-test-token';

/**
 * One handler per start process. The session token is the handle identity: a client whose file
 * points at another live server cannot execute here. /status stays reachable without it (it
 * answers liveness) but reveals only whether the presented token matches, never the token.
 */
export function createHandler({ session, token, onStop }) {
  const authorized = (req) => req.headers[TOKEN_HEADER] === token;
  const deny = (req, res) => {
    req.resume(); // drain the body so a large /exec reads the 409 instead of ECONNRESET
    json(res, { ok: false, error: 'session-mismatch', session }, 409);
  };
  // One script at a time: executeScript swaps global console/page/recorder state, so two
  // concurrent runs would interleave. The client --timeout is only an HTTP bound.
  let execBusy = false;
  const busy = (res) => json(res, { ok: false, error: 'session-busy', session }, 409);

  return async function handleRequest(req, res) {
    try {
      if (req.method === 'POST' && req.url === '/exec') {
        if (!authorized(req)) return deny(req, res);
        // Read the body before taking the busy flag: a stalled upload must not hold the session.
        const code = await readBody(req);
        if (execBusy) return busy(res);
        execBusy = true;
        try {
          const noRecord = req.headers['x-no-record'] === '1';
          const result = await executeScript(code, { noRecord });
          // The client may have timed out and destroyed the response mid-script.
          if (!res.destroyed && !res.writableEnded) json(res, result);
        } finally {
          execBusy = false;
        }

      } else if (req.method === 'GET' && req.url === '/shot') {
        if (!authorized(req)) return deny(req, res);
        const png = await browser.screenshot();
        res.writeHead(200, { 'Content-Type': 'image/png' });
        res.end(png);

      } else if (req.method === 'POST' && req.url === '/stop') {
        if (!authorized(req)) return deny(req, res);
        // Release the handle before answering: a client that gets 200 may immediately start
        // a session with the same name. Bound the disconnect like the signal path in start.
        await softDeadline(browser.disconnect(), 20000, 'disconnect');
        try { onStop(); } catch { /* the file is a handle, not a reason to fail the stop */ }
        // A client abort must not leave this one-shot server alive after the handle is gone:
        // exit on close, with a fallback timer in case the response never emits it.
        let exited = false;
        const done = () => { if (exited) return; exited = true; process.exit(0); };
        res.on('close', done);
        const fallback = setTimeout(done, 1000);
        fallback.unref?.();
        try { json(res, { ok: true, message: 'Stopping' }); } catch { done(); }

      } else if (req.method === 'GET' && req.url === '/status') {
        json(res, {
          ok: true,
          connected: browser.isConnected(),
          session,
          tokenOk: req.headers[TOKEN_HEADER] === token,
        });

      } else {
        res.writeHead(404);
        res.end('Not found');
      }
    } catch (e) {
      json(res, { ok: false, error: e.message }, 500);
    }
  };
}
