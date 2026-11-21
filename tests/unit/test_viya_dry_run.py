"""
Гарантии dry-run для deploy.run (REVIEW.md, B4): в dry-run в Viya не уходит НИ ОДНОГО изменяющего
запроса (POST/PUT/PATCH/DELETE), кроме получения OAuth-токена. Если папки модуля нет, все job'ы в ней
считаются «будут созданы» без чтения её содержимого, и отчёт это показывает.

Viya эмулируется in-memory фейком поверх requests-mock (перехватываются все методы и все URL),
история запросов проверяется по requests_mock.request_history.
"""
import itertools
import os
import re
from urllib.parse import parse_qs, unquote, urlparse

import pytest
import requests_mock as rm

from amldeploy.settings import resolve_settings
from amldeploy.viya import deploy as viya_deploy
from amldeploy.project_config import package_schema_path
from fake_viya_load import parse_filter

HOST = "https://aml3.example.local"
TOKEN_PATH = "/SASLogon/oauth/token"
SCHEMA_PATH = package_schema_path()
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

ENV_TEXT = (
    "AML_DEPLOY_VIYA_TENANT=aml3\n"
    "AML_DEPLOY_VIYA_HOST=example.local\n"
    "AML_DEPLOY_VIYA_USER=u\n"
    "AML_DEPLOY_VIYA_PASSWORD=p\n"
)

CONFIG_TEXT = """\
version: 2
root_folder_path: /AML/Jobs
modules:
  - folder_name: mod1
    jobs:
      - name: job_a
        code: "proc options; run;"
        schedule:
          type: daily
          every: 1
          at: "03:00"
      - name: job_b
        code: "proc print data=sashelp.class; run;"
"""

JOB_A = {"name": "job_a", "type": "Compute", "description": "", "code": "proc options; run;", "parameters": []}
JOB_B = {"name": "job_b", "type": "Compute", "description": "",
         "code": "proc print data=sashelp.class; run;", "parameters": []}

DAILY_0300 = [{"recurrence": {"type": "daily", "skipCount": 1}, "hours": "3", "minutes": "00",
               "timezone": "Europe/Moscow"}]
DAILY_0500 = [{"recurrence": {"type": "daily", "skipCount": 1}, "hours": "5", "minutes": "00",
               "timezone": "Europe/Moscow"}]


def _managed(req_id, name, def_uri, job_key):
    return {"id": req_id, "name": name, "jobDefinitionUri": def_uri,
            "properties": [{"name": "managedBy", "value": "deploy_job"}, {"name": "jobKey", "value": job_key}]}


def _sched(sched_id, name, req_id, triggers):
    return {"id": sched_id, "name": name, "triggers": triggers,
            "request": {"uri": f"/jobExecution/jobRequests/{req_id}/jobs"}}


