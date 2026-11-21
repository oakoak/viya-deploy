"""
Загрузка и валидация jobs/config.yaml.

Структура и обязательные поля описаны декларативно в config.schema.yaml (JSON Schema; по
умолчанию — схема из пакета, см. project_config). Здесь — только то, что JSON Schema плохо
выражает (version из SUPPORTED_FORMAT_VERSIONS, уникальность имён в модуле, валидация timezone)
и подстановка констант, которые в 99% случаев не нужно писать руками (job.type,
parameters[].version, schedule.timezone).

version конфига обязана входить в SUPPORTED_FORMAT_VERSIONS инструмента. Проверяется и при сборке
(build, до упаковки), и при деплое (deploy).

expires_after джоба (срок хранения запусков) проверяется здесь как ISO 8601 длительность больше нуля
(pattern схемы не ловит ноль и завершающий '\n'); дефолт из deploy.yaml подставляет viya/deploy.py.
Если схема — legacy jobs/config.schema.yaml v2 и не знает новых ключей (NEW_JOB_KEYS), выдаётся
понятная ошибка с подсказкой перейти на version 3.

load-джобы (секция load: вместо code:, фаза 4, см. amldeploy.viya.load_jobs): Compute-дефолты
(type, parameters) не подставляются — определение генерируется при деплое; description по
умолчанию "". Имена caslib/таблиц перепроверяются fullmatch (pattern схемы пропускает '\n').
Приёмник (target caslib.table, без учёта регистра) уникален по всем модулям — иначе ошибка
валидации (и при build, и при deploy).

timezone расписания без явного timezone: default_timezone проекта (deploy.yaml) -> для version 2
legacy-дефолт (legacy.DEFAULT_TIMEZONE_V2) -> для version 3 ошибка валидации (до запросов в Viya).

zoneinfo доступен с Python 3.9. На сервере 3.8.8 его может не быть (и backports не установлен) —
тогда валидация timezone деградирует до best-effort (строгая на dev/CI 3.9+, мягкая на 3.8). Так же
(проверка недоступна) трактуется пустая база timezone — Windows без пакета tzdata.
"""
import jsonschema
import yaml

from amldeploy import legacy
from amldeploy import project_config
from amldeploy.version import FORMAT_VERSION, SUPPORTED_FORMAT_VERSIONS
from amldeploy.viya import load_jobs

DEFAULT_JOB_TYPE = "Compute"
DEFAULT_PARAMETER_VERSION = 1

# ключи джоба, появившиеся после формата v2 (фаза 1.5+). Legacy-схема AML v2
# (jobs/config.schema.yaml, additionalProperties: false) их не знает — для неё отдельная ошибка.
NEW_JOB_KEYS = ("expires_after", "load")

def _load_yaml_text(text):
    return yaml.safe_load(text)


def _apply_defaults(config):
    for module in config.get("modules") or []:
        for job in module.get("jobs") or []:
            if load_jobs.is_load_job(job):
                # load-джоб: определение (type casl, parameters) генерируется при деплое
                # (load_jobs.render_definition), Compute-дефолты сюда не подставляются
                job.setdefault("description", "")
                continue
            job.setdefault("type", DEFAULT_JOB_TYPE)
            # description по умолчанию — пустая строка (а не отсутствие поля): update() в
            # job_definitions.py делает ТОЛЬКО поверхностный merge (dict(existing); .update(job)),
            # поэтому ключ, которого нет в job, никогда не перезаписывается и existing["description"]
            # навсегда останется тем, что было (обычно "" с сервера) — а content_matches() сравнивал бы
            # его с None из конфига вечно, на каждом прогоне ("изменение", которое невозможно погасить).
            # parameters — другой случай: это один ключ верхнего уровня, при апдейте перезаписывается
            # целиком (значит, список параметров сам по себе не нуждается в дефолте отдельных полей —
            # что мы туда положим, то на сервере и останется после первого же реального деплоя).
            job.setdefault("description", "")
            job.setdefault("parameters", [])
            for param in job["parameters"]:
                param.setdefault("version", DEFAULT_PARAMETER_VERSION)


def _check_version(config):
    version = config.get("version")
    if isinstance(version, bool) or version not in SUPPORTED_FORMAT_VERSIONS:
        supported = ", ".join(str(v) for v in SUPPORTED_FORMAT_VERSIONS)
        raise RuntimeError(
            f"jobs-конфиг: version={version!r} не поддерживается инструментом "
            f"(поддерживаются: {supported}; текущая FORMAT_VERSION={FORMAT_VERSION}). Обновите "
            f"инструмент или приведите конфиг к поддерживаемой версии."
        )


def _apply_timezones(config, default_timezone):
    """Проставить timezone расписаниям без него (до запросов в Viya, без тихого сдвига для v3)."""
    fallback = default_timezone
    if fallback is None and config.get("version") == legacy.FORMAT_VERSION_V2:
        fallback = legacy.DEFAULT_TIMEZONE_V2
    missing = []
    for module in config.get("modules") or []:
        for job in module.get("jobs") or []:
            schedule = job.get("schedule")
            if not schedule or schedule.get("timezone"):
                continue
            if fallback is None:
                missing.append(f"{module.get('folder_name')}/{job.get('name')}")
            else:
                schedule["timezone"] = fallback
    if missing:
        raise RuntimeError(
            "Ошибки валидации конфига:\n  - у расписаний нет timezone, а default_timezone в deploy.yaml "
            "не задан (для version 3 дефолта нет): " + ", ".join(missing)
        )


