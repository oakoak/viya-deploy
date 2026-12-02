"""
Reconcile отчётов VA и файлов SAS Content из дерева content/ (фаза 2). Поведение Viya 3.5 — по фикстурам стенда Viya 3.5
(tests/fixtures/viya35/phase2, исследование разд. 10).

Поиск — только среди members папки: and(eq(name,'…'),eq(contentType,'report'|'file')) с экранированием (B5).
Глобальный /reports/reports?filter= не используется (ищет по всем папкам). Тип члена — по contentType и
префиксу uri; id члена папки не равен id объекта, объект адресуется по uri члена.

Отчёт:
- нет в папке -> POST /reports/reports?parentFolderUri=<папка> {name} (application/vnd.sas.report+json),
  затем первый PUT content БЕЗ If-Match;
- есть -> GET content (только Accept application/vnd.sas.report.content+json, на application/json Viya 3.5
  отвечает 415), сравнение нормализованного content (normalize_report_content); при отличии PUT content
  (Content-Type тот же медиатип) с If-Match = ETag из этого GET (у отчёта и его content ETag общий).
  Заливается content.json из сборки как есть (Q3: без подмены источников).
Файл:
- нет -> POST /files/files?parentFolderUri=<папка>, тело — байты, Content-Type — из дерева (расширение или
  *.meta.yaml), имя — Content-Disposition. Если Viya создала файл под другим именем — созданный файл удаляется,
  объект — ошибка;
- есть -> GET content (байты + ETag, тот же, что у метаданных файла), сравнение sha256; при отличии PUT content
  с If-Match. Сравниваются ТОЛЬКО байты: смена content_type (расширение, *.meta.yaml) при тех же байтах файл не
  обновляет — новый Content-Type уйдёт с ближайшим изменением содержимого (или удалите файл в Viya).
- член папки с нашим именем, но со служебным typeDefName (не "file" и не пусто, например file_jobForm) —
  ошибка объекта: такой файл не перезаписывается.

Члены папки: учитываются только type=child (нет поля — child); ярлыки (type=reference) не ищутся как наши
объекты и не удаляются, а показываются в отчёте (content_kept).

Конкурентный доступ: нет ETag на GET -> ошибка, PUT без If-Match не отправляется. 428 -> ошибка. 412 ->
перечитать и сравнить заново: уже совпадает -> skipped; отличается -> ОДИН повтор с новым ETag (чужая правка
при этом перезаписывается — это отмечается в note отчёта); повторный 412 -> ошибка, без перезаписи.

Владение (решение владельца 2026-11-21): всё содержимое root_folder_path управляется сборкой. Шаг обходит
дерево под root_folder_path рекурсивно (только члены type=child: ярлык на папку не обходится, поэтому за пределы
корня обход не выходит) и считает лишними отчёты и обычные файлы (typeDefName нет или "file" — его Files API
ставит сам при POST), которых нет в сборке, — в папках из content/, в папках модулей jobs-конфига и в любых
других подпапках корня. Лишние всегда в отчёте (content_unexpected); с --allow-delete удаляются (в dry-run —
would_delete) — не сразу: шаг кладёт удаление в planned (delete_guard.Planned), а deploy.py выполняет все
запланированные удаления после анализа всех шагов, если их не больше --max-delete (предохранитель). Файлы со служебным typeDefName (file_jobForm, file_jobPrompts и любые другие) и ярлыки не
удаляются никогда — они в отчёте с пометкой (content_kept); job definitions и папки этот шаг не трогает. Папки
в Viya, которых нет в сборке (DeployModel.build_folders), не удаляются, а только показываются
(content_folders_not_in_build, верхний уровень каждой такой ветки); их отчёты и файлы — лишние, как везде.

Защита от пустой сборки (аналог защиты 0 джобов для сирот; валидация фазы 2): если в сборке нет ни одного отчёта
или файла content/ (дерева нет — не упаковано: content_dir вне content_dirs, сборка v2, — оно пустое или в нём только
каталоги *.job/), уборка не выполняется даже с --allow-delete и дерево под root_folder_path не обходится вообще:
ни одного GET members, лишних в отчёте нет, причина — content_cleanup_skipped. Иначе деплой проекта без content/
(например, AML только с джобами) с --allow-delete удалил бы все отчёты под root_folder_path, а без него — на каждом
деплое читал бы всё дерево (ошибки листинга -> rc=1).

Член папки без uri (адресовать нельзя) уборка пропускает: отчёт/файл — в content_kept с причиной, подпапка — с
предупреждением в логе (не обходится).

В dry-run ни одного изменяющего запроса; отсутствующие папки не создаются, объекты в них — created.

Ошибки (requests.RequestException, PreconditionFailed, RuntimeError, ValueError) ловятся на уровне объекта,
папки и шага целиком (deploy.py) и пишутся в report (failed -> ненулевой код возврата).
"""
import functools
import hashlib
import json
from urllib.parse import quote as url_quote

