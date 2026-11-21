"""
Legacy-значения формата v2 (AML-деплой до фазы 1) — ЕДИНСТВЕННОЕ место, где они записаны.

Нужны для обратной совместимости с уже работающим AML-сервером:
- репозиторий/сборка без deploy.yaml получает эти значения как дефолты проектного конфига;
- метка jobRequest managedBy и формат jobKey=<folder>/<job> не меняются, иначе уже созданные
  объекты в Viya стали бы «чужими» (дубли и сироты);
- расписание без timezone в конфиге version 2 исторически ставилось в Europe/Moscow; для версии 3
  тихого дефолта нет (см. viya/config/loader.py);
- срок хранения запусков для сборки без deploy.yaml (JOB_EXPIRES_AFTER).

Здесь же legacy-ключи env-файла (AML_DEPLOY_*; env_file.py реэкспортирует их как LEGACY_KEY_*) и
legacy-имена файлов на сервере (env-файл, audit-лог), которые используются, если новых ещё нет.
"""

# метка properties.managedBy у наших jobRequest
MANAGED_BY = "deploy_job"

# timezone расписаний без явного timezone для jobs-конфига version 2
DEFAULT_TIMEZONE_V2 = "Europe/Moscow"

# срок хранения запусков (jobRequest.expiresAfter) для сборки без deploy.yaml: у v2 срока не было
# вовсе, но бессрочных наших джобов больше нет (фаза 1.5) — берётся тот же дефолт, что и у deploy.yaml
JOB_EXPIRES_AFTER = "P7D"

# каталоги верхнего уровня репозитория, попадавшие в сборку v2
CONTENT_DIRS = ["env", "jobs"]

# расположение jobs-конфига и его схемы в репозитории/сборке v2
JOBS_CONFIG = "jobs/config.yaml"
JOBS_SCHEMA = "jobs/config.schema.yaml"

# версия формата, в которой действуют legacy-дефолты timezone
FORMAT_VERSION_V2 = 2

# ключи старого env-файла: URL Viya собирается как https://<tenant>.<host>
KEY_VIYA_TENANT = "AML_DEPLOY_VIYA_TENANT"
KEY_VIYA_HOST = "AML_DEPLOY_VIYA_HOST"
KEY_VIYA_USER = "AML_DEPLOY_VIYA_USER"
KEY_VIYA_PASSWORD = "AML_DEPLOY_VIYA_PASSWORD"
VIYA_KEYS = (KEY_VIYA_TENANT, KEY_VIYA_HOST, KEY_VIYA_USER, KEY_VIYA_PASSWORD)

# имена файлов в custom_config уже установленного сервера v2
ENV_FILE_NAME = "aml-deploy.env"   # если нет viya-deploy.env
AUDIT_LOG_NAME = "aml_deploy.log"  # logs/<имя>; если файл уже есть, а logs/deploy.log нет
