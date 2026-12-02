"""
Preflight load-джобов (фаза 4): проход по всем джобам с `load:` ДО первого изменяющего запроса,
в том числе в --dry-run. Только GET. Любая ошибка -> PreflightError со списком всех найденных
проблем; оркестратор (viya/deploy.py) тогда не отправляет в Viya ни одного POST/PUT/DELETE.

Проверки:
1. CAS-сервер (serverId), один раз за прогон: VIYA_CAS_SERVER из env-файла среды (сервер должен
   существовать) -> иначе GET /casManagement/servers: ровно один -> он; ноль или несколько -> ошибка.
2. caslib через GET /casManagement/servers/{id}/caslibs/{lib} (имя без учёта регистра, 404 -> нет):
   - источник есть и это DBMS-caslib: type — имя движка (oracle, postgres, ...), не файловый
     (PATH/DNFS/HDFS) и не облачное хранилище; на стенде: ORA_CORE type=oracle, Public type=PATH;
   - приёмник есть; при in_memory_only=false приёмник файловый (PATH/DNFS/HDFS) — иначе save .sashdat
     невозможен.
3. Определение с тем же именем в папке деплоя без нашей метки (properties managedBy) -> ошибка, если
   джоб не указан в --adopt <folder>/<job>. Правило только для load-джобов: Compute-джобы v2 не
   затрагиваются. С --adopt определение (в т.ч. Compute) обновляется PUT на месте (проба P4).
   Чужие jobRequest на принимаемом определении (наш прежний — managedBy проекта и jobKey джоба — не в
   счёт) -> ошибка, если id не в --takeover-id.
4. Чужие jobRequest (без нашей метки managedBy), грузящие ту же таблицу-приёмник:
   - Data Explorer / прокси (createdByApplication=dataMovement или встроенное EXPLORER-PROXY) и
     jobRequest на casl-определения: %VAR-destinationCasLib + %VAR-destinationTable (аргументы
     поверх defaultValue параметров определения), без учёта регистра -> ошибка со списком (имя, id,
     createdBy, есть ли расписание), если id не передан в --takeover-id;
   - casManager (CAS table state management): JSON arguments.options, selectors[].outputCaslib
     (+ filter) -> только предупреждение; системные образцы (createdBy=sas.*), enabled:false и
     джобы без расписания помечаются.
   Чужие Compute-джобы со своим SAS-кодом по аргументам не распознаются (ограничение, см. README).
5. Наш jobRequest-сирота (метка проекта, но jobKey не из текущего конфига — например, load-джоб
   переименован), грузящий таблицу-приёмник -> только предупреждение (id, jobKey, подсказка
   --allow-delete-orphans); takeover к нему не применяется.

--takeover-id <id>: только для Data Explorer и casl-jobRequest из п. 4 и чужих jobRequest на
принимаемом определении из п. 3. Ошибки чтения из Viya (HTTP, RuntimeError) — строки ошибок preflight. Фиксируются ETag и
modifiedTimeStamp; удаление (после успешного деплоя нашего джоба) делает execute_takeovers. id,
которого уже нет (404), — «уже выполнено», без ошибки.
"""
import json
import re

import requests

from amldeploy.env_file import KEY_VIYA_CAS_SERVER
from amldeploy.viya import job_definitions, job_requests, load_jobs, scheduler
from amldeploy.viya.folders import member_uri, resolve_folder_path

FILE_CASLIB_TYPES = frozenset({"PATH", "DNFS", "HDFS"})
# не СУБД и не годятся как источник load-джоба (файлы/объектные хранилища/прочее)
NON_DBMS_CASLIB_TYPES = FILE_CASLIB_TYPES | frozenset({"S3", "ADLS", "GCS", "LASR", "ESP"})

KIND_DATA_EXPLORER = "dataExplorer"
KIND_CASL = "casl"
KIND_CAS_MANAGER = "casManager"
KIND_ADOPTED = "adoptedDefinition"   # чужой jobRequest на определении, принимаемом по --adopt
TAKEOVER_KINDS = (KIND_DATA_EXPLORER, KIND_CASL)
KIND_TITLES = {KIND_DATA_EXPLORER: "Data Explorer", KIND_CASL: "casl",
               KIND_ADOPTED: "jobRequest на принимаемом определении"}

