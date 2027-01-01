---
name: db-compare-cfg
description: Сравнение двух конфигураций 1С пакетным режимом Конфигуратора и получение отчёта о различиях. Используй для сравнения основной конфигурации, конфигурации БД, поставщика, расширений, файлов CF/CFE и версий хранилища.
argument-hint: "[database] -FirstConfigurationType <type> -SecondConfigurationType <type>"
allowed-tools:
  - Bash
  - Read
  - Glob
  - AskUserQuestion
---

# /db-compare-cfg — Сравнение конфигураций

Сравнивает две конфигурации командой пакетного Конфигуратора `/CompareCfg` и сохраняет отчёт в TXT или MXL. Навык не меняет конфигурацию и не загружает отчёт в базу.

## Usage

```
/db-compare-cfg dev -FirstConfigurationType MainConfiguration -SecondConfigurationType File -SecondFile "build/vendor.cf"
/db-compare-cfg dev -FirstConfigurationType MainConfiguration -SecondConfigurationType DBConfiguration -ReportType Brief
/db-compare-cfg dev -FirstConfigurationType MainConfiguration -SecondConfigurationType File -SecondFile "build/extension.cfe" -ReportFormat mxl -ReportFile "build/compare.mxl"
/db-compare-cfg dev -FirstConfigurationType File -FirstFile "old.cf" -SecondConfigurationType File -SecondFile "new.cf" -MappingRule ByObjectIDs -Mode Objects
```

## Разрешение базы и платформы

