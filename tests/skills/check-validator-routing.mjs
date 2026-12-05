#!/usr/bin/env node
// Цели общей карты foreign_validator_hint должны существовать как навыки и совпадать между портами.
// Иначе переименование навыка оставит в диагностике битую навигацию — молча.
import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
const SKILLS = join(ROOT, '.claude', 'skills');
const META = join(SKILLS, 'meta-validate', 'scripts');

function extract(path, header, ps1) {
  const lines = readFileSync(path, 'utf8').split('\n');
  const start = lines.findIndex((l) => l.startsWith(header));
  if (start < 0) throw new Error(`не найдена функция ${header} в ${path}`);
  let end = lines.length;
  if (ps1) {
    const i = lines.findIndex((l, idx) => idx > start && l === '}');
    if (i >= 0) end = i + 1;
  } else {
    for (let i = start + 1; i < lines.length; i++) {
      if (lines[i].trim() && !/^[\s]/.test(lines[i])) {
        end = i;
        break;
      }
    }
  }
  return lines.slice(start, end).join('\n');
}

const ps = extract(join(META, 'meta-validate.ps1'), 'function Get-ForeignValidatorHint($Root) {', true);
const py = extract(join(META, 'meta-validate.py'), 'def foreign_validator_hint(root):', false);
const targetRe = /([a-z][a-z0-9-]*-validate)/g;
const psTargets = new Set([...ps.matchAll(targetRe)].map((m) => m[1]));
const pyTargets = new Set([...py.matchAll(targetRe)].map((m) => m[1]));

const errors = [];
for (const n of psTargets) if (!pyTargets.has(n)) errors.push(`цель ${n} есть в PS1, но нет в PY`);
for (const n of pyTargets) if (!psTargets.has(n)) errors.push(`цель ${n} есть в PY, но нет в PS1`);
const all = [...new Set([...psTargets, ...pyTargets])].sort();
for (const n of all) {
  if (!existsSync(join(SKILLS, n, 'SKILL.md'))) errors.push(`навык ${n} не найден (.claude/skills/${n}/SKILL.md)`);
}

if (errors.length > 0) {
  for (const e of errors) console.error(`ERROR: ${e}`);
  process.exit(1);
}
console.log(`OK — цели маршрутизации существуют и совпадают: ${all.join(', ')}`);
