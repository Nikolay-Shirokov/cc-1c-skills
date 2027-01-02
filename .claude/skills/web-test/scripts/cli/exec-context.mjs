// web-test cli/exec-context v1.5 — buildContext + executeScript для run/exec/test
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
import { mkdirSync, readFileSync, writeFileSync } from 'fs';
import { resolve, dirname } from 'path';
import { fileURLToPath } from 'url';
import * as browser from '../browser.mjs';
import { resetSlideRun } from '../engine/recording/slides/index.mjs';
import { anchorLocator } from '../engine/recording/anchors.mjs';
import { elapsed, slugify, withDeadline, softDeadline, DeadlineError } from './util.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const DEFAULT_ERROR_SHOT_PATH = resolve(__dirname, '..', '..', 'error-shot.png');

// Where 1C-error screenshots go. Unconfigured calls fall back to a fixed file; start/run set
// a scoped directory; cmdTest points them at reportDir (or disables them entirely).
let errorShotDir = null;
let errorShotPrefix = null;
let errorShotSeq = 0;
let errorShotsDisabled = false;

/** `test` contract: one directory, names stay `onec-error-<n>-<slug>.png`. */
export function setErrorShotDir(dir) {
  errorShotDir = dir;
  errorShotPrefix = null;
  errorShotSeq = 0;
  errorShotsDisabled = false;
}

/** `start`/`run`: a directory plus an owner prefix, so parallel sessions do not overwrite. */
export function setErrorShotScope({ dir, prefix, disabled = false } = {}) {
  errorShotDir = dir || null;
  errorShotPrefix = prefix || null;
  errorShotSeq = 0;
  errorShotsDisabled = !!disabled;
}

/** `test --screenshot=off`: never take or write an error screenshot. */
export function setErrorShotsDisabled(disabled = true) {
  errorShotsDisabled = !!disabled;
}

export function nextErrorShotPath(label) {
  if (errorShotsDisabled) return null;
  const slug = slugify(label || 'shot');
  if (!errorShotDir) return DEFAULT_ERROR_SHOT_PATH;
  mkdirSync(errorShotDir, { recursive: true }); // lazy: no directory until an error happens
  if (errorShotPrefix) {
    return resolve(errorShotDir, `error-${errorShotPrefix}-${++errorShotSeq}-${slug}.png`);
  }
  return resolve(errorShotDir, `onec-error-${++errorShotSeq}-${slug}.png`);
}

/**
 * Build a per-context wrapper: same shape as buildContext output, but every call
 * is prefixed with `setActiveContext(name)` so the test can interleave actions
 * across contexts (`ctx.a.click(...); ctx.b.click(...)`).
 */
export function buildScopedContext(name) {
  const inner = buildContext({ noRecord: false });
  const scoped = {};
  for (const [k, v] of Object.entries(inner)) {
    if (typeof v === 'function') {
      scoped[k] = async (...args) => {
        await browser.setActiveContext(name);
        return v(...args);
      };
    } else {
      scoped[k] = v;
    }
  }
  return scoped;
}

export function buildContext({ noRecord = false } = {}) {
  const ctx = {};
  for (const [k, v] of Object.entries(browser)) {
    if (k !== 'default') ctx[k] = v;
  }
  ctx.writeFileSync = writeFileSync;
  ctx.readFileSync = readFileSync;

  // --no-record: stub recording/narration functions to return safe defaults
  if (noRecord) {
    const noop = async () => {};
    ctx.startRecording = noop;
    ctx.stopRecording = async () => ({ file: null, duration: 0, size: 0 });
    ctx.addNarration = async () => ({ file: null, duration: 0, size: 0, captions: 0 });
    for (const fn of ['showCaption', 'hideCaption']) {
      ctx[fn] = noop;
    }
    // no voice, but the words are checked as in the recording (a wrong anchor must not wait for the real run)
    ctx.speak = async (text) => {
      if (typeof text !== 'string' || !text.trim()) throw new Error('speak: the phrase to say (a non-empty string)');
      const next = anchorLocator(text);
      let n = 0;
      return { seconds: 0, at: async (x) => { next(x, `speak at ${++n}`); return { t: 0, by: 'estimate', late: 0 }; } };
    };
    ctx.isRecording = () => false;
    ctx.getCaptions = () => [];
    // slides are still drawn (the page state matters for debugging), without TTS and with short holds
    ctx.showSlide = (spec, opts = {}) => browser.showSlide(spec, { ...opts, fast: 0.3 });
    ctx.prepareSlides = (specs, opts = {}) => browser.prepareSlides(specs, { ...opts, validateOnly: true });
  }

  // Wrap action functions to auto-detect 1C errors (modal, balloon)
  // and stop execution immediately with diagnostic info
  const ACTION_FNS = [
    'clickElement', 'fillFields', 'fillField', 'selectValue', 'fillTableRow',
    'deleteTableRow', 'openCommand', 'navigateSection', 'navigateLink', 'openFile',
    'closeForm', 'filterList', 'unfilterList'
  ];
  for (const name of ACTION_FNS) {
    if (typeof ctx[name] !== 'function') continue;
    const orig = ctx[name];
    ctx[name] = async (...args) => {
      const result = await orig(...args);
      const errors = result?.errors;
      if (errors?.modal || errors?.balloon) {
        // Screenshot while the error modal is still visible (before fetchErrorStack closes it)
        let errorShot;
        if (!errorShotsDisabled) {
          try {
            const png = await ctx.screenshot();
            errorShot = nextErrorShotPath(name);
            writeFileSync(errorShot, png);
          } catch {}
        }
        // Try to fetch call stack for modal errors before throwing
        let stack = null;
        if (errors?.modal && typeof ctx.fetchErrorStack === 'function') {
          try {
            stack = await ctx.fetchErrorStack(errors.modal.formNum, errors.modal.hasReport);
          } catch { /* don't fail if stack fetch fails */ }
        }
        const msg = errors.modal?.message || errors.balloon?.message || 'Unknown 1C error';
        const err = new Error(msg);
        err.onecError = { step: name, args, errors, formState: result, stack, screenshot: errorShot };
        throw err;
      }
      return result;
    };
  }

  return ctx;
}