FILTER_FILE_MASK = "file_mask"   # фильтр casManager — маска файлов (endsWith(...,'.csv')): с таблицей не сопоставить

ARG_TARGET_CASLIB = load_jobs.PARAM_TARGET_CASLIB
ARG_TARGET_TABLE = load_jobs.PARAM_TARGET_TABLE

STATUS_PENDING = "pending"
STATUS_ALREADY_DONE = "already_done"


class PreflightError(Exception):
    def __init__(self, errors, result=None):
        self.errors = list(errors)
        self.result = result
        super().__init__("; ".join(self.errors))


class PreflightResult:
    def __init__(self):
        self.server_id = None
        self.server_source = None     # env | single | None
        self.load_job_count = 0
        self.warnings = []            # [str]
        self.notes = []               # [str] справочные строки отчёта (пропущенные селекторы и т.п.)
        self.errors = []              # [str]
        self.foreign_loaders = []     # чужие загрузчики (DE/casl), все найденные: [dict]
        self.takeovers = []           # [dict] к удалению/уже выполнено (по --takeover-id)

    def to_dict(self):
        return {
            "server_id": self.server_id,
            "server_source": self.server_source,
            "load_jobs": self.load_job_count,
            "warnings": list(self.warnings),
            "notes": list(self.notes),
            "errors": list(self.errors),
            "foreign_loaders": [_public(f) for f in self.foreign_loaders],
            "takeovers": [_public(t) for t in self.takeovers],
        }


def _public(item):
    return {k: v for k, v in item.items() if not k.startswith("_")}


def timestamp_value(value):
    """modifiedTimeStamp: строка, либо {"@class": "java.util.Date", "value": "..."} (экспортный вид)."""
    if isinstance(value, dict):
        return value.get("value")
    return value


def read_error(e):
    """Текст ошибки чтения из Viya для отчёта (без трассировки)."""
    if isinstance(e, requests.HTTPError) and e.response is not None:
        req = e.response.request
        where = f" {req.method} {req.url}" if req is not None else ""
        return f"HTTP {e.response.status_code}{where}: {(e.response.text or '').strip()[:300]}"
    return str(e)


def _upper(value):
    return str(value).strip().upper() if value is not None else ""


# ---------- serverId ----------

def resolve_server_id(client, env):
    """(server_id, source). source: env | single. Ошибка — RuntimeError с понятным текстом."""
    configured = (env or {}).get(KEY_VIYA_CAS_SERVER, "").strip()
    if configured:
        if client.get_json(f"/casManagement/servers/{configured}") is None:
            raise RuntimeError(f"CAS-сервер {KEY_VIYA_CAS_SERVER}={configured!r} из env-файла не найден "
                               f"(GET /casManagement/servers/{configured} -> 404)")
        return configured, "env"
    servers = client.get_all_items("/casManagement/servers")
    names = [s.get("name") for s in servers]
    if len(names) == 1:
        return names[0], "single"
    if not names:
        raise RuntimeError("CAS-сервер не определён: GET /casManagement/servers вернул пустой список; "
                           f"задайте {KEY_VIYA_CAS_SERVER}=<имя сервера> в env-файле среды")
    raise RuntimeError(f"CAS-сервер не определён: серверов несколько ({', '.join(map(str, names))}); "
                       f"задайте {KEY_VIYA_CAS_SERVER}=<имя сервера> в env-файле среды")


# ---------- caslib ----------

def caslib_type(caslib):
    return _upper((caslib or {}).get("type"))


def is_file_caslib(caslib):
    return caslib_type(caslib) in FILE_CASLIB_TYPES


def is_dbms_caslib(caslib):
    ctype = caslib_type(caslib)
    return bool(ctype) and ctype not in NON_DBMS_CASLIB_TYPES


