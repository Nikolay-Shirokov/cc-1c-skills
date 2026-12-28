---
name: template-remove
description: Удалить макет из объекта 1С (обработка, отчёт, справочник, документ и др.)
argument-hint: <ObjectName> <TemplateName>
disable-model-invocation: true
allowed-tools:
  - Bash
  - Read
  - Write
  - Edit
  - Glob
  - Grep
  - AskUserQuestion
---

# /template-remove — Удаление макета

Удаляет макет и убирает его регистрацию из корневого XML объекта.

## Usage

```
/template-remove <ObjectName> <TemplateName>
```

| Параметр     | Обязательный | По умолчанию | Описание                            |
|--------------|:------------:|--------------|-------------------------------------|
| ObjectName   | да           | —            | Имя объекта                         |
| TemplateName | да           | —            | Имя макета для удаления             |
| SrcDir       | нет          | `src`        | Каталог исходников                  |
| Force        | нет          | —            | Удалить при найденных ссылках; внешние ссылки не очищаются и остаются битыми. Только после подтверждения пользователя |

## Команда

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".codex/skills/template-remove/scripts/remove-template.ps1" -ObjectName "<ObjectName>" -TemplateName "<TemplateName>" [-SrcDir "<SrcDir>"] [-Force]
```

## Что удаляется

```
<SrcDir>/<ObjectName>/Templates/<TemplateName>.xml     # Метаданные макета
<SrcDir>/<ObjectName>/Templates/<TemplateName>/         # Каталог макета (рекурсивно)
```

## Что модифицируется

- `<SrcDir>/<ObjectName>.xml` — убирается `<Template>` из `ChildObjects`
- Для ExternalReport/Report: если удалённый макет был указан в `MainDataCompositionSchema` — значение очищается

Проверяются XML-ссылки на макет; вызовы в BSL (`ПолучитьМакет`, `GetTemplate`) не сканируются.

## Подтверждение удаления

1. Запусти скрипт без `-Force`. Он печатает план и проверяет ссылки: без ссылок план выполняется сразу; со ссылками изменения не вносятся, скрипт завершается ошибкой и показывает ссылки.
2. Если скрипт остановился из-за ссылок, покажи пользователю план и весь список ссылок из вывода и спроси, продолжать ли с `-Force`. Перезапускай с `-Force` без вопроса, только если пользователь уже явно согласовал в этой задаче удаление несмотря на ссылки.
3. После запуска с `-Force` перечисли пользователю ссылки, которые скрипт не смог исправить (`unresolved`), если они есть.