import requests

from amldeploy.viya import delete_guard, filters, folders
from amldeploy.viya.client import PreconditionFailed

REPORT_MEDIA = "application/vnd.sas.report+json"
REPORT_CONTENT_MEDIA = "application/vnd.sas.report.content+json"
FILE_META_ACCEPT = "application/json"
# ошибки, которые шаг content переводит в report.failed (объект, папка, шаг целиком)
ERRORS = (requests.RequestException, PreconditionFailed, RuntimeError, ValueError)
CONTENT_KINDS = ("report", "file")
_OBJECT_PREFIX = {"report": "/reports/reports/", "file": "/files/files/"}

# Поля верхнего уровня content отчёта, которые сервер меняет сам: history.versions[].lastDate — на каждом GET
# (фикстуры report_content*.json), остальные — при сохранении (исследование разд. 10, [предп.], уточняет
# api-сценарий фазы 2, шаг 7). @element, xmlns, внутренние имена (bi24, ds7…) и nextUniqueNameIndex — часть
# модели отчёта, их не трогаем.
REPORT_VOLATILE_KEYS = ("history", "dateCreated", "dateModified", "createdApplicationName", "createdVersion",
                        "createdLocale", "lastModifiedApplicationName")


def normalize_report_content(content):
    """Content отчёта для сравнения: без REPORT_VOLATILE_KEYS верхнего уровня."""
    return {k: v for k, v in content.items() if k not in REPORT_VOLATILE_KEYS}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def content_disposition(name):
    """filename="…" (ASCII, запасной) + filename*=UTF-8''… (RFC 5987) для не-ASCII имён. Заголовки HTTP —
    latin-1, поэтому не-ASCII имя в filename="…" передать нельзя."""
    fallback = name.encode("ascii", "replace").decode("ascii").replace("\\", "\\\\").replace('"', '\\"')
    value = f'attachment; filename="{fallback}"'
    if any(ord(ch) > 127 for ch in name):
        value += "; filename*=UTF-8''" + url_quote(name, safe="")
    return value


def error_text(e):
    """Текст ошибки для отчёта."""
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code}: {e.response.text[:500]}"
    if isinstance(e, requests.RequestException):
        return f"{type(e).__name__}: {e}"
    return str(e)


def find_member(client, folder_uri, kind, name):
    """Член папки (type=child) нужного типа с точным именем; ошибка, если таких несколько или это файл со
    служебным typeDefName (его не перезаписываем)."""
    flt = filters.and_(filters.eq("name", name), filters.eq("contentType", kind))
    items = [m for m in client.get_all_items(f"{folder_uri}/members", params={"filter": flt})
             if folders.member_kind(m) == kind and m.get("name") == name and folders.is_child(m)]
    service = [m for m in items if folders.is_job_service_file(m)]
    if service:
        raise RuntimeError(f"в папке {folder_uri} файл '{name}' — служебный (typeDefName="
                           f"{folders.service_type(service[0])}, {folders.member_uri(service[0])}); не перезаписываю. "
                           f"Переименуйте файл в content/ или уберите служебный файл в Viya")
    if len(items) > 1:
        raise RuntimeError(f"в папке {folder_uri} несколько объектов типа {kind} с именем '{name}': "
                           f"{[m.get('uri') for m in items]}")
    return items[0] if items else None


