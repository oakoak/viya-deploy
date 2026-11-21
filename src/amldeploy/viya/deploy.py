"""
Оркестратор полного флоу деплоя job definitions + расписаний в SAS Viya. Порядок (нумерация шагов — как в
docs/architecture.md, разд. 8):
1) deploy.yaml сборки, jobs-конфиг и дерево content/ (модель), env-файл, OAuth-токен;
1a) preflight load-джобов (см. ниже);
2) по каждому модулю: папка root_folder_path/модуль (недостающие уровни создаются; в dry-run НЕ
   создаются — все job'ы в отсутствующей папке считаются «будут созданы», её содержимое не читается) -> по каждому job'у: definition create/update/skip ->
   (если definition обновился — снять текущее расписание перед обновлением, пересоздать после) ->
   расписание reconcile (create/update/skip/remove) по текущему конфигу; у существующего jobRequest
   срок хранения запусков (expiresAfter) приводится к конфигу PUT'ом на месте, новый создаётся сразу
   со сроком. Срок: expires_after джоба -> job_expires_after из deploy.yaml (дефолт P7D) -> без
   deploy.yaml legacy.JOB_EXPIRES_AFTER. expires_after — ключ деплоя, в job definition не уходит;
   у джоба без расписания он игнорируется с предупреждением. Наши orphan jobRequest, которые не
   удаляются в этом прогоне (нет --allow-delete-orphans), получают срок job_expires_after проекта.
   Ключ каждого джоба сборки — ожидаемый при любом исходе деплоя его определения (ошибка PUT/POST не делает
   его живой jobRequest сиротой). Затем лишние объекты в папке модуля — report-only, либо удаление под allow_delete (ожидаемые имена —
   джобы модуля, объекты content/ и подпапки сборки; ярлыки и члены без uri не удаляются никогда — kept_members;
   ошибка DELETE объекта — в report.failed, прогон продолжается). Подпапки модуля не из сборки (пустые и непустые)
   не удаляются никогда — только в отчёте (content_folders_not_in_build), как папки не из сборки у шага content.
2a) перехват --takeover-id (фаза 4); 2b) отчёты и файлы дерева content/ и уборка отчётов/файлов во всём дереве
   под root_folder_path (viya/content.py, фаза 2; без отчётов и файлов content/ в сборке — уборка пропущена,
   дерево не обходится) — после перехватов; ошибки шага (объект, папка, шаг целиком) — в report.failed, отчёт
   пишется и при сбое.
3) анализ jobRequest/scheduler по всему окружению: наши orphan, чужие на наших job'ах, битые ссылки.
   Без джобов в сборке срок хранения и удаление orphan не выполняются (даже с allow_delete_orphans) —
   защита от случайно пустой сборки; в отчёте — orphans_skipped с причиной. Ошибка срока хранения или удаления
   одной сироты (HTTP, сеть, RuntimeError) — в отчёт (orphan_requests_expires / orphan_delete_errors) и failed,
   остальные сироты обрабатываются.
3a) предохранитель от массового удаления (viya/delete_guard.py): шаги 2, 2b и 3 удаления лишнего только
   ПЛАНИРУЮТ; после шага 3 все запланированные удаления считаются разом (до первого DELETE лишнего объекта): больше
   max_delete (--max-delete, дефолт 20; 0 — удалять запрещено) -> не удаляется ничего, ошибка delete_guard
   (failed -> rc=1), в лог — поимённый список запланированного (до 50 строк), сиротам приводится срок хранения,
   как без --allow-delete-orphans; иначе удаления выполняются в
   порядке шагов (модули, отчёты/файлы, сироты). dry-run считает так же: превышение — та же ошибка (rc=1), would_delete
   пуст; в пределах — would_delete. Создание/обновление джобов, расписаний, отчётов и файлов, перехваты
   --takeover-id (явные, поштучные) и снятие jobRequest по конфигу предохранитель не останавливает и не считает.
4) отчёт (консоль + файл).

dry-run: в Viya не уходит ни одного изменяющего запроса (POST/PUT/PATCH/DELETE), кроме получения
OAuth-токена; всё, что было бы изменено/удалено, попадает в отчёт (would_* / would_delete).
Отчёт dry-run пишется в <report_prefix>.dry-run.{json,txt}, чтобы не затирать отчёт последнего
реального деплоя (<report_prefix>.{json,txt}).

Load-джобы (секция load:, фаза 4): до первого изменяющего запроса (и в dry-run) — preflight
(viya/preflight.py: serverId, caslib, определение без нашей метки / --adopt, чужие загрузчики той же
таблицы / --takeover-id). Ошибка preflight -> отчёт с ошибками, в Viya ни одного POST/PUT/DELETE.
Payload определения — load_jobs.render_definition(job, server_id, managed_by, job_key), сравнение —
load_jobs.content_matches (CONTENT_KEYS + наши ключи properties; чужие свойства при PUT сохраняются).
jobRequest, расписание, expiresAfter — тот же конвейер, что у Compute. После деплоя — удаление
перехваченных (--takeover-id) объектов с резервной копией в отчёт и audit-лог, только если наш джоб
задеплоен без ошибки. preflight_only=True — только загрузка конфига и preflight (release/switch до
переключения current); без load-джобов и флагов в Viya не обращается.

Клиент Viya создаётся здесь (ленивая инициализация): реквизиты читаются из settings.env_file_path (viya-deploy.env или legacy-файл v2).
Возвращает Report; решение о коде возврата принимает вызывающий (cli).
"""
import functools

