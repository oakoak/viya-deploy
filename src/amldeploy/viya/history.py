"""
cleanup-history: удаление старых запусков (jobExecution jobs) НАШИХ джобов вместе с логами.

«Наш» запуск определяется по метке, встроенной в сам запуск: jobRequest.properties.managedBy == managed_by
проекта (deploy.yaml, дефолт — legacy-метка v2). Не по текущим id jobRequest: при обновлении определения
jobRequest пересоздаётся, и старые запуски ссылаются на уже удалённые id.

Факты пробы P6 (dev-стенд Viya 3.5, 2026-11-21, tests/fixtures/viya35/probes/p6_*.json):
- по /jobExecution/jobs работают фильтры eq(jobRequest.properties.managedBy,'…'), lt(creationTimeStamp,'…'),
  not(in(state,'pending','running')), а также sortBy=creationTimeStamp:ascending и start/limit;
- ручной DELETE /jobExecution/jobs/{id} удаляет и файл лога (GET logLocation -> 404 сразу), поэтому
  отдельный DELETE лога не нужен.

- составная сортировка creationTimeStamp:ascending,id:ascending сервером принимается (неизвестное поле даёт
  400, p6_sort_composite.json) — порядок стабилен и при равных creationTimeStamp.

Работа идёт пачками (полный список не выкачивается: на стенде их ~600 тыс.), от старых к новым. Удалённые
запуски исчезают из выборки, поэтому следующая пачка снова берётся с начала; смещение растёт только на
оставленные элементы (пропуски и ошибки). Повторный запуск продолжает с того же места — идемпотентно.
Серверный фильтр не единственная защита: метка, состояние и дата каждого запуска перепроверяются перед DELETE.
"""
import calendar
import datetime
import os
import re

import requests
import yaml

from amldeploy import audit_log, project_config
from amldeploy.env_file import load_env
from amldeploy.viya.client import ViyaClient

JOBS_URI = "/jobExecution/jobs"
SORT = "creationTimeStamp:ascending,id:ascending"
ACTIVE_STATES = ("pending", "running")
BATCH_SIZE = 50  # запуск со встроенным jobRequest/jobDefinition ~5 КБ; 100 штук — ~0.5 МБ
MAX_CONSECUTIVE_ERRORS = 20  # столько ошибок DELETE подряд — остановка (права, сбой сервиса)
MIN_OLDER_THAN = datetime.timedelta(days=1)
RESTART_HINT = "перезапустите команду — она продолжит с места"

_DURATION = re.compile(
    r"^P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$", re.IGNORECASE)


class CleanupError(RuntimeError):
    """Ошибка, о которой достаточно сообщения (без трассировки): неверные аргументы, остановка прогона."""


class CleanupStopped(CleanupError):
    """Прогон остановлен посреди удаления; result — сколько успели."""

    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result


class Result:
    def __init__(self, total=0, planned=0, deleted=0, skipped=0, failed=0, first=None, last=None, cutoff=None):
        self.total = total        # подходящих запусков на момент начала
        self.planned = planned    # будет удалено (total, ограниченный --limit)
        self.deleted = deleted
        self.skipped = skipped    # не наши / незавершённые / свежие, если сервер их всё же вернул
        self.failed = failed      # DELETE вернул ошибку
        self.first = first        # {"id", "creationTimeStamp"} самого старого из плана
        self.last = last          # ... последнего из плана
        self.cutoff = cutoff


def parse_duration(text):
    """ISO 8601 длительность (PnYnMnWnDTnHnMnS, целые) -> (years, months, timedelta). Нулевая — ошибка."""
    raw = (text or "").strip()
    m = _DURATION.match(raw)
    if not m or raw.upper().endswith("T") or not any(m.groups()):
        raise ValueError(f"'{text}' — не длительность ISO 8601 (примеры: P7D, PT72H, P1M, P2W, P1DT12H)")
    y, mo, w, d, h, mi, s = (int(g) if g else 0 for g in m.groups())
    delta = datetime.timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)
    if not (y or mo or delta):
        raise ValueError(f"'{text}': нулевая длительность удалила бы всё; укажите срок больше нуля")
    return y, mo, delta