def object_uri(member, kind):
    uri = folders.member_uri(member)
    if not uri.startswith(_OBJECT_PREFIX[kind]):
        raise RuntimeError(f"член папки '{member.get('name')}' ({kind}) ссылается на неожиданный uri {uri}")
    return uri


def _update_with_retry(label, read, same, put, dry_run):
    """Общий цикл обновления с ETag. read() -> (текущее, etag) или (None, None); same(текущее) -> bool;
    put(etag). Возвращает (action, note)."""
    current, etag = read()
    if current is None:
        raise RuntimeError(f"{label}: объект исчез между листингом папки и чтением")
    if same(current):
        return "skipped", None
    if dry_run:
        return "updated", None
    if not etag:
        raise RuntimeError(f"{label}: Viya не вернула ETag — PUT без If-Match не отправляется")
    try:
        put(etag)
        return "updated", None
    except PreconditionFailed:
        pass
    current, etag = read()
    if current is None:
        raise RuntimeError(f"{label}: HTTP 412, а при повторном чтении объекта уже нет")
    if same(current):
        return "skipped", "HTTP 412: объект изменён параллельно и уже совпадает со сборкой"
    if not etag:
        raise RuntimeError(f"{label}: HTTP 412, а повторное чтение не вернуло ETag — PUT без If-Match не отправляется")
    try:
        put(etag)
    except PreconditionFailed:
        raise RuntimeError(f"{label}: HTTP 412 повторно — объект меняется параллельно; не перезаписываю, "
                           f"повторите деплой позже")
    return "updated", "HTTP 412: объект изменён параллельно; перечитан, отличался и обновлён повтором (чужая правка перезаписана)"


# ---------------------------------------------------------------- отчёты


def _read_report_content(client, uri):
    resp = client.send("GET", f"{uri}/content", accept=REPORT_CONTENT_MEDIA)
    if resp.status_code == 404:
        return None, None
    client.check(resp)
    return json.loads(resp.content.decode("utf-8")), resp.headers.get("ETag")


def _put_report_content(client, uri, data, etag):
    client.check(client.send("PUT", f"{uri}/content", data=data, content_type=REPORT_CONTENT_MEDIA,
                             accept=REPORT_CONTENT_MEDIA, headers={"If-Match": etag} if etag else None))


def deploy_report(client, folder_uri, item, dry_run=False, log=print):
    """(action, note): created | updated | skipped."""
    label = f"отчёт '{item.name}'"
    member = find_member(client, folder_uri, "report", item.name) if folder_uri else None
    if member is None:
        if dry_run:
            log(f"[dry-run] {label}: будет создан")
            return "created", None
        resp = client.check(client.send("POST", "/reports/reports", params={"parentFolderUri": folder_uri},
                                        json_body={"name": item.name}, content_type=REPORT_MEDIA, accept=REPORT_MEDIA))
        uri = f"/reports/reports/{resp.json()['id']}"
        try:
            _put_report_content(client, uri, item.data, None)  # первый PUT content после POST — без If-Match
        except ERRORS as e:
            raise RuntimeError(f"{label}: создан ({uri}), но content не залит: {error_text(e)}. Следующий деплой "
                               f"обновит его штатно (If-Match)")
        log(f"[report] {label}: создан")
        return "created", None

    uri = object_uri(member, "report")
    desired = normalize_report_content(item.content)
    action, note = _update_with_retry(
        label, lambda: _read_report_content(client, uri),
        lambda current: normalize_report_content(current) == desired,
        lambda etag: _put_report_content(client, uri, item.data, etag), dry_run)
    log(f"[{'dry-run' if dry_run else 'report'}] {label}: {action}" + (f" ({note})" if note else ""))
    return action, note


