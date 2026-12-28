// web-test cli/commands/sessions v1.0 — list live sessions in the project's state dir
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
import { basename, join } from 'path';
import { out, die } from '../util.mjs';
import { configWarning, publicSession } from '../session.mjs';
import {
  DEFAULT_SESSION,
  LEGACY_SESSION_FILE,
  listSessionFiles,
  probeSessionFile,
  removeIfUnchanged,
  resolveStateDir,
} from '../session-store.mjs';

function stateOf(kind) {
  if (kind === 'starting-live' || kind === 'initializing') return 'starting';
  if (kind === 'running') return 'ready';
  if (kind === 'browser-disconnected') return 'disconnected';
  if (kind === 'unresponsive-live') return 'unresponsive';
  if (kind === 'session-mismatch') return 'mismatch';
  return kind;
}

export async function cmdSessions() {
  let state;
  try {
    state = resolveStateDir({ lenientConfig: true });
  } catch (e) {
    die(e.message);
  }
  const { stateDir, stateDirSource, configError } = state;
  const warning = configWarning({ configError, stateDir });
  if (warning) process.stderr.write(warning);
  const files = listSessionFiles(join(stateDir, 'sessions'));

  const probes = await Promise.all(files.map(file =>
    probeSessionFile(file, { expectedSession: basename(file, '.json') })));

  const live = [];
  let liveDefault = false;
  for (const probe of probes) {
    if (probe.kind === 'missing') continue;
    if (probe.kind === 'stale' || probe.kind === 'invalid') {
      removeIfUnchanged(probe.file, probe.raw);
      continue;
    }
    // The file name is the actionable handle; `recordedSession` exposes a conflicting identity.
    const name = basename(probe.file, '.json');
    const recorded = probe.data?.session;
    if (name === DEFAULT_SESSION
      && ['running', 'browser-disconnected', 'starting-live'].includes(probe.kind)) {
      liveDefault = true;
    }
    live.push({
      session: name,
      state: stateOf(probe.kind),
      ...publicSession(probe.data, { includePort: false }),
      ...(recorded && recorded !== name ? { recordedSession: recorded } : {}),
      ...(probe.legacy ? { legacy: true } : {}),
    });
  }

  // The old-format file lives in the skill copy; list it when it is still live so an
  // update cannot hide an orphan behind the new default.
  const legacy = await probeSessionFile(LEGACY_SESSION_FILE, { expectedSession: DEFAULT_SESSION });
  if (['running', 'browser-disconnected', 'unresponsive-live'].includes(legacy.kind)) {
    live.push({
      session: DEFAULT_SESSION,
      state: stateOf(legacy.kind),
      ...publicSession(legacy.data, { includePort: false }),
      legacy: true,
      ...(liveDefault ? { superseded: true } : {}),
    });
  } else if (['stale', 'invalid', 'session-mismatch'].includes(legacy.kind)) {
    removeIfUnchanged(LEGACY_SESSION_FILE, legacy.raw);
  }

  live.sort((a, b) => a.session.localeCompare(b.session)
    || Number(Boolean(a.legacy)) - Number(Boolean(b.legacy)));
  out({ ok: true, stateDir, stateDirSource, sessions: live });
}