import requests

from amldeploy import audit_log, project_config
from amldeploy.env_file import load_env
from amldeploy.viya import (cleanup, content, delete_guard, folders, job_definitions, job_requests, load_jobs, orphans,
                            preflight, scheduler)
from amldeploy.viya.client import ViyaClient
from amldeploy.viya.config import model as model_mod
from amldeploy.viya.folders import resolve_folder_path
from amldeploy.viya.reporting import Report


DEFAULT_MAX_DELETE = delete_guard.DEFAULT_MAX_DELETE

# ключи jobs-конфига, относящиеся к деплою, а не к содержимому job definition
_DEPLOY_ONLY_KEYS = ("expires_after",)


def _definition_payload(job):
    return {k: v for k, v in job.items() if k not in _DEPLOY_ONLY_KEYS}


def _merge_properties(existing, payload):
    """properties для PUT load-определения: чужие ключи существующего объекта сохраняются, наши —
    из payload (load_jobs.OUR_PROPERTY_KEYS)."""
    ours = list(payload.get("properties") or [])
    keep = [p for p in existing.get("properties") or []
            if isinstance(p, dict) and p.get("name") not in load_jobs.OUR_PROPERTY_KEYS]
    return keep + ours


def _deploy_load_definition(client, folder_uri, payload, dry_run, log):
    """Как job_definitions.deploy, но сравнение — load_jobs.content_matches, а при PUT сохраняются
    чужие properties. Чужое определение без метки сюда попадает только с --adopt (иначе preflight)."""
    name = payload["name"]
    member = job_definitions.find_job_in_folder(client, folder_uri, name)
    if member is None:
        if dry_run:
            log(f"[dry-run] load-джоб '{name}': будет создан")
            return {"action": "created", "job_definition_uri": None, "job_definition_id": None}
        created = job_definitions.create(client, folder_uri, payload)
        log(f"[job] load-джоб '{name}': создан")
        return {"action": "created", "job_definition_uri": f"/jobDefinitions/definitions/{created['id']}",
                "job_definition_id": created["id"]}

    job_uri = folders.member_uri(member)
    existing_full, etag = client.get_json_with_etag(job_uri)
    if existing_full is None:
        raise RuntimeError(f"load-джоб '{name}': определение {job_uri} исчезло между листингом папки и GET")
    if load_jobs.content_matches(existing_full, payload):
        log(f"[job] load-джоб '{name}': без изменений, пропуск")
        return {"action": "skipped", "job_definition_uri": job_uri, "job_definition_id": existing_full["id"]}
    if dry_run:
        log(f"[dry-run] load-джоб '{name}': будет обновлён")
        return {"action": "updated", "job_definition_uri": job_uri, "job_definition_id": existing_full["id"]}
    if not etag:
        raise RuntimeError(f"load-джоб '{name}': Viya не вернула ETag, PUT без If-Match не отправляется")
    job_definitions.update(client, job_uri, existing_full,
                           dict(payload, properties=_merge_properties(existing_full, payload)), etag)
    log(f"[job] load-джоб '{name}': обновлён")
    return {"action": "updated", "job_definition_uri": job_uri, "job_definition_id": existing_full["id"]}