export async function executeScript(code, { noRecord, timeoutMs } = {}) {
  const output = [];
  const origLog = console.log;
  const origErr = console.error;
  console.log = (...a) => output.push(a.map(String).join(' '));
  console.error = (...a) => output.push('[ERR] ' + a.map(String).join(' '));

  const t0 = Date.now();
  try {
    resetSlideRun();   // slide numbers (theme.frame) start over with every script
    const ctx = buildContext({ noRecord });

    // Normalize Windows backslash paths to prevent JS parse errors
    // (e.g. C:\Users\... → \u triggers "Invalid Unicode escape sequence")
    code = code.replace(/[A-Za-z]:\\[^\s'"`;\n)}\]]+/g, m => m.replace(/\\/g, '/'));

    const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
    const fn = new AsyncFunction(...Object.keys(ctx), code);
    const run = fn(...Object.values(ctx));
    // The deadline only stops waiting — a hung call keeps running until the caller tears the
    // browser down (cmdRun disconnects right after).
    await (timeoutMs ? withDeadline(run, timeoutMs, 'script') : run);

    console.log = origLog;
    console.error = origErr;
    return { ok: true, output: output.join('\n'), elapsed: elapsed(t0) };
  } catch (e) {
    if (e instanceof DeadlineError) {
      // The timed-out script keeps running through the teardown; its logs must not reach stdout,
      // which carries the JSON result alone.
      const toStderr = (prefix) => (...a) => process.stderr.write(prefix + a.map(String).join(' ') + '\n');
      console.log = toStderr('[after timeout] ');
      console.error = toStderr('[after timeout][ERR] ');
    } else {
      console.log = origLog;
      console.error = origErr;
    }

    // Auto-stop recording if active (prevents "Already recording" on next exec).
    // Bounded: after a script timeout the renderer may be the thing that hangs.
    if (browser.isRecording()) {
      await softDeadline(browser.stopRecording(), 40000, 'stopRecording');
    }

    // Error screenshot (skip if already taken before fetchErrorStack closed the modal)
    let shotFile = e.onecError?.screenshot;
    if (!shotFile && !errorShotsDisabled) {
      const shot = await softDeadline(browser.screenshot(), 5000, 'screenshot');
      if (shot.ok) {
        try {
          shotFile = nextErrorShotPath('script');
          writeFileSync(shotFile, shot.value);
        } catch { shotFile = undefined; }
      }
    }

    const timedOut = e instanceof DeadlineError;
    const error = timedOut ? `Script timed out after ${e.ms}ms (--timeout)` : e.message;
    const result = { ok: false, error, output: output.join('\n'), screenshot: shotFile, elapsed: elapsed(t0) };
    if (timedOut) result.timedOut = true;

    // Enrich with 1C error context if available
    if (e.onecError) {
      result.step = e.onecError.step;
      result.stepArgs = e.onecError.args;
      result.onecErrors = e.onecError.errors;
      result.formState = e.onecError.formState;
      if (e.onecError.stack) result.stack = e.onecError.stack;
    }

    return result;
  }
}
