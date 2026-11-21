"""Работа с папками SAS Content: поиск/создание по абсолютному пути, листинг содержимого, тип члена папки.

Имена в фильтрах экранируются (B5, viya/filters.py)."""
from amldeploy.viya import filters

# тип члена папки: по contentType, а если его нет — по префиксу uri (фикстуры фазы 2, стенд Viya 3.5)
_URI_KINDS = (("/folders/folders/", "folder"), ("/reports/reports/", "report"), ("/files/files/", "file"),
              ("/jobDefinitions/definitions/", "jobDefinition"))


def get_folder_by_path(client, path):
    return client.get_json("/folders/folders/@item", params={"path": path})


def member_uri(member):
    """uri объекта из ответа members — именно uri, а не id (id в листинге не всегда равен id самого объекта)."""
    return member["uri"]


def member_kind(member):
    """folder | report | file | jobDefinition | другой contentType | None."""
    uri = member.get("uri") or ""
    by_uri = next((kind for prefix, kind in _URI_KINDS if uri.startswith(prefix)), None)
    return member.get("contentType") or by_uri


def is_job_service_file(member):
    """Служебный файл джоба (форма, подсказки: typeDefName file_jobForm / file_jobPrompts и любые другие
    typeDefName у файлов) — такие члены папки инструмент не удаляет никогда."""
    return member_kind(member) == "file" and bool(member.get("typeDefName"))


def get_by_uri(client, uri):
    return client.get_json_with_etag(uri)


def get_root_level_folder(client, name):
    """Папка верхнего уровня по имени (у '/' нет собственного id, поэтому members/@item не подходят)."""
    items = client.get_all_items("/folders/folders", params={"filter": filters.eq("name", name)})
    return items[0] if items else None


def create_root_level_folder(client, name):
    return client.post_json("/folders/folders", {"name": name, "type": "folder"})


def get_subfolder(client, parent_folder_uri, name):
    items = client.get_all_items(f"{parent_folder_uri}/members", params={"filter": filters.eq("name", name)})
    if not items:
        return None
    full, _ = get_by_uri(client, member_uri(items[0]))
    return full


def create_subfolder(client, parent_uri, name):
    return client.post_json("/folders/folders", {"name": name, "type": "folder"}, params={"parentFolderUri": parent_uri})


FOLDER_EXISTS = "exists"
FOLDER_CREATED = "created"
FOLDER_WOULD_CREATE = "would_create"


def resolve_folder_path(client, path, dry_run=False, log=print):
    """Найти цепочку папок по абсолютному пути; недостающие уровни создать (не в dry-run).

    Возвращает (folder_uri, action), action: exists | created | would_create.
    В dry-run при отсутствии любого уровня folder_uri = None, ничего не создаётся, и глубже
    отсутствующего уровня запросы не идут (у несуществующей папки нет uri, читать в ней нечего)."""
    segments = [s for s in path.strip("/").split("/") if s]
    if not segments:
        raise ValueError("путь к папке не может быть пустым")

    action = FOLDER_EXISTS
    current_uri = None
    for idx, seg in enumerate(segments):
        sub = get_root_level_folder(client, seg) if current_uri is None else get_subfolder(client, current_uri, seg)
        if sub is not None:
            log(f"[folder] '{seg}' уже существует (id={sub['id']})")
        elif dry_run:
            missing = "/" + "/".join(segments[:idx + 1])
            log(f"[dry-run] папка '{missing}' не найдена, будет создана (вместе с вложенными уровнями пути '{path}')")
            return None, FOLDER_WOULD_CREATE
        else:
            log(f"[folder] '{seg}' не найдена, создаю...")
            sub = create_root_level_folder(client, seg) if current_uri is None else create_subfolder(client, current_uri, seg)
            action = FOLDER_CREATED
        current_uri = f"/folders/folders/{sub['id']}"

    return current_uri, action


def find_folder_uri(client, path):
    """uri папки по абсолютному пути или None, если какого-то уровня нет; ничего не создаёт и не пишет в лог."""
    current_uri = None
    for seg in [s for s in path.strip("/").split("/") if s]:
        sub = get_root_level_folder(client, seg) if current_uri is None else get_subfolder(client, current_uri, seg)
        if sub is None:
            return None
        current_uri = f"/folders/folders/{sub['id']}"
    return current_uri


def ensure_folder_path(client, path, log=print):
    """Убеждается, что вся цепочка папок по абсолютному пути существует, создавая отсутствующие уровни."""
    return resolve_folder_path(client, path, dry_run=False, log=log)[0]


def get_folder_members(client, folder_uri):
    return client.get_all_items(f"{folder_uri}/members")


def delete_folder(client, folder_uri):
    return client.delete(folder_uri)
