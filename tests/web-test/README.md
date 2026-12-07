# Регресс-тесты web-test

E2E-тесты движка `web-test` (Playwright + изолированная синтетическая БД 1С), запускаются через `node .claude/skills/web-test/scripts/run.mjs test`.

## Запуск

```bash
# Полный регресс (фикстура _hang/ в него не входит — см. ниже)
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/

# Один файл
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/02-crud.test.mjs

# Несколько файлов (позиционные = пути к тестам, можно сколько угодно)
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/04-selectvalue.test.mjs tests/web-test/11-report.test.mjs

# Несколько по фильтру тегов
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/ --tags=table,smoke

# По regex имени теста
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/ --grep=multi
```

URL не передаём позиционно — берётся из `webtest.config.mjs` (`contexts.a.url` = `http://localhost:9191/webtest-runner/ru_RU`). Переопределить можно флагом `--url=<url>`.

Exit code: 0 = все прошли, 1 = есть падения, 2 = сработал `--global-timeout` (отчёт записан, сеансы освобождены), 3 = зависло само сворачивание, 5 = выполнять нечего (фильтры ни с чем не совпали или вся выборка `skip`; хуки не загружаются, стенд не трогается).

## CLI флаги runner'а

| Флаг | Описание |
|---|---|
| `--url=URL` | Переопределить базовый URL (по умолчанию — из `webtest.config.mjs`) |
| `--tags=A,B` | Запустить только тесты с одним из тегов |
| `--grep=regex` | Фильтр по имени теста |
| `--bail` | Остановиться на первой ошибке |
| `--retry=N` | Перепрогон упавших тестов N раз |
| `--timeout=ms` | Таймаут одного теста (default 30000) |
| `--global-timeout=ms` | Потолок на весь прогон; по истечении — отчёт, освобождение сеансов, выход с кодом 2 |
| `--report=path` | Сохранить машинный отчёт в файл |
| `--report=-` | Машинный отчёт в stdout (прогресс → stderr) |
| `--format=json\|allure\|junit` | Формат отчёта |
| `--report-dir=path` | Корень для Allure/JUnit артефактов |
| `--screenshot=on-failure\|every-step\|off` | Когда снимать скриншоты |
| `--record` | Включить запись MP4 (CDP screencast → ffmpeg) |

## Опции стенда (после `--`)

`_hooks.mjs` поднимает изолированный стенд (Apache на `:9191`, своя БД, отдельный набор EPF). По умолчанию работает в smart-режиме: пересборка только когда поменялся `config-hash` / `epf-hash`. Принудительно — через флаги после `--`:

```bash
# Принудительно пересобрать XML + БД + EPF
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/ -- --rebuild-stand

# Точечно — только пересобрать БД из существующего XML (свежая синтетика)
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/ -- --reload-data

# Только пересобрать XML (когда хочется новой конфигурации)
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/ -- --rebuild-config

# Только EPF (внешние обработки для openFile)
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/ -- --rebuild-epf
```

| Флаг | Что делает |
|---|---|
| `--rebuild-stand` | Эквивалент всех трёх ниже |
| `--rebuild-config` | XML-исходники + БД |
| `--reload-data` | Только БД (drop+create+load+update) |
| `--rebuild-epf` | Только EPF-обработки |

## Когда пересобирать стенд

**Warm-старт (~200 ms):** lockfile + probe Apache, БД жива, EPF на диске — ничего не делаем.

**Триггеры авто-пересборки** (без флагов):
- Изменился `config-hash` синтетической XML — пересобирается конфигурация + БД.
- Изменился `epf-hash` исходников EPF — пересобираются EPF.

**Когда нужен `--rebuild-stand` вручную:**
- БД накопила «мусорных» данных от write-сценариев. `15-multi-context-handover` создаёт нового Контрагента каждый прогон с unique-именем — со временем `02-crud` начнёт падать (Контрагент `ООО Север` уезжает за `maxRows=20`).
- Подозрение что Apache держит зависший процесс — `--rebuild-stand` делает `web-stop` + `web-publish`.