def _reconcile_schedule(client, folder_name, job, job_definition_uri, all_scheduler_jobs, dry_run, log,
                        managed_by=job_requests.MANAGED_BY, expires_after=None):
    """Возвращает (schedule_action, request_action); request_action — expires_updated /
    would_update_expires / None."""
    job_key = job_requests.build_job_key(folder_name, job["name"])
    name = job["name"]

    if "schedule" in job:
        req, changed = job_requests.ensure(client, name, job_definition_uri, job_key, dry_run=dry_run, log=log,
                                           managed_by=managed_by, expires_after=expires_after)
        if dry_run and changed:
            # jobRequest будет создан/пересоздан -> у нового id расписания ещё нет, оно будет создано
            log(f"[dry-run] '{name}': расписание будет создано (вместе с jobRequest)")
            return "would_create", None
        request_action = None
        if not changed and expires_after is not None:
            # новый jobRequest уже создан со сроком; существующему срок приводится на месте
            request_action = job_requests.ensure_expires(client, req, expires_after, dry_run=dry_run, log=log)
        schedule_action = scheduler.ensure(client, name, req["id"], job["schedule"], all_scheduler_jobs,
                                           dry_run=dry_run, log=log)[1]
        return schedule_action, request_action

    existing_req = job_requests.find_managed_by_key(client, job_key, managed_by)
    if existing_req is None:
        return None, None
    removed = scheduler.unschedule(client, existing_req["id"], all_scheduler_jobs, dry_run=dry_run, log=log)
    if dry_run:
        log(f"[dry-run] jobRequest '{name}': будет удалён (расписание в конфиге больше не задано)")
        return ("would_remove" if removed else None), None
    job_requests.delete_request(client, existing_req["id"])
    log(f"[jobRequest] '{name}': удалён (расписание в конфиге больше не задано)")
    return ("removed" if removed else None), None


def _teardown_before_update(client, folder_name, job, all_scheduler_jobs, dry_run, log,
                            managed_by=job_requests.MANAGED_BY):
    job_key = job_requests.build_job_key(folder_name, job["name"])
    existing_req = job_requests.find_managed_by_key(client, job_key, managed_by)
    if existing_req is None:
        return
    scheduler.unschedule(client, existing_req["id"], all_scheduler_jobs, dry_run=dry_run, log=log)
    if dry_run:
        log(f"[dry-run] jobRequest '{job['name']}': будет пересоздан после обновления job definition")
    else:
        job_requests.delete_request(client, existing_req["id"])


def _delete_member(client, report, folder_name, member, dry_run, log=print):
    """Лишний объект папки модуля (выполняется после предохранителя). Ошибка — member_errors, прогон дальше."""
    if dry_run:
        log(f"[dry-run] будет удалён лишний объект '{member['name']}'")
        report.add_would_delete("member", member)
        return
    try:
        cleanup.delete_member(client, member)
    except content.ERRORS as e:
        message = content.error_text(e)
        log(f"[cleanup] лишний объект '{member['name']}': ОШИБКА удаления — {message}")
        report.add_member_error(folder_name, cleanup.summarize_member(member),
                                f"удаление {member.get('uri')}: {message[:300]}")
        return
    report.add_deleted("member", member)
    log(f"[cleanup] удалён лишний объект '{member['name']}'")


def _delete_orphan(client, report, req, all_sched, dry_run, log=print):
    """Наша сирота вместе с расписанием — один объект предохранителя. Ошибка — orphan_delete_errors и failed,
    остальные удаления выполняются."""
    if dry_run:
        log(f"[dry-run] orphan jobRequest '{req['name']}' будет удалён вместе с расписанием")
        report.add_would_delete("jobRequest (orphan)", req)
        return
    try:
        scheduler.unschedule(client, req["id"], all_sched, dry_run=False, log=log)
        job_requests.delete_request(client, req["id"])
    except content.ERRORS as e:
        message = content.error_text(e)
        log(f"[cleanup] orphan jobRequest '{req['name']}': ОШИБКА удаления — {message}")
        report.add_orphan_delete_error(req, message[:500])
        return
    report.add_deleted("jobRequest (orphan)", req)
    log(f"[cleanup] orphan jobRequest '{req['name']}' удалён вместе с расписанием")


