"""
Stateful in-memory Viya для тестов фазы 2 (отчёты VA и файлы SAS Content) — расширение FakeViya фазы 4.

Поведение снято с фикстур aml3 (tests/fixtures/viya35/phase2):
- content отчёта отдаётся только с Accept application/vnd.sas.report.content+json, иначе 415; PUT content —
  только с тем же Content-Type, иначе 415;
- у отчёта и его content один ETag; у файла и его content — тоже; у листингов members ETag нет;
- id члена папки НЕ равен id объекта (здесь 'm-<id>'), объект — по uri;
- фильтр members: eq(name,'…') и and(eq(name,'…'),eq(contentType,'…')), апостроф удваивается (B5);
- члены папки — type=child (как в фикстуре folder_members.json), ярлыки — type=reference (self.references);
- файлу, созданному POST /files/files без typeDefName, Viya ставит typeDefName="file" (api-сценарий, A0);
- первый PUT content после POST отчёта без If-Match допустим (content ещё не задан), дальше без If-Match — 428,
  с чужим ETag — 412;
- на каждом GET content сервер ставит history.versions[].lastDate = «сейчас», на PUT — ещё и dateModified,
  history.editors, created*/lastModifiedApplicationName (нормализация должна это гасить).
"""
import copy
import itertools
import json
import re
from email.utils import collapse_rfc2231_value
from urllib.parse import parse_qs, unquote, urlparse

import requests_mock as rm

from fake_viya_load import FakeViya, parse_filter  # noqa: F401 (parse_filter — для тестов)

REPORT_CONTENT_MEDIA = "application/vnd.sas.report.content+json"
REPORT_MEDIA = "application/vnd.sas.report+json"



def _filename(disposition):
    """Имя из Content-Disposition: filename* (RFC 5987) приоритетнее filename."""
    m = re.search(r"filename\*=UTF-8''([^;]+)", disposition or "")
    if m:
        return unquote(m.group(1))
    m = re.search(r'filename="((?:[^"\\]|\\.)*)"', disposition or "")
    if m:
        return collapse_rfc2231_value(m.group(1)).replace('\\"', '"').replace("\\\\", "\\")
    return None


