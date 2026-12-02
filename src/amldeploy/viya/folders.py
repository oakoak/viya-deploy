"""Работа с папками SAS Content: поиск/создание по абсолютному пути, листинг содержимого, тип члена папки.

Имена в фильтрах экранируются (B5, viya/filters.py). Папка верхнего уровня ищется по пути
(/folders/folders/@item?path=/<имя>): фильтр /folders/folders?filter=eq(name,…) ищет по ВСЕМ папкам, и
первой могла оказаться одноимённая вложенная. Подпапка — среди members родителя с
and(eq(name,…),eq(contentType,'folder')) и только type=child (ярлык-reference на папку — не она)."""
from amldeploy.viya import filters

# тип члена папки: для известных префиксов uri решает префикс, иначе contentType (фикстуры фазы 2, Viya 3.5)
_URI_KINDS = (("/folders/folders/", "folder"), ("/reports/reports/", "report"), ("/files/files/", "file"),
              ("/jobDefinitions/definitions/", "jobDefinition"))


def get_folder_by_path(client, path):
    return client.get_json("/folders/folders/@item", params={"path": path})


def member_uri(member):
    """uri объекта из ответа members — именно uri, а не id (id в листинге не всегда равен id самого объекта).
    Нет uri — RuntimeError (ошибка объекта в отчёте, а не KeyError, обрывающий прогон); уборка такие члены
    пропускает заранее (has_uri)."""
    uri = member.get("uri")
    if not uri:
        raise RuntimeError(f"член папки '{member.get('name')}' (contentType={member.get('contentType')}) пришёл в "
                           f"листинге без uri — адресовать его нельзя")
    return uri


def has_uri(member):
    return bool(member.get("uri"))


REASON_NO_URI = "в листинге папки нет uri — пропущен (адресовать объект нельзя)"


# typeDefName обычного файла: Files API сам ставит "file" файлу, созданному POST /files/files без typeDefName
# (api-сценарий фазы 2 на стенде); у старых файлов поля может не быть (фикстура folder_members.json, ttst.sas)
PLAIN_FILE_TYPEDEFS = (None, "", "file")
# известные служебные файлы джобов (форма и подсказки job definition)
JOB_SERVICE_TYPEDEFS = ("file_jobForm", "file_jobPrompts")


def member_kind(member):
    """folder | report | file | jobDefinition | другой contentType | None. Для известных префиксов uri
    решает префикс (объект адресуется по uri), иначе — contentType."""
    uri = member.get("uri") or ""
    by_uri = next((kind for prefix, kind in _URI_KINDS if uri.startswith(prefix)), None)
    return by_uri or member.get("contentType")


def is_child(member):
    """Член папки — сам объект (type=child), а не ярлык (type=reference). Нет поля — child."""
    return member.get("type", "child") == "child"


def service_type(member):
    """typeDefName служебного (не обычного) файла или None — для обычного файла и не файлов."""
    if member_kind(member) != "file":
        return None
    value = member.get("typeDefName")
    return None if value in PLAIN_FILE_TYPEDEFS else value


def is_plain_file(member):
    """Обычный файл SAS Content: typeDefName нет или "file"."""
    return member_kind(member) == "file" and member.get("typeDefName") in PLAIN_FILE_TYPEDEFS


def is_job_service_file(member):
    """Файл со служебным typeDefName (file_jobForm, file_jobPrompts и любые другие, кроме "file") — такие
    члены папки инструмент не удаляет и не перезаписывает никогда."""
    return service_type(member) is not None


def get_by_uri(client, uri):
    return client.get_json_with_etag(uri)


def get_root_level_folder(client, name):
    """Папка верхнего уровня по имени — по пути /<имя> (@item?path=; 404 -> None)."""
    return get_folder_by_path(client, "/" + name)


def create_root_level_folder(client, name):
    return client.post_json("/folders/folders", {"name": name, "type": "folder"})


def get_subfolder(client, parent_folder_uri, name):
    flt = filters.and_(filters.eq("name", name), filters.eq("contentType", "folder"))
    items = [m for m in client.get_all_items(f"{parent_folder_uri}/members", params={"filter": flt})
             if member_kind(m) == "folder" and m.get("name") == name and is_child(m)]
    if not items:
        return None
    if len(items) > 1:
        raise RuntimeError(f"в папке {parent_folder_uri} несколько подпапок '{name}': {[member_uri(m) for m in items]}")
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
