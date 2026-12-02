"""
Снимок реальных ответов SAS Viya для unit-тестов фазы 2 (отчёты и файлы). Только GET — ничего не меняет.

Запуск (из корня репозитория, на машине с доступом к Viya):
    python tests/api/capture_fixtures.py --env-file tests/aml-deploy.local.env --insecure \
        --report-uri /reports/reports/<id> --out tests/fixtures/viya35/phase2

    python tests/api/capture_fixtures.py --env-file tests/aml-deploy.local.env --insecure \
        --folder "/My Folder" --report "Имя отчёта" [--file "имя_файла.csv"]

Папка:
  * --folder "/Путь/в/SAS Content" — через /folders/folders/@item?path=...;
  * --folder "/My Folder/..." или "@myFolder/..." — от /folders/folders/@myFolder, дальше по members
    (на 3.5 @item?path=/My Folder даёт 404, errorCode 11512; полный путь /Users/<user>/My Folder находится);
  * без --folder — родительская папка отчёта из /folders/ancestors?childUri=<uri отчёта>.
Отчёт: --report-uri (uri или id) либо --report (имя в папке).
Файл: --file (имя) либо первый непустой член папки с uri /files/files/ (сначала *.sas/*.csv/*.txt);
если файлов в папке нет — так и пишет, остальное снимается.

Пишет по JSON-файлу на запрос: запрос, статус, заголовки (Authorization, Set-Cookie и т.п. вырезаются),
размер и sha256 сырого тела, тело. Перед коммитом просмотрите файлы: в телах есть имена таблиц и пользователей.
"""
import argparse
import base64
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from amldeploy.env_file import load_env  # noqa: E402
from amldeploy.viya.client import ViyaClient  # noqa: E402

_DROP_HEADERS = {"authorization", "set-cookie", "cookie", "x-csrf-token", "www-authenticate"}
_MY_FOLDER_PREFIXES = ("/My Folder", "@myFolder")
_TEXT_EXT = (".sas", ".csv", ".txt", ".json", ".yaml", ".yml")
_BIG = 1024 * 1024


def _q(value):
    """Экранирование строкового значения для фильтра Viya: апостроф удваивается."""
    return value.replace("'", "''")


