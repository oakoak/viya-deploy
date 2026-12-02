# Архитектура viya-deploy

Это основной документ архитектуры проекта. Планы (`plans/`) и README ссылаются сюда и не повторяют его содержание.
Источник истины — код в `src/amldeploy` и `bin/`. Документ описывает состояние после фаз 0–1, 1.5, 4 и 2 (отчёты и файлы, проверено offline) плана [plans/2026-11-15-universalnyj-deploj-viya.md](../plans/2026-11-15-universalnyj-deploj-viya.md): `FORMAT_VERSION = 3`, поддерживаются форматы 2 и 3.
Где прежний README расходился с кодом, это отмечено в разделе [Расхождения код/документация](#расхождения-коддокументация).

## 1. Назначение и границы

`viya-deploy` (дистрибутив `viya-deploy`, импортируемый пакет `amldeploy`; прежнее имя `aml-deploy` оставлено как алиас) — Python-инструмент, который одним кодом:

1. **собирает** архив `build-<name>.tar.gz` из каталогов репозитория контента, перечисленных в `deploy.yaml` (на машине разработчика или в CI);
2. **разворачивает** архив на сервере: распаковывает в `custom_config/build/<name>/` и атомарно переключает симлинк `custom_config/current`;
3. **деплоит** в SAS Viya через REST API job definitions, jobRequest'ы и расписания (jobs-конфиг и каталоги `*.job/` дерева `content/`), отчёты VA и файлы SAS Content (дерево `content/`, раздел [7a](#7a-дерево-content-фаза-2)) активной сборки.

Цель — SAS Viya 3.5; клиент работает с произвольным base URL, поэтому Viya 4 добавляется без переделки.

Входит в систему:
- подкоманды `build`, `list`, `switch`, `release`, `deploy` (`src/amldeploy/cli.py`);
- лаунчеры `bin/viya-deploy`, `bin/aml-deploy` и установщик `bin/bootstrap.sh`;
- контракт формата архива и jobs-конфига (`FORMAT_VERSION`), проектный конфиг `deploy.yaml`.

Не входит в систему:
- содержимое репозитория контента (SAS-код, jobs-конфиг, дерево `content/`) — инструмент его только упаковывает и читает. Примеры проектов — [examples/aml/](../examples/aml/), [examples/content/](../examples/content/);
- перенос архива на сервер (выполняется вручную: scp/rsync);
- SAS-рантайм и его конфигурация: инструмент их не читает и не меняет;
- импорт DDL/DML/WebDAV и сборка custom VI (см. [Известные ограничения](#известные-ограничения)).

Прежний набор из bash и Python (`build_env.sh`, `deploy_env.sh`, `deploy_job.py`, `deploy_viya/`) и патч-механизм `amltool` удалены. Их заменяет этот пакет.

## 2. Компоненты

| Модуль | Ответственность |
|---|---|
| `cli.py` | argparse, подкоманды (в том числе `cleanup-history`), `--root` (алиас `--custom-config-root`), `--env-file`, `--insecure`; `--adopt`/`--takeover-id` у `deploy`/`release`/`switch`; поиск корня git-репозитория (`_find_repo_root`); `prog` берётся из имени вызова (`viya-deploy` или `aml-deploy`); код возврата 1, если в Viya-отчёте есть `failed`. |
| `__main__.py` | `python -m amldeploy`. |
| `version.py` | `FORMAT_VERSION = 3` (пишет build), `SUPPORTED_FORMAT_VERSIONS = (2, 3)` (принимаются при чтении), `TOOL_VERSION` (только для информации). |
| `legacy.py` | **Единственное** место legacy-значений формата v2: `managedBy=deploy_job`, timezone `Europe/Moscow` для конфигов версии 2, `content_dirs [env, jobs]`, пути `jobs/config.yaml` и `jobs/config.schema.yaml`, ключи `AML_DEPLOY_VIYA_*`, имена `aml-deploy.env` и `aml_deploy.log`. |
| `project_config.py` | Чтение и проверка `deploy.yaml` (из git-ref при build, из каталога сборки на сервере); дефолты из `legacy.py`; путь к jobs-конфигу и выбор схемы. |
| `settings.py` | Пути от корня `custom_config`, переменные окружения не используются: env-файл, `build/`, `current`, `logs/`, audit-лог, префикс отчёта. Расположение jobs-конфига задаёт `deploy.yaml` сборки, а не settings. |
| `names.py` | Валидация имени сборки (`^[A-Za-z0-9][A-Za-z0-9._-]*$`) и проверка, что путь сборки внутри `build/` (A1). |
| `build.py` | Подкоманда `build`: имя сборки, коммит, дата; проверка `content_dirs`, jobs-конфига (из git-ref) и дерева `content/` (по распакованному `git archive`, до записи архива; сведение в модель); упаковка; audit-лог. |
| `content_tree.py` | Разбор дерева `content/` (фаза 2): `*.job/`, `*.report/`, файлы и `*.meta.yaml`, Content-Type по расширению; из каталога (`scan_dir`): сборка на сервере и распакованный `git archive` при `build`. |
| `archive.py` | Формат архива: упаковка (`git archive` → tar.gz + `BUILD_INFO` + `deploy.yaml`), чтение `BUILD_INFO` строго из `<top>/BUILD_INFO`, проверка `FORMAT_VERSION`, безопасная распаковка (A2). Упаковка и распаковка нарочно в одном модуле. |
| `release.py` | Файловая часть на сервере: `deploy_archive`, `dry_run_archive`, `switch_to_build`, `list_builds`, `chmod +x` для `*.sh`, маркер `build/.current`. |
| `env_file.py` | Разбор env-файла (`KEY=VALUE`), `viya_connection`: ключи `VIYA_*`, приём legacy `AML_DEPLOY_VIYA_*` с предупреждением, TLS, таймаут. |
| `audit_log.py` | Журнал действий только на дозапись, формат `TIMESTAMP \| ACTION \| STATUS \| DETAILS`. |
| `schemas/config.schema.yaml` | JSON Schema jobs-конфига (package data). |
| `viya/client.py` | `ViyaClient`: OAuth password grant, одна `requests.Session` с проверкой TLS, таймаутами и повторами GET; пагинация по `links.next`; `send` — сырые байты и свои `Accept`/`Content-Type` на каждый запрос, `check` — 412 → `PreconditionFailed`, 428 → `PreconditionRequired`. Создаётся лениво, только когда команда идёт в Viya. |
| `viya/config/loader.py` | Загрузка jobs-конфига, JSON Schema, `version ∈ SUPPORTED_FORMAT_VERSIONS`, бизнес-правила (уникальные имена, timezone, запрет `/My Folder`), дефолты (`type=Compute`, `description=""`, `parameters=[]`, `parameters[].version=1`); `validate_dict` — тот же путь для джобов из `content/`. |
| `viya/config/model.py` | Одна модель деплоя: jobs-конфиг + дерево `content/` (`DeployModel`: сведённые модули джобов, отчёты и файлы, `root_folder_path`, `build_folders()` — папки сборки). Используется в `deploy.run`, `preflight_build`, `release --dry-run` и `build`. |
| `viya/deploy.py` | Оркестратор деплоя в Viya (раздел 8); `preflight_build` — preflight load-джобов сборки до переключения `current`. |
| `viya/preflight.py` | Preflight load-джобов (только GET, до первого изменяющего запроса): `serverId`, caslib, определение без метки / `--adopt`, чужие загрузчики той же таблицы / `--takeover-id`, предупреждение о нашем jobRequest-сироте на той же таблице; удаление перехваченных после деплоя (`execute_takeovers`). |
| `viya/load_jobs.py` | Генерация casl-определения load-джоба (`render_definition`), метка и сравнение; формат — [load-jobs.md](load-jobs.md). |
| `viya/folders.py` | Папки SAS Content: поиск и создание пути (в dry-run не создаются), `find_folder_uri` без создания; корень — по пути (`@item?path=`), подпапка — `and(eq(name),eq(contentType,'folder'))` и только `type=child`; тип члена папки (`member_kind`: для известных префиксов uri — префикс, иначе `contentType`); обычный файл (`is_plain_file`: `typeDefName` нет или `file`), служебный (`is_job_service_file`: любой другой `typeDefName`), ярлык (`is_child`: `type=reference`). |
| `viya/filters.py` | B5: значения фильтров Viya в апострофах, апостроф удваивается (`eq`, `and_`). |
| `viya/content.py` | Reconcile отчётов VA и файлов SAS Content дерева `content/`, уборка отчётов и файлов во всём дереве под `root_folder_path` (раздел [8](#8-деплой-в-sas-viya-viyadeployrun), шаг 2b). |
| `viya/job_definitions.py` | Создание, обновление и пропуск job definition по `name, description, type, code, parameters`. |
| `viya/job_requests.py` | jobRequest'ы с метками `managedBy=<managed_by>` и `jobKey=<folder>/<job>`; срок хранения запусков `expiresAfter` (создание и PUT на месте). |
| `viya/scheduler.py` | Расписания `minutely`, `hourly`, `daily`; сравнение без учёта `startDate`. |
| `viya/cleanup.py` | Лишние объекты (кандидаты на удаление) и подпапки не из сборки (только в отчёт, не удаляются) в папках модулей джобов; отчёты, файлы и служебные файлы джобов (`typeDefName`) сюда не попадают (ими владеет `viya/content.py`). |
| `viya/delete_guard.py` | Предохранитель от массового удаления: план удалений (`Planned`), подсчёт по видам, ошибка при превышении `--max-delete` (дефолт 20). |
| `viya/history.py` | Подкоманда `cleanup-history`: удаление старых завершённых запусков (`/jobExecution/jobs`) наших джобов вместе с логами, пачками; см. [раздел 8a](#8a-очистка-истории-запусков-viyahistoryrun). |
| `viya/orphans.py` | Анализ окружения: наши осиротевшие jobRequest'ы, чужие jobRequest'ы на наших определениях, битые ссылки. |
| `viya/reporting.py` | Отчёт: консоль и `logs/deploy_report.{json,txt}`; раздел отчётов и файлов (`content`, `content_unexpected`, счётчики `report_*`/`file_*`) (`deploy_report.dry-run.*` для dry-run, `deploy_report.preflight.*` для preflight до переключения): разделы preflight (`serverId`, предупреждения, ошибки) и перехваченных объектов с резервной копией. |
| `bin/viya-deploy` | Bash-лаунчер: `TOOL_DIR` — по расположению лаунчера; корень `custom_config` — из `bin/viya-deploy.config`, иначе из legacy `bin/aml-deploy.config`; запуск `venv/bin/python` с `PYTHONPATH=src` и текущим каталогом, убранным из `sys.path`. |
| `bin/aml-deploy` | Тонкая обёртка над `bin/viya-deploy` под прежним именем. |
| `bin/bootstrap.sh` | Одноразовая установка: Python (сначала `python3.8`), venv в `<tool>/venv`, зависимости из `wheels/` (офлайн) или из PyPI, запись `bin/viya-deploy.config`. Старый `bin/aml-deploy.config` не трогает (нужен для отката). Аргумент `-` — dev-режим: конфиги удаляются. |

## 3. Откуда берётся содержимое сборки

`build` работает только с **закоммиченным** содержимым git-ref, рабочая копия не используется:

- корень репозитория — ближайший вверх от текущего каталога каталог с `.git` (`cli._find_repo_root`). Инструмент не обязан лежать в этом репозитории: раскладка «монорепо с `deploy/`» больше не предполагается;
- `deploy.yaml` читается из того же ref (`git show <ref>:deploy.yaml`). Если его нет — дефолты из `legacy.py`;
- каждый каталог из `content_dirs` должен существовать в ref как каталог, иначе build останавливается с понятной ошибкой;
- jobs-конфиг (`jobs_config`) и схема проверяются до записи архива; дерево `content_dir` (если входит в `content_dirs`) разбирается из распакованного `git archive` того же ref (`git -c core.autocrlf=false -c core.eol=lf archive`, проверяются ровно упакованные байты) и сводится с jobs-конфигом (`viya/config/model.py`); jobs-конфига может не быть, если есть дерево; схема — `jobs_schema` из ref, иначе `jobs/config.schema.yaml` из ref (если он упаковывается), иначе схема из пакета;
- архив по умолчанию пишется в `<repo>/<dist_dir>` (дефолт `dist`), флаг `-o` переопределяет.

```
<repo контента>/   <- .git здесь
  deploy.yaml      <- необязателен, едет в сборку
  env/ jobs/ ...   <- content_dirs, едут в сборку
  content/         <- дерево отчётов/файлов/джобов (если content входит в content_dirs)
  dist/            <- сюда build кладёт архивы
```

### deploy.yaml

| Ключ | Дефолт | Смысл |
|---|---|---|
| `project` | нет | имя проекта для логов и отчётов |
| `content_dirs` | `legacy.CONTENT_DIRS` | каталоги верхнего уровня в сборке |
| `jobs_config` | `legacy.JOBS_CONFIG` | jobs-конфиг; обязан лежать внутри одного из `content_dirs` |
| `jobs_schema` | `null` | `null` — legacy-схема из сборки, если она есть и jobs-конфиг `version: 2`; иначе схема пакета |
| `dist_dir` | `dist` | каталог архивов при build |
| `managed_by` | `legacy.MANAGED_BY` | метка `properties.managedBy` у наших jobRequest |
| `default_timezone` | нет | timezone расписаний без явного timezone |
| `job_expires_after` | `P7D` (без файла — `legacy.JOB_EXPIRES_AFTER`) | срок хранения запусков: `expiresAfter` у наших jobRequest, ISO 8601 `PnDTnHnMnS` больше нуля; пустое/неверное значение — ошибка |
| `root_folder_path` | нет | корень SAS Content проекта, абсолютный путь; нужен для `content/`; всё под ним управляется сборкой; если задан и в jobs-конфиге — значения совпадают. `/My Folder/...` — ошибка |
| `content_dir` | `content` | дерево `content/`; читается, только если его первый сегмент входит в `content_dirs` (явно заданный вне их — ошибка; явно заданный, а дерева в сборке нет или оно пустое — ошибка) |

Ключ `managed_folders` убран 2026-11-21 (решение владельца, до выхода в релиз): теперь это неизвестный ключ, сообщение об ошибке подсказывает причину.

Неизвестные ключи — ошибка. Пути — только относительные, без `..` (кроме `root_folder_path`). Явно заданный `jobs_config` обязан лежать в `content_dirs`; дефолтный вне их означает проект без jobs-конфига. На сервере `deploy.yaml` читается из каталога сборки: `current/` или, для `switch/release --dry-run`, из целевой/распакованной сборки.

## 4. Формат архива и BUILD_INFO

```
build-<name>.tar.gz
  <name>/
    BUILD_INFO
    deploy.yaml        <- если есть в ref
    <content_dirs>/... <- напр. env/, jobs/config.yaml, content/
```

`BUILD_INFO` — текст `KEY=VALUE`:

| Ключ | Значение |
|---|---|
| `BUILD_NAME` | имя сборки |
| `FORMAT_VERSION` | версия контракта, с которой собран архив (новый build пишет 3) |
| `TOOL_VERSION` | версия пакета (только для информации) |
| `BUILD_COMMIT` | полный SHA коммита git-ref |
| `BUILD_DATE` | время сборки в UTC, ISO-8601 |

Архив обязан иметь один верхний каталог; `BUILD_INFO` берётся строго из `<top>/BUILD_INFO`. Имя сборки — `BUILD_NAME` или имя верхнего каталога; оба проходят `names.validate_build_name`.

Безопасная распаковка (A2), рассчитанная на Python 3.8.8 без tarfile filters: до записи на диск проверяются **все** элементы — только обычные файлы и каталоги (никаких симлинков, хардлинков, device, fifo), без абсолютных путей, `..` и конфликтов файл/каталог; владелец — текущий процесс, права 0755/0644 без setuid. Если интерпретатор поддерживает filters, дополнительно применяется `filter='data'`.

## 5. Раскладка на сервере

Инструмент и рабочий каталог — **разные** каталоги (пути — пример):

```
/opt/viya-deploy/tool/               <- инструмент
  bin/viya-deploy, bin/aml-deploy    <- лаунчеры
  bin/bootstrap.sh
  bin/viya-deploy.config             <- пишет bootstrap: CUSTOM_CONFIG_ROOT=...
  bin/aml-deploy.config              <- legacy v2, читается, если нового нет
  src/  requirements.txt  wheels/  venv/

/opt/viya-deploy/custom_config/      <- рабочий каталог (--root)
  viya-deploy.env                    <- реквизиты Viya; legacy aml-deploy.env, если нового нет
  build/
    <name>/                          <- BUILD_INFO, deploy.yaml, content_dirs
    .current                         <- имя активной сборки
    .incoming-*/.trash-*             <- временные каталоги release (удаляются по завершении)
  current -> build/<name>            <- ОДИН относительный симлинк на всю активную сборку
  logs/
    deploy.log                       <- audit-лог; legacy aml_deploy.log, если он уже есть, а нового нет
    deploy_report.{json,txt}         <- отчёт последнего Viya-деплоя
    deploy_report.dry-run.{json,txt} <- отчёт dry-run
```

SAS-потребители должны ссылаться на `custom_config/current/...`. Проверка этого на реальном сервере не проведена (REVIEW.md, B7).

### Переключение (`release.switch_to_build`)

1. Проверить имя и что `build/<name>` существует.
2. `--dry-run`: только сообщить, что было бы сделано.
3. Создать `custom_config/.current.new -> build/<name>` и `os.replace` на `current` — атомарная замена симлинка.
4. Записать `<name>` в `build/.current` и событие в audit-лог.

### Разворачивание архива (`release.deploy_archive`)

1. Прочитать `BUILD_INFO` без распаковки, проверить `FORMAT_VERSION ∈ (2, 3)` и имя. При ошибке диск не трогается.
2. Выбрать имя установки. Если `build/<name>` — **активная** сборка (повторный release той же ветки), она не перезаписывается: новая ставится как `<name>-<BUILD_COMMIT[:8]>` (или `<name>-<YYYYmmddHHMMSS>`), прежняя остаётся для `switch`.
3. Распаковать в `build/.incoming-*` (та же ФС, A3), выставить `+x` всем `*.sh`.
4. Поставить на место `os.rename`. Существующая неактивная сборка с тем же именем уходит в `.trash-*` и удаляется после успешной замены.
5. Если не задан `--no-viya` — preflight load-джобов на распакованной сборке (`pre_switch_check` → `deploy.preflight_build`). Без load-джобов и флагов в Viya не обращается. Ошибка → `PreflightFailed`, код 1, `current` не переключается, сборка остаётся неактивной в `build/`. `switch` делает ту же проверку до переключения.
6. Переключить симлинк, затем шаг Viya, если не задан `--no-viya`.

### Dry-run (B4)

- `release --dry-run` распаковывает архив во временный каталог вне `custom_config`, проверяет его `deploy.yaml` и jobs-конфиг и выполняет шаг Viya в dry-run на распакованной сборке. `build/`, `current`, `build/.current` не меняются.
- `switch --dry-run` выполняет шаг Viya в dry-run на целевой сборке без переключения.
- `deploy --dry-run` в Viya отправляет только чтение и запрос токена; ни POST/PUT/PATCH/DELETE, недостающие папки не создаются. Отчёт — `deploy_report.dry-run.*`.

## 6. Модель версий

| Сущность | Где задаётся | Смысл |
|---|---|---|
| `BUILD_NAME` | `-n/--name` или имя git-ветки (`/` → `_`) | имя каталога в `build/`. Для отсоединённого HEAD имя нужно задать явно. |
| `FORMAT_VERSION` | `version.py` (3) | контракт: структура архива и `BUILD_INFO`, `deploy.yaml`, поле `version:` jobs-конфига. Повышается только при несовместимом изменении. |
| `SUPPORTED_FORMAT_VERSIONS` | `version.py` (2, 3) | что инструмент принимает при чтении `BUILD_INFO` и jobs-конфига. |
| `TOOL_VERSION` | `__init__.py` | пишется в `BUILD_INFO`, ни с чем не сверяется. |

История `FORMAT_VERSION`: 1 — `env/` и `jobs/`; 2 — то же (каталог `api-service/` убран без смены номера); 3 — `deploy.yaml`, состав сборки из `content_dirs`, схема jobs-конфига та же; для `version: 3` расписание без timezone требует `default_timezone`.

Совместимость: инструмент v3 разворачивает и переключает сборки v2. Обратное неверно: старый инструмент отказывает архиву с `FORMAT_VERSION=3` до записи на диск, даже если в jobs-конфиге осталась `version: 2`. Порядок апгрейда и отката — в README, раздел «Миграция с aml-deploy (v2)».

### Где проверяется версия

| Команда | Проверка | Когда | При несовпадении |
|---|---|---|---|
| `build` | `version` jobs-конфига из git-ref | до упаковки | архив не создаётся |
| `release` | `BUILD_INFO: FORMAT_VERSION` | до записи на диск | диск не тронут |
| `release --dry-run` | `BUILD_INFO` и jobs-конфиг архива | на временной копии | ничего не изменено |
| `release` (без `--no-viya`) | jobs-конфиг распакованной сборки и preflight load-джобов (`deploy.preflight_build`) | до переключения | `current` не переключён, сборка неактивна, Viya не тронут |
| `switch` (без `--no-viya`) | `BUILD_INFO` не проверяется; jobs-конфиг и preflight load-джобов | до переключения (`--dry-run` — без переключения) | `current` не переключён |
| `deploy` | `version` jobs-конфига текущей сборки | до обращения к Viya | Viya не тронут |

## 7. Jobs-конфиг

Путь задаёт `deploy.yaml: jobs_config` (дефолт `jobs/config.yaml`), на сервере он читается из `current/`. Схема — JSON Schema draft-07: `jobs_schema` из `deploy.yaml`, если задан; иначе legacy `jobs/config.schema.yaml` из сборки, но только для конфига `version: 2`; иначе схема из пакета (`amldeploy/schemas/config.schema.yaml`). Выбор делает `ProjectConfig.schema_path` (сервер) и `build._schema_text` (build) по одному правилу (`legacy_schema_applies(version)`). Legacy-схема AML v2 (`additionalProperties: false`) не знает новых ключей джоба (`loader.NEW_JOB_KEYS = ("expires_after", "load")`); если она их встречает, загрузчик выдаёт отдельную ошибку с подсказкой перейти на `version: 3`.

```yaml
version: 3                     # 2 или 3
root_folder_path: /Projects/X  # корневая папка SAS Content
modules:                       # minItems: 1
  - folder_name: ETL           # подпапка root_folder_path
    jobs:                      # minItems: 1
      - name: ...              # уникально в модуле
        code: |                # SAS-код inline
        description: ...       # по умолчанию ""
        type: Compute          # по умолчанию
        expires_after: PT72H   # необязательно; срок хранения запусков, иначе job_expires_after из deploy.yaml
        parameters: [{name, type, defaultValue, required, version}]
        schedule:              # необязательно
          type: daily          # daily: every, at "HH:MM"; minutely/hourly: every
          every: 1
          at: "02:30"
          timezone: UTC        # нет — default_timezone из deploy.yaml; для version 2 — legacy-дефолт
      - name: load_party_dim   # load-джоб: вместо code/type/parameters — load (нужна схема v3 из пакета)
        load:
          source: {caslib: ORA_CORE, table: PARTY_DIM}
          target: {caslib: Public, table: PARTY_DIM}   # table необязательно, по умолчанию = source.table
          in_memory_only: false                        # необязательно, по умолчанию false
        schedule: {type: daily, every: 1, at: "03:30", timezone: UTC}
```

Формат секции `load:` и генерируемое casl-определение — [load-jobs.md](load-jobs.md).

## 7a. Дерево content/ (фаза 2)

Каталог `content_dir` сборки — зеркало SAS Content от `root_folder_path` (`content_tree.py`):

| В дереве | В Viya |
|---|---|
| каталог | папка SAS Content |
| `<имя>.job/job.yaml` + `code.sas` | джоб модуля `folder_name=<папка>` (вложенная папка допустима); ключи и схема — как у джоба jobs-конфига, `name` — из каталога; у `load:` нет `code.sas`; в корне `content/` нельзя |
| `<имя>.report/content.json` [+ `report.yaml`: `name`] | отчёт VA; content заливается как есть (Q3) |
| прочий файл [+ `<файл>.meta.yaml`: `content_type`] | файл Files service; `Content-Type` — из meta, иначе по расширению (`content_tree.CONTENT_TYPES`), иначе `application/octet-stream` |

Имена в папке уникальны по всем типам; скрытые сегменты пути пропускаются. Сведение с jobs-конфигом (`viya/config/model.py`): каждый джоб из дерева проверяется схемой пакета как конфиг `version: 3` из одного модуля (те же дефолты; timezone — из джоба или `default_timezone`), затем добавляется в модуль; один джоб (папка + имя) в обоих источниках — ошибка (`folder_name` jobs-конфига сравнивается без `/` по краям); явный `content_dir` без дерева (не закоммичено, только `.gitkeep`) — ошибка; бизнес-правила (приёмники load-джобов) — ещё раз на сведённой модели. Проверка выполняется в `build` (из git-ref), `release --dry-run`, `preflight_build` и `deploy.run` до запросов в Viya.

Сверх схемы проверяются версия, уникальность имён job'ов в модуле, имена caslib и таблиц load-джобов (повторно, `fullmatch` по `load_jobs.CAS_NAME_RE`: `pattern` схемы пропускает завершающий `\n`), уникальность таблицы-приёмника (`caslib.table` без учёта регистра) по всем модулям, `expires_after` (длительность больше нуля, `fullmatch`) и существование timezone. `expires_after` — ключ деплоя: в payload job definition он не попадает (`deploy._definition_payload`). Строгая проверка timezone — при наличии `zoneinfo` (Python 3.9+); на 3.8 без backports она пропускается.

## 8. Деплой в SAS Viya (`viya/deploy.run`)

1. Прочитать `deploy.yaml` сборки, загрузить и проверить jobs-конфиг, прочитать env-файл, получить OAuth-токен.
1a. **Preflight load-джобов** (`viya/preflight.py`, только GET, в том числе в dry-run). При любой ошибке — отчёт с ошибками, код 1, в Viya ни одного POST/PUT/DELETE. Без load-джобов и флагов шаг не делает запросов.
   - `serverId` — один раз за прогон: `VIYA_CAS_SERVER` (сервер должен существовать) → единственный из `GET /casManagement/servers` → иначе ошибка.
   - caslib — `GET /casManagement/servers/{id}/caslibs/{lib}` (имя без учёта регистра, 404 — нет). Источник — DBMS: `type` равен имени движка (на стенде `oracle`), а не `PATH`/`DNFS`/`HDFS`/облачное хранилище. Приёмник существует; при `in_memory_only: false` он файловый (`PATH`/`DNFS`/`HDFS`).
   - Определение с именем load-джоба в папке деплоя без `properties.managedBy` проекта → ошибка, кроме `--adopt <folder>/<job>`: тогда PUT на месте (тип Compute → casl, id сохраняется, проба P4). Compute-джобов правило не касается. Чужие jobRequest на принимаемом определении (`find_all_by_job_definition_uri`; наш прежний — `managedBy` проекта и `jobKey` джоба — не считается) → ошибка, кроме `--takeover-id`.
   - Чужие jobRequest (без нашей `managedBy`): Data Explorer (`createdByApplication=dataMovement` / `EXPLORER-PROXY`) и jobRequest на casl-определения — `%VAR-destinationCasLib` + `%VAR-destinationTable` (аргументы поверх `defaultValue` параметров определения), без учёта регистра → ошибка, кроме `--takeover-id`. `casManager` — `options.selectors[].outputCaslib` + `filter` (eq/in/contains/startsWith/endsWith/and/or/not; неразобранный фильтр считается возможным совпадением, маска файлов `endsWith(...,'.csv')` помечается «не сопоставлялась») → только предупреждение с пометками «системный образец», `enabled:false`, «без расписания». Селекторы с `serverName` другого CAS-сервера пропускаются (одна строка в отчёте). Тип определения `casManager` проверяется раньше `createdByApplication`.
   - Наш jobRequest-сирота (метка `managedBy` проекта, но `jobKey` нет в текущем конфиге — например, load-джоб переименован), грузящий таблицу-приёмник → только предупреждение с `id` и `jobKey` и подсказкой `--allow-delete-orphans`; `--takeover-id` к нему не применяется.
   - Ошибки чтения (HTTP 403/5xx, `RuntimeError` вроде двух одноимённых объектов) превращаются в строки ошибок preflight: отчёт пишется, код 1, без трассировки. Если элемент списка jobRequest без `arguments`, читается полный объект.
2. Для каждого модуля:
   - папка `root_folder_path/folder_name` (недостающие уровни создаются; в dry-run — нет, job'ы в отсутствующей папке считаются «будут созданы»);
   - job definition создаётся, обновляется или пропускается. Для load-джоба payload — `load_jobs.render_definition(job, serverId, managed_by, jobKey)`, сравнение — `load_jobs.content_matches` (`CONTENT_KEYS` + только наши ключи `properties`); при PUT чужие ключи `properties` сохраняются. Если определение обновилось, текущий jobRequest и расписание снимаются и создаются заново;
   - расписание приводится к конфигу (create/update/skip/remove);
   - срок хранения запусков: новый jobRequest создаётся с `expiresAfter`; у существующего с другим сроком — `PUT` с ETag на месте (`job_requests.ensure_expires`), без пересоздания jobRequest и без изменения расписания. Сравниваются длительности (`P7D` = `PT168H`). Если элемент списка jobRequest не содержит `expiresAfter`, читается полный объект (GET, допустим и в dry-run). Если jobRequest исчез между list и GET (404) или GET не вернул ETag — ошибка джоба в отчёте, PUT без `If-Match` не отправляется. Действие попадает в отчёт: `request_action` джоба `expires_updated` / `would_update_expires`, счётчики `request_*` в summary. `expires_after` у джоба без расписания игнорируется с предупреждением в логе;
   - лишние объекты папки модуля (job definitions и прочее, кроме папок, отчётов, файлов и служебных файлов джобов) попадают в отчёт (`unexpected_members`); с `--allow-delete` их удаление планируется (шаг 3a). Ожидаемые имена — джобы модуля и `DeployModel.expected_names_in` (объекты `content/` в папке и её подпапки из `build_folders()`: вложенный модуль `A/B` не лишний в `A`). Лишние подпапки модуля (пустые и непустые) не удаляются никогда (решение владельца 2026-11-21) — `cleanup.find_unexpected_subfolders`, в отчёт в общий список `content_folders_not_in_build` (путь от корня, без повторов: шаг content видит ту же папку). Ярлыки (`type=reference`, их `uri` — целевой объект, часто вне корня) и члены без `uri` лишними не бывают: `kept_members` с причиной. Ошибка DELETE объекта (при выполнении плана после предохранителя) — `member_errors` и `failed`, остальные удаления выполняются.
2a. Перехват (`--takeover-id`, `preflight.execute_takeovers`): только для джобов, чей деплой прошёл без ошибки. Свежий GET с ETag, сверка ETag и `modifiedTimeStamp` с preflight (изменён — ошибка, не удаляется) → резервная копия JSON jobRequest и всех его scheduler-джобов в отчёт (`takeovers[].backup.schedulerJobs`) и audit-лог (`takeover-backup`) → DELETE всех расписаний → DELETE jobRequest. Сбой (403 и т.п.) — `failed`, код 1. id, которого уже нет, — «уже выполнено» с предупреждением (удалён или опечатка). В dry-run — только `would_delete`.
2b. **Отчёты и файлы** (`viya/content.py`), после джобов и перехватов `--takeover-id` (шаг 2a), до анализа сирот. Ошибки (`requests.RequestException`, `PreconditionFailed`, `RuntimeError`) ловятся на уровне объекта, папки и шага целиком и идут в `failed`; отчёт пишется и при непредвиденном сбое. Поведение Viya 3.5 — по фикстурам `tests/fixtures/viya35/phase2` (исследование, разд. 10).
   - Папки дерева с отчётами и файлами — `resolve_folder_path` (в dry-run не создаются; объекты в отсутствующей папке — `created` без чтения).
   - Поиск — только `members` папки: `and(eq(name,'…'),eq(contentType,'report'|'file'))` с экранированием (B5), только `type=child`; глобальный `/reports/reports?filter=` не используется. Объект адресуется по `uri` члена (id члена ≠ id объекта). Член с нашим именем и служебным `typeDefName` — ошибка, не цель для PUT.
   - Отчёт: нет → `POST /reports/reports?parentFolderUri=…` `{name}` (`application/vnd.sas.report+json`), затем первый `PUT …/content` без `If-Match`; есть → `GET …/content` с `Accept: application/vnd.sas.report.content+json` (на `application/json` — 415), сравнение `normalize_report_content` (без `REPORT_VOLATILE_KEYS`), при отличии `PUT …/content` с тем же `Content-Type` и `If-Match` (ETag отчёта и content общий).
   - Файл: нет → `POST /files/files?parentFolderUri=…`, тело — байты, `Content-Type` файла, имя в `Content-Disposition` (`filename=` и `filename*=UTF-8''…` для не-ASCII); есть → `GET …/content` (байты и ETag), сравнение sha256 (только байты: смена `content_type` при тех же байтах не обновляет файл), при отличии `PUT …/content` с `If-Match`. Viya создала файл под другим именем — созданный удаляется, объект — ошибка.
   - Нет ETag → ошибка без PUT; 428 → ошибка; 412 → перечитать и сравнить: совпадает → `skipped`, отличается → один повтор (с пометкой в отчёте), второй 412 → ошибка.
   - Уборка (`cleanup_tree`, решение владельца 2026-11-21): обход в ширину всего дерева под `root_folder_path` (корень — `find_folder_uri`, GET), только подпапки `type=child`, каждая один раз — за пределы корня обход не выходит. В каждой папке отчёты и файлы, которых нет в сборке, — в `content_unexpected`; с `--allow-delete` — запланированный (шаг 3a) `DELETE` объекта (`/reports/reports/{id}`, `/files/files/{id}`), в dry-run — `would_delete`. Удаляются только отчёты и обычные файлы (`typeDefName` нет или `file` — его Files API ставит сам при `POST`); файлы с другим `typeDefName` и ярлыки (`type=reference`) не удаляются никогда и попадают в `content_kept` с причиной; job definitions и папки шаг не трогает. Папки, которых нет в сборке (`DeployModel.build_folders()`: папки дерева, модулей jobs-конфига и их предки), — `content_folders_not_in_build` (верхний уровень ветки, только информационно). Ошибка листинга папки — `failed`, её поддерево пропускается.
   - Защита от пустой сборки: в сборке нет ни одного отчёта или файла `content/` (`DeployModel.has_content_objects`: дерева нет — не упаковано, сборка v2, пустое — или в нём только `*.job/`) — уборка не выполняется даже с `--allow-delete` и дерево под корнем не обходится вообще (ни одного GET members, лишних нет), причина — `content_cleanup_skipped` (аналог `orphans_skipped`). Член папки без `uri` уборка пропускает: отчёт/файл — `content_kept`, подпапка — предупреждение в логе.
   - Cleanup модулей джобов (шаг 2) отчёты, файлы и служебные файлы джобов не учитывает, а наши объекты дерева в папке модуля считает ожидаемыми; лишние подпапки модуля не удаляет никто — ни он, ни шаг content (только `content_folders_not_in_build`). Job definitions ищутся фильтром `and(eq(name,…),eq(contentType,'jobDefinition'))` (B5), только `type=child`; имя джоба и отчёта/файла `content/` в одной папке совпадать не может (ошибка модели).
   - Ошибка одного объекта — строка с `error` и `failed` в отчёте, остальные обрабатываются.
3. Анализ окружения: наши осиротевшие jobRequest'ы (`managedBy=<managed_by>`, но `jobKey` нет в конфиге; ключ каждого джоба сборки ожидаемый при любом исходе деплоя его определения — если PUT/POST определения упал, живой jobRequest джоба не сирота: не удаляется и срок ему не меняется; в dry-run при отсутствующей папке модуля — так же), чужие jobRequest'ы на наших определениях, битые ссылки. Если в сборке нет ни одного джоба (проект только из `content/` или случайно пустая сборка), срок хранения и удаление сирот не выполняются даже с `--allow-delete-orphans` — только анализ и строка `orphans_skipped` в отчёте с причиной. С `--allow-delete-orphans` удаление осиротевших вместе с расписанием планируется (шаг 3a); без флага (или если предохранитель сработал) они получают срок хранения `job_expires_after` проекта тем же `ensure_expires` (в dry-run — только в отчёте, `orphan_requests_expires`). Ошибка срока хранения или удаления одной сироты (HTTP, сетевой сбой `requests.RequestException`, `RuntimeError`) — строка в отчёте (`orphan_requests_expires` с `error` / `orphan_delete_errors`) и `failed`, остальные сироты обрабатываются.
3a. **Предохранитель от массового удаления** (`viya/delete_guard.py`, решение владельца 2026-11-21; пока нет резервной копии фазы 3b). Шаги 2, 2b и 3 удаления лишнего не выполняют, а кладут в общий план (`Planned`: вид, имя, `execute(dry_run)`). После анализа сирот план считается целиком — до первого DELETE лишнего объекта: больше `max_delete` (`deploy --max-delete N`, дефолт 20; `0` — удалять запрещено) → не выполняется ни одно удаление, `delete_guard` в отчёте (`limit`, `count`, `by_kind`, `blocked`, `message` с числом и подсказкой `--max-delete <count>`), `failed` +1, код 1; в лог — поимённый список запланированных удалений (до 50 строк «вид: имя», дальше «… и ещё N»), у лишних отчётов и файлов в тексте отчёта подпись «не удалены — сработал предохранитель --max-delete»; иначе удаления выполняются в порядке шагов (модули → отчёты/файлы → сироты). Виды: `member` (лишний объект папки модуля), `report`, `file`, `jobRequest (orphan)` — сирота вместе с расписанием один объект. Не считаются и предохранителем не останавливаются: перехваты `--takeover-id`, снятие jobRequest по конфигу (убран `schedule`, пересоздание при обновлении definition), удаление файла, созданного Viya под чужим именем. dry-run: тот же подсчёт; превышение → та же ошибка (сообщение «реальный деплой упал бы»), `would_delete` пуст, код 1; в пределах → `would_delete`. Почему не «бюджет по шагам»: при превышении на позднем шаге ранние удаления уже прошли бы. Цена выбранного варианта: удаления лишнего выполняются в конце прогона, после создания и обновления объектов сборки (порядок удалений относительно перехватов и шага content поменялся; на результат это не влияет — удаляемые объекты не пересекаются с создаваемыми). `release`/`switch` не передают `--allow-delete`, поэтому флага `--max-delete` у них нет.
4. Отчёт в консоль и в `logs/deploy_report.{json,txt}`. Код возврата 1, если хотя бы один job завершился с ошибкой или сработал предохранитель удаления (и в dry-run).

Срок хранения (`expiresAfter`, проба P5 на aml3): по завершении запуска Viya ставит ему `expirationTimeStamp` = конец + `expiresAfter` и после истечения удаляет запуск вместе с логом (у лога `parentUri` указывает на запуск). Запуски по расписанию (`POST /jobRequests/{id}/jobs` без тела) берут срок из jobRequest. jobRequest есть только у джобов с расписанием, поэтому ручные запуски из SAS Studio / Environment Manager срок не получают.

Свои объекты: jobRequest — свойства `managedBy=<managed_by>` и `jobKey=<folder_name>/<job_name>`; расписание — по ссылке `request.uri` на наш jobRequest (у scheduler properties не сохраняются). Без `deploy.yaml` метка — `legacy.MANAGED_BY`, поэтому объекты, созданные инструментом v2, остаются своими.

Эндпоинты: `/SASLogon/oauth/token`, `/folders/folders`, `/jobDefinitions/definitions`, `/jobExecution/jobRequests`, `/scheduler/jobs`, `/casManagement/servers` (только GET, preflight load-джобов), `/reports/reports`, `/files/files` (фаза 2).

Сеть и TLS (`viya/client.py`):
- **TLS (A4).** Проверка включена по умолчанию, в том числе для legacy env-файлов. `VIYA_CA_BUNDLE` задаёт свой CA. Отключается только явно — `VIYA_VERIFY_TLS=false` или `--insecure` — с громким предупреждением. Глобального `urllib3.disable_warnings` нет: `InsecureRequestWarning` подавляется только внутри сессии, где проверка отключена явно. Ошибка SSL выводится с подсказкой про `VIYA_CA_BUNDLE`. `verify` берётся только из сессии: `REQUESTS_CA_BUNDLE`/`CURL_CA_BUNDLE` окружения его не перекрывают (иначе `VIYA_CA_BUNDLE` и `--insecure` молча игнорировались бы); прокси из окружения (`HTTPS_PROXY`, `NO_PROXY`) работают как обычно.
- **Токен (A5).** Форма передаётся через `data=dict`, пароль со спецсимволами кодируется корректно; `client_id/secret` из env (дефолт `sas.cli` без секрета).
- **Таймауты и повторы (B3).** `VIYA_TIMEOUT` на каждый запрос. Повторы (3, экспоненциальная пауза; итого не более 4 попыток):
  - GET — при ошибках соединения и ответах 502/503/504 (urllib3 `Retry` на адаптере сессии);
  - получение токена — при ошибках соединения/таймауте и 502/503/504, только циклом в `fetch_token` (запрос токена идёт через копию сессии без `Retry`, поэтому попытки не перемножаются);
  - POST/PUT/DELETE к API при ответах сервера (в том числе 5xx) и при обрыве после отправки не повторяются. При ошибке *установки* соединения (запрос ещё не отправлен) urllib3 повторяет любой метод — это безопасно, сервер запроса не получал.

## 8a. Очистка истории запусков (`viya/history.run`)

Подкоманда `cleanup-history --older-than <ISO 8601> [--limit N] [--dry-run] [--managed-by <метка>]` — разовая расчистка запусков, накопившихся до появления `expiresAfter`.

- Удаляются только **наши** завершённые запуски: по метке, встроенной в сам запуск, — `jobRequest.properties.managedBy` (серверный фильтр `eq(jobRequest.properties.managedBy,…)` + `lt(creationTimeStamp,…)` + `not(in(state,'pending','running'))`, проба P6). Поэтому находятся и запуски уже пересозданных jobRequest. Метка, состояние и дата каждого запуска перепроверяются перед DELETE.
- Метка — `--managed-by`, иначе `managed_by` из `deploy.yaml` активной сборки (сборка v2 без `deploy.yaml` — legacy-метка с предупреждением; нет активной сборки и `--managed-by` — ошибка без запросов к Viya).
- `--older-than` не меньше `P1D` (`MIN_OLDER_THAN`); если срок хранения какого-то джоба активной сборки больше, выводится предупреждение со списком джобов.
- Пачками (`BATCH_SIZE`) от старых к новым (`sortBy=creationTimeStamp:ascending,id:ascending`), полный список не выкачивается; `--limit` ограничивает число удалений за прогон, повторный запуск продолжает с того же места. Отдельный DELETE лога не нужен: Viya удаляет его вместе с запуском.
- Остановка с кодом 1: 20 ошибок DELETE подряд (`MAX_CONSECUTIVE_ERRORS`) или ответ 401. Код 1 и при частичных ошибках.
- Аудит: перед первым DELETE — сводка (`cleanup-history-plan`: сколько, диапазон дат, id первого и последнего), по завершении — итог (`cleanup-history`), прерванный прогон — со статусом FAIL. `--dry-run` ничего не удаляет и в журнал не пишет.

## 9. Реквизиты Viya: env-файл

- Путь по умолчанию — `<custom_config>/viya-deploy.env`; если его нет, а есть `aml-deploy.env` — он. `--env-file` задаёт другой путь (его используют локальные API-тесты).
- Формат: `KEY=VALUE`, строки с `#` и пустые пропускаются, разбивка по первому `=`; пустое значение отличается от отсутствующего ключа.
- Ключи: `VIYA_URL` (http(s), хвостовой `/` убирается), `VIYA_USER`, `VIYA_PASSWORD` — обязательны и непусты; `VIYA_CLIENT_ID` (дефолт `sas.cli`), `VIYA_CLIENT_SECRET` (дефолт пусто), `VIYA_CA_BUNDLE`, `VIYA_VERIFY_TLS` (дефолт true), `VIYA_TIMEOUT` (дефолт 60 с); `VIYA_CAS_SERVER` — CAS-сервер load-джобов (необязателен, если сервер на стенде один).
- Legacy v2: если `VIYA_URL` нет, но есть `AML_DEPLOY_VIYA_TENANT/HOST/USER/PASSWORD`, URL строится как `https://<tenant>.<host>`, выводится предупреждение. Необязательные ключи `VIYA_*` действуют и для legacy-файла.
- Файл читается только для шага Viya и не должен попадать ни в git, ни в сборку.

## 10. Пакет и офлайн-установка

- Дистрибутив `viya-deploy`, console scripts `viya-deploy` и `aml-deploy` (оба → `amldeploy.cli:main`). Импортируемый пакет остаётся `amldeploy`: переименование дало бы много изменений без пользы для пользователя.
- Сервер: Python 3.8.8 без PyPI. Пины `requirements.txt` — последние версии с поддержкой 3.8. Колёса скачиваются на машине с интернетом (`pip download ... --python-version 38 --only-binary=:all:` в `wheels/`) и ставятся `bin/bootstrap.sh` через `pip install --no-index --find-links wheels/`. Если `wheels/` пуст, установка идёт из PyPI.
- На dev-машине: `pip install -e .` по именам из `pyproject.toml` без пинов.
- Лаунчеры и `bootstrap.sh` хранятся в git с режимом 100755 и LF (`.gitattributes: bin/* text eol=lf`).

## 11. Ограничения среды

- Сервер: Python 3.8.8, нет PyPI, нет `tarfile` filters, может не быть `zoneinfo`.
- Viya 3.5: расписания только `minutely`, `hourly`, `daily`; часто самоподписанный TLS-сертификат (нужен `VIYA_CA_BUNDLE`).
- Репозитории контента часто ведутся на Windows (`core.filemode=false`), поэтому `+x` для `*.sh` выставляется при разворачивании.
- Блокировки параллельных запусков нет (B2).

## 12. Ключевые решения и причины

| Решение | Причина |
|---|---|
| Один пакет и для сборки, и для разворачивания; упаковка и распаковка в одном модуле `archive.py` | Сборщик не может записать то, что разворачиватель не прочитает. |
| `FORMAT_VERSION` для записи и `SUPPORTED_FORMAT_VERSIONS` для чтения | Новый инструмент принимает сборки v2 (откат через `switch`), а старый явно отказывает сборкам v3. |
| Проектный конфиг `deploy.yaml` в сборке; legacy-значения v2 только в `legacy.py` | Любой проект настраивается без правки кода; AML-репозиторий без `deploy.yaml` ведёт себя как раньше, дублей и сирот в Viya не появляется. |
| Сборка из `git archive <ref>`, а не из рабочей копии | Воспроизводимый состав; конфиг проверяется в той же версии, что попадёт в архив. |
| Версионированные `build/<name>`, один симлинк `current` с атомарной заменой; активная сборка не перезаписывается | Мгновенный откат через `switch`; SAS видит либо старую, либо новую сборку целиком. |
| Пути от корня `custom_config`, переменные окружения не нужны | Корень передаёт лаунчер; запуск из cron и вручную ведёт себя одинаково. |
| Отдельный env-файл инструмента | Реквизиты деплоя не смешиваются с SAS-рантаймом; файл не переключается вместе со сборкой. |
| TLS проверяется по умолчанию, отключение только явное и громкое | Пароль и токен не уходят на неподтверждённый сервер незаметно. |
| Новые имена (`viya-deploy`, `viya-deploy.env`, `deploy.log`, `viya-deploy.config`) с чтением старых | Уже установленный сервер продолжает работать после апгрейда без переименований. |
| Идемпотентный reconcile с метками `managedBy` и `jobKey` | Повторный деплой не порождает дублей; свои объекты отличаются от созданных вручную. |
| Удаление в Viya только по явным флагам | Защита объектов, созданных вручную. |
| Папки инструмент не удаляет никогда, включая лишние подпапки модулей джобов (решение владельца 2026-11-21) | Одно правило для шага content и cleanup модулей; папка может содержать чужое, а пустую убрать руками дёшево. |
| Предохранитель `--max-delete` (дефолт 20, `0` — запрет): все удаления лишнего считаются до первого DELETE, превышение — ничего не удаляется, rc=1, и в dry-run (решение владельца 2026-11-21) | Пока нет резервной копии (фаза 3b), ошибочная сборка или корень не должны снести окружение; частичное удаление хуже, чем никакого. |
| Срок хранения запусков (`expiresAfter`) обязателен у всех наших jobRequest, дефолт `P7D`; меняется PUT на месте | Без срока запуски и логи копятся бесконечно (613 700 на aml3). Пересоздание jobRequest сломало бы ссылку расписания. |
| `startDate` расписания не сравнивается | Иначе расписание пересоздавалось бы при каждом запуске. |
| Дерево `content/` с типом по суффиксу; джобы из `*.job/` — через ту же модель, что jobs-конфиг | Репозиторий читается как SAS Content; один конвейер джобов (метки, `expiresAfter`, `load:`, preflight) без второй реализации. |
| Всё под `root_folder_path` управляется сборкой: лишние отчёты и файлы удаляются во всём дереве (с `--allow-delete`), но только если в сборке есть хотя бы один отчёт или файл `content/` (иначе дерево не обходится); служебные файлы джобов, ярлыки (ни шагом content, ни cleanup модулей), папки шагом content и объекты вне корня — никогда (решение владельца 2026-11-21, заменило `managed_folders`) | Корень проекта — его собственная зона; список управляемых папок легко забыть обновить. Без дерева ожидаемых объектов нет, и уборка снесла бы все отчёты. Формы и подсказки — части джобов. |
| Content отчёта сравнивается без полей, которые Viya меняет сама (`REPORT_VOLATILE_KEYS`, одна константа) | Иначе каждый деплой обновлял бы отчёт; список уточняется api-сценарием. |
| 412 → перечитать, сравнить, один повтор; второй 412 — ошибка | Не затирать чужую правку молча и не зацикливаться. |
| Content-Type файлов по своей таблице расширений, а не `mimetypes` | `mimetypes` зависит от ОС (`/etc/mime.types`, реестр Windows), сборки на разных машинах давали бы разный результат. |
| Ленивая инициализация клиента Viya | `build`, `list` не требуют реквизитов и сети. |
| Audit-лог только на дозапись | Трассируемость действий на сервере. |

## Расхождения код/документация

Расхождения прежнего README и комментариев с кодом, найденные на версии 0.1.1. Статус — после фаз 0–1.

1. **Симлинки** — закрыто. Модель одного симлинка `current` отражена в README, docstring и тестах.
2. **Путь к конфигу и env на сервере** — закрыто. Везде `custom_config/current/...`; путь к jobs-конфигу задаёт `deploy.yaml`.
3. **Раскладка репозитория** — закрыто. Состав сборки задаёт `deploy.yaml: content_dirs`; инструмент не обязан лежать в `deploy/`. AML-конфиги перенесены в `examples/aml/`.
4. **Каталог архивов** — закрыто. `<repo>/<dist_dir>`, дефолт `dist`.
5. **Проверка версии при деплое** — частично. `release`/`switch` без `--no-viya` проверяют jobs-конфиг и preflight load-джобов до переключения `current` (фаза 4); с `--no-viya` конфиг не проверяется, `switch` не читает `BUILD_INFO` (раздел 6, бэклог B1).
6. **`--dry-run`** — закрыто (B4, раздел 5).
7. **Лаунчер** — закрыто. Корень берётся из `bin/viya-deploy.config` (или legacy `bin/aml-deploy.config`); описание в `settings.py` исправлено.
8. **Версия Python на dev** — закрыто. README: 3.8+, для строгой timezone 3.9+.
9. **Имя локального env-файла тестов** — закрыто. `pyproject.toml` и `requirements-dev.txt` ссылаются на `tests/viya-deploy.local.env` (или legacy `tests/aml-deploy.local.env`).
10. **Секрет в git** — частично. `tests/aml-deploy.local.env` и `__pycache__` сняты с индекса (ab7962e). За владельцем: сменить пароль и решить, переписывать ли историю.
11. **Ссылка на список «Не сделано»** — закрыто, список в разделе ниже.

## Известные ограничения

Функций нет:
- автоматического переноса архива на сервер по сети — сейчас вручную, scp/rsync;
- импорта DDL/DML/WebDAV в БД при изменениях;
- сборки и деплоя custom VI (Angular);
- экспорта со среды — фаза 3 плана;
- переноса описания (`description`) отчётов и файлов, резервной копии перед `--allow-delete` (фаза 3b).

Ограничения текущей реализации (подробности — в `REVIEW.md`):
- релиз не транзакционен относительно Viya, нет команды `rollback`, нет блокировки, нет очистки старых сборок и временных `.incoming-*`/`.trash-*` после обрыва (B1, B2, B9);
- активная сборка хранится в двух местах: в `build/.current` и в симлинке `current`;
- O(N²) запросов (B6; у отчётов и файлов — по одному листингу members на объект), checksum архива (B8) — бэклог. B5 (экранирование фильтров) закрыт в фазе 2;
- срок хранения получают только запуски через наш jobRequest (джобы с расписанием); ручные запуски из SAS Studio / Environment Manager его не получают, накопленные до первого деплоя запуски срок не получают;
- чужие Compute-джобы со своим SAS-кодом (PROC CASUTIL и т.п.), грузящие ту же таблицу, preflight load-джобов не распознаёт;
- при пересоздании jobRequest из-за изменённого определения его расписание остаётся битым в Viya (бэклог фазы 0).
