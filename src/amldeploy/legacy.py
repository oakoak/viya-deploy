"""
Legacy-значения формата v2 (AML-деплой до фазы 1) — ЕДИНСТВЕННОЕ место, где они записаны.

Нужны для обратной совместимости с уже работающим AML-сервером:
- репозиторий/сборка без deploy.yaml получает эти значения как дефолты проектного конфига;
- метка jobRequest managedBy и формат jobKey=<folder>/<job> не меняются, иначе уже созданные
  объекты в Viya стали бы «чужими» (дубли и сироты);
- расписание без timezone в конфиге version 2 исторически ставилось в Europe/Moscow; для версии 3
  тихого дефолта нет (см. viya/config/loader.py).

Legacy-ключи env-файла (AML_DEPLOY_*) живут в env_file.py.
"""

# метка properties.managedBy у наших jobRequest
MANAGED_BY = "deploy_job"

# timezone расписаний без явного timezone для jobs-конфига version 2
DEFAULT_TIMEZONE_V2 = "Europe/Moscow"

# каталоги верхнего уровня репозитория, попадавшие в сборку v2
CONTENT_DIRS = ["env", "jobs"]

# расположение jobs-конфига и его схемы в репозитории/сборке v2
JOBS_CONFIG = "jobs/config.yaml"
JOBS_SCHEMA = "jobs/config.schema.yaml"

# версия формата, в которой действуют legacy-дефолты timezone
FORMAT_VERSION_V2 = 2