## Конфигурация

`tests/web-test/webtest.config.mjs` задаёт:
- **`contexts.a` / `contexts.b` / `contexts.c`** — независимые 1C-сеансы (разные cookies) на той же URL. `a`,`b` — два «пользователя» мультиконтекст-тестов; `c` задействован только `14-multi-context-routing` и служит топливом для проверки вытеснения пула.
- **`defaultContext: 'a'`** — большинство тестов работают в одном контексте.
- **`isolation: 'tab'`** — вкладки в одном окне (default). Альтернатива `'window'` — отдельный BrowserContext (полная изоляция cookies).
- **`deadlines: {...}`** — бюджеты служебных операций (сброс состояния, закрытие контекста, скриншот…).
  Дефолты рассчитаны на лёгкий стенд; здесь не переопределяются. Если в выводе появились строки
  `! resetState(a): timed out after Nms` — стенд стал тяжелее бюджета, поднимай ключ, а не терпи:
  пробой сброса прерывает контекст (следующий тест получит чистый ценой перезапуска).
- **`maxContexts: 2` / `contextPolicy: 'reuse'` / `pinnedContexts: []`** — дай-фуд управления пулом лицензий. Лимит 2 одновременных сеанса: на границе `14 (c) → 15 (a,b)` раннер автоматически вытесняет LRU-контекст `c` (проверяется первым шагом `15-multi-context-handover`). Благодаря лимиту 3 контекста никогда не живут одновременно.

## Env переменные

| Переменная | Значение |
|---|---|
| `WEB_TEST_PRESERVE_CLIPBOARD=0` | Отключить save/restore буфера обмена вокруг `pasteText` |
| `WEB_TEST_USER` / `WEB_TEST_PASSWORD` | Логин для `start`/`run`; флаг важнее, env очищается до запуска браузера |
| `CC_1C_SKILLS_SECRETS_CONFIG` | Абсолютный путь к пользовательскому конфигу провайдеров `secret://` |
| `WEBTEST_HOOKS_RUNTIME=python` | Использовать py-версии скиллов вместо ps1 (для не-Windows) |

## Фикстура зависания — `_hang/`

Не часть регресса, а **ручная проверка прерывания зависшего теста**. `_`-префикс держит её вне обычного
прогона: `walk()` в `discover.mjs` пропускает `_`-записи внутри каталога, но явно переданный корневой путь
не фильтрует — поэтому `test tests/web-test/` её не видит, а `test tests/web-test/_hang` находит.

```bash
# стенд должен быть уже опубликован — своих _hooks.mjs у фикстуры нет
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/_hang
```

Состав: `01-renderer-block` вешает JS-поток рендерера (`page.evaluate(() => { while(true) {} })`) —
до появления abort-механики такой тест вешал прогон навсегда; `02-survivor` идёт следом и доказывает,
что прогон поехал дальше, а контекст пересоздан со свежим сеансом (то есть лицензия вернулась).

**Ожидаемый результат — `1 passed, 1 failed` и exit code 1. Красный `01` здесь означает успех.**
Читать глазами два условия:

1. `01` упал со строкой `verdict: hang (renderer unresponsive, browser alive)` и
   `recovery: context aborted (logout: node, closed: page)` — а не завис;
2. `02` зелёный — прогон продолжился и лицензия освободилась.

Эти условия проверяет обвязка `node tests/web-test/_hang/check.mjs` (spawn раннера → вердикт 0/1/2) —
плюс третье: после прогона не осталось процессов Chromium (только Windows). Зависший рендерер переживает
браузер, если тот закрывается сразу после его вкладки — так бывает при прерывании последней вкладки в
`tab`-режиме; `abortContext` поэтому снимает дерево процессов до закрытия и добивает выживших после.
Сам набор в CI как обычный класть нельзя — код выхода 1 тут штатный.