class FakeViya:
    """Минимальная in-memory Viya: папки, job definitions, jobRequests, scheduler jobs."""

    def __init__(self):
        self.folders = {}   # id -> {id, name, parent}
        self.defs = {}      # id -> {id, name, ..., folder}
        self.reqs = []
        self.scheds = []
        self._seq = itertools.count(1)

    # --- наполнение ---
    def add_folder(self, fid, name, parent=None):
        self.folders[fid] = {"id": fid, "name": name, "parent": parent}

    def add_def(self, did, job, folder):
        self.defs[did] = dict(job, id=did, folder=folder)

    # --- представления ---
    def _members(self, fid):
        out = [{"name": f["name"], "uri": f"/folders/folders/{f['id']}", "contentType": "folder", "type": "child"}
               for f in self.folders.values() if f["parent"] == fid]
        out += [{"name": d["name"], "uri": f"/jobDefinitions/definitions/{d['id']}", "contentType": "jobDefinition",
                 "type": "child"}
                for d in self.defs.values() if d["folder"] == fid]
        return out

    @staticmethod
    def _filter(items, flt, getter):
        if not flt:
            return items
        terms = parse_filter(flt)
        return [i for i in items if all(getter(i, f) == v for f, v in terms)]

    @staticmethod
    def _field(item, field):
        if field.startswith("properties."):
            name = field.split(".", 1)[1]
            for p in item.get("properties") or []:
                if p["name"] == name:
                    return p["value"]
            return None
        return item.get(field)

    # --- обработчик requests-mock ---
    def handle(self, request, context):
        url = urlparse(request.url)
        path = unquote(url.path)
        qs = parse_qs(url.query)
        flt = (qs.get("filter") or [None])[0]
        method = request.method

        if path == TOKEN_PATH and method == "POST":
            return {"access_token": "tok"}

        if method == "GET":
            if path == "/folders/folders/@item":
                return self._item_by_path((qs.get("path") or [""])[0], context)
            return self._get(path, flt, context)
        return self._mutate(method, path, request, context)

    def _item_by_path(self, path, context):
        parent, found = None, None
        for seg in [s for s in path.split("/") if s]:
            found = next((f for f in self.folders.values() if f["parent"] == parent and f["name"] == seg), None)
            if found is None:
                context.status_code = 404
                return {"errorCode": 11512, "message": "No folders match the search criteria."}
            parent = found["id"]
        return {"id": found["id"], "name": found["name"]}

    def _items(self, items):
        return {"items": items, "links": []}

    def _get(self, path, flt, context):
        if path == "/folders/folders":
            # как на стенде: фильтр по имени ищет по ВСЕМ папкам, не только верхнего уровня
            every = [{"id": f["id"], "name": f["name"]} for f in self.folders.values()]
            return self._items(self._filter(every, flt, self._field))
        m = re.match(r"^/folders/folders/([^/]+)(/members)?$", path)
        if m:
            fid, members = m.groups()
            if fid not in self.folders:
                context.status_code = 404
                return {}
            if members:
                return self._items(self._filter(self._members(fid), flt, self._field))
            f = self.folders[fid]
            return {"id": f["id"], "name": f["name"]}
        m = re.match(r"^/jobDefinitions/definitions/([^/]+)$", path)
        if m:
            d = self.defs.get(m.group(1))
            if d is None:
                context.status_code = 404
                return {}
            context.headers["ETag"] = f'"etag-{d["id"]}"'
            return {k: v for k, v in d.items() if k != "folder"}
        if path == "/jobExecution/jobRequests":
            return self._items(self._filter(list(self.reqs), flt, self._field))
        m = re.match(r"^/jobExecution/jobRequests/([^/]+)$", path)
        if m:  # полный jobRequest с ETag (срок хранения expiresAfter читается перед PUT, и в dry-run)
            for r in self.reqs:
                if r["id"] == m.group(1):
                    context.headers["ETag"] = f'"etag-{r["id"]}"'
                    return dict(r)
            context.status_code = 404
            return {}
        if path == "/scheduler/jobs":
            return self._items(list(self.scheds))
        context.status_code = 404
        return {}

    def _mutate(self, method, path, request, context):
        """Нужен только для контрольного не-dry-run прогона (доказать, что фейк видит изменения)."""
        new_id = f"new{next(self._seq)}"
        if method == "DELETE":
            context.status_code = 204
            return {}
        body = request.json() if request.body else {}
        if method == "POST" and path == "/folders/folders":
            parent = (parse_qs(urlparse(request.url).query).get("parentFolderUri") or [""])[0]
            self.add_folder(new_id, body["name"], parent.rsplit("/", 1)[-1] or None)
        elif method == "POST" and path == "/jobDefinitions/definitions":
            parent = parse_qs(urlparse(request.url).query)["parentFolderUri"][0]
            self.add_def(new_id, body, parent.rsplit("/", 1)[-1])
        return dict(body, id=new_id)


# ---------- состояния окружения ----------

def _orphans(fake):
    """Наш осиротевший jobRequest (jobKey не из конфига) с расписанием — кандидат для allow_delete_orphans."""
    fake.reqs.append(_managed("orph1", "gone", "/jobDefinitions/definitions/deleted", "oldmod/gone"))
    fake.scheds.append(_sched("s-orph1", "gone", "orph1", DAILY_0300))


def state_root_missing():
    fake = FakeViya()
    _orphans(fake)
    return fake


def state_module_missing():
    fake = FakeViya()
    fake.add_folder("aml", "AML")
    fake.add_folder("jobs", "Jobs", "aml")
    fake.add_folder("othermod", "othermod", "jobs")
    _orphans(fake)
    return fake


def state_exists():
    """Папка модуля есть: job_a изменился (код) и стоит на другом расписании, job_b без изменений, но
    расписание у него в конфиге убрано; в папке лишняя пустая подпапка (не удаляется, только в отчёте); плюс
    orphan."""
    fake = state_module_missing()
    fake.add_folder("mod1", "mod1", "jobs")
    fake.add_folder("junk", "junk", "mod1")
    fake.add_def("da", dict(JOB_A, code="old code"), "mod1")
    fake.add_def("db", JOB_B, "mod1")
    fake.reqs.append(_managed("ra", "job_a", "/jobDefinitions/definitions/da", "mod1/job_a"))
    fake.reqs.append(_managed("rb", "job_b", "/jobDefinitions/definitions/db", "mod1/job_b"))
    fake.scheds.append(_sched("sa", "job_a", "ra", DAILY_0500))
    fake.scheds.append(_sched("sb", "job_b", "rb", DAILY_0300))
    return fake


