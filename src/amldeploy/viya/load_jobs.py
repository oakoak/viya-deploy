"""
Джобы загрузки таблиц в CAS (фаза 4): секция `load:` джоба -> job definition `type: casl`.

Определение собирается при деплое (serverId известен только из Viya), загрузчик конфига лишь
валидирует `load:`. CASL-код одинаковый для всех load-джобов — шаблон из пакета
(amldeploy/templates/load_table.casl); всё, что отличает джобы, лежит в defaultValue параметров,
поэтому экспорт восстанавливает `load:` из параметров без разбора кода (spec_from_definition).

Провайдер casl передаёт параметры `%VAR-<имя>` в код как переменные CASL `<имя>` — только
объявленные в определении (необъявленные молча становятся missing), поэтому набор параметров и
переменных шаблона совпадает. Порядок параметров фиксирован: генерация детерминирована, а сервер
возвращает параметры как отправлены (проба P2) — повторный деплой даёт «без изменений».

Метка определения — properties [managedBy, jobKey, loadTemplateVersion] (проба P1). Сравнение с
сервером: job_definitions.CONTENT_KEYS + только наши ключи properties (чужие свойства не мешают).
Смена шаблона -> новая LOAD_TEMPLATE_VERSION -> одно законное обновление каждого load-джоба.
"""
import os
import re

from amldeploy.viya import job_definitions

LOAD_TEMPLATE_VERSION = "1"
TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "templates", "load_table.casl")

JOB_TYPE = "casl"
OUR_PROPERTY_KEYS = ("managedBy", "jobKey", "loadTemplateVersion")

PARAM_SERVER_ID = "serverId"
PARAM_SOURCE_CASLIB = "%VAR-sourceCasLib"
PARAM_SOURCE_TABLE = "%VAR-sourceTable"
PARAM_TARGET_CASLIB = "%VAR-destinationCasLib"
PARAM_TARGET_TABLE = "%VAR-destinationTable"
PARAM_PERSIST = "%VAR-persist"
PARAMETER_NAMES = (PARAM_SERVER_ID, PARAM_SOURCE_CASLIB, PARAM_SOURCE_TABLE, PARAM_TARGET_CASLIB,
                   PARAM_TARGET_TABLE, PARAM_PERSIST)

# то же, что cas_name в schemas/config.schema.yaml; fullmatch — потому что '$' в python-regex схемы
# пропускает завершающий '\n'
CAS_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,31}")

_template_cache = None


def template_code():
    """Текст CASL-шаблона (переводы строк нормализованы к \\n — одинаково на любой ОС)."""
    global _template_cache
    if _template_cache is None:
        with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
            _template_cache = f.read()
    return _template_cache


def is_load_job(job):
    return "load" in job


def _target_table(load):
    return (load.get("target") or {}).get("table") or load["source"]["table"]


def target_key(job):
    """Приёмник (CASLIB, TABLE) в верхнем регистре: CAS не различает регистр имён."""
    load = job["load"]
    return (load["target"]["caslib"].upper(), _target_table(load).upper())


def invalid_names(job):
    """Пути вида 'source.table' с недопустимыми именами caslib/таблицы (после проверки схемой)."""
    bad = []
    for side in ("source", "target"):
        for field in ("caslib", "table"):
            value = (job["load"].get(side) or {}).get(field)
            if value is not None and not (isinstance(value, str) and CAS_NAME_RE.fullmatch(value)):
                bad.append(f"{side}.{field}={value!r}")
    return bad


def _param(name, ptype, value):
    return {"version": 1, "name": name, "type": ptype, "defaultValue": value, "label": name, "required": False}


def render_definition(job, server_id, managed_by, job_key):
    """Payload job definition для POST/PUT: без load/schedule/expires_after, description по умолчанию ""
    (иначе сервер хранит null и сравнение не сходится — проба P2)."""
    if not server_id:
        raise ValueError(f"load-джоб '{job.get('name')}': не определён CAS-сервер (serverId)")
    load = job["load"]
    persist = "0" if load.get("in_memory_only", False) else "1"
    parameters = [
        _param(PARAM_SERVER_ID, "CHARACTER", server_id),
        _param(PARAM_SOURCE_CASLIB, "CHARACTER", load["source"]["caslib"]),
        _param(PARAM_SOURCE_TABLE, "CHARACTER", load["source"]["table"]),
        _param(PARAM_TARGET_CASLIB, "CHARACTER", load["target"]["caslib"]),
        _param(PARAM_TARGET_TABLE, "CHARACTER", _target_table(load)),
        _param(PARAM_PERSIST, "NUMERIC", persist),
    ]
    properties = [
        {"name": "managedBy", "value": managed_by},
        {"name": "jobKey", "value": job_key},
        {"name": "loadTemplateVersion", "value": LOAD_TEMPLATE_VERSION},
    ]
    return {
        "name": job["name"],
        "description": job.get("description") or "",
        "type": JOB_TYPE,
        "code": template_code(),
        "parameters": parameters,
        "properties": properties,
    }


def labels(definition):
    """Наши ключи из properties определения (список {name, value}); чужие ключи отбрасываются."""
    result = {}
    for prop in definition.get("properties") or []:
        if isinstance(prop, dict) and prop.get("name") in OUR_PROPERTY_KEYS:
            result[prop["name"]] = prop.get("value")
    return result


def labels_match(existing, expected):
    return labels(existing) == labels(expected)


def content_matches(existing, expected):
    return job_definitions.content_matches(existing, expected) and labels_match(existing, expected)


def spec_from_definition(definition, managed_by=None):
    """Обратно в спецификацию джоба {"name", "description", "load"} (экспорт, фаза 3a), без serverId.

    None — не наш load-джоб: не casl, нет метки (managedBy/loadTemplateVersion), не тот managed_by
    (если задан) или нет какого-либо из параметров."""
    if definition.get("type") != JOB_TYPE:
        return None
    lbl = labels(definition)
    if not lbl.get("managedBy") or not lbl.get("loadTemplateVersion"):
        return None
    if managed_by is not None and lbl["managedBy"] != managed_by:
        return None
    values = {p.get("name"): p.get("defaultValue") for p in definition.get("parameters") or []
              if isinstance(p, dict)}
    if any(values.get(name) in (None, "") for name in PARAMETER_NAMES):
        return None
    return {
        "name": definition.get("name"),
        "description": definition.get("description") or "",
        "load": {
            "source": {"caslib": values[PARAM_SOURCE_CASLIB], "table": values[PARAM_SOURCE_TABLE]},
            "target": {"caslib": values[PARAM_TARGET_CASLIB], "table": values[PARAM_TARGET_TABLE]},
            "in_memory_only": str(values[PARAM_PERSIST]).strip() in ("0", "0.0"),
        },
    }