**Когда гонять:**
- правки пути очистки в `cli/commands/test.mjs` (дедлайны, ветка таймаута) и жизненного цикла в
  `engine/core/session.mjs` (`abortContext`, `probeContext`, `disconnect`, `createContext`);
- **обновление Playwright** — механика стоит на замеренном поведении библиотеки: `page.close({runBeforeUnload:false})`
  возвращается поверх зависшего `evaluate`, тот отваливается «Target closed», а `cookies()` отвечает при
  мёртвом рендерере (пробник). Новая версия может это поменять;
- перед вливанием движковых правок web-test в `dev`.

**Цена:** ~18 с чистого таймаута, намеренное уничтожение контекста, а в `tab`-режиме — ещё и перезапуск
браузера (закрывается последняя вкладка persistent-контекста).

**Слепая зона:** каскад logout считает успехом ответ 2xx. Если 1С однажды начнёт держать сеанс на куке,
а не на `seanceId` в URL, Node-logout продолжит получать 200, фикстура покажет `logout: node` — и поломка
всплывёт только когда утёкшие сеансы упрутся в лимит лицензий. Фикстура этого не ловит.

**Воспроизводит один режим** — заблокированный рендерер. Полумёртвый CDP (сокет жив, браузер не отвечает)
ловится дедлайнами, а не `abortContext`, и здесь не покрыт.

## Фикстура таймаута `run` — `_run-timeout/`

Тоже не часть регресса: проверяет автономный `run`, а не раннер `test`. Обвязка сама гоняет `run` дочерним
процессом со своим дедлайном и выдаёт вердикт 0/1/2 (2 — стенд не поднят).

```bash
node tests/web-test/_run-timeout/check.mjs
```

Проверяет: мусор в `--timeout`/`--timeout-min` отклоняется до запуска браузера; зависший сценарий
обрывается по `--timeout` с кодом 2, `timedOut: true` и сохранённым выводом; после зависшего **рендерера**
(`while(true)` в `evaluate`) не остаётся процессов Chromium; обычный сценарий — код 0.

Зависший рендерер — главный кейс: такой процесс переживает всё мягкое (закрытие вкладки проходит, а процесс
жив; `browser.close()` висит, браузер выходит сам — и рендерер остаётся сиротой, крутя ядро). Поэтому
`disconnect` проверяет рендерер заранее и при зависании убивает дерево процессов, пока корень жив.
Подсчёт сирот — по `chrome.exe` Playwright до/после, только Windows; параллельно другие сессии web-test
не запускать.

**Когда гонять:** правки `cli/commands/run.mjs`, `cli/exec-context.mjs` (`executeScript`) и закрытия браузера
в `engine/core/session.mjs` (`disconnect`, `shutdownBrowser`); обновление Playwright.

## Фикстура корня набора — `_suite-root/`

Не часть регресса: проверяет, откуда раннер берёт `webtest.config.mjs` и `_hooks.mjs`, когда ему передан
подкаталог или файл. Ошибка здесь молчаливая — подхватились чужие хуки или никаких, а прогон всё равно зелёный.

```bash
# офлайн: правила подъёма на одноразовых деревьях, стенд не нужен
node tests/web-test/_suite-root/check.mjs

# сквозной: стенд должен быть уже опубликован
node .claude/skills/web-test/scripts/run.mjs test tests/web-test/_suite-root/nested/
```

`check.mjs` закрепляет правила `findSuiteRoot`: побеждает ближайший маркер (конфиг или только `_hooks.mjs`);
подъём останавливается на `.git` / `.v8-project.json`, а без них — на cwd (граничный каталог проверяется
сам); маркера нет — `null`. Сквозной тест в `nested/` проходит, только если URL взят из конфига уровнем выше
и `prepare()` оттуда же отработал (пишет `prepare-ran.txt`).

