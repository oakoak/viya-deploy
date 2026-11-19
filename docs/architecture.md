# Архитектура aml-deploy

Это основной документ архитектуры проекта. Планы (`plans/`) и README ссылаются сюда и не повторяют его содержание.
Источник истины — код в `src/amldeploy` и `bin/`. Документ описывает состояние кода на версии пакета `0.1.1` (`FORMAT_VERSION = 2`).
Где прежний README расходится с кодом, это отмечено в разделе [Расхождения код/документация](#расхождения-коддокументация).

## 1. Назначение и границы

`aml-deploy` — Python-инструмент (пакет `amldeploy`), который одним кодом:

1. **собирает** архив `build-<name>.tar.gz` из каталогов `env/` и `jobs/` git-репозитория (на машине разработчика или в CI);
2. **разворачивает** архив на сервере SAS AML: распаковывает в `custom_config/build/<name>/` и атомарно переключает симлинк `custom_config/current`;
3. **деплоит** job definitions, jobRequest'ы и расписания в SAS Viya 3.5 через REST API по `jobs/config.yaml` активной сборки.

Входит в систему:
- подкоманды `build`, `list`, `switch`, `release`, `deploy` (`src/amldeploy/cli.py`);
- лаунчер `bin/aml-deploy` и установщик `bin/bootstrap.sh`;
- контракт формата архива и `config.yaml` (`FORMAT_VERSION`).

Не входит в систему:
- содержимое `env/` (SAS-код, скрипты) и `jobs/config.yaml` — их ведёт основной репозиторий, инструмент их только упаковывает и читает;
- перенос архива на сервер (выполняется вручную: scp/rsync);
- SAS-рантайм и его `params.env`: инструмент их не читает и не меняет;
- импорт DDL/DML/WebDAV и сборка custom VI (см. [Известные ограничения](#известные-ограничения)).

Прежний набор из bash и Python (`build_env.sh`, `deploy_env.sh`, `deploy_job.py`, `deploy_viya/`) и патч-механизм `amltool` удалены. Их заменяет этот пакет.

## 2. Компоненты

| Модуль | Ответственность |
|---|---|
| `cli.py` | argparse, подкоманды, поиск корня git-репозитория (`_find_repo_root`), код возврата (1, если в Viya-отчёте есть `failed`). |
| `__main__.py` | `python -m amldeploy`. |
| `version.py` | `FORMAT_VERSION` (контракт) и `TOOL_VERSION` (= `amldeploy.__version__`, только для информации). |
| `settings.py` | Все пути выводятся из корня `custom_config`, переменные окружения не используются: `aml-deploy.env`, `build/`, `current`, `current/env`, `current/jobs/config.yaml`, `logs/`. |
| `build.py` | Подкоманда `build`: имя сборки, коммит, дата, валидация `jobs/config.yaml` из git-ref, вызов упаковки, запись в audit-лог. |
| `archive.py` | Формат архива: упаковка (`git archive` → tar.gz + `BUILD_INFO`), чтение `BUILD_INFO`, проверка `FORMAT_VERSION`, распаковка с проверкой путей. Упаковка и распаковка нарочно лежат в одном модуле. |
| `release.py` | Файловая часть на сервере: `deploy_archive` (распаковать и переключить), `switch_to_build`, `list_builds`, `chmod +x` для `*.sh`, маркер `build/.current`. |
| `env_file.py` | Разбор `aml-deploy.env` (`KEY=VALUE`), ключи `AML_DEPLOY_VIYA_*`, `require` и `require_nonempty`. |
| `audit_log.py` | Журнал действий только на дозапись: `custom_config/logs/aml_deploy.log`, формат `TIMESTAMP \| ACTION \| STATUS \| DETAILS`. |
| `viya/client.py` | `ViyaClient`: OAuth password grant (`/SASLogon/oauth/token`, клиент `sas.cli`), одна `requests.Session`, GET/POST/PUT/DELETE, пагинация по `links.next`. Клиент создаётся лениво, только когда команда идёт в Viya. |
| `viya/config/loader.py` | Загрузка `config.yaml`, проверка по JSON Schema, проверка `version == FORMAT_VERSION`, бизнес-правила (уникальные имена job'ов, timezone), подстановка значений по умолчанию (`type=Compute`, `description=""`, `parameters=[]`, `parameters[].version=1`). |
| `viya/deploy.py` | Оркестратор деплоя в Viya (порядок описан в разделе 8). |
| `viya/folders.py` | Папки SAS Content: создание пути, список содержимого. |
| `viya/job_definitions.py` | Создание, обновление и пропуск job definition. Изменение определяется по `name, description, type, code, parameters`. |
| `viya/job_requests.py` | jobRequest'ы с метками `managedBy=deploy_job` и `jobKey=<module>/<job>`. |
| `viya/scheduler.py` | Расписания `minutely`, `hourly`, `daily`; сравнение без учёта `startDate`. |
| `viya/cleanup.py` | Лишние объекты и пустые папки в управляемых папках. |
| `viya/orphans.py` | Анализ всего окружения: наши осиротевшие jobRequest'ы, чужие jobRequest'ы на наших определениях, битые ссылки. |
| `viya/reporting.py` | Отчёт: консоль и `custom_config/logs/deploy_report.{json,txt}`. |
| `bin/aml-deploy` | Bash-лаунчер: `TOOL_DIR` определяется по расположению лаунчера, `CUSTOM_CONFIG_ROOT` берётся из `bin/aml-deploy.config`, запуск через `venv/bin/python -m amldeploy` с `PYTHONPATH=src`. |
| `bin/bootstrap.sh` | Одноразовая установка: venv в `<tool>/venv`, зависимости из `wheels/` (офлайн) или из PyPI, запись `bin/aml-deploy.config`. Аргумент `-` включает dev-режим, в котором конфиг не пишется. |

## 3. Откуда берётся содержимое сборки

`build` работает только с **закоммиченным** содержимым git-ref, рабочая копия не используется:

- корень репозитория `repo_root` — ближайший вверх от текущего каталога каталог, в котором есть `.git` (`cli.py:21-29`). Если `.git` не найден, корнем молча становится текущий каталог;
- упаковываются каталоги `BUILD_CONTENT_DIRS = ["env", "jobs"]` **в корне этого репозитория**: `git archive --format=tar <ref> -- env jobs` (`archive.py:24,66-70`);
- до упаковки проверяются `jobs/config.yaml` и `jobs/config.schema.yaml`, прочитанные из того же ref через `git show <ref>:jobs/...` (`build.py:34-47`);
- архив по умолчанию пишется в `<repo_root>/deploy/dist/build-<name>.tar.gz` (`build.py:51`). Каталог задаётся флагом `-o`.

Из этого следует, что код рассчитан на раскладку **монорепозитория**, в котором `deploy/` — подкаталог рядом с `env/` и `jobs/`:

```
<repo>/            <- .git здесь
  env/             <- едет в сборку
  jobs/            <- config.yaml + config.schema.yaml, едут в сборку
  deploy/          <- этот инструмент (pyproject, src/, bin/, tests/)
    dist/          <- сюда build кладёт архивы
```

На это же рассчитаны тесты: `tests/unit/test_build.py:9` и `tests/unit/test_config_loader.py:8` ищут схему по пути `../../../jobs/config.schema.yaml`, то есть в `<repo>/jobs/`.

**Текущее состояние этого репозитория** (каталог `deploy/` вынесен в отдельный репозиторий):
- `.git` лежит в корне самого инструмента, а не уровнем выше;
- каталогов `env/` и `jobs/` нет. `config.yaml` и `config.schema.yaml` лежат в корне репозитория, и **код их не использует**: `build` ищет `jobs/config.yaml` в git-ref и упадёт на `git show HEAD:jobs/config.yaml`;
- архив по умолчанию попал бы в `<корень>/deploy/dist/`, а не в существующий пустой `<корень>/dist/`.

Как привести раскладку и код в соответствие, нужно решить отдельно (см. раздел 13).

## 4. Формат архива и BUILD_INFO

```
build-<name>.tar.gz
  <name>/
    env/...
    jobs/config.yaml
    jobs/config.schema.yaml
    BUILD_INFO
```

`BUILD_INFO` — текст в формате `KEY=VALUE` (`archive.py:28-35`):

| Ключ | Значение |
|---|---|
| `BUILD_NAME` | имя сборки |
| `FORMAT_VERSION` | версия контракта, с которой собран архив |
| `TOOL_VERSION` | версия пакета `amldeploy` (только для информации) |
| `BUILD_COMMIT` | полный SHA коммита git-ref |
| `BUILD_DATE` | время сборки в UTC, ISO-8601 |

При разворачивании `BUILD_INFO` ищется как первый обычный файл с таким именем в любом каталоге архива (`archive.py:106-114`). Имя каталога сборки на сервере берётся из `BUILD_INFO: BUILD_NAME`, а если ключа нет — из имени верхнего каталога архива (`release.py:107`).

## 5. Раскладка на сервере

Инструмент и рабочий каталог — **разные** каталоги:

```
/opt/sas/aml3/aml-deploy/            <- инструмент (копия deploy/), путь пример
  bin/aml-deploy                     <- лаунчер
  bin/bootstrap.sh
  bin/aml-deploy.config              <- создаёт bootstrap: CUSTOM_CONFIG_ROOT=...
  src/  requirements.txt
  wheels/                            <- офлайн-колёса
  venv/                              <- создаёт bootstrap

/opt/sas/aml3/custom_config/         <- рабочий каталог (--custom-config-root)
  aml-deploy.env                     <- реквизиты Viya (не в git, не в сборке, не переключается)
  build/
    <name>/
      BUILD_INFO
      env/
      jobs/
    .current                         <- имя активной сборки (служебный маркер)
  current -> build/<name>            <- ОДИН относительный симлинк на всю активную сборку
  logs/
    aml_deploy.log                   <- audit-лог
    deploy_report.json / .txt        <- отчёт последнего Viya-деплоя (dry-run: deploy_report.dry-run.*)
```

Пути, по которым код читает данные активной сборки (`settings.py`):
- `custom_config/current/env`;
- `custom_config/current/jobs/config.yaml` и `config.schema.yaml`.

Симлинков `custom_config/env` и `custom_config/jobs` код **не создаёт**. SAS-потребители (`get_param.sh`, `m_load_env.sas`, autoexec, cron) должны ссылаться на `custom_config/current/env`. Проверка этого не проведена (REVIEW.md, B7).

### Переключение (`release.switch_to_build`)

1. Проверить, что `build/<name>` существует.
2. Создать `custom_config/.current.new -> build/<name>` и выполнить `os.replace` на `custom_config/current`. Это атомарная замена симлинка.
3. Записать `<name>` в `build/.current`.
4. Записать событие в audit-лог (`switch-symlink`).

`list` определяет активную сборку по маркеру `build/.current`, а не по симлинку (`release.py:89`).

### Разворачивание архива (`release.deploy_archive`)

1. Прочитать `BUILD_INFO` без полной распаковки и проверить `FORMAT_VERSION`. При несовпадении работа останавливается до записи на диск.
2. Распаковать архив во временный каталог (`tempfile.mkdtemp()`, обычно `/tmp`) с проверкой, что пути не выходят за его пределы.
3. Если `build/<name>` уже есть, удалить его (`rmtree`) и перенести новый (`shutil.move`). Удаляется и активная сборка.
4. Выставить `+x` всем `*.sh` в сборке. Причина: репозиторий ведётся на Windows с `core.filemode=false`, и исполняемый бит не попадает в git.
5. Переключить симлинк (см. выше).
6. Шаг Viya, если не задан `--no-viya` (см. раздел 8).

## 6. Модель версий

| Сущность | Где задаётся | Смысл |
|---|---|---|
| `BUILD_NAME` | `-n/--name` или имя git-ветки для `-r` (`git rev-parse --abbrev-ref`), `/` заменяется на `_` | что развёрнуто, имя каталога в `build/`. Для отсоединённого HEAD имя нужно задать явно. |
| `FORMAT_VERSION` | `src/amldeploy/version.py` (сейчас `2`) | контракт: структура архива и `BUILD_INFO` **и** поле `version:` в `config.yaml`. Повышается только при несовместимом изменении механизма. |
| `TOOL_VERSION` | `src/amldeploy/__init__.py` (`0.1.1`) | версия инструмента, пишется в `BUILD_INFO` и ни с чем не сверяется. |

История `FORMAT_VERSION`: 1 — `env/` и `jobs/`; 2 — то же. Каталог `api-service/` позже убран из сборки, номер при этом не меняли.

### Где проверяется FORMAT_VERSION

| Команда | Проверка | Когда | Последствия при несовпадении |
|---|---|---|---|
| `build` | `config.yaml: version` из git-ref (`build.py:57` → `loader._check_version`) | до упаковки | архив не создаётся |
| `release` | `BUILD_INFO: FORMAT_VERSION` (`release.py:105-106`) | до записи на диск | диск не тронут |
| `release` (без `--no-viya`) | `config.yaml: version` активной сборки (`deploy.py:65`) | **после** распаковки и переключения симлинка | сборка уже активна, Viya не тронут |
| `release --no-viya` | `config.yaml` не проверяется | — | — |
| `switch` | `BUILD_INFO` **не проверяется**; `config.yaml: version` проверяется только в шаге Viya | после переключения | сборка уже активна |
| `deploy` | только `config.yaml: version` текущей сборки | до обращения к Viya | Viya не тронут |

## 7. Конфиг jobs: config.yaml и config.schema.yaml

В сборке оба файла лежат в `jobs/`. На сервере их читают по пути `custom_config/current/jobs/`. Схема — JSON Schema draft-07, она едет в той же сборке, что и конфиг.

Структура (по `config.schema.yaml`):

```yaml
version: 2                     # == FORMAT_VERSION
root_folder_path: /Environment # корневая папка SAS Content
modules:                       # minItems: 1
  - folder_name: WLF           # подпапка root_folder_path
    jobs:                      # minItems: 1
      - name: ...              # уникально в модуле
        code: |                # SAS-код inline
        description: ...       # по умолчанию ""
        type: Compute          # по умолчанию
        parameters: [{name, type, defaultValue, required, version}]
        schedule:              # необязательно
          type: daily          # daily: every, at "HH:MM"; minutely/hourly: every
          every: 1
          at: "02:30"
          timezone: Europe/Moscow  # по умолчанию Europe/Moscow
```

Сверх схемы проверяются `version == FORMAT_VERSION`, уникальность имён job'ов внутри модуля и существование timezone. Timezone проверяется строго только при наличии `zoneinfo` (Python 3.9+); на Python 3.8 без backports проверка пропускается.

## 8. Деплой в SAS Viya (`viya/deploy.run`)

Порядок действий:

1. Загрузить и проверить конфиг, прочитать `aml-deploy.env`, получить OAuth-токен.
2. Для каждого модуля:
   - `ensure_folder_path(root_folder_path/folder_name)` — недостающие папки создаются **даже в dry-run**;
   - для каждого job'а: job definition создаётся, обновляется или пропускается. Если определение обновилось, текущий jobRequest и расписание удаляются и создаются заново;
   - расписание приводится к конфигу: если `schedule` задан, создаётся jobRequest и расписание (при расхождении расписание пересоздаётся); если `schedule` убран, наш jobRequest и его расписание удаляются;
   - лишние объекты в папке модуля и пустые подпапки попадают в отчёт. С `--allow-delete` они удаляются.
3. Анализ всего окружения: наши осиротевшие jobRequest'ы (`managedBy=deploy_job`, но `jobKey` нет в конфиге), чужие jobRequest'ы на наших определениях, битые ссылки. С `--allow-delete-orphans` осиротевшие jobRequest'ы удаляются вместе с расписанием.
4. Отчёт выводится в консоль и пишется в `logs/deploy_report.{json,txt}`. Код возврата 1, если хотя бы один job завершился с ошибкой.

Как отличить свои объекты от чужих:
- jobRequest: свойства `managedBy=deploy_job` и `jobKey=<folder_name>/<job_name>`;
- расписание: у scheduler properties не сохраняются, поэтому принадлежность определяется по ссылке `request.uri` на наш jobRequest.

Флаги удаления `--allow-delete` и `--allow-delete-orphans` есть только у `deploy`. `switch` и `release` вызывают деплой без них и без dry-run (у `switch`) — см. `cli.py:89-105`.

Используемые эндпоинты: `/SASLogon/oauth/token`, `/folders/folders`, `/jobDefinitions/definitions`, `/jobExecution/jobRequests`, `/scheduler/jobs`. TLS-проверка по умолчанию выключена (`verify=False`), и в CLI она не настраивается.

## 9. Реквизиты Viya: aml-deploy.env

- Путь по умолчанию — `<custom_config>/aml-deploy.env`. Флаг `--env-file` задаёт другой путь; его используют локальные API-тесты.
- Формат: `KEY=VALUE`, строки с `#` и пустые строки пропускаются, разбивка идёт по первому `=`.
- Обязательные непустые ключи: `AML_DEPLOY_VIYA_TENANT`, `AML_DEPLOY_VIYA_HOST`, `AML_DEPLOY_VIYA_USER`, `AML_DEPLOY_VIYA_PASSWORD`. Адрес хоста: `https://<TENANT>.<HOST>`.
- Файл читается только для шага Viya. `build`, `list`, `switch --no-viya` и `release --no-viya` без него работают.
- Файл содержит секрет и не должен попадать ни в git, ни в сборку. С SAS-шным `params.env` он не связан. Миграция с `params.env`: `mvgViyaActiveTenantName` → `AML_DEPLOY_VIYA_TENANT`, `mvgViyaHost` → `..._HOST`, `mvgViyaAdminUserName` → `..._USER`, `mvgViyaAdminUserPass` → `..._PASSWORD`.

## 10. Офлайн-установка

- На сервере SAS-хост с Python 3.8.8 без доступа к PyPI. Пины в `requirements.txt` — последние версии, которые ещё поддерживают 3.8 (`requests==2.32.4`, `PyYAML==6.0.3`, `jsonschema==4.23.0` и транзитивные зависимости).
- На машине с интернетом выполняется `pip download -r requirements.txt` с параметрами `--platform manylinux2014_x86_64 --python-version 38 --implementation cp --abi cp38 --only-binary=:all:` в каталог `wheels/`, затем `wheels/` копируется на сервер вместе с инструментом.
- `bin/bootstrap.sh <custom_config_root>` создаёт venv и ставит зависимости через `pip install --no-index --find-links wheels/`. Если `wheels/` пуст, установка идёт из PyPI.
- На dev-машине пакет ставится через `pip install -e .` по именам из `pyproject.toml` (`requires-python >=3.8`) без пинов `requirements.txt`.

## 11. Ограничения среды

- Сервер: Python 3.8.8, нет PyPI, нет `tarfile` filters, может не быть `zoneinfo`.
- Viya 3.5: расписания только `minutely`, `hourly`, `daily`; самоподписанный TLS-сертификат.
- Исходники ведутся на Windows (`core.filemode=false`), поэтому `+x` для `*.sh` выставляется при разворачивании.
- Блокировки параллельных запусков нет.

## 12. Ключевые решения и причины

| Решение | Причина |
|---|---|
| Один пакет и для сборки, и для разворачивания; упаковка и распаковка в одном модуле `archive.py` | Раньше были две версии формата на двух машинах, которые синхронизировали вручную. Теперь сборщик не может записать то, что разворачиватель не прочитает. |
| Одна константа `FORMAT_VERSION` для архива и `config.yaml` | Ловит ситуацию «на сервере старый инструмент, а сборка в новом формате» и обратную. |
| Сборка из `git archive <ref>`, а не из рабочей копии | Воспроизводимый состав без локальных правок и мусора. Конфиг проверяется в той же версии, что попадёт в архив. |
| Версионированные каталоги `build/<name>` и один симлинк `current` с атомарной заменой | Мгновенный откат через `switch`; SAS видит либо старую, либо новую сборку целиком. Стабильный путь `current/env` избавляет от правки job definition на каждом релизе. |
| Пути считаются от корня `custom_config`, переменные окружения не нужны | Корень передаёт лаунчер через `bin/aml-deploy.config`; запуск из cron и вручную ведёт себя одинаково. |
| Отдельный `aml-deploy.env` вместо `params.env` | Реквизиты деплоя не смешиваются с SAS-рантаймом; файл не переключается вместе со сборкой. |
| Идемпотентный reconcile с метками `managedBy` и `jobKey` | Повторный деплой не порождает дублей; свои объекты отличаются от созданных вручную в UI. |
| Удаление в Viya только по явным флагам, по умолчанию лишнее попадает только в отчёт | Защита объектов, созданных вручную. |
| `startDate` расписания не сравнивается | Иначе расписание пересоздавалось бы при каждом запуске. |
| Ленивая инициализация клиента Viya | Команды без Viya (`build`, `list`) не требуют реквизитов и сети. |
| Audit-лог только на дозапись | Трассируемость действий на сервере. |

## Расхождения код/документация

Ниже — расхождения прежнего `README.md` и устаревших комментариев с кодом. Во всех случаях источником истины считается код.

1. **Симлинки.** README описывал отдельные симлинки `custom_config/env` и `custom_config/jobs` (по одному на каждый каталог сборки, «появятся новые — появятся симлинки») и тут же, ниже, один симлинк `current -> build/<name>/`. Код создаёт только `current` (`settings.py:57-70`, `release.py:56-72`). Устаревшие описания остались в коде: в docstring `release.py:2-4` и в комментарии `archive.py:22-23`. Тесты `tests/unit/test_release_symlinks.py` и `tests/unit/test_settings.py` проверяют старую модель и падают (REVIEW.md, раздел «Тесты»).
2. **Путь к конфигу и env на сервере.** README: `custom_config/jobs/config.yaml` и стабильный путь `custom_config/env`. Код: `custom_config/current/jobs/config.yaml` и `custom_config/current/env`.
3. **Раскладка репозитория.** README: `jobs/` в корне репозитория, `deploy/` — подкаталог. Код действительно ожидает `env/` и `jobs/` в корне git-репозитория (`archive.py:24`, `build.py:40-41`), но в этом репозитории корень совпадает с каталогом инструмента, `env/` и `jobs/` отсутствуют, а `config.yaml` и `config.schema.yaml` лежат в корне и в сборку не попадают. В таком виде `build` не работает.
4. **Каталог архивов.** README: `deploy/dist/`. Код: `<repo_root>/deploy/dist` (`build.py:51`). В этом репозитории это `<корень>/deploy/dist`, а не существующий `<корень>/dist`.
5. **Проверка версии при деплое.** README: «при `release`/`deploy` сверяются `BUILD_INFO` и `version` в конфиге; несовпадение → стоп, ничего не меняется». В коде `config.yaml: version` при `release` проверяется только в шаге Viya, уже после распаковки и переключения; при `--no-viya` не проверяется вовсе. `switch` не проверяет `BUILD_INFO`. `deploy` не читает `BUILD_INFO`. См. таблицу в разделе 6.
6. **`--dry-run`.** README: «показать Viya-изменения, не применяя». В коде `release --dry-run` распаковывает архив и переключает `current`; в Viya недостающие папки создаются и в dry-run (`deploy.py:84`, REVIEW.md B4).
7. **Лаунчер.** README и docstring `settings.py:3,9`: лаунчер лежит в `custom_config/bin/`, корень вычисляется как `dirname(dirname)`. В коде лаунчер находится в каталоге инструмента, а корень `custom_config` берётся из `bin/aml-deploy.config`, который пишет `bootstrap.sh` (`bin/aml-deploy:20-23`).
8. **Версия Python на dev.** README: 3.9+. `pyproject.toml`: `requires-python >=3.8`. 3.9+ нужен лишь для строгой проверки timezone.
9. **Имя локального env-файла тестов.** `pyproject.toml` (marker `api`) и `requirements-dev.txt` упоминают `tests/params.local.env`. Код тестов использует `tests/aml-deploy.local.env` (`tests/api/conftest.py:21`).
10. **Секрет в git.** README: `aml-deploy.env` и `tests/aml-deploy.local.env` «в git не входят». На деле `tests/aml-deploy.local.env` с реальными реквизитами дев-стенда попал в первый коммит (1ea72d8) вместе с `__pycache__/*.pyc`. Правила в `.gitignore` (`*.local.env`, `aml-deploy.env`, `bin/aml-deploy.config`, `__pycache__/`, `dist/`, `wheels/`, `venv/`) добавлены позже и уже отслеживаемые файлы не исключают: их нужно снять с индекса (`git rm --cached`) и вычистить из истории, а пароль считать скомпрометированным.
11. **Ссылка на список «Не сделано».** README ссылался на список в `/workspace/CLAUDE.md`, но там такого списка нет. Список перенесён в раздел ниже.

## Известные ограничения

Функции, которых нет (перенесено из прежнего README):
- автоматический перенос архива на сервер по сети — сейчас вручную, scp/rsync;
- импорт DDL/DML/WebDAV в БД при изменениях — замена механизма, ушедшего вместе с `amltool`;
- сборка и деплой custom VI (Angular) — отдельно от `env/`.

Ограничения текущей реализации (подробности и план исправлений — в `REVIEW.md`):
- имя сборки и содержимое архива проверяются недостаточно; повторный релиз сборки с тем же именем перезаписывает активную сборку на месте (A1–A3);
- TLS-проверка выключена; пароль не URL-кодируется (A4, A5);
- релиз не транзакционен относительно Viya, нет команды `rollback`, нет блокировки, нет очистки старых сборок (B1, B2, B9);
- у HTTP-запросов нет таймаутов и повторов (B3);
- активная сборка хранится в двух местах: в `build/.current` и в симлинке `current`.