class _CaslibCache:
    def __init__(self, client, server_id):
        self.client = client
        self.server_id = server_id
        self._cache = {}

    def get(self, name):
        key = _upper(name)
        if key not in self._cache:
            self._cache[key] = self.client.get_json(f"/casManagement/servers/{self.server_id}/caslibs/{name}")
        return self._cache[key]


def _check_caslibs(caslibs, job_key, job):
    errors = []
    load = job["load"]
    src_name = load["source"]["caslib"]
    dst_name = load["target"]["caslib"]
    src = caslibs.get(src_name)
    if src is None:
        errors.append(f"{job_key}: caslib-источник '{src_name}' не найден на CAS-сервере '{caslibs.server_id}'")
    elif not is_dbms_caslib(src):
        errors.append(f"{job_key}: caslib-источник '{src_name}' имеет тип '{src.get('type')}', а нужен "
                      f"DBMS-caslib (Oracle и т.п.); загрузка файлов из path-caslib не поддерживается")
    dst = caslibs.get(dst_name)
    if dst is None:
        errors.append(f"{job_key}: caslib-приёмник '{dst_name}' не найден на CAS-сервере '{caslibs.server_id}'")
    elif not load.get("in_memory_only", False) and not is_file_caslib(dst):
        errors.append(f"{job_key}: caslib-приёмник '{dst_name}' имеет тип '{dst.get('type')}', а при "
                      f"in_memory_only: false нужен файловый ({'/'.join(sorted(FILE_CASLIB_TYPES))}) — "
                      f"иначе save .sashdat невозможен; либо задайте in_memory_only: true")
    return errors


# ---------- определение без метки ----------

def _get_property(item, name):
    for prop in (item or {}).get("properties") or []:
        if isinstance(prop, dict) and prop.get("name") == name:
            return prop.get("value")
    return None


def _check_existing_definitions(client, root_folder_path, folder_name, jobs, managed_by, adopt, all_scheduler_jobs,
                                log):
    """(errors, adopted_requests): ошибки по load-джобам модуля, у которых в папке деплоя есть определение
    без нашей метки; для принимаемых по --adopt — чужие jobRequest на этом определении (кандидаты в
    --takeover-id). Наш прежний jobRequest (managedBy проекта и jobKey этого джоба) чужим не считается."""
    errors, adopted_requests = [], []
    folder_uri, _action = resolve_folder_path(client, f"{root_folder_path}/{folder_name}", dry_run=True,
                                              log=lambda *_a, **_k: None)
    if folder_uri is None:
        return errors, adopted_requests
    for job in jobs:
        key = job_requests.build_job_key(folder_name, job["name"])
        member = job_definitions.find_job_in_folder(client, folder_uri, job["name"])
        if member is None:
            if key in adopt:
                log(f"[preflight] --adopt {key}: определения в папке нет, будет создано")
            continue
        existing = client.get_json(member_uri(member)) or {}
        if _get_property(existing, "managedBy") == managed_by:
            continue
        if key in adopt:
            log(f"[preflight] {key}: определение без нашей метки (type={existing.get('type')}) "
                f"принимается под управление (--adopt), будет обновлено на месте")
            for req in job_requests.find_all_by_job_definition_uri(client, member_uri(member)):
                if _get_property(req, "managedBy") == managed_by and _get_property(req, "jobKey") == key:
                    continue
                adopted_requests.append(dict(_summary(req, KIND_ADOPTED, _schedules(req["id"], all_scheduler_jobs),
                                                      key), _request=req))
            continue
        errors.append(f"{key}: в папке деплоя уже есть определение '{job['name']}' без нашей метки "
                      f"managedBy={managed_by!r} (type={existing.get('type')}, createdBy={existing.get('createdBy')}, "
                      f"id={existing.get('id')}). Принять под управление: --adopt {key}")
    return errors, adopted_requests


# ---------- чужие jobRequest ----------

class _DefinitionCache:
    def __init__(self, client):
        self.client = client
        self._cache = {}

    def get(self, uri):
        if not uri:
            return None
        if uri not in self._cache:
            self._cache[uri] = self.client.get_json(uri)
        return self._cache[uri]