def validate_older_than(older_than):
    """Как parse_duration, плюс нижняя граница P1D: меньший срок задел бы ещё нужную свежую историю."""
    years, months, delta = parse_duration(older_than)
    if not (years or months) and delta < MIN_OLDER_THAN:
        raise ValueError(f"--older-than {older_than}: срок меньше P1D не допускается")
    return years, months, delta


def _minus_months(dt, months):
    total = dt.year * 12 + (dt.month - 1) - months
    year, month = divmod(total, 12)
    month += 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def cutoff(older_than, now=None):
    """Момент среза: now минус длительность (годы и месяцы — календарно, день прижимается к концу месяца)."""
    years, months, delta = parse_duration(older_than)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return _minus_months(now, years * 12 + months) - delta


def _iso(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _parse_ts(value):
    if not value:
        return None
    text = value.rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.datetime.strptime(text, fmt).replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
    return None


def build_filter(managed_by, cut):
    return (f"and(eq(jobRequest.properties.managedBy,'{managed_by}'),"
            f"lt(creationTimeStamp,'{_iso(cut)}'),"
            f"not(in(state,'pending','running')))")


def managed_by_of(job):
    """Метка managedBy из встроенного в запуск jobRequest (None, если её нет)."""
    jr = job.get("jobRequest") if isinstance(job, dict) else None
    if not isinstance(jr, dict):
        return None
    for prop in jr.get("properties") or []:
        if isinstance(prop, dict) and prop.get("name") == "managedBy":
            return prop.get("value")
    return None


def _eligible(job, managed_by, cut):
    if managed_by_of(job) != managed_by or job.get("state") in ACTIVE_STATES or not job.get("state"):
        return False
    created = _parse_ts(job.get("creationTimeStamp"))
    return created is not None and created < cut


def _brief(job):
    return {"id": job.get("id"), "creationTimeStamp": job.get("creationTimeStamp")} if job else None


def _page(client, flt, start, limit):
    return client.get_json(JOBS_URI, params={"filter": flt, "sortBy": SORT, "start": start, "limit": limit}) or {}


def _is_401(exc):
    resp = getattr(exc, "response", None)
    return resp is not None and resp.status_code == 401


def _auth_stopped(res):
    return CleanupStopped(f"Viya ответила 401 (истёк токен или сессия). Удалено {res.deleted}; {RESTART_HINT}.", res)


def _page_checked(client, flt, start, limit, res):
    try:
        return _page(client, flt, start, limit)
    except requests.HTTPError as e:
        if _is_401(e):
            raise _auth_stopped(res) from e
        raise


def _fmt(brief):
    return f"{brief['id']} ({brief['creationTimeStamp']})" if brief else "-"


def cleanup(client, managed_by, older_than, limit=None, dry_run=False, batch_size=BATCH_SIZE,
            log=print, audit=None, now=None):
    """Удалить завершённые запуски с меткой managed_by старше older_than (ISO 8601). Возвращает Result.
    audit(action, status, details) вызывается перед первым DELETE (сводка) и в конце; в dry-run — не вызывается."""
    if limit is not None and limit < 1:
        raise ValueError("--limit должен быть положительным числом")
    audit = audit or (lambda *a: None)
    validate_older_than(older_than)
    cut = cutoff(older_than, now)
    flt = build_filter(managed_by, cut)
    res = Result(cutoff=cut)

    head = _page_checked(client, flt, 0, 1, res)
    head_items = head.get("items") or []
    res.total = head.get("count") if head.get("count") is not None else len(head_items)
    res.planned = res.total if limit is None else min(res.total, limit)
    scope = f"managed_by={managed_by} older_than={older_than} cutoff={_iso(cut)}"
    if res.planned == 0 or not head_items:
        res.planned = 0
        log(f"[cleanup] {scope}: подходящих запусков нет")
        return res
    res.first = _brief(head_items[0])
    if res.planned == 1:
        res.last = res.first
    else:
        res.last = _brief(next(iter(_page_checked(client, flt, res.planned - 1, 1, res).get("items") or []), None))
    summary = (f"{scope} total={res.total} planned={res.planned} "
               f"first={_fmt(res.first)} last={_fmt(res.last)}")
    log(f"[cleanup] {'[dry-run] ' if dry_run else ''}к удалению {res.planned} из {res.total} запусков "
        f"(создан до {_iso(cut)}): от {_fmt(res.first)} до {_fmt(res.last)}")
    if dry_run:
        log("[dry-run] ничего не удалено")
        return res

    audit("cleanup-history-plan", "OK", summary)
    try:
        _delete_loop(client, flt, managed_by, cut, limit, batch_size, res, log)
    except BaseException as e:  # и KeyboardInterrupt: прерванный прогон должен остаться в журнале
        audit("cleanup-history", "FAIL", f"{scope} deleted={res.deleted} skipped={res.skipped} "
                                         f"failed={res.failed} error={type(e).__name__}: {e}")
        raise
    status = "OK" if res.failed == 0 else "FAIL"
    audit("cleanup-history", status, f"{scope} deleted={res.deleted} skipped={res.skipped} failed={res.failed}")
    return res


def _delete_loop(client, flt, managed_by, cut, limit, batch_size, res, log):
    offset = 0              # сколько оставленных элементов в начале выборки
    just_deleted = set()    # id, удалённые в прошлой пачке: если сервер их снова вернул — не зацикливаться
    streak = 0              # ошибок DELETE подряд
    while limit is None or res.deleted < limit:
        size = batch_size if limit is None else min(batch_size, limit - res.deleted)
        items = _page_checked(client, flt, offset, size, res).get("items") or []
        if not items:
            break
        deleted_now = set()
        for job in items:
            if limit is not None and res.deleted >= limit:
                break
            job_id = job.get("id")
            if not job_id or job_id in just_deleted or not _eligible(job, managed_by, cut):
                res.skipped += 1
                offset += 1
                continue
            try:
                client.delete(f"{JOBS_URI}/{job_id}")  # 404 (уже удалён/истёк) — тоже успех
            except requests.RequestException as e:
                if _is_401(e):
                    raise _auth_stopped(res) from e
                res.failed += 1
                offset += 1
                streak += 1
                log(f"[cleanup] ошибка удаления запуска {job_id}: {e}")
                if streak >= MAX_CONSECUTIVE_ERRORS:
                    raise CleanupStopped(
                        f"{MAX_CONSECUTIVE_ERRORS} ошибок DELETE подряд (последняя: {e}) — остановка. Проверьте права "
                        f"и состояние Viya; удалено {res.deleted}, после исправления {RESTART_HINT}.", res) from e
                continue
            streak = 0
            res.deleted += 1
            deleted_now.add(job_id)
        just_deleted = deleted_now
        log(f"[cleanup] удалено {res.deleted}/{res.planned} (пропущено {res.skipped}, ошибок {res.failed}); "
            f"последний: {items[-1].get('creationTimeStamp')}")


def _check_label(value):
    if not isinstance(value, str) or not project_config._LABEL_RE.fullmatch(value):
        raise CleanupError(f"--managed-by {value!r}: допустимы буквы, цифры, '_', '.', '-' (не с '.'/'-' в начале)")
    return value


def _duration_seconds(text, now):
    """Длительность в секундах относительно now (годы/месяцы — календарно); None, если не разбирается."""
    try:
        return (now - cutoff(text, now)).total_seconds()
    except (ValueError, TypeError):
        return None


def _warn_longer_retention(project, build_dir, older_than, log):
    """Джобы активной сборки, у которых срок хранения запусков больше --older-than: команда удалит их запуски
    раньше, чем это сделал бы сам срок. Только предупреждение; нечитаемый конфиг — не помеха."""
    now = datetime.datetime.now(datetime.timezone.utc)
    limit_s = _duration_seconds(older_than, now)
    default = getattr(project, "job_expires_after", None)
    config_path = project.config_path(build_dir)
    jobs = []
    # jobs-конфига может не быть (проект только из content/) — это не ошибка чтения
    if os.path.lexists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f) or {}
            modules = config.get("modules") or []
            jobs = [(m.get("folder_name"), j) for m in modules if isinstance(m, dict)
                    for j in (m.get("jobs") or []) if isinstance(j, dict)]
        except (OSError, yaml.YAMLError, AttributeError) as e:
            log(f"[cleanup] jobs-конфиг активной сборки не прочитан ({type(e).__name__}), сроки джобов не сверены")
            jobs = []
    # джобы из дерева content/ (фаза 2)
    content_root = project.content_root(build_dir) if hasattr(project, "content_root") else None
    if content_root:
        from amldeploy import content_tree
        try:
            tree = content_tree.scan_dir(content_root)
        except content_tree.ContentError as e:
            log(f"[cleanup] дерево content/ активной сборки не прочитано ({e}), сроки его джобов не сверены")
            tree = None
        if tree is not None:
            jobs += [(folder, j) for folder in sorted(tree.jobs) for j in tree.jobs[folder]]
    longer = []
    for folder, job in jobs:
        expires = job.get("expires_after", default)
        seconds = _duration_seconds(expires, now) if expires else None
        if seconds is not None and limit_s is not None and seconds > limit_s:
            longer.append(f"{folder}/{job.get('name')} ({expires})")
    if longer:
        log(f"[cleanup] ВНИМАНИЕ: у джобов срок хранения запусков (expires_after) больше --older-than {older_than}; "
            f"их запуски будут удалены раньше срока: {', '.join(longer)}")


