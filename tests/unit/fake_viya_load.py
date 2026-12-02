"""
Stateful in-memory Viya поверх requests-mock для тестов фазы 4 (load-джобы, preflight, takeover):
папки, job definitions (с properties), jobRequests, scheduler jobs, CAS-серверы и caslib.
Изменяющие запросы применяются к состоянию, поэтому повторные прогоны деплоя видят результат
предыдущих (идемпотентность). Отказ DELETE для заданных uri — self.deny_delete.
"""
import copy
import itertools
import json
import os
import re
from urllib.parse import parse_qs, unquote, urlparse

import requests_mock as rm

HOST = "https://viya.example.local"
TOKEN_PATH = "/SASLogon/oauth/token"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
FIXTURES = os.path.join(os.path.dirname(__file__), "..", "fixtures", "viya35")

ENV_TEXT = "VIYA_URL=" + HOST + "\nVIYA_USER=u\nVIYA_PASSWORD=p\n"


def fixture(*parts):
    with open(os.path.join(FIXTURES, *parts), "r", encoding="utf-8") as f:
        return json.load(f)


_EQ = r"eq\(([A-Za-z_.]+),'((?:[^']|'')*)'\)"


def parse_filter(flt):
    """[(field, value), ...] из eq(...) или and(eq(...),eq(...)); значение — с раскрытым '' (B5)."""
    m = re.fullmatch(_EQ, flt)
    if m:
        return [(m.group(1), m.group(2).replace("''", "'"))]
    m = re.fullmatch(r"and\((" + _EQ + r"(?:," + _EQ + r")*)\)", flt)
    assert m, f"фейк не понимает фильтр {flt!r}"
    return [(f, v.replace("''", "'")) for f, v in re.findall(_EQ, m.group(1))]


def caslib(name, ctype):
    return {"name": name, "type": ctype, "scope": "global"}


