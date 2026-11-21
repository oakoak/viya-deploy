"""Лишние файлы/папки внутри папок SAS Content, которыми мы управляем (root_folder_path/модуль).

С фазы 2 отчёты и файлы здесь не считаются: ими владеет шаг content (viya/content.py) и только в
managed_folders из deploy.yaml; в папках модулей вне managed_folders они только показываются в отчёте
(content_kept), не удаляются — до фазы 2 (v2) --allow-delete удалял их здесь как лишние. Служебные файлы джобов (typeDefName) не считаются никогда. Наши объекты из
дерева content/ в той же папке передаются в expected_names."""
from amldeploy.viya import folders

# типы, которыми владеет шаг content (viya/content.py), а не cleanup модулей джобов
CONTENT_KINDS = ("report", "file")


def summarize_member(member):
    return {
        "name": member.get("name"),
        "uri": folders.member_uri(member),
        "createdBy": member.get("createdBy"),
        "creationTimeStamp": member.get("creationTimeStamp"),
        "modifiedBy": member.get("modifiedBy"),
        "modifiedTimeStamp": member.get("modifiedTimeStamp"),
    }


def find_unexpected_members(client, folder_uri, expected_names, log=print, members=None):
    """members — уже прочитанный листинг папки (иначе читается здесь)."""
    if members is None:
        members = folders.get_folder_members(client, folder_uri)
    unexpected = [m for m in members if m["name"] not in expected_names
                  and folders.member_kind(m) not in CONTENT_KINDS and not folders.is_job_service_file(m)]
    if unexpected:
        log(f"[folder] ВНИМАНИЕ: найдены объекты не из конфига: {[m['name'] for m in unexpected]}")
    else:
        log("[folder] лишних объектов не найдено")
    return unexpected


def find_empty_subfolders(client, members):
    """Среди 'лишних' объектов — какие из них папки без содержимого. Определяем через попытку листинга
    members: если у объекта нет собственного списка members, значит это не папка."""
    empty = []
    for member in members:
        try:
            sub_members = folders.get_folder_members(client, folders.member_uri(member))
        except Exception:
            continue
        if not sub_members:
            empty.append(member)
    return empty


def delete_member(client, member):
    return client.delete(folders.member_uri(member))