def resolve_managed_by(settings, managed_by=None, older_than=None, log=print):
    """Метка: явный --managed-by; иначе managed_by из deploy.yaml активной сборки; сборка v2 без deploy.yaml —
    legacy-метка с предупреждением; нет активной сборки — ошибка (до любых запросов в Viya)."""
    build_dir = settings.current_link
    has_build = os.path.isdir(build_dir)
    project = project_config.load_from_dir(build_dir) if has_build else None
    if has_build and older_than:
        _warn_longer_retention(project, build_dir, older_than, log)
    if managed_by is not None:
        return _check_label(managed_by)
    if not has_build:
        raise CleanupError(f"нет активной сборки ({build_dir}), метку managedBy взять неоткуда: "
                           f"укажите --managed-by <метка>")
    if not project.exists:
        log(f"[cleanup] ВНИМАНИЕ: в активной сборке нет deploy.yaml (сборка v2) — используется legacy-метка "
            f"managedBy='{project.managed_by}'. Если это не так, укажите --managed-by.")
    return project.managed_by


def run(settings, older_than, limit=None, dry_run=False, managed_by=None, log=print):
    """Команда cleanup-history. Проверки аргументов и метки — до подключения к Viya."""
    try:
        validate_older_than(older_than)
    except ValueError as e:
        raise CleanupError(str(e))
    label = resolve_managed_by(settings, managed_by, older_than, log=log)
    env = load_env(settings.env_file_path)
    client = ViyaClient.from_env(env, insecure=getattr(settings, "insecure", False), log=log)

    def audit(action, status, details):
        audit_log.log_action(action, status, details, settings.audit_log_path, log=log)

    return cleanup(client, label, older_than, limit=limit, dry_run=dry_run, log=log, audit=audit)
