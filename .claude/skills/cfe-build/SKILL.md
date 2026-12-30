---
name: cfe-build
description: Сборка расширения 1С в .cfe под конкретную (младшую) версию платформы. Используй когда прод/целевая база на другой платформе, чем дев — формат XML-выгрузки привязан к версии платформы и вниз не совместим.
argument-hint: <ExtensionDir> -PlatformVersion 8.5.x [-ConfigFile cfg.cf] [-OutputFile out.cfe]
allowed-tools:
  - Bash
  - Read
  - Glob
---

# /cfe-build — сборка расширения под заданную версию платформы

Собирает `.cfe` той платформой, что стоит на целевом окружении (проде).

## Зачем

Формат сериализации конфигурации привязан к версии платформы: 8.5.1 пишет `version="2.21"`, 8.5.4 — `version="2.22"`. Платформа **не читает** файлы (ни `.cfe`, ни XML), созданные старшей версией. `ConfigurationExtensionCompatibilityMode` — про поведение рантайма, а не про формат файла, и не помогает.

## Пайплайн (что делает скрипт)

1. Создаёт/берёт рабочую файловую ИБ (`-WorkBase`, умолчание `tmp/ib<версия>` текущего каталога — `tmp/` обычно в `.gitignore`)
2. При первой сборке грузит `.cf` основной конфигурации (заимствованные объекты расширения должны что-то видеть); повторно — не нужен
3. Если формат исходников новее целевого — копирует расширение в `<WorkBase>/_extsrc` и снижает `version="X.Y"` во всех `*.xml` (BOM/кодировка сохраняются)
4. `/LoadConfigFromFiles -Extension` → `/UpdateDBCfg` → `/DumpCfg -Extension`

## Команда

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "${CLAUDE_SKILL_DIR}/scripts/cfe-build.ps1" <параметры>
```

### Параметры

| Параметр | Обяз. | Описание |
|----------|:-----:|----------|
| `-ExtensionDir` | да | Каталог XML-исходников расширения |
| `-PlatformVersion` | * | Целевая платформа: `8.5.1` или точная `8.5.1.1529` (ищется в `C:\Program Files\1cv8`) |
| `-V8Path` | * | Прямой путь к bin/1cv8.exe (вместо `-PlatformVersion`) |
| `-ConfigFile` | при 1-й сборке | `.cf` основной конфигурации с прода |
| `-WorkBase` | нет | Рабочая файловая ИБ (умолчание `tmp/ib<версия>`) — переиспользуется |
| `-OutputFile` | нет | Выходной `.cfe` (умолчание `<Имя>_<Версия>.cfe`) |
| `-ExtensionName` | нет | Имя расширения (умолчание — из `Configuration.xml`) |
| `-FormatVersion` | нет | Целевой формат вручную, если платформы нет в карте (`8.5.1→2.21`, `8.5.4→2.22`) |
| `-ForceConfig` | нет | Перезалить `.cf` в существующую базу (сменилась прод-конфигурация) |

`*` — нужен либо `-PlatformVersion`, либо `-V8Path`

## Примеры

```powershell
# Первая сборка под прод 8.5.1 — создаст tmp/ib851 и зальёт .cf
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "${CLAUDE_SKILL_DIR}/scripts/cfe-build.ps1" -ExtensionDir "extensions/MyExt" -PlatformVersion "8.5.1" -ConfigFile "1Cv8.cf" -OutputFile "artifacts/ext/1.0.2.2/MyExt_1.0.2.2.cfe"

# Повторная сборка той же версии — база уже есть, .cf не нужен
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "${CLAUDE_SKILL_DIR}/scripts/cfe-build.ps1" -ExtensionDir "extensions/MyExt" -PlatformVersion "8.5.1" -OutputFile "artifacts/ext/1.0.2.3/MyExt_1.0.2.3.cfe"
```

## Нормальные предупреждения

При даунгрейде платформа отбрасывает свойства формата, которого ещё нет в старой версии (`ActionOnConfigurationObjectMissing`, `DefaultExtensionPropertyCheckAction` и т.п. — новинки 8.5.4). Скрипт считает их и пишет `[info]` — это штатно.

## Ограничения

- Даунгрейд — только атрибут `version`, без пересборки семантики. Если расширение использует конструкции, появившиеся в новом формате (новые виды объектов/свойств), загрузка упадёт — в логе будет явная ошибка.
- Если платформа отсутствует в `FormatMap` и формат неизвестен — передай `-FormatVersion` явно и допиши пару в карту в скрипте.
- `.ps1` редактировать в UTF-8 с BOM — без BOM PowerShell 5.1 ломает кириллицу.