class FakeViya:
    def __init__(self):
        self.folders = {}
        self.defs = {}
        self.reqs = []
        self.scheds = []
        self.servers = []
        self.caslibs = {}        # server -> {NAME_UP: caslib}
        self.deny_delete = {}    # path -> status
        self.deny_get = {}       # path -> status (отказ/ошибка сервера на GET)
        self.after_get = {}      # path -> callable(fake), однократно после GET (имитация чужой правки)
        self.fail_create = set() # имена определений, на POST которых Viya отвечает 500
        self.raise_on_get = {}   # path -> исключение (сетевой сбой на GET, например requests.ConnectionError)
        self._seq = itertools.count(1)
        self._ver = itertools.count(1)

    # --- наполнение ---
    def add_folder(self, fid, name, parent=None):
        self.folders[fid] = {"id": fid, "name": name, "parent": parent}

    def add_def(self, did, job, folder=None):
        self.defs[did] = dict(copy.deepcopy(job), id=did, folder=folder)

    def add_server(self, name, libs=()):
        self.servers.append({"name": name})
        self.caslibs[name] = {lib["name"].upper(): lib for lib in libs}

    def add_req(self, req):
        req = copy.deepcopy(req)
        req.setdefault("modifiedTimeStamp", f"2026-11-21T00:00:{next(self._ver):02d}.000Z")
        self.reqs.append(req)
        return req

    def add_sched(self, sid, name, req_id, triggers=None):
        self.scheds.append({"id": sid, "name": name, "triggers": triggers or [],
                            "request": {"uri": f"/jobExecution/jobRequests/{req_id}/jobs"}})

    def standard(self, root="Env", module="LOAD"):
        """Папка root/module, CAS-сервер с DBMS-caslib ORA_CORE и файловым Public (как на стенде)."""
        self.add_folder("root", root)
        self.add_folder("mod", module, "root")
        self.add_server("cas-test", [fixture("caslibs", "caslib_ora_core.json"),
                                     fixture("caslibs", "caslib_public.json")])
        return self

    # --- requests-mock ---
    def install(self, requests_mock):
        requests_mock.register_uri(rm.ANY, rm.ANY, json=self.handle)

    @staticmethod
    def _field(item, field):
        if field.startswith("properties."):
            name = field.split(".", 1)[1]
            for p in item.get("properties") or []:
                if p["name"] == name:
                    return p["value"]
            return None
        return item.get(field)

    def _filter(self, items, flt):
        if not flt:
            return items
        terms = parse_filter(flt)
        return [i for i in items if all(self._field(i, f) == v for f, v in terms)]

    @staticmethod
    def _items(items):
        return {"items": copy.deepcopy(items), "links": []}

    def handle(self, request, context):
        url = urlparse(request.url)
        path = unquote(url.path)
        qs = parse_qs(url.query)
        flt = (qs.get("filter") or [None])[0]
        if path == TOKEN_PATH and request.method == "POST":
            return {"access_token": "tok"}
        if request.method == "GET" and path in self.raise_on_get:
            raise self.raise_on_get[path]
        if request.method == "GET" and path in self.deny_get:
            context.status_code = self.deny_get[path]
            return {"message": "denied"}
        if request.method == "GET":
            self._qs = qs   # query текущего GET (@item?path=...), сигнатура _get переопределяется в тестах
            out = self._get(path, flt, context)
            hook = self.after_get.pop(path, None)
            if hook:
                hook(self)
            return out
        return self._mutate(request.method, path, request, context)

    def _members(self, fid):
        out = [{"name": f["name"], "uri": f"/folders/folders/{f['id']}", "contentType": "folder", "type": "child"}
               for f in self.folders.values() if f["parent"] == fid]
        out += [{"name": d["name"], "uri": f"/jobDefinitions/definitions/{d['id']}", "contentType": "jobDefinition",
                 "type": "child"}
                for d in self.defs.values() if d["folder"] == fid]
        return out

    def folder_by_path(self, path):
        """GET /folders/folders/@item?path=...: папка по абсолютному пути или None (404, как на стенде)."""
        parent = None
        found = None
        for seg in [s for s in path.split("/") if s]:
            found = next((f for f in self.folders.values() if f["parent"] == parent and f["name"] == seg), None)
            if found is None:
                return None
            parent = found["id"]
        return found

    def _req(self, rid):
        return next((r for r in self.reqs if r["id"] == rid), None)

    def _get(self, path, flt, context):
        if path == "/folders/folders/@item":
            f = self.folder_by_path((self._qs.get("path") or [""])[0])
            if f is None:
                context.status_code = 404
                return {"errorCode": 11512, "message": "No folders match the search criteria."}
            return {"id": f["id"], "name": f["name"]}
        if path == "/folders/folders":
            # как на стенде: фильтр по имени ищет по ВСЕМ папкам, не только верхнего уровня
            every = [{"id": f["id"], "name": f["name"]} for f in self.folders.values()]
            return self._items(self._filter(every, flt))
        m = re.match(r"^/folders/folders/([^/]+)(/members)?$", path)
        if m:
            fid, members = m.groups()
            if fid not in self.folders:
                context.status_code = 404
                return {}
            if members:
                return self._items(self._filter(self._members(fid), flt))
            return {"id": fid, "name": self.folders[fid]["name"]}
        m = re.match(r"^/jobDefinitions/definitions/([^/]+)$", path)
        if m:
            d = self.defs.get(m.group(1))
            if d is None:
                context.status_code = 404
                return {}
            context.headers["ETag"] = f'"def-{d["id"]}-{d.get("version", 1)}"'
            return {k: v for k, v in copy.deepcopy(d).items() if k != "folder"}
        if path == "/jobExecution/jobRequests":
            return self._items(self._filter(self.reqs, flt))
        m = re.match(r"^/jobExecution/jobRequests/([^/]+)$", path)
        if m:
            r = self._req(m.group(1))
            if r is None:
                context.status_code = 404
                return {}
            context.headers["ETag"] = f'"req-{r["id"]}-{timestamp(r)}"'
            return copy.deepcopy(r)
        if path == "/scheduler/jobs":
            return self._items(self.scheds)
        m = re.match(r"^/scheduler/jobs/([^/]+)$", path)
        if m:
            s = next((s for s in self.scheds if s["id"] == m.group(1)), None)
            if s is None:
                context.status_code = 404
                return {}
            return copy.deepcopy(s)
        if path == "/casManagement/servers":
            return self._items(self.servers)
        m = re.match(r"^/casManagement/servers/([^/]+)$", path)
        if m:
            s = next((s for s in self.servers if s["name"] == m.group(1)), None)
            if s is None:
                context.status_code = 404
                return {}
            return dict(s)
        m = re.match(r"^/casManagement/servers/([^/]+)/caslibs/([^/]+)$", path)
        if m:
            lib = self.caslibs.get(m.group(1), {}).get(m.group(2).upper())
            if lib is None:
                context.status_code = 404
                return {}
            return copy.deepcopy(lib)
        context.status_code = 404
        return {}

    def _mutate(self, method, path, request, context):
        if method == "DELETE":
            if path in self.deny_delete:
                context.status_code = self.deny_delete[path]
                return {"message": "Forbidden"}
            m = re.match(r"^/jobExecution/jobRequests/([^/]+)$", path)
            if m:
                self.reqs = [r for r in self.reqs if r["id"] != m.group(1)]
            m = re.match(r"^/scheduler/jobs/([^/]+)$", path)
            if m:
                self.scheds = [s for s in self.scheds if s["id"] != m.group(1)]
            m = re.match(r"^/jobDefinitions/definitions/([^/]+)$", path)
            if m:
                self.defs.pop(m.group(1), None)
            context.status_code = 204
            return {}
        body = request.json() if request.body else {}
        new_id = f"new{next(self._seq)}"
        qs = parse_qs(urlparse(request.url).query)
        if method == "POST" and path == "/folders/folders":
            parent = (qs.get("parentFolderUri") or [""])[0]
            self.add_folder(new_id, body["name"], parent.rsplit("/", 1)[-1] or None)
            return {"id": new_id, "name": body["name"]}
        if method == "POST" and path == "/jobDefinitions/definitions" and body.get("name") in self.fail_create:
            context.status_code = 500
            return {"message": "boom"}
        if method == "POST" and path == "/jobDefinitions/definitions":
            self.add_def(new_id, dict(body, version=1), qs["parentFolderUri"][0].rsplit("/", 1)[-1])
            return dict(body, id=new_id)
        if method == "PUT":
            m = re.match(r"^/jobDefinitions/definitions/([^/]+)$", path)
            if m:
                d = self.defs[m.group(1)]
                folder = d["folder"]
                self.defs[m.group(1)] = dict(body, id=m.group(1), folder=folder, version=d.get("version", 1) + 1)
                return body
            m = re.match(r"^/jobExecution/jobRequests/([^/]+)$", path)
            if m:
                self.reqs = [dict(body, modifiedTimeStamp=f"mod-{next(self._ver)}") if r["id"] == m.group(1) else r
                             for r in self.reqs]
                return body
        if method == "POST" and path == "/jobExecution/jobRequests":
            self.add_req(dict(body, id=new_id))
            return dict(body, id=new_id)
        if method == "POST" and path == "/scheduler/jobs":
            self.scheds.append(dict(body, id=new_id))
            return dict(body, id=new_id)
        raise AssertionError(f"неожиданный запрос {method} {path}")