def preflight_build(settings, build_dir, adopt=(), takeover_ids=(), insecure=False, log=print):
    """Preflight load-джобов сборки build_dir до переключения current (release/switch). Возвращает Report
    (ошибки — в summary.failed). Без load-джобов и флагов --adopt/--takeover-id — только валидация
    конфига, в Viya не обращается и run не вызывает."""
    project = project_config.load_from_dir(build_dir)
    config = model_mod.load_from_build(project, build_dir).config
    if not adopt and not takeover_ids and not any(preflight.load_jobs_of(config)):
        log("[preflight] load-джобов в сборке нет — проверка Viya до переключения не нужна")
        return Report()
    return run(settings, build_dir=build_dir, adopt=adopt, takeover_ids=takeover_ids, insecure=insecure, log=log,
               preflight_only=True)


def run(settings, dry_run=False, allow_delete=False, allow_delete_orphans=False,
        config_path=None, schema_path=None, report_prefix=None, insecure=False, log=print,
        build_dir=None, adopt=(), takeover_ids=(), preflight_only=False, max_delete=DEFAULT_MAX_DELETE):
    # проектный конфиг (deploy.yaml) — из каталога сборки: current/ или целевая/распакованная
    # сборка при switch/release --dry-run. Нет файла — legacy-дефолты v2.
    build_dir = build_dir or settings.current_link
    project = project_config.load_from_dir(build_dir)
    managed_by = project.managed_by
    config_path = config_path or project.config_path(build_dir)
    report_prefix = report_prefix or settings.report_prefix
    if dry_run:
        report_prefix = f"{report_prefix}.dry-run"
    elif preflight_only:
        report_prefix = f"{report_prefix}.preflight"

    # jobs-конфиг + дерево content/ (фаза 2) -> одна модель; ошибки — до запросов в Viya
    model = model_mod.load_from_build(project, build_dir, config_path, schema_path)
    config = model.config
    log(f"[config] '{config_path}' загружен и провалидирован"
        + (f", дерево {project.content_dir}/: отчётов {len(model.content.reports)}, файлов {len(model.content.files)}"
           if model.content is not None else "")
        + (f" (проект '{project.project}')" if project.project else ""))
    report = Report(dry_run=dry_run)

    env = load_env(settings.env_file_path)
    insecure = insecure or getattr(settings, "insecure", False)
    client = ViyaClient.from_env(env, insecure=insecure, log=log)
    log("[auth] токен получен")

    # preflight — до первого изменяющего запроса (и в dry-run)
    try:
        pre = preflight.run(client, env, config, managed_by, adopt=adopt, takeover_ids=takeover_ids, log=log)
    except preflight.PreflightError as e:
        report.set_preflight(e.result.to_dict() if e.result else {"errors": e.errors})
        text_report = report.to_text()
        log(text_report)
        report.write(report_prefix)
        log(f"\n[report] сохранён в {report_prefix}.json / {report_prefix}.txt")
        return report
    report.set_preflight(pre.to_dict())
    if preflight_only:
        return report

    try:
        root_folder_path = config["root_folder_path"].rstrip("/")
        modules = config["modules"]
        job_errors = set()   # job_key джобов, которые не задеплоились

        all_job_definition_uris = []
        expected_job_keys = set()
        # удаления лишнего (модули, отчёты/файлы, сироты) — только план; выполняются после предохранителя (3a)
        planned = []

        for module in modules:
            folder_name = module["folder_name"]
            jobs = module["jobs"]
            log(f"\n--- Модуль '{folder_name}' ---")

            folder_path = f"{root_folder_path}/{folder_name}"
            folder_uri, folder_action = resolve_folder_path(client, folder_path, dry_run=dry_run, log=log)
            report.set_folder(folder_name, folder_path, folder_action)

            if folder_uri is None:
                # dry-run, папки нет: читать в ней нечего, всё её содержимое будет создано реальным прогоном
                for job in jobs:
                    name = job["name"]
                    schedule_action = "would_create" if "schedule" in job else None
                    log(f"[dry-run] job '{name}': будет создан (папки '{folder_path}' ещё нет)"
                        + (", расписание будет создано" if schedule_action else ""))
                    # как в реальном прогоне: ключ любого джоба сборки ожидаемый (наш jobRequest джоба без
                    # schedule реальный прогон снимет по конфигу — это не уборка сирот)
                    expected_job_keys.add(job_requests.build_job_key(folder_name, name))
                    report.add_job_result(folder_name, name, "created", schedule_action)
                continue

            all_scheduler_jobs = scheduler.find_all(client)

            for job in jobs:
                name = job["name"]
                expires_after = job.get("expires_after", project.job_expires_after)
                if "expires_after" in job and "schedule" not in job:
                    log(f"[jobRequest] ПРЕДУПРЕЖДЕНИЕ: job '{name}': expires_after={job['expires_after']!r} "
                        f"игнорируется — у джоба нет расписания, поэтому нет и нашего jobRequest")
                request_action = None
                job_key = job_requests.build_job_key(folder_name, name)
                # ключ ожидаемый при любом исходе деплоя: если определение не задеплоилось (500, 412, таймаут),
                # живой jobRequest джоба не сирота — его не удаляют (--allow-delete-orphans) и не меняют ему срок.
                # jobRequest джоба без schedule снимается по конфигу в _reconcile_schedule (в dry-run — только в
                # логе), в анализе сирот его не считаем ещё раз
                expected_job_keys.add(job_key)
                try:
                    if load_jobs.is_load_job(job):
                        payload = load_jobs.render_definition(job, pre.server_id, managed_by, job_key)
                        result = _deploy_load_definition(client, folder_uri, payload, dry_run, log)
                    else:
                        result = job_definitions.deploy(client, folder_uri, _definition_payload(job),
                                                        dry_run=dry_run, log=log)
                    all_job_definition_uris.append(result["job_definition_uri"])

                    if result["action"] == "updated":
                        _teardown_before_update(client, folder_name, job, all_scheduler_jobs, dry_run, log,
                                                managed_by=managed_by)
                        all_scheduler_jobs = scheduler.find_all(client) if not dry_run else all_scheduler_jobs

                    schedule_action = None
                    if dry_run and "schedule" in job and (
                            result["action"] == "updated" or result["job_definition_uri"] is None):
                        # реальный прогон создаст расписание заново: после обновления definition jobRequest
                        # и расписание снимаются (_teardown_before_update) и пересоздаются, а для нового
                        # definition их ещё нет. Сравнивать с текущим расписанием в Viya нечего.
                        schedule_action = "would_create"
                        log(f"[dry-run] '{name}': расписание будет создано (вместе с jobRequest)")
                    elif result["job_definition_uri"] is not None:
                        schedule_action, request_action = _reconcile_schedule(
                            client, folder_name, job, result["job_definition_uri"], all_scheduler_jobs, dry_run, log,
                            managed_by=managed_by, expires_after=expires_after,
                        )
                    else:
                        log(f"[schedule] '{name}': пропуск — job definition будет создан только в реальном прогоне")

                    report.add_job_result(folder_name, name, result["action"], schedule_action,
                                          request_action=request_action)
                except (requests.HTTPError, RuntimeError, ValueError) as e:
                    message = e.response.text if isinstance(e, requests.HTTPError) else str(e)
                    log(f"[job] '{name}': ОШИБКА — {message}")
                    report.add_job_result(folder_name, name, None, None, error=message)
                    job_errors.add(job_key)

            expected_names = [job["name"] for job in jobs] + sorted(model.expected_names_in(folder_name))
            members = folders.get_folder_members(client, folder_uri)
            unexpected = cleanup.find_unexpected_members(client, folder_uri, expected_names, log=log, members=members)
            report.set_unexpected_members(folder_name, [cleanup.summarize_member(m) for m in unexpected])
            report.set_kept_members(folder_name, cleanup.find_kept_members(members, log=log))
            # отчёты и файлы папки модуля — дело шага content (уборка всего дерева под root_folder_path)
            # подпапки не из сборки не удаляются никогда (решение владельца 2026-11-21) — только в отчёт
            report.add_folders_not_in_build(
                f"{folder_name.strip('/')}/{name}" for name in cleanup.find_unexpected_subfolders(
                    members, expected_names, log=log))

            if allow_delete:
                # ошибка одного объекта не обрывает прогон (member_errors); выполняется после предохранителя
                for member in unexpected:
                    planned.append(delete_guard.Planned("member", f"{folder_name}/{member['name']}", functools.partial(
                        _delete_member, client, report, folder_name, member, log=log)))

        if pre.takeovers:
            log("\n--- Перевод под управление (--takeover-id) ---")

            def audit(action, status, details):
                audit_log.log_action(action, status, details, settings.audit_log_path, log=log)

            preflight.execute_takeovers(client, pre, lambda key: key not in job_errors, report, dry_run=dry_run,
                                        audit=audit, log=log)

        # отчёты и файлы дерева content/ + уборка дерева под root_folder_path (фаза 2) — после takeovers: сбой этого шага не
        # должен оставлять неисполненными перехваты фазы 4 и не должен ронять запись отчёта
        try:
            content.deploy(client, model, report, dry_run=dry_run, allow_delete=allow_delete, log=log, planned=planned)
        except content.ERRORS as e:
            message = content.error_text(e)
            log(f"[content] ОШИБКА шага content: {message}")
            report.add_content_result("content", "", project.content_dir, None, error=f"шаг content прерван: {message}")

        log("\n--- Анализ jobRequest/scheduler по всему окружению ---")
        orphan_report = orphans.analyze(client, expected_job_keys, [u for u in all_job_definition_uris if u],
                                        managed_by=managed_by)
        report.set_orphans(orphan_report)

        # без джобов в сборке (проект только из content/ или случайно пустая сборка) каждый jobRequest с нашей
        # меткой managedBy выглядит сиротой. Защита: ни срок хранения, ни удаление — только анализ.
        no_jobs = model.job_count == 0
        if no_jobs:
            reason = ("джобов нет в сборке — шаг «срок хранения и удаление сирот» пропущен (защита от случайной "
                      "пустой сборки; --allow-delete-orphans не действует), выше только анализ")
            log(f"[jobRequest] {reason}")
            report.set_orphans_skipped(reason)
        if allow_delete_orphans and not no_jobs:
            for req in orphan_report["_raw_orphan_requests"]:
                planned.append(delete_guard.Planned("jobRequest (orphan)", req.get("name"), functools.partial(
                    _delete_orphan, client, report, req, orphan_report["_all_scheduler_jobs"], log=log)))

        # 3a) предохранитель: все удаления лишнего уже запланированы, ни одно ещё не выполнено
        blocked = None
        if allow_delete or allow_delete_orphans:
            blocked = delete_guard.blocked_message(planned, max_delete, dry_run=dry_run)
            report.set_delete_guard(max_delete, len(planned), delete_guard.by_kind(planned), blocked)
            if blocked:
                log(f"\n[delete-guard] ОШИБКА: {blocked}")
                log("[delete-guard] запланированные удаления (не выполнены):")
                for line in delete_guard.name_lines(planned):
                    log(f"  {line}")
            elif planned:
                log(f"\n[delete-guard] удалений: {len(planned)}, порог --max-delete {max_delete} — выполняются")
        orphans_kept = not allow_delete_orphans or bool(blocked)

        if not no_jobs and orphans_kept:
            # наши сироты остаются в Viya (и, возможно, на расписании) -> срок хранения и им: дефолт проекта
            for req in orphan_report["_raw_orphan_requests"]:
                try:
                    action = job_requests.ensure_expires(client, req, project.job_expires_after,
                                                         dry_run=dry_run, log=log)
                except content.ERRORS as e:
                    # в т.ч. сетевой сбой (requests.RequestException): ошибка в отчёт, остальные сироты — дальше
                    message = content.error_text(e)
                    log(f"[jobRequest] orphan '{req.get('name')}': ОШИБКА обновления срока — {message}")
                    report.add_orphan_expires(req, "error", error=message)
                    continue
                if action:
                    report.add_orphan_expires(req, action)

        if not blocked:
            for item in planned:
                item.execute(dry_run=dry_run)

    except Exception:
        # отчёт о том, что уже сделано, пишется и при непредвиденном сбое (ошибка поднимается дальше)
        report.write(report_prefix)
        log(f"\n[report] прогон прерван ошибкой; частичный отчёт сохранён в {report_prefix}.json / {report_prefix}.txt")
        raise

    text_report = report.to_text()
    log(text_report)
    report.write(report_prefix)
    log(f"\n[report] сохранён в {report_prefix}.json / {report_prefix}.txt")

    return report