# ---------------------------------------------------------------- файлы


def _read_file_content(client, uri):
    resp = client.send("GET", f"{uri}/content", accept="*/*")
    if resp.status_code == 404:
        return None, None
    client.check(resp)
    return resp.content, resp.headers.get("ETag")


def _put_file_content(client, uri, item, etag):
    client.check(client.send("PUT", f"{uri}/content", data=item.data, content_type=item.content_type,
                             accept=FILE_META_ACCEPT, headers={"If-Match": etag}))


def deploy_file(client, folder_uri, item, dry_run=False, log=print):
    """(action, note): created | updated | skipped. Сравнение — только sha256 байтов: смена content_type при тех
    же байтах файл не обновляет."""
    label = f"файл '{item.name}'"
    member = find_member(client, folder_uri, "file", item.name) if folder_uri else None
    if member is None:
        if dry_run:
            log(f"[dry-run] {label}: будет создан")
            return "created", None
        resp = client.check(client.send("POST", "/files/files", params={"parentFolderUri": folder_uri},
                                        data=item.data, content_type=item.content_type, accept=FILE_META_ACCEPT,
                                        headers={"Content-Disposition": content_disposition(item.name)}))
        created = resp.json()
        if created.get("name") != item.name:
            uri = f"/files/files/{created.get('id')}"
            try:
                client.delete(uri)
                cleanup_note = "созданный файл удалён"
            except ERRORS as e:
                cleanup_note = f"созданный файл удалить не удалось ({error_text(e)}) — удалите его вручную"
            raise RuntimeError(f"{label}: Viya создала файл с именем {created.get('name')!r} ({uri}) — имя из "
                               f"Content-Disposition не принято; {cleanup_note}")
        log(f"[file] {label}: создан ({item.content_type})")
        return "created", None

    uri = object_uri(member, "file")
    desired = sha256(item.data)
    action, note = _update_with_retry(
        label, lambda: _read_file_content(client, uri), lambda current: sha256(current) == desired,
        lambda etag: _put_file_content(client, uri, item, etag), dry_run)
    log(f"[{'dry-run' if dry_run else 'file'}] {label}: {action}" + (f" ({note})" if note else ""))
    return action, note


# ---------------------------------------------------------------- лишние под root_folder_path


def _summary(member, kind):
    return {"kind": kind, "name": member.get("name"), "uri": member.get("uri"),
            "createdBy": member.get("createdBy"), "modifiedTimeStamp": member.get("modifiedTimeStamp")}


def _kept(member, kind, reason):
    entry = _summary(member, kind)
    entry["reason"] = reason
    return entry


REASON_REFERENCE = "ярлык (reference), не удаляется"
SKIP_NO_TREE = ("в сборке нет отчётов и файлов дерева content/ (дерева нет, оно не упаковано или в нём только "
                "каталоги *.job/) — уборка отчётов и файлов под root_folder_path пропущена, дерево в Viya не обходится "
                "(защита от случайной пустой сборки; --allow-delete для отчётов и файлов не действует)")


def _service_reason(member):
    return f"служебный файл (typeDefName={folders.service_type(member)}), не удаляется"


