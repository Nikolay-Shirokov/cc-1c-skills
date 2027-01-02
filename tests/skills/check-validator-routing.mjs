#!/usr/bin/env node
// Цели общей карты foreign_validator_hint должны существовать как навыки, а пары
// «семейство → навык» — совпадать между портами. Иначе переименование навыка или
// перепутанная строка карты оставят в диагностике битую навигацию — молча.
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

function pairs(text, re) {
  const out = new Map();
  for (const m of text.matchAll(re)) out.set(m[1].toLowerCase(), [m[2], m[3]]);
  return out;
}

function psMap(body, name) {
  const block = new RegExp(`\\$${name}\\s*=\\s*@\\{([\\s\\S]*?)\\n\\s*\\}`).exec(body);
  if (!block) throw new Error(`не найдена карта $${name}`);
  return pairs(block[1], /"([^"]+)"\s*=\s*@\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*\)/g);
}

function pyMap(body, name) {
  const block = new RegExp(`${name}\\s*=\\s*\\{([\\s\\S]*?)\\n\\s*\\}`).exec(body);
  if (!block) throw new Error(`не найдена карта ${name}`);
  return pairs(block[1], /"([^"]+)"\s*:\s*\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*\)/g);
}

const ps = extract(join(META, 'meta-validate.ps1'), 'function Get-ForeignValidatorHint($Root, $Path) {', true);
const py = extract(join(META, 'meta-validate.py'), 'def foreign_validator_hint(root, path=None):', false);

// 1. Все цели в теле функции (включая ветки Configuration/document) существуют как навыки.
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

// 2. Пары «семейство → навык» в картах должны совпадать, а не только набор имён.
function compare(label, a, b) {
  for (const key of [...new Set([...a.keys(), ...b.keys()])].sort()) {
    const va = a.get(key);
    const vb = b.get(key);
    if (!va) errors.push(`${label}['${key}'] есть в PY, нет в PS1`);
    else if (!vb) errors.push(`${label}['${key}'] есть в PS1, нет в PY`);
    else if (va[0] !== vb[0] || va[1] !== vb[1]) {
      errors.push(`${label}['${key}']: PS1=(${va[0]}, ${va[1]}) vs PY=(${vb[0]}, ${vb[1]})`);
    }
  }
}
compare('type_hints', psMap(ps, 'typeHints'), pyMap(py, 'type_hints'));
compare('root_hints', psMap(ps, 'rootHints'), pyMap(py, 'root_hints'));

if (errors.length > 0) {
  for (const e of errors) console.error(`ERROR: ${e}`);
  process.exit(1);
}
console.log(`OK — цели маршрутизации существуют, карты совпадают: ${all.join(', ')}`);