def timestamp(req):
    ts = req.get("modifiedTimeStamp")
    return ts.get("value") if isinstance(ts, dict) else ts


def mutations(requests_mock):
    return [(r.method, urlparse(r.url).path) for r in requests_mock.request_history
            if r.method in MUTATING and urlparse(r.url).path != TOKEN_PATH]


def gets(requests_mock):
    return [urlparse(r.url).path for r in requests_mock.request_history if r.method == "GET"]


LOAD_CONFIG = """\
version: 3
root_folder_path: /Env
modules:
  - folder_name: LOAD
    jobs:
      - name: load_a
        load:
          source: {caslib: ORA_CORE, table: T_A}
          target: {caslib: Public}
        schedule: {type: daily, every: 1, at: "03:30", timezone: UTC}
      - name: load_b
        load:
          source: {caslib: ORA_CORE, table: AML_CORE_INTEGRATION}
          target: {caslib: public, table: aml_core_integration}
        schedule: {type: hourly, every: 1, timezone: UTC}
"""


def _silent(*_a, **_k):
    return None


def run_deploy(requests_mock, tmp_path, fake, config_text=LOAD_CONFIG, env_extra="", dry_run=False, log=_silent,
               **kwargs):
    """deploy.run на фейке; конфиг — настоящим загрузчиком (схема пакета). Возвращает Report."""
    from amldeploy.project_config import package_schema_path
    from amldeploy.settings import resolve_settings
    from amldeploy.viya import deploy as viya_deploy

    fake.install(requests_mock)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(config_text, encoding="utf-8")
    env = tmp_path / "viya-deploy.env"
    env.write_text(ENV_TEXT + env_extra, encoding="utf-8")
    settings = resolve_settings(custom_config_root=str(tmp_path), env_file=str(env))
    return viya_deploy.run(settings, dry_run=dry_run, config_path=str(cfg), schema_path=package_schema_path(),
                           report_prefix=str(tmp_path / "rep"), log=log, build_dir=str(tmp_path), **kwargs)
