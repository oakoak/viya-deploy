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
        }
        self.folders = {}              # folder_name -> {path, action: exists|created|would_create}
        self.unexpected_members = {}   # folder_name -> [member summary]
        self.empty_folders = {}        # folder_name -> [member summary]
        self.orphans = None            # dict из orphans.analyze()
        # срок хранения у наших сирот, которые в этом прогоне не удаляются: [{id, name, action[, error]}]
        self.orphan_requests_expires = []
        self.deleted = []              # что реально удалили в этом прогоне (allow_delete)
        self.would_delete = []         # что было бы удалено (dry-run + allow_delete/allow_delete_orphans)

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

    def set_empty_folders(self, folder_name, members):
        if members:
            self.empty_folders[folder_name] = members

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

    def add_deleted(self, kind, item):
        self.deleted.append({"kind": kind, "id": item.get("id"), "name": item.get("name")})

    def add_would_delete(self, kind, item):
        self.would_delete.append({"kind": kind, "id": item.get("id"), "name": item.get("name")})

    def to_dict(self):
        return {
            "dry_run": self.dry_run,
            "folders": self.folders,
            "summary": self.summary,
            "modules": self.modules,
            "unexpected_members": self.unexpected_members,
            "empty_folders": self.empty_folders,
            "orphans": self.orphans,
            "orphan_requests_expires": self.orphan_requests_expires,
            "deleted": self.deleted,
            "would_delete": self.would_delete,
        }

    def to_text(self):
        lines = []
        if self.dry_run:
            lines.append("\n=== DRY-RUN: изменения в Viya НЕ применялись, ниже — что будет сделано ===")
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

        if self.unexpected_members:
            lines.append("\n--- Лишние объекты в папках ---")
            for folder_name, members in self.unexpected_members.items():
                lines.append(f"  {folder_name}: {[m['name'] for m in members]}")

        if self.empty_folders:
            lines.append("\n--- Пустые папки ---")
            for folder_name, members in self.empty_folders.items():
                lines.append(f"  {folder_name}: {[m['name'] for m in members]}")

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
        if self.orphan_requests_expires:
            lines.append("  срок хранения запусков у наших orphan jobRequest:")
            for e in self.orphan_requests_expires:
                detail = f"ОШИБКА: {e['error']}" if e.get("error") else e["action"]
                lines.append(f"    {e['name']} (id={e['id']}): {detail}")

        if self.deleted:
            lines.append("\n--- Удалено в этом прогоне ---")
            for d in self.deleted:
                lines.append(f"  {d['kind']}: {d['name']} (id={d['id']})")

        if self.would_delete:
            lines.append("\n--- Будет удалено (dry-run) ---")
            for d in self.would_delete:
                lines.append(f"  {d['kind']}: {d['name']} (id={d['id']})")

        lines.append("\n=== Summary ===")
        for k, v in self.summary.items():
            lines.append(f"{k}: {v}")

        return "\n".join(lines)

    def write(self, path_prefix):
        os.makedirs(os.path.dirname(os.path.abspath(path_prefix)), exist_ok=True)
        with open(f"{path_prefix}.json", "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2, default=str)
        with open(f"{path_prefix}.txt", "w", encoding="utf-8") as f:
            f.write(self.to_text())
