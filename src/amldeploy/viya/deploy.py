"""
Оркестратор полного флоу деплоя job definitions + расписаний в SAS Viya. Порядок:
1) по каждому модулю: папка root_folder_path/модуль (недостающие уровни создаются; в dry-run НЕ
   создаются — все job'ы в отсутствующей папке считаются «будут созданы», её содержимое не читается) -> по каждому job'у: definition create/update/skip ->
   (если definition обновился — снять текущее расписание перед обновлением, пересоздать после) ->
   расписание reconcile (create/update/skip/remove) по текущему конфигу; у существующего jobRequest
   срок хранения запусков (expiresAfter) приводится к конфигу PUT'ом на месте, новый создаётся сразу
   со сроком. Срок: expires_after джоба -> job_expires_after из deploy.yaml (дефолт P7D) -> без
   deploy.yaml legacy.JOB_EXPIRES_AFTER. expires_after — ключ деплоя, в job definition не уходит;
   у джоба без расписания он игнорируется с предупреждением. Наши orphan jobRequest, которые не
   удаляются в этом прогоне (нет --allow-delete-orphans), получают срок job_expires_after проекта.
3) лишние файлы/пустые папки в managed-папках — report-only, либо удаление под allow_delete.
4) анализ jobRequest/scheduler по всему окружению: наши orphan, чужие на наших job'ах, битые ссылки.
5) отчёт (консоль + файл).

dry-run: в Viya не уходит ни одного изменяющего запроса (POST/PUT/PATCH/DELETE), кроме получения
OAuth-токена; всё, что было бы изменено/удалено, попадает в отчёт (would_* / would_delete).
Отчёт dry-run пишется в <report_prefix>.dry-run.{json,txt}, чтобы не затирать отчёт последнего
реального деплоя (<report_prefix>.{json,txt}).

Клиент Viya создаётся здесь (ленивая инициализация): реквизиты читаются из settings.env_file_path (viya-deploy.env или legacy-файл v2).
Возвращает Report; решение о коде возврата принимает вызывающий (cli).
"""
import requests

from amldeploy import project_config
from amldeploy.env_file import load_env
from amldeploy.viya import cleanup, job_definitions, job_requests, orphans, scheduler
from amldeploy.viya.client import ViyaClient
from amldeploy.viya.config.loader import load_and_validate
from amldeploy.viya.folders import resolve_folder_path
from amldeploy.viya.reporting import Report


# ключи jobs-конфига, относящиеся к деплою, а не к содержимому job definition
_DEPLOY_ONLY_KEYS = ("expires_after",)


def _definition_payload(job):
    return {k: v for k, v in job.items() if k not in _DEPLOY_ONLY_KEYS}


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


def run(settings, dry_run=False, allow_delete=False, allow_delete_orphans=False,
        config_path=None, schema_path=None, report_prefix=None, insecure=False, log=print,
        build_dir=None):
    # проектный конфиг (deploy.yaml) — из каталога сборки: current/ или целевая/распакованная
    # сборка при switch/release --dry-run. Нет файла — legacy-дефолты v2.
    build_dir = build_dir or settings.current_link
    project = project_config.load_from_dir(build_dir)
    managed_by = project.managed_by
    config_path = config_path or project.config_path(build_dir)
    schema_path = schema_path or project.schema_path(build_dir)
    report_prefix = report_prefix or settings.report_prefix
    if dry_run:
        report_prefix = f"{report_prefix}.dry-run"

    config = load_and_validate(config_path, schema_path, default_timezone=project.default_timezone)
    log(f"[config] '{config_path}' загружен и провалидирован"
        + (f" (проект '{project.project}')" if project.project else ""))

    env = load_env(settings.env_file_path)
    insecure = insecure or getattr(settings, "insecure", False)
    client = ViyaClient.from_env(env, insecure=insecure, log=log)
    log("[auth] токен получен")

    root_folder_path = config["root_folder_path"].rstrip("/")
    modules = config["modules"]
    report = Report(dry_run=dry_run)

    all_job_definition_uris = []
    expected_job_keys = set()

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
                if "schedule" in job:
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
            try:
                result = job_definitions.deploy(client, folder_uri, _definition_payload(job), dry_run=dry_run,
                                                log=log)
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

                if "schedule" in job or dry_run:
                    # dry-run: jobRequest job'а без schedule в реальном прогоне уже удалён выше
                    # (_reconcile_schedule), поэтому в анализе orphans его не считаем ещё раз
                    expected_job_keys.add(job_requests.build_job_key(folder_name, name))

                report.add_job_result(folder_name, name, result["action"], schedule_action,
                                      request_action=request_action)
            except (requests.HTTPError, RuntimeError) as e:
                message = e.response.text if isinstance(e, requests.HTTPError) else str(e)
                log(f"[job] '{name}': ОШИБКА — {message}")
                report.add_job_result(folder_name, name, None, None, error=message)

        expected_names = [job["name"] for job in jobs]
        unexpected = cleanup.find_unexpected_members(client, folder_uri, expected_names, log=log)
        report.set_unexpected_members(folder_name, [cleanup.summarize_member(m) for m in unexpected])

        empty_folders = cleanup.find_empty_subfolders(client, unexpected) if unexpected else []
        report.set_empty_folders(folder_name, [cleanup.summarize_member(m) for m in empty_folders])

        if allow_delete and unexpected:
            for member in unexpected:
                if dry_run:
                    log(f"[dry-run] будет удалён лишний объект '{member['name']}'")
                    report.add_would_delete("member", member)
                else:
                    cleanup.delete_member(client, member)
                    report.add_deleted("member", member)
                    log(f"[cleanup] удалён лишний объект '{member['name']}'")

    log("\n--- Анализ jobRequest/scheduler по всему окружению ---")
    orphan_report = orphans.analyze(client, expected_job_keys, [u for u in all_job_definition_uris if u],
                                    managed_by=managed_by)
    report.set_orphans(orphan_report)

    if not allow_delete_orphans:
        # наши сироты остаются в Viya (и, возможно, на расписании) -> срок хранения и им: дефолт проекта
        for req in orphan_report["_raw_orphan_requests"]:
            try:
                action = job_requests.ensure_expires(client, req, project.job_expires_after,
                                                     dry_run=dry_run, log=log)
            except (requests.HTTPError, RuntimeError) as e:
                message = e.response.text if isinstance(e, requests.HTTPError) else str(e)
                log(f"[jobRequest] orphan '{req.get('name')}': ОШИБКА обновления срока — {message}")
                report.add_orphan_expires(req, "error", error=message)
                continue
            if action:
                report.add_orphan_expires(req, action)

    if allow_delete_orphans and orphan_report["_raw_orphan_requests"]:
        all_sched = orphan_report["_all_scheduler_jobs"]
        for req in orphan_report["_raw_orphan_requests"]:
            if dry_run:
                log(f"[dry-run] orphan jobRequest '{req['name']}' будет удалён вместе с расписанием")
                report.add_would_delete("jobRequest (orphan)", req)
                continue
            scheduler.unschedule(client, req["id"], all_sched, dry_run=False, log=log)
            job_requests.delete_request(client, req["id"])
            report.add_deleted("jobRequest (orphan)", req)
            log(f"[cleanup] orphan jobRequest '{req['name']}' удалён вместе с расписанием")

    text_report = report.to_text()
    log(text_report)
    report.write(report_prefix)
    log(f"\n[report] сохранён в {report_prefix}.json / {report_prefix}.txt")

    return report