def request_kind(request, definition):
    dtype = (definition or {}).get("type")
    if dtype == KIND_CAS_MANAGER:   # тип определения важнее createdByApplication
        return KIND_CAS_MANAGER
    if request.get("createdByApplication") == "dataMovement":
        return KIND_DATA_EXPLORER
    if dtype == "EXPLORER-PROXY":
        return KIND_DATA_EXPLORER
    if dtype == KIND_CASL:
        return KIND_CASL
    return None


def effective_arguments(request, definition):
    """defaultValue параметров определения, поверх — arguments jobRequest (так их видит провайдер)."""
    args = {}
    for param in (definition or {}).get("parameters") or []:
        if isinstance(param, dict) and param.get("name"):
            args[param["name"]] = param.get("defaultValue")
    args.update(request.get("arguments") or {})
    return args


def _schedules(request_id, all_scheduler_jobs):
    """Все scheduler-джобы, ссылающиеся на jobRequest (их может быть несколько)."""
    needle = f"/jobExecution/jobRequests/{request_id}/"
    return [j for j in all_scheduler_jobs if needle in (j.get("request") or {}).get("uri", "")]


# --- casManager: selectors[].outputCaslib + filter ---

_FILTER_FUNC = re.compile(r"^\s*(\w+)\((.*)\)\s*$", re.S)


def _split_args(text):
    parts, depth, quote, buf = [], 0, False, []
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    buf.append("'")
                    i += 1
                else:
                    quote = False
        elif ch == "'":
            quote = True
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    if buf or parts:
        parts.append("".join(buf).strip())
    return parts


def _literal(token):
    token = token.strip()
    if len(token) >= 2 and token[0] == token[-1] == "'":
        return token[1:-1].replace("''", "'")
    return None


def filter_matches_table(filter_text, table):
    """Покрывает ли фильтр casManager таблицу table: True / False / None (не удалось разобрать) /
    FILTER_FILE_MASK (маска файлов, с именем таблицы не сопоставляется).
    Поддержаны eq, ne, in, contains, startsWith, endsWith, and, or, not; сравнение без учёта регистра,
    имя файла сравнивается и без расширения (IMPORT: 'X.csv' -> таблица X)."""
    if filter_text is None or not str(filter_text).strip():
        return True
    m = _FILTER_FUNC.match(str(filter_text))
    if not m:
        return None
    func, rest = m.group(1).lower(), _split_args(m.group(2))
    if func in ("and", "or"):
        results = [filter_matches_table(part, table) for part in rest]
        decisive = False if func == "and" else True
        if any(r is decisive for r in results):
            return decisive
        unknown = [r for r in results if r is None or r == FILTER_FILE_MASK]
        if unknown:
            return FILTER_FILE_MASK if all(r == FILTER_FILE_MASK for r in unknown) else None
        return not decisive
    if func == "not":
        inner = filter_matches_table(rest[0], table) if len(rest) == 1 else None
        return inner if inner is None or inner == FILTER_FILE_MASK else not inner
    if len(rest) < 2:
        return None
    values = [_literal(v) for v in rest[1:]]
    if any(v is None for v in values):
        return None
    name = _upper(table)
    candidates = {name}
    values = [v.upper() for v in values]

    def strip_ext(v):
        return v.rsplit(".", 1)[0] if "." in v else v

    if func == "eq":
        return any(v in candidates or strip_ext(v) in candidates for v in values[:1])
    if func == "ne":
        return not any(v in candidates or strip_ext(v) in candidates for v in values[:1])
    if func == "in":
        return any(v in candidates or strip_ext(v) in candidates for v in values)
    if func == "contains":
        return values[0] in name
    if func == "startswith":
        return name.startswith(values[0]) or name.startswith(strip_ext(values[0]))
    if func == "endswith":
        if values[0].startswith("."):
            return FILTER_FILE_MASK  # маска файлов (IMPORT '*.csv'): таблица может получиться из любого файла
        return name.endswith(values[0]) or name.endswith(strip_ext(values[0]))
    return None