def state_exists_no_requests():
    """Определения уже совпадают с конфигом, но jobRequest/расписания ещё нет."""
    fake = state_module_missing()
    fake.add_folder("mod1", "mod1", "jobs")
    fake.add_def("da", JOB_A, "mod1")
    fake.add_def("db", JOB_B, "mod1")
    return fake


STATES = {
    "root_missing": state_root_missing,
    "module_missing": state_module_missing,
    "exists": state_exists,
    "exists_no_requests": state_exists_no_requests,
}
FLAGS = [(False, False), (True, False), (False, True), (True, True)]


# ---------- инфраструктура ----------

def _silent(*_a, **_k):
    return None


_DEFAULT = object()


def _run(requests_mock, tmp_path, fake, dry_run, allow_delete=False, allow_delete_orphans=False,
         report_prefix=_DEFAULT):
    requests_mock.register_uri(rm.ANY, rm.ANY, json=fake.handle)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(CONFIG_TEXT, encoding="utf-8")
    env = tmp_path / "aml-deploy.env"
    env.write_text(ENV_TEXT, encoding="utf-8")
    settings = resolve_settings(custom_config_root=str(tmp_path), env_file=str(env))
    return viya_deploy.run(
        settings, dry_run=dry_run, allow_delete=allow_delete, allow_delete_orphans=allow_delete_orphans,
        config_path=str(cfg), schema_path=SCHEMA_PATH,
        report_prefix=str(tmp_path / "rep") if report_prefix is _DEFAULT else report_prefix, log=_silent,
    )


def _mutations(requests_mock):
    return [
        (r.method, urlparse(r.url).path)
        for r in requests_mock.request_history
        if r.method in MUTATING and not (r.method == "POST" and urlparse(r.url).path == TOKEN_PATH)
    ]


def _member_listings(requests_mock):
    return {urlparse(r.url).path for r in requests_mock.request_history if urlparse(r.url).path.endswith("/members")}


def _jobs(report):
    (module,) = report.modules
    return {j["job_name"]: j for j in module["jobs"]}


# ---------- тесты ----------

@pytest.mark.parametrize("allow_delete,allow_delete_orphans", FLAGS)
@pytest.mark.parametrize("state", sorted(STATES))
def test_dry_run_sends_no_mutating_requests(requests_mock, tmp_path, state, allow_delete, allow_delete_orphans):
    fake = STATES[state]()
    report = _run(requests_mock, tmp_path, fake, dry_run=True,
                  allow_delete=allow_delete, allow_delete_orphans=allow_delete_orphans)
    assert _mutations(requests_mock) == []
    # токен всё-таки получен — иначе проверка выше ничего не доказывает
    assert any(urlparse(r.url).path == TOKEN_PATH for r in requests_mock.request_history)
    assert report.summary["failed"] == 0, report.modules


@pytest.mark.parametrize("state", ["root_missing", "module_missing"])
def test_dry_run_missing_folder_plans_create_without_reading_it(requests_mock, tmp_path, state):
    fake = STATES[state]()
    report = _run(requests_mock, tmp_path, fake, dry_run=True, allow_delete=True, allow_delete_orphans=True)

    assert _mutations(requests_mock) == []
    # содержимое несуществующей папки не читается: листинги members — только у реально существующих папок
    for path in _member_listings(requests_mock):
        fid = path.split("/")[3]
        assert fid in fake.folders, path

    jobs = _jobs(report)
    assert jobs["job_a"]["definition_action"] == "created"
    assert jobs["job_a"]["schedule_action"] == "would_create"
    assert jobs["job_b"]["definition_action"] == "created"
    assert jobs["job_b"]["schedule_action"] is None
    assert report.summary["created"] == 2
    assert report.summary["schedule_would_create"] == 1

    data = report.to_dict()
    assert data["dry_run"] is True
    assert data["folders"]["mod1"] == {"path": "/AML/Jobs/mod1", "action": "would_create"}
    text = report.to_text()
    assert "dry-run" in text.lower()
    assert "would_create" in text
    # orphan под allow_delete_orphans в dry-run не удалён, но запланирован и виден в отчёте
    assert data["deleted"] == []
    assert [d["name"] for d in data["would_delete"]] == ["gone"]


