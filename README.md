# aml-deploy — сборка и деплой env + jobs в SAS AML / SAS Viya

`aml-deploy` — один Python-инструмент (пакет `amldeploy`) для сборки и для разворачивания. На машине разработчика или в CI он упаковывает закоммиченные каталоги `env/` и `jobs/` в архив `build-<имя>.tar.gz`. На сервере он распаковывает архив в `custom_config/build/<имя>/`, атомарно переключает симлинк `custom_config/current` и деплоит job definitions и расписания в SAS Viya по `jobs/config.yaml`.

Совместимость сборки и деплоя обеспечивает константа `FORMAT_VERSION`: инструмент откажется разворачивать архив другого формата. Архитектура, раскладка на сервере, модель версий и известные расхождения описаны в [docs/architecture.md](docs/architecture.md).

## Установка

### Dev-машина (Python 3.8+, для строгой проверки timezone нужен 3.9+)

Из корня этого каталога:

```bash
pip install -e .                      # пакет + requests / PyYAML / jsonschema
pip install -r requirements-dev.txt   # pytest + requests-mock
```

После этого доступны `aml-deploy …` и `python -m amldeploy …`.

### Сервер (Python 3.8.8, без доступа к PyPI)

1. На машине с интернетом скачайте колёса под сервер:

   ```bash
   pip download -r requirements.txt --dest wheels \
     --platform manylinux2014_x86_64 --python-version 38 \
     --implementation cp --abi cp38 --only-binary=:all:
   ```

   Если менялись зависимости, повторите команду.
2. Скопируйте каталог инструмента вместе с `wheels/` на сервер, например в `/opt/sas/aml3/aml-deploy/`.
3. Один раз выполните bootstrap, указав корень `custom_config`:

   ```bash
   bin/bootstrap.sh /opt/sas/aml3/custom_config
   ```

   Скрипт создаст `venv/`, поставит зависимости из `wheels/` (если каталог пуст — из PyPI) и запишет путь в `bin/aml-deploy.config`. Дальше лаунчер `bin/aml-deploy` сам передаёт `--custom-config-root`. Аргумент `-` вместо пути включает dev-режим без деплоя.

## Команды

```
aml-deploy [--custom-config-root DIR] [--env-file FILE] <команда> ...

build   [-n ИМЯ] [-r GIT_REF] [-o КАТАЛОГ]                   собрать архив из git        [dev/CI]
list                                                         сборки на сервере, активная  [сервер]
switch  <имя> [--no-viya]                                    переключиться на сборку      [сервер]
release <архив> [--no-viya] [--dry-run]                      распаковать, переключить, Viya [сервер]
deploy  [--dry-run] [--allow-delete] [--allow-delete-orphans] только Viya по активной сборке [сервер]
```

Общие флаги `--custom-config-root` и `--env-file` ставятся **перед** именем команды.

### Сборка (dev/CI)

Команду запускают внутри git-репозитория, в корне которого лежат `env/` и `jobs/`. Упаковывается только закоммиченное содержимое ref.

```bash
aml-deploy build                    # имя сборки = текущая ветка ('/' -> '_')
aml-deploy build -n release_1.4     # явное имя
aml-deploy build -r v1.4 -n v1.4    # из тега/коммита; для отсоединённого HEAD имя обязательно
aml-deploy build -o /tmp/out        # другой каталог для архива (по умолчанию <repo>/deploy/dist)
```

Перед упаковкой `jobs/config.yaml` проверяется по схеме, и его `version` должна совпадать с `FORMAT_VERSION`.

> В нынешнем репозитории `env/` и `jobs/` нет, поэтому `build` здесь не сработает. Подробности — в [docs/architecture.md, раздел 3](docs/architecture.md#3-откуда-берётся-содержимое-сборки).

### Разворачивание (сервер)

Архив переносится на сервер вручную (scp/rsync).

```bash
bin/aml-deploy release build-release_1.4.tar.gz            # распаковать + переключить current + деплой в Viya
bin/aml-deploy release build-release_1.4.tar.gz --no-viya  # только файлы, без Viya
bin/aml-deploy list                                        # список сборок, активная помечена *
bin/aml-deploy switch release_1.3                          # откат на ранее распакованную сборку (+ Viya)
bin/aml-deploy deploy --dry-run                            # показать изменения в Viya для активной сборки
bin/aml-deploy deploy --allow-delete --allow-delete-orphans  # с удалением лишнего
```

Важно:
- `release --dry-run` относится **только** к шагу Viya: архив всё равно распаковывается, а `current` переключается. Для просмотра без изменений используйте `deploy --dry-run` на уже активной сборке. Даже в dry-run недостающие папки в Viya создаются.
- Повторный `release` архива с тем же именем перезаписывает каталог `build/<имя>`, в том числе активный.
- Флаги удаления есть только у `deploy`. `switch` и `release` ничего в Viya не удаляют.
- Если в Viya-отчёте есть ошибки, код возврата равен 1. Отчёт: `custom_config/logs/deploy_report.{json,txt}` (для `--dry-run` — `deploy_report.dry-run.{json,txt}`), журнал действий: `custom_config/logs/aml_deploy.log`.
- SAS-код должен ссылаться на активную сборку через `custom_config/current/env`.

## Реквизиты Viya: aml-deploy.env

Файл `custom_config/aml-deploy.env` в формате `KEY=VALUE` используется только этим инструментом. SAS-шный `params.env` и переменные окружения процесса не читаются.

```
AML_DEPLOY_VIYA_TENANT=      # адрес: https://<TENANT>.<HOST>
AML_DEPLOY_VIYA_HOST=
AML_DEPLOY_VIYA_USER=
AML_DEPLOY_VIYA_PASSWORD=
```

- Все четыре ключа обязательны и не могут быть пустыми. Шаблон — `tests/aml-deploy.local.env.example`.
- Другой путь можно задать флагом `--env-file`.
- Файл содержит пароль: не кладите его в git и в сборку.
- Миграция из `params.env`: значения переносятся из `mvgViyaActiveTenantName`, `mvgViyaHost`, `mvgViyaAdminUserName`, `mvgViyaAdminUserPass`.

## Тесты

```bash
pytest tests/unit   # офлайн, без Viya
pytest -m api       # против реального Viya; нужен tests/aml-deploy.local.env
pytest              # всё; api-тесты пропускаются, если локального env-файла нет
```

API-тесты создают объекты только в отдельной временной папке и удаляют их после себя (`tests/api/conftest.py`). Сейчас часть юнит-тестов падает: они ищут `jobs/` уровнем выше и проверяют старую модель симлинков. Подробности — в [REVIEW.md](REVIEW.md), раздел «Тесты».

## Документы

- [docs/architecture.md](docs/architecture.md) — архитектура, решения, расхождения код/документация, известные ограничения.
- [REVIEW.md](REVIEW.md) — ревью кода v0.1.1 и план исправлений.
- [plans/](plans/) — планы работ.
- [retrospectives/](retrospectives/) — ретроспективы.
