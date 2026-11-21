"""Сбор детального и сводного отчёта по деплою. Пишется и на консоль, и в файл (json + текст)."""
import json
import os


class Report:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.modules = []  # [{folder_name, jobs: [...]}]
        # в dry-run definition_action остаётся created/updated/skipped («что будет сделано»),
        # а действия расписаний — would_* (см. scheduler.ensure / deploy._reconcile_schedule)
        self.summary = {
            "created": 0, "updated": 0, "skipped": 0, "failed": 0,
            "schedule_created": 0, "schedule_updated": 0, "schedule_skipped": 0, "schedule_removed": 0,
            "schedule_would_create": 0, "schedule_would_update": 0, "schedule_would_remove": 0,
            # действия над самим jobRequest (сейчас — срок хранения запусков expiresAfter, PUT на месте)
            "request_expires_updated": 0, "request_would_update_expires": 0,
            # отчёты VA и файлы SAS Content (фаза 2): в dry-run created/updated/skipped — «что будет сделано»,
            # удаление — *_would_delete
            "report_created": 0, "report_updated": 0, "report_skipped": 0, "report_deleted": 0,
            "report_would_delete": 0,
            "file_created": 0, "file_updated": 0, "file_skipped": 0, "file_deleted": 0, "file_would_delete": 0,
        }
        self.folders = {}              # folder_name -> {path, action: exists|created|would_create}
        self.unexpected_members = {}   # folder_name -> [member summary]
        # члены папок модулей, которые cleanup модулей не трогает никогда (ярлыки, нет uri): folder_name ->
        # [member summary + kind, reason]
        self.kept_members = {}
        # ошибки удаления лишних объектов папок модулей: [{folder_name, name, uri, error, ...}]
        self.member_errors = []
        self.orphans = None            # dict из orphans.analyze()
        # срок хранения у наших сирот, которые в этом прогоне не удаляются: [{id, name, action[, error]}]
        self.orphan_requests_expires = []
        # ошибки удаления наших сирот (--allow-delete-orphans): [{id, name, error}]
        self.orphan_delete_errors = []
        self.deleted = []              # что реально удалили в этом прогоне (allow_delete)
        self.would_delete = []         # что было бы удалено (dry-run + allow_delete/allow_delete_orphans)
        # preflight load-джобов (viya/preflight.py): server_id, warnings, errors, foreign_loaders, takeovers
        self.preflight = None
        # перевод под управление (--takeover-id): [{id, name, kind, job_key, status, error?, note?, backup?}]
        # status: deleted | would_delete | already_done | skipped (наш джоб не задеплоен) | failed
        self.takeovers = []
        # отчёты и файлы: [{kind: report|file, path (папка от root_folder_path), name, action, error?, note?}]
        self.content = []
        # отчёты/файлы под root_folder_path, которых нет в сборке: folder -> [{kind, name, uri, createdBy, ...}]
        self.content_unexpected = {}
        # отчёты/файлы, которые шаг content видит, но не удаляет никогда: ярлыки, служебные файлы джобов
        # (typeDefName): folder -> [{kind, name, uri, reason, ...}]
        self.content_kept = {}
        # папки под root_folder_path, которых нет в сборке (не удаляются никогда; верхний уровень каждой ветки):
        # от шага content и от cleanup модулей (подпапки папок модулей джобов) — одно правило «папки инструмент не
        # удаляет», пути от root_folder_path, без повторов
        self.content_folders_not_in_build = []
        # почему уборка отчётов и файлов не выполнялась (нет дерева content/) — только анализ
        self.content_cleanup_skipped = None
        # почему действия над сиротами (срок хранения, удаление) не выполнялись — только анализ
        self.orphans_skipped = None
        # предохранитель от массового удаления (deploy.py, --max-delete): {limit, count, by_kind, blocked[, message]};
        # None — прогон без --allow-delete/--allow-delete-orphans
        self.delete_guard = None

    def _module(self, folder_name):
        for m in self.modules:
            if m["folder_name"] == folder_name:
                return m
        m = {"folder_name": folder_name, "jobs": []}
        self.modules.append(m)
        return m

    def set_folder(self, folder_name, path, action):
        self._module(folder_name)
        self.folders[folder_name] = {"path": path, "action": action}

    def add_job_result(self, folder_name, job_name, definition_action, schedule_action=None, error=None,
                       request_action=None):
        entry = {"job_name": job_name, "definition_action": definition_action, "schedule_action": schedule_action,
                 "request_action": request_action, "error": error}
        self._module(folder_name)["jobs"].append(entry)
        if error:
            self.summary["failed"] += 1
            return
        if definition_action:
            self.summary[definition_action] += 1
        if schedule_action:
            self.summary[f"schedule_{schedule_action}"] += 1
        if request_action:
            self.summary[f"request_{request_action}"] += 1

    def set_unexpected_members(self, folder_name, members):
        if members:
            self.unexpected_members[folder_name] = members

    def set_kept_members(self, folder_name, members):
        if members:
            self.kept_members[folder_name] = members

    def add_member_error(self, folder_name, member, error):
        self.member_errors.append(dict(member, folder_name=folder_name, error=error))
        self.summary["failed"] += 1

    def set_orphans(self, orphans):
        self.orphans = {k: v for k, v in orphans.items() if not k.startswith("_")}

    def add_orphan_expires(self, item, action, error=None):
        entry = {"id": item.get("id"), "name": item.get("name"), "action": action}
        if error:
            entry["error"] = error
            self.summary["failed"] += 1
        else:
            self.summary[f"request_{action}"] += 1
        self.orphan_requests_expires.append(entry)

    def add_orphan_delete_error(self, item, error):
        self.orphan_delete_errors.append({"id": item.get("id"), "name": item.get("name"), "error": error})
        self.summary["failed"] += 1

    def add_deleted(self, kind, item):
        self.deleted.append({"kind": kind, "id": item.get("id"), "name": item.get("name")})

    def add_would_delete(self, kind, item):
        self.would_delete.append({"kind": kind, "id": item.get("id"), "name": item.get("name")})

    def set_preflight(self, data):
        self.preflight = {k: v for k, v in (data or {}).items() if k != "takeovers"}
        errors = self.preflight.get("errors") or []
        self.summary["failed"] += len(errors)

    def add_takeover(self, item, status, error=None, backup=None, note=None):
        entry = {"id": item.get("id"), "name": item.get("name"), "kind": item.get("kind"),
                 "job_key": item.get("job_key"), "createdBy": item.get("createdBy"),
                 "has_schedule": item.get("has_schedule"), "status": status}
        if error:
            entry["error"] = error
        if note:
            entry["note"] = note
        if backup is not None:
            entry["backup"] = backup
        if status == "failed":
            self.summary["failed"] += 1
        self.takeovers.append(entry)

    def add_content_result(self, kind, path, name, action, error=None, note=None):
        entry = {"kind": kind, "path": path, "name": name, "action": action}
        if error:
            entry["error"] = error
            self.summary["failed"] += 1
        elif action:
            self.summary[f"{kind}_{action}"] += 1
        if note:
            entry["note"] = note
        self.content.append(entry)

    def set_content_unexpected(self, folder, members):
        if members:
            self.content_unexpected[folder] = members

    def set_content_kept(self, folder, members):
        if members:
            self.content_kept.setdefault(folder, []).extend(members)

    def set_content_folders_not_in_build(self, folders):
        self.add_folders_not_in_build(folders)

    def add_folders_not_in_build(self, paths):
        for path in paths:
            if path not in self.content_folders_not_in_build:
                self.content_folders_not_in_build.append(path)

    def set_delete_guard(self, limit, count, by_kind, message=None):
        """Итог предохранителя. message задан — удаление заблокировано: ошибка (failed -> rc=1)."""
        self.delete_guard = {"limit": limit, "count": count, "by_kind": dict(by_kind), "blocked": bool(message)}
        if message:
            self.delete_guard["message"] = message
            self.summary["failed"] += 1

    def set_content_cleanup_skipped(self, reason):
        self.content_cleanup_skipped = reason

    def set_orphans_skipped(self, reason):
        self.orphans_skipped = reason

    def to_dict(self):
        return {
            "dry_run": self.dry_run,
            "folders": self.folders,
            "summary": self.summary,
            "modules": self.modules,
            "unexpected_members": self.unexpected_members,
            "kept_members": self.kept_members,
            "member_errors": self.member_errors,
            "orphans": self.orphans,
            "orphan_requests_expires": self.orphan_requests_expires,
            "orphan_delete_errors": self.orphan_delete_errors,
            "deleted": self.deleted,
            "would_delete": self.would_delete,
            "preflight": self.preflight,
            "takeovers": self.takeovers,
            "content": self.content,
            "content_unexpected": self.content_unexpected,
            "content_kept": self.content_kept,
            "content_folders_not_in_build": self.content_folders_not_in_build,
            "content_cleanup_skipped": self.content_cleanup_skipped,
            "orphans_skipped": self.orphans_skipped,
            "delete_guard": self.delete_guard,
        }

    def to_text(self):
        lines = []
        if self.dry_run:
            lines.append("\n=== DRY-RUN: изменения в Viya НЕ применялись, ниже — что будет сделано ===")
        lines.extend(self._preflight_lines())
        for module in self.modules:
            lines.append(f"\n--- Модуль '{module['folder_name']}' ---")
            folder = self.folders.get(module["folder_name"])
            if folder:
                lines.append(f"  папка {folder['path']}: {folder['action']}")
            for job in module["jobs"]:
                if job["error"]:
                    lines.append(f"  [{job['job_name']}] ОШИБКА: {job['error']}")
                else:
                    sched = f", schedule={job['schedule_action']}" if job["schedule_action"] else ""
                    req = f", jobRequest={job['request_action']}" if job.get("request_action") else ""
                    lines.append(f"  [{job['job_name']}] definition={job['definition_action']}{sched}{req}")

        lines.extend(self._content_lines())

        if self.unexpected_members:
            lines.append("\n--- Лишние объекты в папках ---")
            for folder_name, members in self.unexpected_members.items():
                lines.append(f"  {folder_name}: {[m['name'] for m in members]}")

        if self.kept_members:
            lines.append("\n--- Не удаляются в папках модулей ---")
            for folder_name, members in self.kept_members.items():
                for m in members:
                    lines.append(f"  {folder_name}: {m['kind']} {m['name']} ({m['uri']}): {m['reason']}")

        if self.member_errors:
            lines.append("\n--- Ошибки удаления лишних объектов ---")
            for m in self.member_errors:
                lines.append(f"  {m['folder_name']}: {m['name']}: ОШИБКА: {m['error']}")

        if self.content_folders_not_in_build:
            lines.append("\n--- Папки, которых нет в сборке (папки не удаляются, только в отчёте) ---")
            for path in self.content_folders_not_in_build:
                lines.append(f"  {path}")

        if self.orphans:
            lines.append("\n--- Расписание: анализ jobRequest/scheduler ---")
            o = self.orphans
            if o.get("our_orphan_requests"):
                lines.append(f"  наши orphan jobRequest (кандидаты на удаление): {[r['name'] for r in o['our_orphan_requests']]}")
            if o.get("unmanaged_requests_on_our_definitions"):
                lines.append(f"  ВНИМАНИЕ, чужие jobRequest на наших job'ах: {[r['name'] for r in o['unmanaged_requests_on_our_definitions']]}")
            if o.get("broken_requests"):
                lines.append(f"  БИТЫЕ jobRequest (ссылка на удалённый jobDefinition): {[r['name'] for r in o['broken_requests']]}")
            if o.get("broken_schedulers"):
                lines.append(f"  БИТЫЕ scheduler job (ссылка на удалённый jobRequest): {[r['name'] for r in o['broken_schedulers']]}")
            if not any(o.get(k) for k in ["our_orphan_requests", "unmanaged_requests_on_our_definitions", "broken_requests", "broken_schedulers"]):
                lines.append("  аномалий не найдено")
        if self.orphans_skipped:
            lines.append(f"  {self.orphans_skipped}")
        if self.orphan_requests_expires:
            lines.append("  срок хранения запусков у наших orphan jobRequest:")
            for e in self.orphan_requests_expires:
                detail = f"ОШИБКА: {e['error']}" if e.get("error") else e["action"]
                lines.append(f"    {e['name']} (id={e['id']}): {detail}")
        if self.orphan_delete_errors:
            lines.append("  ошибки удаления наших orphan jobRequest:")
            for e in self.orphan_delete_errors:
                lines.append(f"    {e['name']} (id={e['id']}): ОШИБКА: {e['error']}")

        if self.deleted:
            lines.append("\n--- Удалено в этом прогоне ---")
            for d in self.deleted:
                lines.append(f"  {d['kind']}: {d['name']} (id={d['id']})")

        if self.would_delete:
            lines.append("\n--- Будет удалено (dry-run) ---")
            for d in self.would_delete:
                lines.append(f"  {d['kind']}: {d['name']} (id={d['id']})")

        lines.extend(self._takeover_lines())
        lines.extend(self._delete_guard_lines())

        lines.append("\n=== Summary ===")
        for k, v in self.summary.items():
            lines.append(f"{k}: {v}")

        return "\n".join(lines)

    def _content_lines(self):
        if not (self.content or self.content_unexpected or self.content_kept or self.content_cleanup_skipped):
            return []
        lines = ["\n--- Отчёты и файлы ---"]
        for c in self.content:
            where = f"{c['path']}/{c['name']}" if c["path"] else c["name"]
            line = f"  [{c['kind']}] {where}: " + (f"ОШИБКА: {c['error']}" if c.get("error") else str(c["action"]))
            if c.get("note"):
                line += f" ({c['note']})"
            lines.append(line)
        for folder, members in self.content_unexpected.items():
            if self.content_cleanup_skipped:
                hint = "уборка пропущена"
            elif self.delete_guard and self.delete_guard.get("blocked"):
                hint = "не удалены — сработал предохранитель --max-delete"
            else:
                hint = "удаляются только с --allow-delete"
            lines.append(f"  лишние в папке {folder or '/'} ({hint}): "
                         f"{[m['kind'] + ' ' + m['name'] for m in members]}")
        if self.content_cleanup_skipped:
            lines.append(f"  {self.content_cleanup_skipped}")
        for folder, members in self.content_kept.items():
            lines.append(f"  не удаляются в папке {folder or '/'}:")
            for m in members:
                lines.append(f"    {m['kind']} {m['name']} ({m['uri']}): {m['reason']}")
        return lines

    def _delete_guard_lines(self):
        g = self.delete_guard
        if not g or not g["count"]:
            return []
        lines = ["\n--- Предохранитель удаления (--max-delete) ---"]
        if g["blocked"]:
            lines.append(f"  ОШИБКА: {g['message']}")
        else:
            kinds = ", ".join(f"{k}: {v}" for k, v in g["by_kind"].items())
            lines.append(f"  удалений: {g['count']} ({kinds}), порог {g['limit']} — в пределах")
        return lines

    def _preflight_lines(self):
        pre = self.preflight
        if not pre or not (pre.get("load_jobs") or pre.get("errors") or pre.get("warnings") or pre.get("notes")):
            return []
        lines = ["\n--- Preflight load-джобов ---"]
        if pre.get("server_id"):
            source = {"env": "VIYA_CAS_SERVER из env-файла", "single": "единственный сервер"}.get(
                pre.get("server_source"), pre.get("server_source"))
            lines.append(f"  CAS-сервер (serverId): {pre['server_id']} ({source})")
        for w in pre.get("warnings") or []:
            lines.append(f"  ПРЕДУПРЕЖДЕНИЕ: {w}")
        for n in pre.get("notes") or []:
            lines.append(f"  {n}")
        errors = pre.get("errors") or []
        for e in errors:
            lines.append(f"  ОШИБКА: {e}")
        if errors:
            lines.append("  PREFLIGHT НЕ ПРОЙДЕН: в Viya ничего не изменено")
        return lines

    def _takeover_lines(self):
        if not self.takeovers:
            return []
        titles = {"deleted": "удалён (резервная копия JSON — в json-отчёте и audit-логе)",
                  "would_delete": "будет удалён (dry-run)", "already_done": "уже выполнено (объекта нет)",
                  "skipped": "НЕ удалён", "failed": "ОШИБКА удаления"}
        lines = ["\n--- Перевод под управление (--takeover-id) ---"]
        for t in self.takeovers:
            sched = " вместе с расписанием" if t.get("has_schedule") and t["status"] in ("deleted", "would_delete") else ""
            what = f"чужой jobRequest '{t['name']}' (id={t['id']}, {t.get('kind')}, createdBy={t.get('createdBy')})" \
                if t.get("name") else f"jobRequest id={t['id']}"
            target = f" -> {t['job_key']}" if t.get("job_key") else ""
            line = f"  {what}{target}: {titles.get(t['status'], t['status'])}{sched}"
            if t.get("note"):
                line += f" — {t['note']}"
            if t.get("error"):
                line += f": {t['error']}"
            lines.append(line)
        return lines

    def write(self, path_prefix):
        os.makedirs(os.path.dirname(os.path.abspath(path_prefix)), exist_ok=True)
        with open(f"{path_prefix}.json", "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2, default=str)
        with open(f"{path_prefix}.txt", "w", encoding="utf-8") as f:
            f.write(self.to_text())