**Когда гонять:** правки `cli/test-runner/suite-root.mjs` и разбора путей в `cli/commands/test.mjs`.

## Фикстура пустой выборки — `_selection/`

Не часть регресса: проверяет отказ раннера `test`, когда выполнять нечего. Стенд и браузер не нужны —
отказ происходит до них, поэтому гонять можно всегда.

```bash
node tests/web-test/_selection/check.mjs
```

Три мини-набора со своими `webtest.config.mjs` (URL фиктивный) и `_hooks.mjs`, который при импорте пишет
маркер, а `prepare` бросает исключение: `basic/` (обычный тест + skipped), `only/` (`only` на
skipped-тесте) и `params/` (параметризованный skipped-тест). Проверяет: `--grep` и `--tags` мимо, выборка целиком skipped, `only` на skipped — везде
код 5, причина в выводе и маркера нет (хуки не импортированы); с `--report=-` в stdout JSON с
`state: "empty"`. Заодно — подстановка параметров в имя теста: в отчёте пропущенного
параметризованного теста имена уже развёрнуты, кириллические ключи (`{случай}`) подставляются наравне с
латинскими.

**Когда гонять:** правки фильтрации, загрузки хуков, итогового кода выхода и разворачивания `params` в
`cli/commands/test.mjs` / `cli/util.mjs`.

## Фикстура входа под пользователем — `_login/`

Не часть регресса: проверяет `run <url> - --user= --password=` против фейковой 1С — HTTP-сервера в
самом скрипте, который отвечает на `POST …/e1cib/start` замеренными отказами. Нужен Chromium, стенд
не нужен.

```bash
node tests/web-test/_login/check.mjs
```

Проверяет: форма уходит целиком (`Usr`, `Pwd`, `AuthFailHandling=error`, кириллица и спецсимволы не
искажены); 402, 412 (тело HTML), 403 и 400 с `reason: 9` — ненулевой выход и названная причина;
параметры запуска из query URL доходят до `e1cib/start`; пустой `--user=` и `--password=` без
`--user=` отвергаются до запроса; раннер отвергает конфиги из `suites/` (`user` на верхнем уровне при
`contexts`, `password` без `user` у контекста); пароль не встречается в выводе. Успешный вход
требует настоящей 1С и здесь не проверяется.

**Когда гонять:** правки `navigateTo` / `describeStartRefusal` в `engine/core/session.mjs`, разбора
`--user=` / `--password=` в `run.mjs` и проверки полей входа в `cli/commands/test.mjs`.

## Фикстура сеансов — `_sessions/`

Не часть регресса: проверяет именованные сеансы и каталог состояния без 1С и Chromium.

```bash
node tests/web-test/_sessions/check.mjs
```

`check.mjs` закрепляет: валидацию имён `--session`, приоритет `WEB_TEST_STATE_DIR` → `webTest.stateDir` → `.web-test-state` проекта → копия навыка, прощающий разбор путей, двухфазный резерв (`wx`) и атомарную замену, матрицу liveness по `/status`, token mismatch, legacy-мост, листинг `sessions`, имена скриншотов ошибок и CLI-smoke без браузера.

**Когда гонять:** правки `cli/session-store.mjs`, `cli/session.mjs`, разбора `--session` в `run.mjs` и `cli/exec-context.mjs`.

## Фикстура clipboard — `_clipboard/`

Не часть регресса: проверяет межпроцессную сериализацию вставок через OS clipboard без 1С и браузера.

```bash
node tests/web-test/_clipboard/check.mjs
```

`check.mjs` закрепляет: путь lock-файла (хэш пользователя в tmpdir), claim/release, режим `0600`, свежий частично записанный файл не отбирается, старый битый/мёртвый pid — stale, живой держатель не отбирается по возрасту, release по токену, межпроцессный contention через `holder.mjs`, crash recovery и кириллический путь. `WEB_TEST_PRESERVE_CLIPBOARD=0` отключает save/restore, но не сериализацию.

