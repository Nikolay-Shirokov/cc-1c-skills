// web-test core/project-config v1.0 — the project's .v8-project.json, one parser for the skill
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
// The CLI and the recording modules must agree on where the project file is and how it is read.
// Keeping the parser in one place avoids a second, subtly different copy drifting in cli/.
import { readFileSync, statSync } from 'fs';
import { join as pathJoin } from 'path';
import { projectRoot } from './state.mjs';

const cache = new Map(); // resolved file → { mtime, value }
const stripBom = (s) => (s.charCodeAt(0) === 0xFEFF ? s.slice(1) : s);

export function projectConfigPath(dir = projectRoot) {
  return pathJoin(dir, '.v8-project.json');
}

/**
 * { exists, value, error } — a parse error is reported, not swallowed, so callers that depend on
 * a deterministic path can fail loudly. Cached by mtime: a change with the same mtime (coarse
 * filesystems) is not re-read until the mtime moves.
 */
export function readProjectConfigInfo(dir = projectRoot) {
  const file = projectConfigPath(dir);
  let mtime;
  try {
    mtime = statSync(file).mtimeMs;
  } catch {
    return { exists: false, value: {}, error: null };
  }
  const hit = cache.get(file);
  if (hit && hit.mtime === mtime) return { exists: true, value: hit.value, error: null };
  try {
    // Tolerate a BOM: other tools on Windows write it, JSON.parse does not.
    const raw = stripBom(readFileSync(file, 'utf8'));
    const value = JSON.parse(raw) || {};
    cache.set(file, { mtime, value });
    return { exists: true, value, error: null };
  } catch (error) {
    return { exists: true, value: {}, error };
  }
}

/**
 * Parsed config, {} when absent or unreadable. The recording path calls this often (every slide,
 * every caption) and must not fail because of an unrelated typo in the project file.
 */
export function readProjectConfig(dir = projectRoot) {
  return readProjectConfigInfo(dir).value;
}
