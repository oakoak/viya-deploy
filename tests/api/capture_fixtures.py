"""
Снимок реальных ответов SAS Viya для unit-тестов фазы 2 (отчёты и файлы). Только GET — ничего не меняет.

Запуск (из корня репозитория, на машине с доступом к Viya):
    python tests/api/capture_fixtures.py --env-file tests/viya-deploy.local.env \
        --folder "/Путь/к/папке" --report "Имя отчёта" --file "имя_файла.csv" --out tests/fixtures/viya35

Пишет по JSON-файлу на запрос: статус, заголовки (Authorization, Set-Cookie и т.п. вырезаются), тело.
Перед коммитом просмотрите файлы: в теле отчёта могут быть имена таблиц и пользователей.
"""
import argparse
import base64
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from amldeploy.env_file import load_env  # noqa: E402
from amldeploy.viya import folders  # noqa: E402
from amldeploy.viya.client import ViyaClient  # noqa: E402

_DROP_HEADERS = {"authorization", "set-cookie", "cookie", "x-csrf-token", "www-authenticate"}


def _save(out_dir, name, resp):
    body_type = resp.headers.get("Content-Type", "")
    if "json" in body_type:
        body = resp.json()
    elif "text" in body_type or "csv" in body_type:
        body = resp.text
    else:
        body = {"base64": base64.b64encode(resp.content).decode()}
    record = {
        "request": {"method": resp.request.method, "url": resp.request.path_url,
                    "accept": resp.request.headers.get("Accept")},
        "status": resp.status_code,
        "headers": {k: v for k, v in resp.headers.items() if k.lower() not in _DROP_HEADERS},
        "body": body,
    }
    path = os.path.join(out_dir, f"{name}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2, sort_keys=True)
    print(f"{resp.status_code} {resp.request.method} {resp.request.path_url} -> {path}")


def _get(client, uri, accept, params=None):
    return client.session.get(f"{client.host}{uri}", params=params, timeout=client.timeout,
                              headers={"Authorization": f"Bearer {client.token}", "Accept": accept})


def _find_member(members, name, prefix):
    for m in members:
        if m.get("name") == name and (m.get("uri") or "").startswith(prefix):
            return m
    raise SystemExit(f"В папке нет '{name}' с uri {prefix}*")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--folder", required=True, help="путь папки SAS Content, где лежат отчёт и файл")
    ap.add_argument("--report", required=True, help="имя отчёта VA в этой папке")
    ap.add_argument("--file", required=True, help="имя файла (CSV и т.п.) в этой папке")
    ap.add_argument("--out", default="tests/fixtures/viya35")
    ap.add_argument("--insecure", action="store_true")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    client = ViyaClient.from_env(load_env(args.env_file), insecure=args.insecure)

    folder = folders.get_folder_by_path(client, args.folder)
    if not folder:
        raise SystemExit(f"Папка '{args.folder}' не найдена")
    folder_uri = folders.member_uri(folder) if "uri" in folder else f"/folders/folders/{folder['id']}"

    _save(args.out, "folder", _get(client, "/folders/folders/@item", "application/json", {"path": args.folder}))
    members_resp = _get(client, f"{folder_uri}/members", "application/json", {"limit": 1000})
    _save(args.out, "folder_members", members_resp)
    members = members_resp.json().get("items", [])

    report = _find_member(members, args.report, "/reports/reports/")
    _save(args.out, "report", _get(client, report["uri"], "application/vnd.sas.report+json"))
    _save(args.out, "report_content",
          _get(client, f"{report['uri']}/content", "application/vnd.sas.report.content+json"))

    file_m = _find_member(members, args.file, "/files/files/")
    _save(args.out, "file", _get(client, file_m["uri"], "application/json"))
    _save(args.out, "file_content", _get(client, f"{file_m['uri']}/content", "*/*"))

    for svc in ("/reports/", "/files/", "/folders/"):
        _save(args.out, "root" + svc.strip("/").replace("/", "_"), _get(client, svc, "application/json"))


if __name__ == "__main__":
    main()