def _cas_manager_options(args):
    raw = args.get("options")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _summary(request, kind, schedules, job_key):
    return {
        "id": request.get("id"),
        "name": request.get("name"),
        "createdBy": request.get("createdBy"),
        "createdByApplication": request.get("createdByApplication"),
        "kind": kind,
        "has_schedule": bool(schedules),
        "scheduler_ids": [j.get("id") for j in schedules or []],
        "job_key": job_key,
        "modifiedTimeStamp": timestamp_value(request.get("modifiedTimeStamp")),
    }


def _scan_foreign_requests(client, targets, managed_by, all_scheduler_jobs, server_id=None, config_keys=None):
    """targets: {(CASLIB, TABLE): job_key}. Возвращает (loaders, warnings, skipped): loaders — чужие DE/casl
    на наши таблицы-приёмники; warnings — строки по casManager и по нашим jobRequest-сиротам (метка проекта,
    jobKey не из config_keys — например, после переименования load-джоба), которые грузят таблицу-приёмник;
    skipped — {serverName: n} селекторов casManager на другой CAS-сервер (не server_id), которые не
    проверялись. config_keys=None — наши jobRequest не проверяются."""
    loaders, warnings, skipped = [], [], {}
    definitions = _DefinitionCache(client)
    target_caslibs = {}
    for (lib, table), key in targets.items():
        target_caslibs.setdefault(lib, []).append((table, key))

    for item in client.get_all_items("/jobExecution/jobRequests"):
        own = _get_property(item, "managedBy") == managed_by
        if own and (config_keys is None or _get_property(item, "jobKey") in config_keys):
            continue
        request = item
        if "arguments" not in request or ("jobDefinition" not in request and not request.get("jobDefinitionUri")):
            request = client.get_json(job_requests.request_uri(item["id"])) or item
        definition = request.get("jobDefinition") or definitions.get(request.get("jobDefinitionUri"))
        kind = request_kind(request, definition)
        if kind is None:
            continue
        args = effective_arguments(request, definition)

        if own:  # наш сирота: не ошибка и не takeover — его удаляет --allow-delete-orphans
            if kind not in TAKEOVER_KINDS:
                continue
            lib, table = _upper(args.get(ARG_TARGET_CASLIB)), _upper(args.get(ARG_TARGET_TABLE))
            key = targets.get((lib, table))
            if key is not None:
                warnings.append(
                    f"{key}: таблицу-приёмник {lib}.{table} грузит и наш jobRequest-сирота '{request.get('name')}' "
                    f"(id={request.get('id')}, jobKey={_get_property(request, 'jobKey')}, расписание: "
                    f"{'есть' if _schedules(request['id'], all_scheduler_jobs) else 'нет'}) — джоба с таким "
                    f"jobKey нет в конфиге (переименован?). Удалить: deploy --allow-delete-orphans")
            continue

        if kind in TAKEOVER_KINDS:
            key = targets.get((_upper(args.get(ARG_TARGET_CASLIB)), _upper(args.get(ARG_TARGET_TABLE))))
            if key is None:
                continue
            loaders.append(dict(_summary(request, kind, _schedules(request["id"], all_scheduler_jobs), key),
                                _request=request))
            continue

        # casManager — только предупреждение
        options = _cas_manager_options(args)
        if options is None:
            continue
        sched = _schedules(request["id"], all_scheduler_jobs)
        for selector in options.get("selectors") or []:
            if not isinstance(selector, dict):
                continue
            lib = _upper(selector.get("outputCaslib"))
            server_name = selector.get("serverName")
            if server_id and server_name and _upper(server_name) != _upper(server_id):
                if target_caslibs.get(lib):
                    skipped[server_name] = skipped.get(server_name, 0) + len(target_caslibs[lib])
                continue
            for table, key in target_caslibs.get(lib, []):
                covered = filter_matches_table(selector.get("filter"), table)
                if covered is False:
                    continue
                notes = []
                if str(request.get("createdBy") or "").startswith("sas."):
                    notes.append("системный образец SAS, удалить нельзя")
                if options.get("enabled") is False:
                    notes.append("отключён (enabled:false)")
                if not sched:
                    notes.append("без расписания")
                if covered == FILTER_FILE_MASK:
                    notes.append("маска файлов — не сопоставлялась с таблицей")
                elif covered is None:
                    notes.append("фильтр не разобран — возможно покрывает таблицу")
                warnings.append(
                    f"{key}: casManager-джоб '{request.get('name')}' (id={request.get('id')}, "
                    f"createdBy={request.get('createdBy')}, type={options.get('type')}) может грузить "
                    f"{lib}.{table}: outputCaslib={selector.get('outputCaslib')}, filter={selector.get('filter')!r}"
                    + (f" [{'; '.join(notes)}]" if notes else ""))
    return loaders, warnings, skipped