def _save(out_dir, name, resp):
    body_type = resp.headers.get("Content-Type", "")
    raw = resp.content
    if "json" in body_type:
        try:
            body = resp.json()
        except ValueError:
            body = resp.text
    elif "text" in body_type or "csv" in body_type:
        body = resp.text
    elif not raw:
        body = None
    else:
        try:
            body = {"text_utf8": raw.decode("utf-8")}
        except UnicodeDecodeError:
            body = {"base64": base64.b64encode(raw).decode()}
    record = {
        "request": {"method": resp.request.method, "url": resp.request.path_url,
                    "accept": resp.request.headers.get("Accept")},
        "status": resp.status_code,
        "headers": {k: v for k, v in resp.headers.items() if k.lower() not in _DROP_HEADERS},
        "body_bytes": len(raw),
        "body_sha256": hashlib.sha256(raw).hexdigest(),
        "body": body,
    }
    path = os.path.join(out_dir, f"{name}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2, sort_keys=True)
    size_note = f" [{len(raw)} байт, БОЛЬШЕ 1 МБ]" if len(raw) > _BIG else ""
    print(f"{resp.status_code} {resp.request.method} {resp.request.path_url} -> {path}{size_note}")
    return resp


def _get(client, uri, accept, params=None):
    headers = {"Authorization": f"Bearer {client.token}"}
    if accept is not None:
        headers["Accept"] = accept
    else:
        # requests по умолчанию шлёт Accept: */* — для «без Accept» явно убираем заголовок
        headers["Accept"] = None
    return client.session.get(f"{client.host}{uri}", params=params, timeout=client.timeout, headers=headers)


def _members(client, folder_uri, out_dir=None, name=None):
    resp = _get(client, f"{folder_uri}/members", "application/json", {"limit": 1000})
    if out_dir:
        _save(out_dir, name, resp)
    resp.raise_for_status()
    return resp.json().get("items", [])


def _resolve_folder(client, path, out):
    """uri папки по пути; путь от My Folder разбирается вручную через members."""
    for prefix in _MY_FOLDER_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            resp = _save(out, "my_folder", _get(client, "/folders/folders/@myFolder", "application/json"))
            resp.raise_for_status()
            uri = f"/folders/folders/{resp.json()['id']}"
            # для фикстуры: штатный поиск по пути на папке пользователя
            _save(out, "folder_by_path_my_folder", _get(client, "/folders/folders/@item", "application/json",
                                                         {"path": path}))
            # а по полному пути /Users/<user>/My Folder — находит
            anc = _get(client, "/folders/ancestors", "application/json", {"childUri": uri})
            if anc.status_code == 200:
                full = "/" + "/".join(a["name"] for a in reversed(anc.json())) + "/" + resp.json()["name"]
                _save(out, "folder_by_full_path_my_folder",
                      _get(client, "/folders/folders/@item", "application/json", {"path": full}))
            for part in [p for p in path[len(prefix):].split("/") if p]:
                hit = [m for m in _members(client, uri) if m.get("name") == part
                       and (m.get("uri") or "").startswith("/folders/folders/")]
                if not hit:
                    raise SystemExit(f"В '{path}' нет подпапки '{part}'")
                uri = hit[0]["uri"]
            return uri
    resp = _save(out, "folder_by_path", _get(client, "/folders/folders/@item", "application/json", {"path": path}))
    if resp.status_code != 200:
        raise SystemExit(f"Папка '{path}' не найдена ({resp.status_code})")
    return f"/folders/folders/{resp.json()['id']}"


def _report_uri(value):
    return value if value.startswith("/") else f"/reports/reports/{value}"


def _pick_file(client, members, name):
    files = [m for m in members if (m.get("uri") or "").startswith("/files/files/")]
    if name:
        hit = [m for m in files if m.get("name") == name]
        if not hit:
            raise SystemExit(f"В папке нет файла '{name}'")
        return hit[0]
    files.sort(key=lambda m: not m.get("name", "").lower().endswith(_TEXT_EXT))
    for m in files:
        meta = _get(client, m["uri"], "application/json")
        if meta.status_code == 200 and 0 < (meta.json().get("size") or 0) <= _BIG:
            return m
    return files[0] if files else None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--folder", help="путь папки (SAS Content или '/My Folder/...'); по умолчанию — папка отчёта")
    ap.add_argument("--report-uri", help="uri или id отчёта")
    ap.add_argument("--report", help="имя отчёта VA в папке (если нет --report-uri)")
    ap.add_argument("--file", help="имя файла в папке; по умолчанию — первый подходящий")
    ap.add_argument("--out", default="tests/fixtures/viya35/phase2")
    ap.add_argument("--insecure", action="store_true")
    args = ap.parse_args()
    if not (args.report_uri or args.report):
        ap.error("нужен --report-uri или --report")

    out = args.out
    os.makedirs(out, exist_ok=True)
    client = ViyaClient.from_env(load_env(args.env_file), insecure=args.insecure, log=lambda *a, **k: None)

    report_uri = _report_uri(args.report_uri) if args.report_uri else None

    if args.folder:
        folder_uri = _resolve_folder(client, args.folder, out)
    elif report_uri:
        anc = _save(out, "report_ancestors",
                    _get(client, "/folders/ancestors", "application/json", {"childUri": report_uri}))
        anc.raise_for_status()
        folder_uri = f"/folders/folders/{anc.json()[0]['id']}"
    else:
        ap.error("без --report-uri нужна --folder")

    _save(out, "folder", _get(client, folder_uri, "application/json"))
    _save(out, "folder_vnd", _get(client, folder_uri, "application/vnd.sas.content.folder+json"))
    members = _members(client, folder_uri, out, "folder_members")

    if not report_uri:
        hit = [m for m in members if m.get("name") == args.report
               and (m.get("uri") or "").startswith("/reports/reports/")]
        if not hit:
            raise SystemExit(f"В папке нет отчёта '{args.report}'")
        report_uri = hit[0]["uri"]

    # отчёт: метаданные и содержимое (content дважды подряд — для поиска нестабильных полей)
    report = _save(out, "report", _get(client, report_uri, "application/vnd.sas.report+json")).json()
    _save(out, "report_json", _get(client, report_uri, "application/json"))
    _save(out, "report_no_accept", _get(client, report_uri, None))
    _save(out, "report_content", _get(client, f"{report_uri}/content", "application/vnd.sas.report.content+json"))
    _save(out, "report_content_2", _get(client, f"{report_uri}/content", "application/vnd.sas.report.content+json"))
    _save(out, "report_content_json", _get(client, f"{report_uri}/content", "application/json"))
    _save(out, "report_content_wrong_accept", _get(client, f"{report_uri}/content", "text/csv"))

    # поиск по имени, как будет делать reconcile
    name = _q(report["name"])
    _save(out, "folder_members_filter_report",
          _get(client, f"{folder_uri}/members", "application/json",
               {"filter": f"and(eq(name,'{name}'),eq(contentType,'report'))", "limit": 100}))
    _save(out, "reports_filter_name",
          _get(client, "/reports/reports", "application/json", {"filter": f"eq(name,'{name}')", "limit": 100}))
    _save(out, "folder_members_filter_missing",
          _get(client, f"{folder_uri}/members", "application/json",
               {"filter": "eq(name,'Client''s report __no_such__')", "limit": 100}))

    file_m = _pick_file(client, members, args.file)
    if not file_m:
        print("В папке нет файлов Files service (/files/files/) — фикстуры файла не сняты")
    else:
        _save(out, "file", _get(client, file_m["uri"], "application/json"))
        _save(out, "file_vnd", _get(client, file_m["uri"], "application/vnd.sas.file+json"))
        _save(out, "file_content", _get(client, f"{file_m['uri']}/content", "*/*"))
        fname = _q(file_m["name"])
        _save(out, "folder_members_filter_file",
              _get(client, f"{folder_uri}/members", "application/json",
                   {"filter": f"and(eq(name,'{fname}'),eq(contentType,'file'))", "limit": 100}))

    for svc in ("/reports/", "/files/", "/folders/"):
        _save(out, "root_" + svc.strip("/"), _get(client, svc, "application/json"))


if __name__ == "__main__":
    main()
