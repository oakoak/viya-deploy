"""Лишние файлы/папки внутри папок SAS Content, которыми мы управляем (root_folder_path/модуль).

С фазы 2 отчёты и файлы здесь не считаются: ими владеет шаг content (viya/content.py), который убирает их во
всём дереве под root_folder_path, включая папки модулей (без отчётов и файлов content/ в сборке шаг content
дерево не обходит и ничего не удаляет). Служебные файлы джобов (typeDefName) не считаются никогда. Ожидаемые
имена (expected_names) — джобы модуля, наши объекты из дерева content/ в той же папке и её подпапки из сборки
(DeployModel.expected_names_in: вложенный модуль 'A/B' не лишний в 'A').

Подпапки (решение владельца 2026-11-21): папки инструмент не удаляет никогда. Подпапка модуля, которой нет в сборке
(пустая или нет), — не «лишний объект», а строка в отчёте content_folders_not_in_build (find_unexpected_subfolders),
по тому же правилу, что и папки не из сборки у шага content.

Ярлыки (type=reference) лишними не бывают никогда: uri ярлыка — это uri целевого объекта (часто вне корня), и DELETE
по нему удалил бы сам объект. Они, как и члены папки без uri, показываются в отчёте (kept_members) с причиной."""
from amldeploy.viya import folders

# типы, которыми владеет шаг content (viya/content.py), а не cleanup модулей джобов
CONTENT_KINDS = ("report", "file")


def summarize_member(member):
    return {
        "name": member.get("name"),
        "uri": member.get("uri"),
        "createdBy": member.get("createdBy"),
        "creationTimeStamp": member.get("creationTimeStamp"),
        "modifiedBy": member.get("modifiedBy"),
        "modifiedTimeStamp": member.get("modifiedTimeStamp"),
    }


def _candidate(member, expected_names):
    return (member.get("name") not in expected_names and folders.is_child(member) and folders.has_uri(member)
            and folders.member_kind(member) not in CONTENT_KINDS and not folders.is_job_service_file(member))


def find_unexpected_members(client, folder_uri, expected_names, log=print, members=None):
    """Кандидаты на удаление (с --allow-delete) в папке модуля: не из сборки, не отчёт/файл, не служебный файл, не
    ярлык, с uri и не папка. members — уже прочитанный листинг папки (иначе читается здесь)."""
    if members is None:
        members = folders.get_folder_members(client, folder_uri)
    unexpected = [m for m in members if _candidate(m, expected_names) and folders.member_kind(m) != "folder"]
    if unexpected:
        log(f"[folder] ВНИМАНИЕ: найдены объекты не из конфига: {[m['name'] for m in unexpected]}")
    else:
        log("[folder] лишних объектов не найдено")
    return unexpected


REASON_REFERENCE = "ярлык (reference) — uri ведёт к целевому объекту, не удаляется"


def find_kept_members(members, log=print):
    """Члены папки модуля, которые cleanup модулей видит, но не трогает никогда: ярлыки и члены без uri (кроме
    отчётов и файлов — их показывает шаг content). Возвращает [summary + reason]."""
    kept = []
    for m in members:
        if folders.member_kind(m) in CONTENT_KINDS:
            continue
        if not folders.has_uri(m):
            reason = folders.REASON_NO_URI
        elif not folders.is_child(m):
            reason = REASON_REFERENCE
        else:
            continue
        kept.append(dict(summarize_member(m), kind=folders.member_kind(m), reason=reason))
    if kept:
        log(f"[folder] не удаляются: {[str(k['name']) + ' — ' + k['reason'] for k in kept]}")
    return kept


def find_unexpected_subfolders(members, expected_names, log=print):
    """Подпапки папки модуля, которых нет в сборке (пустые и непустые): не удаляются никогда, только в отчёт.
    Возвращает их имена."""
    names = sorted(str(m.get("name")) for m in members
                   if _candidate(m, expected_names) and folders.member_kind(m) == "folder")
    if names:
        log(f"[folder] подпапки не из сборки (папки не удаляются, только в отчёте): {names}")
    return names


def delete_member(client, member):
    return client.delete(folders.member_uri(member))
