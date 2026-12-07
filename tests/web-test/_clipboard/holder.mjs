// web-test _clipboard/holder — child that holds the clipboard lock for contention tests
// Source: https://github.com/Nikolay-Shirokov/cc-1c-skills
//
//   node holder.mjs <lockPath> <holdMs> [crash]
//
// Prints "held" once the lock is ours; with `crash` exits without releasing.
import { dirname, resolve } from 'path';
import { fileURLToPath } from 'url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO = resolve(__dirname, '../../..');
const { acquireClipboardLock } = await import(
  'file:///' + resolve(REPO, '.claude/skills/web-test/scripts/engine/core/clipboard-lock.mjs').replace(/\\/g, '/')
);

const [lockPath, holdMsRaw, mode] = process.argv.slice(2);
try {
  const release = await acquireClipboardLock({ path: lockPath, timeoutMs: 5000 });
  process.stdout.write('held\n', () => {
    if (mode === 'crash') process.exit(0); // leave the lock behind for crash recovery
    setTimeout(() => { release(); process.exit(0); }, Number(holdMsRaw) || 0);
  });
} catch (e) {
  process.stderr.write(`${e.message}\n`);
  process.exit(1);
}