class FakeContentViya(FakeViya):
    def __init__(self):
        super().__init__()
        self.reports = {}        # id -> {id, name, folder, content(dict|None), n, description}
        self.files = {}          # id -> {id, name, folder, data, content_type, n, typeDefName}
        self.no_etag = set()     # пути, на GET которых ETag не отдаётся
        self.put_status = {}     # путь PUT -> [статусы] (по одному на запрос, затем — обычная обработка)
        self.clock = itertools.count(1)
        self.mutated_content = []  # (path, headers) всех PUT content
        self.references = []     # ярлыки (members type=reference): {folder, name, contentType, uri}
        self.rename_on_create = {}  # имя из Content-Disposition -> имя, под которым Viya «создаёт» файл

    # --- наполнение ---
    def add_report(self, rid, name, folder, content, description=""):
        self.reports[rid] = {"id": rid, "name": name, "folder": folder, "content": copy.deepcopy(content),
                             "n": 1, "description": description}

    def add_file(self, fid, name, folder, data, content_type="application/octet-stream", typeDefName=None):
        self.files[fid] = {"id": fid, "name": name, "folder": folder, "data": data, "content_type": content_type,
                           "n": 1, "typeDefName": typeDefName}

    def report_by_name(self, name):
        return next((r for r in self.reports.values() if r["name"] == name), None)

    def file_by_name(self, name):
        return next((f for f in self.files.values() if f["name"] == name), None)

    # --- requests-mock: тело может быть байтами (content файла) ---
    def install(self, requests_mock):
        requests_mock.register_uri(rm.ANY, rm.ANY, content=self.handle_bytes)

    def handle_bytes(self, request, context):
        out = self.handle(request, context)
        if isinstance(out, bytes):
            return out
        context.headers.setdefault("Content-Type", "application/json")
        return json.dumps(out).encode("utf-8")

    def _members(self, fid):
        out = super()._members(fid)
        for r in self.reports.values():
            if r["folder"] == fid:
                out.append({"id": f"m-{r['id']}", "name": r["name"], "contentType": "report", "type": "child",
                            "uri": f"/reports/reports/{r['id']}", "createdBy": "someone"})
        for f in self.files.values():
            if f["folder"] == fid:
                member = {"id": f"m-{f['id']}", "name": f["name"], "contentType": "file", "type": "child",
                          "uri": f"/files/files/{f['id']}"}
                if f["typeDefName"]:
                    member["typeDefName"] = f["typeDefName"]
                out.append(member)
        for ref in self.references:
            if ref["folder"] == fid:
                out.append({"id": f"ref-{next(self._seq)}", "name": ref["name"], "contentType": ref["contentType"],
                            "type": "reference", "uri": ref["uri"]})
        return out

    @staticmethod
    def _etag(kind, obj):
        return f'"{kind}-{obj["id"]}-{obj["n"]}"'

    def _now(self):
        return f"2026-11-21T12:00:{next(self.clock) % 60:02d}Z"

    def handle(self, request, context):
        path = unquote(urlparse(request.url).path)
        if request.method == "GET":
            m = re.match(r"^/(reports/reports|files/files)/([^/]+)(/content)?$", path)
            if m:
                out = self._get_content_object(m.group(1), m.group(2), bool(m.group(3)), request, context)
                if path in self.no_etag:
                    context.headers.pop("ETag", None)
                hook = self.after_get.pop(path, None)
                if hook:
                    hook(self)
                return out
        if request.method in ("POST", "PUT", "DELETE") and re.match(r"^/(reports/reports|files/files)", path):
            return self._mutate_content(request.method, path, request, context)
        return super().handle(request, context)

    def _get_content_object(self, kind, oid, content, request, context):
        store = self.reports if kind == "reports/reports" else self.files
        obj = store.get(oid)
        if obj is None:
            context.status_code = 404
            return {}
        context.headers["ETag"] = self._etag(kind.split("/")[0], obj)
        if kind == "reports/reports":
            if not content:
                return {"id": oid, "name": obj["name"], "description": obj["description"]}
            accept = request.headers.get("Accept", "")
            if not accept.startswith(REPORT_CONTENT_MEDIA):
                context.status_code = 415
                return {"errorCode": 415}
            body = copy.deepcopy(obj["content"]) or {}
            if body:
                body.setdefault("history", {})["versions"] = [{"@element": "Version", "lastDate": self._now(),
                                                               "versionKey": "4.2.4"}]
            context.headers["Content-Type"] = REPORT_CONTENT_MEDIA + ";version=5"
            return body
        if not content:
            return {"id": oid, "name": obj["name"], "contentType": obj["content_type"],
                    "typeDefName": obj["typeDefName"]}
        context.headers["Content-Type"] = obj["content_type"]
        return obj["data"]

    def _check_precondition(self, path, request, context, current_etag, first=False):
        queued = self.put_status.get(path)
        if queued:
            context.status_code = queued.pop(0)
            return {"errorCode": context.status_code}
        if_match = request.headers.get("If-Match")
        if if_match is None and not first:
            context.status_code = 428
            return {"errorCode": 428, "message": "If-Match required"}
        if if_match is not None and if_match != current_etag:
            context.status_code = 412
            return {"errorCode": 412}
        return None

    def _mutate_content(self, method, path, request, context):
        qs = parse_qs(urlparse(request.url).query)
        parent = (qs.get("parentFolderUri") or [""])[0].rsplit("/", 1)[-1]
        if method == "POST" and path == "/reports/reports":
            body = json.loads(request.body)
            if any(r["name"] == body["name"] and r["folder"] == parent for r in self.reports.values()):
                context.status_code = 409
                return {"errorCode": 409}
            rid = f"rep{next(self._seq)}"
            self.add_report(rid, body["name"], parent, None, body.get("description", ""))
            context.status_code = 201
            context.headers["ETag"] = self._etag("reports", self.reports[rid])
            return {"id": rid, "name": body["name"]}
        if method == "POST" and path == "/files/files":
            name = _filename(request.headers.get("Content-Disposition"))
            name = self.rename_on_create.get(name, name)
            fid = f"file{next(self._seq)}"
            # Files API сам ставит typeDefName="file" файлу, созданному без typeDefName (api-сценарий фазы 2, A0)
            self.add_file(fid, name, parent, request.body if isinstance(request.body, bytes) else
                          (request.body or "").encode("utf-8"), request.headers.get("Content-Type"),
                          typeDefName="file")
            context.status_code = 201
            context.headers["ETag"] = self._etag("files", self.files[fid])
            return {"id": fid, "name": name, "contentType": request.headers.get("Content-Type"), "typeDefName": "file"}
        m = re.match(r"^/reports/reports/([^/]+)/content$", path)
        if m and method == "PUT":
            rep = self.reports[m.group(1)]
            if not request.headers.get("Content-Type", "").startswith(REPORT_CONTENT_MEDIA):
                context.status_code = 415
                return {"errorCode": 415}
            err = self._check_precondition(path, request, context, self._etag("reports", rep),
                                           first=rep["content"] is None)
            self.mutated_content.append((path, dict(request.headers)))
            if err is not None:
                return err
            body = json.loads(request.body)
            now = self._now()
            body.update({"dateModified": now, "lastModifiedApplicationName": "SAS Visual Analytics 8.5.2",
                         "createdApplicationName": "SAS Visual Analytics 8.5.2", "createdLocale": "en",
                         "createdVersion": "4.2.4",
                         "history": {"editors": [{"revisions": [{"lastDate": now}]}]}})
            body.setdefault("dateCreated", now)
            rep["content"] = body
            rep["n"] += 1
            context.headers["ETag"] = self._etag("reports", rep)
            return body
        m = re.match(r"^/files/files/([^/]+)/content$", path)
        if m and method == "PUT":
            f = self.files[m.group(1)]
            err = self._check_precondition(path, request, context, self._etag("files", f))
            self.mutated_content.append((path, dict(request.headers)))
            if err is not None:
                return err
            f["data"] = request.body if isinstance(request.body, bytes) else request.body.encode("utf-8")
            f["content_type"] = request.headers.get("Content-Type")
            f["n"] += 1
            context.headers["ETag"] = self._etag("files", f)
            return {"id": f["id"], "name": f["name"]}
        m = re.match(r"^/(reports/reports|files/files)/([^/]+)$", path)
        if m and method == "DELETE":
            if path in self.deny_delete:
                context.status_code = self.deny_delete[path]
                return {"message": "Forbidden"}
            (self.reports if m.group(1) == "reports/reports" else self.files).pop(m.group(2), None)
            context.status_code = 204
            return {}
        raise AssertionError(f"неожиданный запрос {method} {path}")