Используй общий алгоритм `db-*` из [docs/db-guide.md](../../../docs/db-guide.md#разрешение-базы):

1. Если пользователь указал путь или серверную базу — используй эти параметры напрямую.
2. Если указал имя базы — найди запись в `.v8-project.json` по `id`, затем `aliases`, затем `name`.
3. Если имя не указано — сопоставь текущую Git-ветку с `databases[].branches`; затем используй `default`.
4. Если база не найдена, задай вопрос, не угадывая подключение.

Передай скрипту `-InfoBasePath` либо пару `-InfoBaseServer` и `-InfoBaseRef`. Путь `v8path`, пользователь и пароль из записи найденной базы используются по умолчанию; явные `-V8Path`, `-UserName` и `-Password` имеют приоритет. Если путь платформы не задан, скрипт ищет установленный `1cv8.exe`. Для сравнения версий из хранилища параметры берутся из `databases[].repository`; для `ExtensionConfigurationRepository` укажи `-Extension`, тогда используются настройки соответствующей записи `databases[].extensions[].repository`. Настройки можно переопределить через `-RepositoryPath`, `-RepositoryUser` и `-RepositoryPassword`.

Для сравнения нужен пакетный **Конфигуратор `1cv8.exe`**. `ibcmd` не поддерживает `/CompareCfg`; если `v8path` указывает на `ibcmd.exe`, навык остановится с ошибкой.

## Типы сравниваемых конфигураций

Для каждой стороны обязательно укажи `-FirstConfigurationType` и `-SecondConfigurationType`.

| Тип | Дополнительный параметр |
|---|---|
| `MainConfiguration` | нет |
| `DBConfiguration` | нет |
| `VendorConfiguration` | `-FirstName` / `-SecondName` — имя конфигурации поставщика |
| `ExtensionConfiguration` | `-FirstName` / `-SecondName` — имя расширения |
| `ExtensionDBConfiguration` | `-FirstName` / `-SecondName` — имя расширения в базе |
| `ConfigurationRepository` | `-FirstVersion` / `-SecondVersion` |
| `ExtensionConfigurationRepository` | `-FirstVersion` / `-SecondVersion` |
| `File` | `-FirstFile` / `-SecondFile` — путь к CF или CFE |

Не передавай лишние параметры стороны. Файлы и файл со списком объектов проверяются до запуска Конфигуратора.

## Параметры скрипта

| Параметр | Описание |
|---|---|
| `-V8Path` | Каталог `bin` или полный путь к `1cv8.exe` |
| `-InfoBasePath` | Файловая информационная база |
| `-InfoBaseServer` + `-InfoBaseRef` | Сервер и имя серверной базы |
| `-UserName`, `-Password` | Учётные данные информационной базы |
| `-RepositoryPath`, `-RepositoryUser`, `-RepositoryPassword` | Подключение к хранилищу; по умолчанию — из `repository` базы или `extensions[].repository` |
| `-Extension` | Имя расширения при сравнении с `ExtensionConfigurationRepository` |
| `-FirstConfigurationType`, `-SecondConfigurationType` | Типы сравниваемых конфигураций |
| `-FirstName`, `-SecondName` | Имена конфигурации поставщика или расширения |
| `-FirstFile`, `-SecondFile` | CF/CFE-файлы для соответствующей стороны |
| `-FirstVersion`, `-SecondVersion` | Версии конфигурации в хранилище |
| `-MappingRule` | `ByObjectNames` или `ByObjectIDs`; по умолчанию правило платформы |
| `-Objects` | Путь к XML-файлу со списком объектов для сравнения |
| `-ReportType` | `Brief` или `Full` (по умолчанию `Full`) |
| `-ReportFormat` | `txt` или `mxl` (по умолчанию `txt`) |
| `-ReportFile` | Путь к отчёту; без параметра создаётся файл во временном каталоге ОС |
| `-Mode` | Глубина анализа отчёта моделью: `Summary`, `Objects` или `Full` |
| `-IncludeChangedObjects` | Включить изменённые подчинённые объекты |
| `-IncludeDeletedObjects` | Включить удалённые подчинённые объекты |
| `-IncludeAddedObjects` | Включить добавленные подчинённые объекты |
| `-AdditionalV8Arguments` | Дополнительные аргументы Конфигуратора |

Имя пользователя передаётся обычной строкой. Пароль может быть литералом или ссылкой `secret://provider/ref`: встроенный `env` читает переменную окружения, остальные зарегистрированные провайдеры берутся из пользовательского `secrets.json`. Нераспознанные ссылки остаются литеральными значениями. Ссылки поддерживаются для паролей базы и хранилища; для `-UserName` и `-RepositoryUser` они запрещены. Формат и расположение конфигурации описаны в [docs/secret-providers.md](../../../docs/secret-providers.md). Настройка проекта `secureCommandLine` учитывается: команда целиком передаётся через приватный `/@`-файл.

`-AdditionalV8Arguments` не может переопределять параметры подключения, `/CompareCfg`, `/Out` и параметры запуска, которыми управляет скрипт.

## Как читать отчёт

Параметр `-Mode` не меняет формат, который генерирует Конфигуратор. Он задаёт глубину анализа файла:

- `Summary` — общий итог и наиболее существенные расхождения.
- `Objects` — перечень добавленных, удалённых и изменённых объектов без подробного разбора модулей и свойств.
- `Full` — полный разбор отчёта, включая подробности изменений.

Для TXT прочитай файл `Report:` целиком либо по частям. Для MXL используй навык анализа табличных документов. Не делай выводов по одной строке лога, если сам отчёт ещё не прочитан.

Путь `-ReportFile` не должен совпадать с `-FirstFile`, `-SecondFile` или `-Objects`; существующий файл отчёта удаляется перед сравнением, чтобы не принять старый отчёт за новый.

Код возврата `0` сам по себе недостаточен: скрипт дополнительно проверяет, что Конфигуратор создал непустой файл отчёта. Лог пакетного режима сохраняется отдельно от отчёта.

## Примеры

Сравнить конфигурацию базы с файлом поставщика:

```powershell
powershell.exe -NoProfile -File "${CLAUDE_SKILL_DIR}/scripts/db-compare-cfg.ps1" -InfoBasePath "C:\Bases\Dev" -FirstConfigurationType MainConfiguration -SecondConfigurationType File -SecondFile "C:\Releases\vendor.cf" -ReportType Full -ReportFormat txt -Mode Objects
```

Сравнить два CF-файла по идентификаторам объектов:

```powershell
powershell.exe -NoProfile -File "${CLAUDE_SKILL_DIR}/scripts/db-compare-cfg.ps1" -InfoBasePath "C:\Bases\Dev" -FirstConfigurationType File -FirstFile "C:\Releases\old.cf" -SecondConfigurationType File -SecondFile "C:\Releases\new.cf" -MappingRule ByObjectIDs -ReportFile "C:\Reports\compare.txt"
```