def _format_loader(loader):
    return (f"'{loader['name']}' (id={loader['id']}, createdBy={loader['createdBy']}, "
            f"{KIND_TITLES.get(loader['kind'], loader['kind'])}, "
            f"расписание: {'есть' if loader['has_schedule'] else 'нет'})")


# ---------- takeover ----------

def _prepare_takeovers(client, takeover_ids, loaders, all_scheduler_jobs, result, log):
    by_id = {l["id"]: l for l in loaders}
    for tid in takeover_ids:
        if tid in by_id:
            loader = by_id[tid]
            full, etag = client.get_json_with_etag(job_requests.request_uri(tid))
            if full is None:
                result.takeovers.append({"id": tid, "status": STATUS_ALREADY_DONE, "job_key": loader["job_key"],
                                         "name": loader["name"]})
                continue
            sched = _schedules(tid, all_scheduler_jobs)
            result.takeovers.append(dict(
                loader, status=STATUS_PENDING, etag=etag,
                modifiedTimeStamp=timestamp_value(full.get("modifiedTimeStamp")),
                scheduler_ids=[j.get("id") for j in sched], has_schedule=bool(sched), _request=full,
            ))
            continue
        full = client.get_json(job_requests.request_uri(tid))
        if full is None:
            warning = f"--takeover-id {tid}: jobRequest не найден: уже удалён или опечатка в id"
            log(f"[preflight] ПРЕДУПРЕЖДЕНИЕ: {warning}")
            result.warnings.append(warning)
            result.takeovers.append({"id": tid, "status": STATUS_ALREADY_DONE, "job_key": None, "name": None})
            continue
        result.errors.append(
            f"--takeover-id {tid}: jobRequest '{full.get('name')}' не является ни чужой загрузкой (Data Explorer "
            f"или casl) таблицы-приёмника load-джоба этого конфига, ни чужим jobRequest на определении, "
            f"принимаемом по --adopt; перехват разрешён только для таких")


# ---------- вход ----------

def load_jobs_of(config):
    for module in config.get("modules") or []:
        for job in module.get("jobs") or []:
            if load_jobs.is_load_job(job):
                yield module["folder_name"], job


