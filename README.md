# viya-deploy — сборка и деплой контента в SAS Viya

`viya-deploy` — один Python-инструмент и для сборки, и для разворачивания. На машине разработчика или в CI он упаковывает закоммиченное содержимое репозитория контента (каталоги из `deploy.yaml`) в архив `build-<имя>.tar.gz`. На сервере он распаковывает архив в `<custom_config>/build/<имя>/`, атомарно переключает симлинк `<custom_config>/current` и деплоит job definitions и расписания в SAS Viya.

Совместимость сборки и деплоя задаёт `FORMAT_VERSION` (сейчас 3, сборки и конфиги версии 2 тоже принимаются). Архитектура, раскладка на сервере и модель версий описаны в [docs/architecture.md](docs/architecture.md). Прежнее имя инструмента — `aml-deploy`. Оно продолжает работать, см. [Миграция с aml-deploy (v2)](#миграция-с-aml-deploy-v2).

## Установка

### Dev-машина (Python 3.8+, для строгой проверки timezone нужен 3.9+)

Из корня репозитория инструмента:

```bash
pip install -e .                      # пакет viya-deploy + requests / PyYAML / jsonschema
pip install -r requirements-dev.txt   # pytest + requests-mock
```

После этого доступны команды `viya-deploy …` (и то же самое под именем `aml-deploy …`), а также `python -m amldeploy …`.

### Сервер (Python 3.8, без доступа к PyPI)

1. На машине с интернетом скачайте колёса под сервер:

   ```bash
   pip download -r requirements.txt --dest wheels \
     --platform manylinux2014_x86_64 --python-version 38 \
     --implementation cp --abi cp38 --only-binary=:all:
   ```

   Если менялись зависимости, повторите команду.
2. Выгрузите из git только то, что нужно для работы инструмента, и скопируйте на сервер вместе с `wheels/`, например в `/opt/viya-deploy/tool/`:

   ```bash
   git archive --format=tar.gz --prefix=viya-deploy/ -o viya-deploy.tar.gz <тег или ветка>
   ```

   В архив попадают только `bin/`, `src/`, `pyproject.toml`, `requirements.txt`, `README.md`. Документация, планы, тесты и примеры исключены правилами `export-ignore` в `.gitattributes`. Если в архив нужно добавить или убрать каталог, правьте `.gitattributes`. Команда берёт закоммиченное состояние, а не рабочую копию.
3. Один раз выполните bootstrap, указав корень `custom_config` — рабочий каталог, где будут лежать env-файл, `build/`, `current` и `logs/`:

   ```bash
   bin/bootstrap.sh /opt/viya-deploy/custom_config
   ```

   Скрипт найдёт Python (сначала `python3.8`), создаст `venv/`, поставит зависимости из `wheels/` (если каталог пуст — из PyPI) и запишет путь в `bin/viya-deploy.config`. Дальше лаунчер `bin/viya-deploy` сам передаёт `--root`. Аргумент `-` вместо пути включает dev-режим без деплоя.

## Проектный конфиг deploy.yaml

`deploy.yaml` лежит в корне репозитория контента и едет в сборку. Файл необязателен: без него действуют значения формата v2 (`content_dirs: [env, jobs]`, `managed_by: deploy_job`, timezone `Europe/Moscow` для конфигов версии 2).

```yaml
project: fraud                   # имя проекта, для логов и отчётов
content_dirs: [sas, jobs]        # каталоги верхнего уровня, которые попадают в сборку
jobs_config: jobs/config.yaml    # jobs-конфиг; должен лежать внутри одного из content_dirs
jobs_schema: null                # null — схема из пакета (или jobs/config.schema.yaml из сборки, если он есть)
dist_dir: dist                   # куда build кладёт архив, относительно корня репозитория
managed_by: fraud_deploy         # метка properties.managedBy у jobRequest этого проекта
default_timezone: UTC            # timezone расписаний, у которых он не указан
```

- Неизвестный ключ — ошибка: опечатка не превращается в тихий дефолт.
- `managed_by` должна быть своей у каждого проекта на одном Viya. Иначе проекты будут считать объекты друг друга своими или осиротевшими.
- Если у расписания нет timezone, а `default_timezone` не задан, конфиг `version: 3` не проходит проверку.
- Полный пример реального проекта — [examples/aml/](examples/aml/).

Формат `jobs/config.yaml` описан схемой `src/amldeploy/schemas/config.schema.yaml`. Поле `version` — 2 или 3.

## Реквизиты Viya: env-файл

Файл `<custom_config>/viya-deploy.env` в формате `KEY=VALUE` читает только этот инструмент. Переменные окружения процесса не используются. Шаблон — [tests/viya-deploy.local.env.example](tests/viya-deploy.local.env.example).

```
VIYA_URL=https://viya.example.com     # base URL, можно с портом и путём
VIYA_USER=deploy_user
VIYA_PASSWORD=...
# необязательные
VIYA_CLIENT_ID=                       # OAuth-клиент, по умолчанию sas.cli
VIYA_CLIENT_SECRET=                   # по умолчанию пусто
VIYA_CA_BUNDLE=/opt/viya-deploy/viya-ca.pem
VIYA_VERIFY_TLS=                      # true по умолчанию
VIYA_TIMEOUT=                         # секунды на один HTTP-запрос, по умолчанию 60
```

- `VIYA_URL`, `VIYA_USER`, `VIYA_PASSWORD` обязательны и не могут быть пустыми.
- Другой путь к файлу задаёт флаг `--env-file`.
- Файл содержит пароль: не кладите его в git и в сборку.
- Файл нужен только для шагов с Viya. `build`, `list`, `switch --no-viya` и `release --no-viya` работают без него.

### TLS

Сертификат Viya проверяется **всегда по умолчанию**. Если сертификат самоподписанный или выпущен внутренним CA:

1. Получите PEM корневого CA у администратора Viya. На Viya 3.5 доверенные CA обычно лежат в `/opt/sas/viya/config/etc/SASSecurityCertificateFramework/cacerts/trustedcerts.pem` на хосте Viya.
2. Положите файл на сервер деплоя и укажите **абсолютный** путь: `VIYA_CA_BUNDLE=/opt/viya-deploy/viya-ca.pem`.

Если сертификат не проходит проверку, инструмент останавливается с подсказкой про `VIYA_CA_BUNDLE`. Отключить проверку можно только явно: `VIYA_VERIFY_TLS=false` в env-файле или флаг `--insecure`. В этом случае каждый запуск выводит громкое предупреждение. Используйте это только для отладки.

## Команды

```
viya-deploy [--root DIR] [--env-file FILE] [--insecure] <команда> ...

build   [-n ИМЯ] [-r GIT_REF] [-o КАТАЛОГ]                   собрать архив из git          [dev/CI]
list                                                         сборки на сервере, активная    [сервер]
switch  <имя> [--no-viya] [--dry-run]                        переключиться на сборку        [сервер]
release <архив> [--no-viya] [--dry-run]                      распаковать, переключить, Viya [сервер]
deploy  [--dry-run] [--allow-delete] [--allow-delete-orphans] только Viya по активной сборке  [сервер]
```

Общие флаги ставятся **перед** именем команды. `--root` — короткое имя для `--custom-config-root`, оба работают.

### Сборка (dev/CI)

Запускается из любого места внутри git-репозитория контента. Упаковывается только закоммиченное содержимое ref.

```bash
viya-deploy build                    # имя сборки = текущая ветка ('/' -> '_')
viya-deploy build -n release_1.4     # явное имя
viya-deploy build -r v1.4 -n v1.4    # из тега/коммита; для отсоединённого HEAD имя обязательно
viya-deploy build -o /tmp/out        # другой каталог для архива (по умолчанию <repo>/<dist_dir>)
```

Перед упаковкой jobs-конфиг из того же ref проверяется по схеме, версии и timezone.

### Разворачивание (сервер)

Архив переносится на сервер вручную (scp/rsync).

```bash
bin/viya-deploy release build-release_1.4.tar.gz --dry-run   # ничего не меняет: проверка + план изменений в Viya
bin/viya-deploy release build-release_1.4.tar.gz             # распаковать + переключить current + деплой в Viya
bin/viya-deploy release build-release_1.4.tar.gz --no-viya   # только файлы, без Viya
bin/viya-deploy list                                         # список сборок, активная помечена *
bin/viya-deploy switch release_1.3                           # откат на ранее распакованную сборку (+ Viya)
bin/viya-deploy deploy --dry-run                             # план изменений в Viya для активной сборки
bin/viya-deploy deploy --allow-delete --allow-delete-orphans # с удалением лишнего
```

Важно:
- `--dry-run` ничего не меняет ни на диске, ни в Viya. В Viya уходят только чтение и запрос токена. Отчёт пишется в `logs/deploy_report.dry-run.{json,txt}`.
- Активная сборка не перезаписывается. Повторный `release` той же ветки ставит архив рядом как `<имя>-<commit8>` и переключает `current` на него. Прежняя сборка остаётся для `switch`.
- Флаги удаления есть только у `deploy`. `switch` и `release` ничего в Viya не удаляют.
- Если в Viya-отчёте есть ошибки, код возврата равен 1. Отчёт: `logs/deploy_report.{json,txt}`, журнал действий: `logs/deploy.log`.
- SAS-код должен ссылаться на активную сборку через `<custom_config>/current/...`.

## Миграция с aml-deploy (v2)

### Что продолжает работать без изменений

- **Старый env-файл.** Если `viya-deploy.env` нет, читается `aml-deploy.env`. Ключи `AML_DEPLOY_VIYA_TENANT/HOST/USER/PASSWORD` понимаются: URL собирается как `https://<tenant>.<host>`, при каждом запуске выводится предупреждение с предложением перейти на `VIYA_*`.
- **Старый лаунчер и конфиг.** `bin/aml-deploy` остаётся и делает то же, что `bin/viya-deploy`. Оба лаунчера читают `bin/viya-deploy.config`, а если его нет — `bin/aml-deploy.config`, записанный прежним bootstrap. Console script `aml-deploy` тоже остаётся.
- **Журнал.** Если на сервере уже есть `logs/aml_deploy.log`, запись продолжается в него.
- **Сборки v2.** Архивы и распакованные сборки с `FORMAT_VERSION=2` (без `deploy.yaml`) разворачиваются и переключаются через `switch`, в том числе для отката.
- **Объекты в Viya.** Без `deploy.yaml` метка остаётся `managedBy=deploy_job`, формат `jobKey=<folder>/<job>` тот же. Уже созданные jobRequest и расписания остаются «своими», дублей и сирот не появляется. Для AML-репозитория готовый `deploy.yaml` с теми же значениями лежит в [examples/aml/](examples/aml/).

### Что нужно сделать

- **TLS — обязательно.** Прежний инструмент не проверял сертификат. Новый проверяет, поэтому на стенде с самоподписанным сертификатом первый же деплой остановится с ошибкой TLS. До апгрейда добавьте в env-файл `VIYA_CA_BUNDLE=<путь к PEM>` (рекомендуется, см. [TLS](#tls)). Временный вариант — `VIYA_VERIFY_TLS=false`.
- **По желанию** создайте `viya-deploy.env` с ключами `VIYA_URL/VIYA_USER/VIYA_PASSWORD` (он приоритетнее старого файла). Значение `VIYA_URL` — `https://<прежний tenant>.<прежний host>`. Пока возможен откат на старый инструмент, **не удаляйте и не переименовывайте `aml-deploy.env`**: прежний `aml-deploy` читает только его и только ключи `AML_DEPLOY_VIYA_*`.
- **Каталог архивов сборки сменился.** Прежний инструмент клал архив в `<repo>/deploy/dist`, новый — в `<repo>/<dist_dir>`, по умолчанию `<repo>/dist`. В AML-монорепо либо задайте в `deploy.yaml` `dist_dir: deploy/dist` (архивы останутся на прежнем месте), либо добавьте `dist/` в `.gitignore` репозитория контента, чтобы архивы не попали в git.
- **Dev-машина: переустановка пакета.** Прежний дистрибутив назывался `amldeploy`, новый — `viya-deploy`, а модуль `amldeploy` и команда `aml-deploy` у них общие. Перед установкой нового удалите старый, иначе два дистрибутива перезапишут файлы друг друга:

  ```bash
  pip uninstall amldeploy
  pip install -e .
  ```

### Порядок апгрейда сервера

1. Сохраните копию текущего каталога инструмента (`bin/`, `src/`, `venv/`, `bin/aml-deploy.config`).
2. Добавьте в env-файл `VIYA_CA_BUNDLE` (или `VIYA_VERIFY_TLS=false`).
3. Замените `bin/` и `src/` новой версией. Если менялся `requirements.txt`, обновите `wheels/`.
4. Выполните `bin/bootstrap.sh <custom_config>` с прежним путём. Будет записан `bin/viya-deploy.config`, старый `bin/aml-deploy.config` останется для отката.
5. Проверьте без изменений: `bin/viya-deploy list`, затем `bin/viya-deploy deploy --dry-run`. Отчёт `logs/deploy_report.dry-run.txt` для текущей сборки v2 не должен содержать create для уже существующих job'ов и расписаний.
6. Дальше разворачивайте сборки, собранные новым инструментом (`viya-deploy build`).

### Откат

1. Если активна сборка, собранная новым инструментом, сначала переключитесь **новым** инструментом на сборку v2: `bin/viya-deploy switch <имя_v2>`.
2. Верните сохранённые `bin/` и `src/`. Старый лаунчер прочитает `bin/aml-deploy.config`.
3. Убедитесь, что в `custom_config` есть `aml-deploy.env` с ключами `AML_DEPLOY_VIYA_*`: старый инструмент не читает `viya-deploy.env` и ключи `VIYA_*`.

Сборки, собранные новым инструментом, имеют `FORMAT_VERSION=3`, даже если в `jobs/config.yaml` осталась `version: 2`. Старый `aml-deploy` их **не разворачивает**: `release` откажет до записи на диск. Поэтому для отката на старый инструмент нужна сборка v2 — уже распакованная на сервере или архив, собранный старым инструментом.

## Тесты

```bash
pytest tests/unit   # офлайн, без Viya
pytest -m api       # против реального Viya; нужен tests/viya-deploy.local.env (или прежний tests/aml-deploy.local.env)
pytest              # всё; api-тесты пропускаются, если локального env-файла нет
```

API-тесты создают объекты только в отдельной временной папке и удаляют их после себя (`tests/api/conftest.py`).

## Документы

- [docs/architecture.md](docs/architecture.md) — архитектура, решения, расхождения код/документация, известные ограничения.
- [examples/aml/](examples/aml/) — пример репозитория контента (проект AML).
- [REVIEW.md](REVIEW.md) — ревью кода v0.1.1 и план исправлений.
- [plans/](plans/) — планы работ.
- [retrospectives/](retrospectives/) — ретроспективы.