**Когда гонять:** правки `engine/core/clipboard-lock.mjs`, `engine/core/clipboard.mjs` или мест вызова `pasteText`.

## Фикстура источников логина — `_credentials/`

Не часть регресса: проверяет `WEB_TEST_USER` / `WEB_TEST_PASSWORD` для `start`/`run` без 1С и Chromium.

```bash
node tests/web-test/_credentials/check.mjs
```

`check.mjs` закрепляет: приоритет по каждому полю (флаг → env), смешивание источников, пустой пароль как допустимое значение, ошибки пустого user и пароля без user с указанием источника, игнор env при `--web`, очистку env и отсутствие наследования дочерним процессом. CLI-кейсы падают на валидации до запуска браузера.

**Когда гонять:** правки `cli/credentials.mjs`, разбора логина в `run.mjs`, доков про `--user`/`--password`.

## Фикстура ссылок на секреты — `_secrets/`

Не часть регресса: проверяет `secret://`-пароли и провайдеров без 1С и Chromium.

```bash
node tests/web-test/_secrets/check.mjs
```

`check.mjs` закрепляет: всё, что не является ссылкой на `env` или зарегистрированного провайдера, уходит литералом; `env` (значение, пусто, отсутствие, регистр Windows, own-property); exec-провайдера (значение, пробелы, `\n`/`\r\n`, пустой stdout, exit, таймаут, spawn failure, подстановка всех `{ref}`); конфиг (`version`, пути Windows/POSIX, `CC_1C_SKILLS_SECRETS_CONFIG`, валидацию, кэш); отказ для ссылки в `user`; резолв `connect`/`createContext` **до** запуска браузера.

**Когда гонять:** правки `engine/core/secrets.mjs`, `engine/core/session.mjs` (`connect`/`createContext`), доков про `secret://`.

## Фикстура одного `exec` на сеанс — `_exec-busy/`

Не часть регресса: проверяет `execBusy` в HTTP-сервере `start` без 1С и Chromium.

```bash
node tests/web-test/_exec-busy/check.mjs
```

`check.mjs` поднимает настоящий `createHandler` в процессе теста (фейковый только `/status`) и пишет
временный файл сеанса. Первый `exec` паркуется внутри `executeScript`; пока он жив, прямой `POST /exec`
и второй CLI-`exec` получают `409 session-busy` (код второго не выполняется, подсказка не предлагает
`stop`), `/status` продолжает отвечать. После завершения первого флаг снимается и повторный `exec` проходит.

**Когда гонять:** правки `/exec` в `cli/server.mjs`, `cli/commands/exec.mjs` или `cli/exec-context.mjs`
(глобальное состояние `console`/`page`).

## Артефакты

- `tests/web-test/error-*.png` — скриншоты упавших шагов (auto на `--screenshot=on-failure`)
- `.web-test-state/error-shots/` — скриншоты ошибок `exec`/`run` в каталоге состояния проекта
- `tests/web-test/_allure/` — Allure-результаты (на `--format=allure`)
- `tests/skills/.cache/webtest-stand/` — lockfiles стенда (config-hash, epf-hash, data-hash)

## Известные нюансы

- **`15-multi-context-handover`** создаёт `unique`-Контрагента и **сохраняет** — за серию прогонов накапливаются «лишние» записи. Если `02-crud` начал падать на «`ООО Север` должен быть в списке» — это симптом, лечится `-- --rebuild-stand`.
- **`04-selectvalue` auto-history шаг** — в изоляции делает warm-up через двойной `selectValue('Менеджер', 'ООО Юг')` чтобы наполнить history, иначе первый вызов идёт через `method:form`, а тест ожидает `method:dropdown`. Не зависит от других файлов.
- **Скриншот ошибки только на последнем падении** — `--screenshot=on-failure` (default) делает один кадр в момент исключения. Для full-trace используй `--screenshot=every-step`.