def run(client, env, config, managed_by, adopt=(), takeover_ids=(), log=print):
    """Выполнить preflight. Возвращает PreflightResult; при ошибках — PreflightError(errors, result).
    Без load-джобов и без --adopt/--takeover-id в Viya не обращается."""
    result = PreflightResult()
    adopt = set(adopt or ())
    takeover_ids = list(dict.fromkeys(takeover_ids or ()))
    root_folder_path = config["root_folder_path"].rstrip("/")

    all_jobs = {}
    modules_load = {}
    for module in config.get("modules") or []:
        for job in module.get("jobs") or []:
            key = job_requests.build_job_key(module["folder_name"], job["name"])
            all_jobs[key] = job
            if load_jobs.is_load_job(job):
                modules_load.setdefault(module["folder_name"], []).append(job)
    load_keys = {job_requests.build_job_key(f, j["name"]) for f, jobs in modules_load.items() for j in jobs}
    result.load_job_count = len(load_keys)

    for key in sorted(adopt):
        if key not in all_jobs:
            result.errors.append(f"--adopt {key}: такого джоба нет в конфиге (ожидается <folder>/<job>)")
        elif key not in load_keys:
            result.errors.append(f"--adopt {key}: джоб не load-джоб; --adopt нужен только джобам с load:")

    if not load_keys:
        if takeover_ids:
            result.errors.append("--takeover-id задан, но в конфиге нет load-джобов")
        if result.errors:
            raise PreflightError(result.errors, result)
        return result

    log("\n--- Preflight load-джобов ---")
    _READ_ERRORS = (requests.RequestException, RuntimeError)

    def stage(where, fn):
        """Ошибка чтения из Viya (403/5xx, два одноимённых объекта и т.п.) -> строка ошибки preflight."""
        try:
            return fn()
        except _READ_ERRORS as e:
            result.errors.append(f"{where}: {read_error(e)}")
            return None

    def server():
        result.server_id, result.server_source = resolve_server_id(client, env)
        log(f"[preflight] CAS-сервер: {result.server_id} "
            f"({'из ' + KEY_VIYA_CAS_SERVER if result.server_source == 'env' else 'единственный на стенде'})")
    try:
        server()
    except RuntimeError as e:
        result.errors.append(str(e))
    except requests.RequestException as e:
        result.errors.append(f"CAS-сервер не определён: {read_error(e)}")

    if result.server_id:
        caslibs = _CaslibCache(client, result.server_id)
        for folder_name, jobs in modules_load.items():
            for job in jobs:
                key = job_requests.build_job_key(folder_name, job["name"])
                result.errors.extend(stage(f"{key}: проверка caslib", lambda: _check_caslibs(caslibs, key, job)) or [])

    all_scheduler_jobs = stage("чтение расписаний (/scheduler/jobs)", lambda: scheduler.find_all(client))
    if all_scheduler_jobs is None:
        raise PreflightError(_log_errors(result, log), result)

    adopted_requests = []
    for folder_name, jobs in modules_load.items():
        found = stage(f"{folder_name}: проверка определений в папке деплоя",
                      lambda: _check_existing_definitions(client, root_folder_path, folder_name, jobs, managed_by,
                                                          adopt, all_scheduler_jobs, log))
        if found:
            result.errors.extend(found[0])
            adopted_requests.extend(found[1])

    targets = {}
    for folder_name, jobs in modules_load.items():
        for job in jobs:
            targets[load_jobs.target_key(job)] = job_requests.build_job_key(folder_name, job["name"])
    scanned = stage("поиск чужих загрузчиков (/jobExecution/jobRequests)",
                    lambda: _scan_foreign_requests(client, targets, managed_by, all_scheduler_jobs, result.server_id,
                                                   config_keys=set(all_jobs)))
    loaders, warnings, skipped = scanned or ([], [], {})
    known = {l["id"] for l in loaders}
    loaders = loaders + [r for r in adopted_requests if r["id"] not in known]
    result.foreign_loaders = loaders
    result.warnings.extend(warnings)
    for w in warnings:
        log(f"[preflight] ПРЕДУПРЕЖДЕНИЕ: {w}")
    if skipped:
        note = "casManager: пропущено {} селекторов на другой CAS-сервер ({}), выбран {}".format(
            sum(skipped.values()), ", ".join(f"{k}: {v}" for k, v in sorted(skipped.items())), result.server_id)
        result.notes.append(note)
        log(f"[preflight] {note}")

    for loader in loaders:
        if loader["id"] in takeover_ids:
            continue
        if loader["kind"] == KIND_ADOPTED:
            result.errors.append(
                f"{loader['job_key']}: на принимаемом (--adopt) определении есть чужой jobRequest "
                f"{_format_loader(loader)}. Удалить его после успешного деплоя: --takeover-id {loader['id']}")
        else:
            result.errors.append(
                f"{loader['job_key']}: таблицу-приёмник уже грузит чужой jobRequest {_format_loader(loader)}. "
                f"Перевести под управление (удалить после успешного деплоя): --takeover-id {loader['id']}")

    stage("--takeover-id", lambda: _prepare_takeovers(client, takeover_ids, loaders, all_scheduler_jobs, result, log))

    if result.errors:
        raise PreflightError(_log_errors(result, log), result)
    log("[preflight] OK")
    return result


def _log_errors(result, log):
    for e in result.errors:
        log(f"[preflight] ОШИБКА: {e}")
    return result.errors


# ---------- исполнение перехвата (после деплоя) ----------