def _delete_object(client, report, kind, folder_rel, member, uri, dry_run, log=print):
    """Удаление одного лишнего отчёта/файла (выполняет deploy.py после предохранителя). Ошибка — в отчёт."""
    where = folder_rel or "/"
    item = {"id": uri.rsplit("/", 1)[-1], "name": member.get("name")}
    if dry_run:
        log(f"[dry-run] {kind} '{member['name']}' в '{where}' будет удалён")
        report.add_content_result(kind, folder_rel, member["name"], "would_delete")
        report.add_would_delete(kind, item)
        return
    try:
        client.delete(uri)
    except ERRORS as e:
        log(f"[content] {kind} '{member['name']}': ОШИБКА удаления — {error_text(e)}")
        report.add_content_result(kind, folder_rel, member["name"], None,
                                  error=f"удаление {uri}: {error_text(e)[:300]}")
        return
    log(f"[cleanup] {kind} '{member['name']}' в '{where}' удалён")
    report.add_content_result(kind, folder_rel, member["name"], "deleted")
    report.add_deleted(kind, item)


def cleanup_folder(client, members, folder_rel, expected, report, delete=False, dry_run=False, log=print,
                   planned=None):
    """Отчёты и обычные файлы папки (members — её листинг), которых нет в сборке (expected — {(kind, name)}): в
    отчёт; с delete — запланировать удаление в planned (список delete_guard.Planned; выполняет deploy.py после
    предохранителя, в dry-run — would_delete). Ярлыки и файлы со служебным typeDefName не трогаются, а попадают в
    отчёт с пометкой (content_kept)."""
    extra, kept = [], []
    for member in members:
        kind = folders.member_kind(member)
        if kind not in CONTENT_KINDS:
            continue
        if not folders.has_uri(member):
            kept.append(_kept(member, kind, folders.REASON_NO_URI))
        elif not folders.is_child(member):
            kept.append(_kept(member, kind, REASON_REFERENCE))
        elif folders.is_job_service_file(member):
            kept.append(_kept(member, kind, _service_reason(member)))
        elif (kind, member.get("name")) not in expected:
            extra.append((kind, member))
    where = folder_rel or "/"
    report.set_content_kept(folder_rel, kept)
    report.set_content_unexpected(folder_rel, [_summary(m, k) for k, m in extra])
    if kept:
        log(f"[content] в папке '{where}' не удаляются: "
            f"{[m['kind'] + ' ' + m['name'] + ' — ' + m['reason'] for m in kept]}")
    if not extra:
        return
    log(f"[content] в папке '{where}' нет в сборке: {[k + ' ' + m['name'] for k, m in extra]}")
    if not delete:
        return
    for kind, member in extra:
        try:
            uri = object_uri(member, kind)
        except RuntimeError as e:
            report.add_content_result(kind, folder_rel, member.get("name"), None, error=str(e))
            continue
        planned.append(delete_guard.Planned(kind, f"{where}/{member.get('name')}", functools.partial(
            _delete_object, client, report, kind, folder_rel, member, uri, log=log)))


def cleanup_tree(client, root, root_uri, expected, build_folders, report, delete=False, dry_run=False, log=print,
                 planned=None):
    """Обход дерева под корнем root (root_uri) в ширину: в каждой папке — cleanup_folder. expected — {папка от
    корня: {(kind, name)}}; build_folders — папки сборки ('' — корень). Обходятся только подпапки type=child,
    каждая один раз. Ошибка листинга папки — в отчёт, её поддерево пропускается, остальные обходятся дальше.
    Возвращает папки, которых нет в сборке (верхний уровень каждой такой ветки)."""
    queue, seen, not_in_build = [("", root_uri)], set(), []
    while queue:
        rel, uri = queue.pop(0)
        if uri in seen:
            continue
        seen.add(uri)
        try:
            members = folders.get_folder_members(client, uri)
        except ERRORS as e:
            _record_error(report, "folder", rel, _folder_path(root, rel), e, log)
            continue
        for m in sorted(members, key=lambda m: str(m.get("name"))):
            if folders.member_kind(m) == "folder" and folders.is_child(m):
                if not folders.has_uri(m):
                    log(f"[content] ПРЕДУПРЕЖДЕНИЕ: подпапка '{m.get('name')}' в '{rel or '/'}' пришла в листинге "
                        f"без uri — не обходится")
                    continue
                child = f"{rel}/{m.get('name')}" if rel else str(m.get("name"))
                if child not in build_folders and rel in build_folders:
                    not_in_build.append(child)
                queue.append((child, folders.member_uri(m)))
        cleanup_folder(client, members, rel, expected.get(rel, set()), report, delete=delete, dry_run=dry_run,
                       log=log, planned=planned)
    return not_in_build


