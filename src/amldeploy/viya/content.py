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
  *.meta.yaml), имя — Content-Disposition;
- есть -> GET content (байты + ETag, тот же, что у метаданных файла), сравнение sha256; при отличии PUT content
  с If-Match.

Конкурентный доступ: нет ETag на GET -> ошибка, PUT без If-Match не отправляется. 428 -> ошибка. 412 ->
перечитать и сравнить заново: уже совпадает -> skipped; отличается -> ОДИН повтор с новым ETag (чужая правка
при этом перезаписывается — это отмечается в note отчёта); повторный 412 -> ошибка, без перезаписи.

Владение: удаляются только отчёты и файлы в папках managed_folders из deploy.yaml, которых нет в сборке, и
только с --allow-delete (в dry-run — would_delete). Члены-файлы с typeDefName (file_jobForm, file_jobPrompts и
любые другие — служебные файлы джобов) не удаляются никогда; job definitions и папки этот шаг не трогает.
В dry-run ни одного изменяющего запроса; отсутствующие папки не создаются, объекты в них — created.
"""
import hashlib
import json
from urllib.parse import quote as url_quote

import requests

from amldeploy.viya import filters, folders
from amldeploy.viya.client import PreconditionFailed

REPORT_MEDIA = "application/vnd.sas.report+json"
REPORT_CONTENT_MEDIA = "application/vnd.sas.report.content+json"
FILE_META_ACCEPT = "application/json"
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


def find_member(client, folder_uri, kind, name):
    """Член папки нужного типа с точным именем; ошибка, если таких несколько."""
    flt = filters.and_(filters.eq("name", name), filters.eq("contentType", kind))
    items = [m for m in client.get_all_items(f"{folder_uri}/members", params={"filter": flt})
             if folders.member_kind(m) == kind and m.get("name") == name]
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
        except (requests.HTTPError, RuntimeError) as e:
            detail = e.response.text if isinstance(e, requests.HTTPError) else str(e)
            raise RuntimeError(f"{label}: создан ({uri}), но content не залит: {detail}. Следующий деплой "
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
    """(action, note): created | updated | skipped. Сравнение — sha256 байтов."""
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
            raise RuntimeError(f"{label}: Viya создала файл с именем {created.get('name')!r} "
                               f"(/files/files/{created.get('id')}) — имя из Content-Disposition не принято")
        log(f"[file] {label}: создан ({item.content_type})")
        return "created", None

    uri = object_uri(member, "file")
    desired = sha256(item.data)
    action, note = _update_with_retry(
        label, lambda: _read_file_content(client, uri), lambda current: sha256(current) == desired,
        lambda etag: _put_file_content(client, uri, item, etag), dry_run)
    log(f"[{'dry-run' if dry_run else 'file'}] {label}: {action}" + (f" ({note})" if note else ""))
    return action, note


# ---------------------------------------------------------------- лишние в управляемых папках


def _summary(member, kind):
    return {"kind": kind, "name": member.get("name"), "uri": folders.member_uri(member),
            "createdBy": member.get("createdBy"), "modifiedTimeStamp": member.get("modifiedTimeStamp")}


def cleanup_folder(client, folder_uri, folder_rel, expected, report, allow_delete=False, dry_run=False, log=print):
    """Отчёты и файлы управляемой папки, которых нет в сборке (expected — {(kind, name)}): в отчёт; с
    allow_delete — удалить (dry-run: would_delete). Служебные файлы джобов (typeDefName) не трогаются."""
    extra = []
    for member in folders.get_folder_members(client, folder_uri):
        kind = folders.member_kind(member)
        if kind not in CONTENT_KINDS or folders.is_job_service_file(member):
            continue
        if (kind, member.get("name")) not in expected:
            extra.append((kind, member))
    report.set_content_unexpected(folder_rel, [_summary(m, k) for k, m in extra])
    if not extra:
        return
    log(f"[content] в управляемой папке '{folder_rel}' нет в сборке: {[k + ' ' + m['name'] for k, m in extra]}")
    if not allow_delete:
        return
    for kind, member in extra:
        uri = object_uri(member, kind)
        item = {"id": uri.rsplit("/", 1)[-1], "name": member.get("name")}
        if dry_run:
            log(f"[dry-run] {kind} '{member['name']}' в '{folder_rel}' будет удалён")
            report.add_content_result(kind, folder_rel, member["name"], "would_delete")
            report.add_would_delete(kind, item)
            continue
        try:
            client.delete(uri)
        except requests.HTTPError as e:
            log(f"[content] {kind} '{member['name']}': ОШИБКА удаления — {e.response.text}")
            report.add_content_result(kind, folder_rel, member["name"], None,
                                      error=f"удаление {uri}: HTTP {e.response.status_code} {e.response.text[:300]}")
            continue
        log(f"[cleanup] {kind} '{member['name']}' в '{folder_rel}' удалён")
        report.add_content_result(kind, folder_rel, member["name"], "deleted")
        report.add_deleted(kind, item)


# ---------------------------------------------------------------- оркестрация


def _folder_path(root, rel):
    return f"{root}/{rel}" if rel else root


def deploy(client, model, report, dry_run=False, allow_delete=False, log=print):
    """Отчёты и файлы дерева content/ + уборка managed_folders. Ошибки отдельных объектов — в отчёт (failed),
    остальные объекты обрабатываются дальше."""
    tree = model.content
    if tree is None and not model.managed_folders:
        return
    root = model.root_folder_path.rstrip("/")
    log("\n--- Отчёты и файлы (content/) ---")
    uris = {}
    if tree is not None:
        for rel in sorted({r.folder for r in tree.reports} | {f.folder for f in tree.files}):
            uris[rel] = folders.resolve_folder_path(client, _folder_path(root, rel), dry_run=dry_run, log=log)[0]
        for kind, items, func in (("report", tree.reports, deploy_report), ("file", tree.files, deploy_file)):
            for item in items:
                try:
                    action, note = func(client, uris[item.folder], item, dry_run=dry_run, log=log)
                except (requests.HTTPError, RuntimeError, ValueError) as e:
                    message = (f"HTTP {e.response.status_code}: {e.response.text[:500]}"
                               if isinstance(e, requests.HTTPError) else str(e))
                    log(f"[{kind}] '{item.name}': ОШИБКА — {message}")
                    report.add_content_result(kind, item.folder, item.name, None, error=message)
                    continue
                report.add_content_result(kind, item.folder, item.name, action, note=note)

    for rel in model.managed_folders:
        uri = uris[rel] if rel in uris else folders.find_folder_uri(client, _folder_path(root, rel))
        if uri is None:
            log(f"[content] управляемой папки '{_folder_path(root, rel)}' в Viya нет — убирать нечего")
            continue
        expected = set()
        if tree is not None:
            expected = {("report", r.name) for r in tree.reports if r.folder == rel}
            expected |= {("file", f.name) for f in tree.files if f.folder == rel}
        cleanup_folder(client, uri, rel, expected, report, allow_delete=allow_delete, dry_run=dry_run, log=log)
