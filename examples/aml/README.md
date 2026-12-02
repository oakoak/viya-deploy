# Пример: проект AML

Раскладка репозитория контента AML для `viya-deploy` / `aml-deploy`:

```
deploy.yaml              проектный конфиг (что упаковывать, метка managedBy, timezone)
env/                     SAS-код окружения (в примере не приведён)
jobs/config.yaml         job definitions и расписания (version 2)
jobs/config.schema.yaml  схема jobs-конфига (копия схемы из пакета amldeploy/schemas)
```

`deploy.yaml` повторяет legacy-дефолты формата v2: `managed_by: deploy_job`,
`default_timezone: Europe/Moscow`, `content_dirs: [env, jobs]`, а `job_expires_after: P7D` —
дефолт срока хранения запусков. Поэтому AML-репозиторий можно собирать и без него — результат
в Viya будет тем же (`jobKey=<folder>/<job>`, `expiresAfter=P7D` у jobRequest).

Схема `jobs/config.schema.yaml` знает ключ джоба `expires_after` (свой срок вместо
`job_expires_after`). Если в репозитории лежит старая схема v2 без него, а конфиг остаётся
`version: 2`, ключ `expires_after` даст ошибку проверки: обновите схему или переведите конфиг
на `version: 3` (тогда берётся схема из пакета).

Чтобы начать свой проект, скопируйте этот каталог в корень репозитория контента, задайте
`project`, свою метку `managed_by` (два проекта на одном Viya не должны делить метку)
и `default_timezone`, затем `viya-deploy build` из любого места внутри репозитория.
Архив появится в `dist/` (или в `dist_dir` из `deploy.yaml`; `-o` переопределяет).