def test_dry_run_existing_folder_reports_planned_changes(requests_mock, tmp_path):
    fake = state_exists()
    report = _run(requests_mock, tmp_path, fake, dry_run=True, allow_delete=True, allow_delete_orphans=True)

    assert _mutations(requests_mock) == []
    jobs = _jobs(report)
    assert jobs["job_a"]["definition_action"] == "updated"
    # реальный прогон снимет jobRequest+расписание перед обновлением и создаст их заново
    assert jobs["job_a"]["schedule_action"] == "would_create"
    assert jobs["job_b"]["definition_action"] == "skipped"
    assert jobs["job_b"]["schedule_action"] == "would_remove"

    data = report.to_dict()
    assert data["folders"]["mod1"]["action"] == "exists"
    assert data["deleted"] == []
    # лишняя пустая подпапка junk не удаляется (решение владельца 2026-11-21) — только в отчёте
    assert sorted((d["kind"], d["name"]) for d in data["would_delete"]) == [("jobRequest (orphan)", "gone")]
    assert data["content_folders_not_in_build"] == ["mod1/junk"]
    assert data["delete_guard"] == {"limit": 20, "count": 1, "by_kind": {"jobRequest (orphan)": 1}, "blocked": False}


def test_dry_run_existing_definition_without_request_reports_would_create(requests_mock, tmp_path):
    report = _run(requests_mock, tmp_path, state_exists_no_requests(), dry_run=True)
    assert _mutations(requests_mock) == []
    jobs = _jobs(report)
    assert jobs["job_a"]["definition_action"] == "skipped"
    assert jobs["job_a"]["schedule_action"] == "would_create"


def test_real_run_is_detected_by_harness(requests_mock, tmp_path):
    """Контроль: без dry-run тот же фейк фиксирует изменяющие запросы (проверка не вырождена)."""
    report = _run(requests_mock, tmp_path, state_module_missing(), dry_run=False)
    muts = _mutations(requests_mock)
    assert ("POST", "/folders/folders") in muts
    assert ("POST", "/jobDefinitions/definitions") in muts
    assert report.to_dict()["folders"]["mod1"]["action"] == "created"
    assert report.to_dict()["dry_run"] is False


def state_module_empty():
    """Папка модуля есть, но пуста: оба definition будут созданы в существующей папке."""
    fake = state_module_missing()
    fake.add_folder("mod1", "mod1", "jobs")
    return fake


def test_dry_run_updated_definition_with_schedule_reports_would_create(requests_mock, tmp_path):
    # расписание у job_a совпадает с конфигом, меняется только код: реальный прогон всё равно
    # пересоздаёт jobRequest и расписание (_teardown_before_update), dry-run не должен писать skipped
    fake = state_exists()
    fake.scheds = [_sched("sa", "job_a", "ra", DAILY_0300) if s["id"] == "sa" else s for s in fake.scheds]
    report = _run(requests_mock, tmp_path, fake, dry_run=True)
    assert _mutations(requests_mock) == []
    jobs = _jobs(report)
    assert jobs["job_a"]["definition_action"] == "updated"
    assert jobs["job_a"]["schedule_action"] == "would_create"
    assert report.summary["schedule_would_create"] == 1


def test_dry_run_created_definition_in_existing_folder_reports_schedule(requests_mock, tmp_path):
    report = _run(requests_mock, tmp_path, state_module_empty(), dry_run=True)
    assert _mutations(requests_mock) == []
    jobs = _jobs(report)
    assert jobs["job_a"]["definition_action"] == "created"
    assert jobs["job_a"]["schedule_action"] == "would_create"
    assert jobs["job_b"]["definition_action"] == "created"
    assert jobs["job_b"]["schedule_action"] is None
    assert report.summary["schedule_would_create"] == 1


def test_dry_run_report_does_not_overwrite_real_report(requests_mock, tmp_path):
    # report_prefix по умолчанию (settings: custom_config/logs/deploy_report)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "deploy_report.json").write_text('{"real": true}', encoding="utf-8")
    (logs / "deploy_report.txt").write_text("REAL REPORT", encoding="utf-8")

    _run(requests_mock, tmp_path, state_exists(), dry_run=True, report_prefix=None)

    assert (logs / "deploy_report.json").read_text(encoding="utf-8") == '{"real": true}'
    assert (logs / "deploy_report.txt").read_text(encoding="utf-8") == "REAL REPORT"
    assert '"dry_run": true' in (logs / "deploy_report.dry-run.json").read_text(encoding="utf-8")
    assert (logs / "deploy_report.dry-run.txt").read_text(encoding="utf-8").strip()


def test_real_run_report_uses_default_prefix(requests_mock, tmp_path):
    _run(requests_mock, tmp_path, state_module_missing(), dry_run=False, report_prefix=None)
    logs = tmp_path / "logs"
    assert (logs / "deploy_report.json").is_file() and (logs / "deploy_report.txt").is_file()
    assert not (logs / "deploy_report.dry-run.json").exists()
