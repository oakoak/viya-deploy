"""
Предохранитель от массового удаления (решение владельца 2026-11-21; действует, пока нет резервной копии фазы 3b).

Деплой с --allow-delete / --allow-delete-orphans не удаляет сразу: шаги только планируют удаления (Planned), а
deploy.py после анализа всех шагов считает их и решает один раз — до первого DELETE лишнего объекта:
- count <= limit — удаления выполняются (в dry-run — would_delete);
- count > limit — не удаляется ничего, ошибка в отчёте и логе (failed -> rc=1), и в dry-run тоже.
limit — --max-delete (дефолт DEFAULT_MAX_DELETE = 20); 0 — удалять запрещено (любой кандидат — ошибка).

Что считается (kind): "member" — лишний объект папки модуля джобов (job definition и т.п.; папки не удаляются
никогда); "report", "file" — лишние отчёты и файлы под root_folder_path; "jobRequest (orphan)" — наша сирота
ВМЕСТЕ с её расписанием: один объект (расписание — триггер этого jobRequest, отдельно от него не живёт и
отдельным решением не удаляется). Не считаются: перехваты --takeover-id (явные и поштучные), снятие jobRequest
джоба, у которого убрали schedule, и пересоздание jobRequest при обновлении definition — это применение конфига,
а не уборка лишнего.
"""
from collections import OrderedDict, namedtuple

DEFAULT_MAX_DELETE = 20

# kind — вид объекта (см. выше), name — для лога, execute(dry_run) — удалить (dry-run: записать would_delete)
Planned = namedtuple("Planned", "kind name execute")


def by_kind(planned):
    counts = OrderedDict()
    for p in planned:
        counts[p.kind] = counts.get(p.kind, 0) + 1
    return counts


def name_lines(planned, limit=50):
    """Поимённый список запланированных удалений для лога: до limit строк «вид: имя», дальше «… и ещё N»."""
    lines = [f"{p.kind}: {p.name}" for p in planned[:limit]]
    if len(planned) > limit:
        lines.append(f"… и ещё {len(planned) - limit}")
    return lines


def blocked_message(planned, limit, dry_run=False):
    """Текст ошибки, если удалений больше limit; иначе None."""
    count = len(planned)
    if count <= limit:
        return None
    kinds = ", ".join(f"{k}: {v}" for k, v in by_kind(planned).items())
    if limit == 0:
        head = f"деплой собирался удалить {count} объект(ов) ({kinds}), а удаление запрещено (--max-delete 0)"
    else:
        head = f"деплой собирался удалить {count} объект(ов) ({kinds}) — больше порога --max-delete {limit}"
    tail = ("dry-run: реальный деплой с теми же флагами не удалил бы ничего и завершился бы с ошибкой"
            if dry_run else "ничего не удалено")
    return (f"предохранитель от массового удаления: {head}; {tail}. Проверьте списки лишних в отчёте "
            f"(unexpected_members, content_unexpected, our_orphan_requests); если удаление ожидаемо — повторите "
            f"с --max-delete {count}")