# ---------------------------------------------------------------- оркестрация


def _folder_path(root, rel):
    return f"{root}/{rel}" if rel else root


def _record_error(report, kind, folder, name, e, log):
    message = error_text(e)
    log(f"[{kind}] '{name}': ОШИБКА — {message}")
    report.add_content_result(kind, folder, name, None, error=message)


def deploy(client, model, report, dry_run=False, allow_delete=False, log=print, planned=None):
    """Отчёты и файлы дерева content/ + уборка всего дерева под root_folder_path. Ошибки объекта и папки — в отчёт
    (failed), остальные объекты и папки обрабатываются дальше. Ошибку шага целиком ловит вызывающий (deploy.py).
    С allow_delete удаления лишних только планируются в planned (список delete_guard.Planned) — выполняет их
    вызывающий после предохранителя."""
    if allow_delete and planned is None:
        raise ValueError("content.deploy: allow_delete без planned — удаления выполняет вызывающий (delete_guard)")
    tree = model.content
    if not model.root_folder_path:
        return
    root = model.root_folder_path.rstrip("/")
    log("\n--- Отчёты и файлы (content/) ---")
    uris, failed_folders = {}, {}
    if tree is not None:
        for rel in sorted({r.folder for r in tree.reports} | {f.folder for f in tree.files}):
            try:
                uris[rel] = folders.resolve_folder_path(client, _folder_path(root, rel), dry_run=dry_run, log=log)[0]
            except ERRORS as e:
                failed_folders[rel] = error_text(e)
                log(f"[content] папка '{_folder_path(root, rel)}': ОШИБКА — {failed_folders[rel]}")
        for kind, items, func in (("report", tree.reports, deploy_report), ("file", tree.files, deploy_file)):
            for item in items:
                if item.folder in failed_folders:
                    report.add_content_result(kind, item.folder, item.name, None,
                                              error=f"папка '{_folder_path(root, item.folder)}' не получена: "
                                                    f"{failed_folders[item.folder]}")
                    continue
                try:
                    action, note = func(client, uris[item.folder], item, dry_run=dry_run, log=log)
                except ERRORS as e:
                    _record_error(report, kind, item.folder, item.name, e, log)
                    continue
                report.add_content_result(kind, item.folder, item.name, action, note=note)

    # уборка: только если в сборке есть хотя бы один отчёт или файл content/ (защита от пустой сборки) — иначе
    # дерево под корнем не обходится вообще (AML-сборка без content/ не читает всё окружение на каждом деплое)
    if not model.has_content_objects:
        log(f"[content] {SKIP_NO_TREE}")
        report.set_content_cleanup_skipped(SKIP_NO_TREE)
        return
    expected = {}
    for item in tree.reports:
        expected.setdefault(item.folder, set()).add(("report", item.name))
    for item in tree.files:
        expected.setdefault(item.folder, set()).add(("file", item.name))
    try:
        root_uri = uris[""] if uris.get("") else folders.find_folder_uri(client, root)
    except ERRORS as e:
        _record_error(report, "folder", "", root, e, log)
        return
    if root_uri is None:
        log(f"[content] папки '{root}' в Viya нет — убирать нечего")
        return
    not_in_build = cleanup_tree(client, root, root_uri, expected, model.build_folders(), report,
                                delete=allow_delete, dry_run=dry_run, log=log, planned=planned)
    if not_in_build:
        log(f"[content] папки нет в сборке (не удаляются, их отчёты и файлы — лишние): {not_in_build}")
        report.set_content_folders_not_in_build(not_in_build)
