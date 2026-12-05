#!/usr/bin/env node
// Прогон всех гардов-инвариантов одной командой. Гарды не входят в snapshot-прогон runner.mjs:
// они проверяют не вывод навыков, а инварианты исходников. Выход 1, если упал хотя бы один.
// Запуск: node tests/skills/check-all.mjs
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));

const GUARDS = [
  ['check-enum-drift.mjs', 'allowlist-и перечислений: meta-compile ↔ meta-validate ↔ meta-edit'],
  ['check-type-synonyms.mjs', 'словари типов: meta-edit не противоречит meta-compile'],
  ['check-uuid-invariant.mjs', 'сохранение uuid объекта и сущностей при правке'],
  ['check-minimal-diff.mjs', 'правка роли и формы: диф только там, где просили'],
  ['check-inline-drift.mjs', 'общие inline-реализации: копии совпадают с эталонами'],
  ['check-validator-routing.mjs', 'маршрутизация валидаторов: цели существуют и совпадают между портами'],
  ['check-ps-define-before-call.mjs', 'порядок в .ps1: функция объявлена выше точки вызова'],
  ['check-type-maps.mjs', 'карты типов метаданных: согласованы со спецификацией'],
  ['check-typeset-coverage.mjs', 'имена типов: вывод meta-info замыкается на вход meta-compile'],
  ['check-format-versions.mjs', 'проверенный диапазон версий формата: согласован со спецификацией'],
  ['check-form-purposes.mjs', 'назначения форм в form-add: согласованы со спецификацией и между портами'],
  ['check-cfe-prop-lists.mjs', 'группы свойств заимствованного: cfe-borrow и cfe-validate, оба порта'],
  ['check-object-child-order.mjs', 'канон групп ChildObjects объекта: порты, спецификация и XSD согласованы'],
  ['check-positional-binding.mjs', 'read-only навыки: позиционным остаётся только путь ко входу'],
  ['check-agent-portability.mjs', 'исходники навыков: без привязки к конкретному AI-агенту'],
  ['check-error-streams.mjs', 'сообщения об ошибках: один и тот же поток в обоих портах'],
  ['check-nonascii-fs.mjs', 'fsutil: удаление и копирование держат не-ASCII пути, копии не разошлись'],
  ['check-switch-install.mjs', 'switch.py: обновление и --undo не трогают сторонние навыки'],
  ['check-ps-portability.mjs', '.ps1: без $env:TEMP и Write-Output -NoEnumerate, необработанная ошибка у db-*/epf-* даёт код 1'],
  ['check-py-undefined-names.mjs', '.py: все имена разрешаются — без NameError в непокрытых ветках'],
  ['check-py-fstring-compat.mjs', '.py: f-строки разбираются на Python 3.9+ — без кавычек PEP 701 внутри {…}'],
];

let failed = 0;
for (const [script, title] of GUARDS) {
  console.log(`\n${'='.repeat(70)}\n${script} — ${title}\n${'='.repeat(70)}`);
  const r = spawnSync(process.execPath, [join(HERE, script)], { stdio: 'inherit' });
  if (r.status !== 0) failed++;
}

console.log(`\n${'='.repeat(70)}`);
console.log(failed === 0
  ? `OK — все гарды прошли (${GUARDS.length}).`
  : `${failed} из ${GUARDS.length} гардов упали.`);
process.exit(failed ? 1 : 0);