def execute_takeovers(client, result, job_ok, report, dry_run=False, audit=None, log=print):
    """Удалить перехваченные jobRequest (по --takeover-id) и их расписания.

    job_ok(job_key) -> bool: наш джоб задеплоен без ошибки. Иначе оригинал не трогается.
    Перед удалением: свежий GET с ETag, сверка с preflight (ETag и modifiedTimeStamp), резервная копия
    JSON jobRequest и всех его scheduler-джобов в отчёт и audit(action, status, details). Порядок: DELETE
    всех расписаний -> DELETE jobRequest. Сбой -> report.add_takeover(..., error=...) (ненулевой код)."""
    for item in result.takeovers:
        tid = item["id"]
        if item["status"] == STATUS_ALREADY_DONE:
            report.add_takeover(item, "already_done")
            log(f"[takeover] jobRequest {tid}: уже удалён ранее — уже выполнено")
            continue
        if dry_run:
            report.add_takeover(item, "would_delete")
            log(f"[dry-run] [takeover] будет удалён чужой jobRequest '{item['name']}' (id={tid})"
                + (" вместе с расписанием" if item.get("has_schedule") else ""))
            continue
        if not job_ok(item["job_key"]):
            report.add_takeover(item, "skipped", note=f"наш джоб {item['job_key']} не задеплоен — оригинал не тронут")
            log(f"[takeover] '{item['name']}' (id={tid}): НЕ удалён — наш джоб {item['job_key']} не задеплоен")
            continue
        try:
            _delete_one(client, item, report, audit, log)
        except Exception as e:  # noqa: BLE001 — любой сбой удаления должен попасть в отчёт и код возврата
            message = getattr(getattr(e, "response", None), "text", None) or str(e)
            status = getattr(getattr(e, "response", None), "status_code", None)
            detail = f"HTTP {status}: {message}" if status else message
            report.add_takeover(item, "failed", error=detail, backup=item.get("_backup"))
            if audit:
                audit("takeover-delete", "FAIL", f"jobRequest id={tid} name={item.get('name')}: {detail}")
            log(f"[takeover] ОШИБКА удаления чужого jobRequest '{item.get('name')}' (id={tid}): {detail}")


def _delete_one(client, item, report, audit, log):
    tid = item["id"]
    full, etag = client.get_json_with_etag(job_requests.request_uri(tid))
    if full is None:
        report.add_takeover(item, "already_done")
        log(f"[takeover] jobRequest {tid}: уже удалён — уже выполнено")
        return
    modified = timestamp_value(full.get("modifiedTimeStamp"))
    changed = (item.get("etag") and etag and item["etag"] != etag) or \
              (item.get("modifiedTimeStamp") and modified and item["modifiedTimeStamp"] != modified)
    if changed:
        raise RuntimeError(f"jobRequest изменён после preflight (ETag {item.get('etag')} -> {etag}, "
                           f"modifiedTimeStamp {item.get('modifiedTimeStamp')} -> {modified}); не удалён")
    all_sched = scheduler.find_all(client)
    schedules = [client.get_json(f"/scheduler/jobs/{j['id']}") or j for j in _schedules(tid, all_sched)]
    backup = {"jobRequest": full, "schedulerJobs": schedules}
    item["_backup"] = backup
    if audit:
        audit("takeover-backup", "OK", json.dumps(backup, ensure_ascii=False, sort_keys=True, default=str))
    for sched in schedules:
        scheduler.delete_scheduler_job(client, sched["id"])
        log(f"[takeover] снято расписание чужого jobRequest (scheduler id={sched['id']})")
    job_requests.delete_request(client, tid)
    report.add_takeover(item, "deleted", backup=backup)
    sched_ids = ",".join(j["id"] for j in schedules)
    if audit:
        audit("takeover-delete", "OK", f"jobRequest id={tid} name={item.get('name')}"
                                       + (f" scheduler id={sched_ids}" if sched_ids else ""))
    log(f"[takeover] удалён чужой jobRequest '{item.get('name')}' (id={tid})"
        + (f" вместе с расписаниями ({sched_ids})" if sched_ids else ""))