def _validate_business_rules(config):
    errors = []
    root = config.get("root_folder_path")
    if isinstance(root, str) and project_config.starts_with_my_folder(root):
        errors.append(f"root_folder_path {root!r}: {project_config.MY_FOLDER_HINT}")
    known = project_config.known_timezones()  # None — проверка недоступна (нет zoneinfo/tzdata)
    targets = {}  # (CASLIB, TABLE) -> ["module/job", ...] — приёмники load-джобов по всем модулям
    for m_idx, module in enumerate(config.get("modules") or []):
        module_label = module.get("folder_name", f"#{m_idx}")
        names_seen = set()
        for job in module.get("jobs") or []:
            name = job.get("name")
            if name:
                if name in names_seen:
                    errors.append(f"module '{module_label}': дублирующееся имя job'а в конфиге: '{name}'")
                names_seen.add(name)

            if load_jobs.is_load_job(job):
                bad_names = load_jobs.invalid_names(job)
                if bad_names:
                    errors.append(f"module '{module_label}', job '{name}': load: недопустимые имена "
                                  f"{', '.join(bad_names)} — ожидается {load_jobs.CAS_NAME_RE.pattern}")
                    continue
                targets.setdefault(load_jobs.target_key(job), []).append(f"{module_label}/{name}")

            if "expires_after" in job and project_config.parse_duration(job["expires_after"]) is None:
                errors.append(f"module '{module_label}', job '{name}': expires_after={job['expires_after']!r} — "
                              f"ожидается {project_config.DURATION_HINT}")

            schedule = job.get("schedule")
            if not schedule:
                continue
            tz_name = schedule.get("timezone")
            if tz_name and known is not None and tz_name not in known:
                errors.append(f"module '{module_label}', job '{name}': неизвестная timezone '{tz_name}'")

    for (caslib, table), owners in targets.items():
        if len(owners) > 1:
            errors.append(f"несколько load-джобов пишут в одну таблицу {caslib}.{table} (без учёта регистра): "
                          f"{', '.join(owners)}")

    if errors:
        raise RuntimeError("Ошибки валидации конфига:\n  - " + "\n  - ".join(errors))


def _unknown_new_keys(error):
    """Новые ключи джоба, которые схема отвергла как additionalProperties (legacy-схема v2)."""
    if error.validator != "additionalProperties" or not isinstance(error.instance, dict):
        return []
    known = (error.schema or {}).get("properties") or {}
    return [k for k in NEW_JOB_KEYS if k in error.instance and k not in known]


def _message(error):
    """oneOf с description (джоб: code | load) — понятный текст вместо «not valid under any of the given schemas»."""
    description = (error.schema or {}).get("description") if isinstance(error.schema, dict) else None
    if error.validator == "oneOf" and description:
        return description
    return error.message


def _validate_against_schema(config, schema):
    validator_cls = jsonschema.validators.validator_for(schema)
    validator_cls.check_schema(schema)
    validator = validator_cls(schema)
    schema_errors = sorted(validator.iter_errors(config), key=lambda e: list(e.path))
    new_keys = sorted({k for e in schema_errors for k in _unknown_new_keys(e)})
    if new_keys:
        raise RuntimeError(
            f"Ошибки валидации конфига (schema): ключи {', '.join(new_keys)} не поддерживаются схемой "
            f"jobs-конфига — это legacy-схема формата v2 (обычно {legacy.JOBS_SCHEMA}, "
            f"additionalProperties: false). Укажите в jobs-конфиге version: 3 — тогда используется схема "
            f"из пакета инструмента, — либо удалите/обновите {legacy.JOBS_SCHEMA} или jobs_schema из deploy.yaml."
        )
    if schema_errors:
        formatted = [f"{'/'.join(str(p) for p in e.path) or '<root>'}: {_message(e)}" for e in schema_errors]
        raise RuntimeError("Ошибки валидации конфига (schema):\n  - " + "\n  - ".join(formatted))


def validate_business_rules(config):
    """Бизнес-правила на уже сведённой модели (jobs-конфиг + джобы из content/, viya/config/model.py)."""
    _validate_business_rules(config)


def validate_dict(config, schema, default_timezone=None):
    """Проверка и дефолты для уже разобранного конфига (dict) — общий путь для jobs-конфига и джобов из
    content/ (model.py собирает для каждого такого джоба конфиг из одного модуля)."""
    _validate_against_schema(config, schema)
    _check_version(config)
    _validate_business_rules(config)
    _apply_timezones(config, default_timezone)
    _apply_defaults(config)
    return config


def load_and_validate_text(config_text, schema_text, default_timezone=None):
    """default_timezone — из проектного конфига (deploy.yaml), None если не задан."""
    return validate_dict(_load_yaml_text(config_text), _load_yaml_text(schema_text),
                         default_timezone=default_timezone)


def load_and_validate(config_path, schema_path, default_timezone=None):
    with open(config_path, "r", encoding="utf-8") as f:
        config_text = f.read()
    with open(schema_path, "r", encoding="utf-8") as f:
        schema_text = f.read()
    return load_and_validate_text(config_text, schema_text, default_timezone=default_timezone)
