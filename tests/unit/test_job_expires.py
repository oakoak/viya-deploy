"""
Фаза 1.5 (часть A): срок хранения запусков (jobRequest.expiresAfter).

- deploy.yaml: job_expires_after (ISO 8601, дефолт P7D), в джобе — expires_after (переопределение);
  пустое/невалидное значение — ошибка валидации до запросов в Viya; сборка v2 без deploy.yaml —
  legacy-дефолт;
- jobRequest при создании получает expiresAfter в payload, у существующего с другим значением —
  PUT с ETag на месте (без пересоздания и без изменения расписания);
- идемпотентность: первый деплой на стенде без срока обновляет jobRequest, повторный — 0 изменений;
  dry-run — ни одного изменяющего запроса, но в отчёте видно «будет обновлён срок»;
- legacy-схема jobs/config.schema.yaml не знает новых ключей: для version 3 берётся схема из пакета,
  для version 2 — понятная ошибка.
"""
import copy
import os
import re
from urllib.parse import parse_qs, unquote, urlparse

import pytest
import requests_mock as rm

from amldeploy import legacy, project_config
from amldeploy.settings import resolve_settings
from amldeploy.viya import deploy as viya_deploy
from amldeploy.viya import job_requests
from amldeploy.viya.config import loader
from amldeploy.viya.reporting import Report

from test_viya_dry_run import ENV_TEXT, JOB_A, JOB_B, TOKEN_PATH, FakeViya, _managed, _sched

HOST = "https://viya.example.local"
PKG_SCHEMA_TEXT = open(project_config.package_schema_path(), encoding="utf-8").read()

# legacy-схема AML v2: у джоба required [name, code], additionalProperties false, без expires_after
# и load (фаза 4: в пакетной схеме required [name] + oneOf code | load)
def _legacy_schema_text():
    import yaml
    schema = yaml.safe_load(PKG_SCHEMA_TEXT)
    job = schema["properties"]["modules"]["items"]["properties"]["jobs"]["items"]
    for key in ("expires_after", "load"):
        job["properties"].pop(key, None)
    job.pop("oneOf", None)
    job.pop("description", None)
    job["required"] = ["name", "code"]
    assert job["additionalProperties"] is False
    return yaml.safe_dump(schema, allow_unicode=True)


LEGACY_SCHEMA_TEXT = _legacy_schema_text()

DAILY_0300_MSK = [{"recurrence": {"type": "daily", "skipCount": 1}, "hours": "03", "minutes": "00",
                   "timezone": "Europe/Moscow"}]

CONFIG = """\
version: {version}
root_folder_path: /AML/Jobs
modules:
  - folder_name: mod1
    jobs:
      - name: job_a
        code: "proc options; run;"
{extra_a}        schedule:
          type: daily
          every: 1
          at: "03:00"
      - name: job_b
        code: "proc print data=sashelp.class; run;"
"""


def _config(version=2, expires_a=None):
    extra = f"        expires_after: {expires_a}\n" if expires_a is not None else ""
    return CONFIG.format(version=version, extra_a=extra)


def _silent(*_a, **_k):
    return None


# =========================================================================== длительность

@pytest.mark.parametrize("value,seconds", [
    ("P7D", 7 * 86400), ("PT72H", 72 * 3600), ("PT2M", 120), ("PT30S", 30),
    ("P1DT2H30M15S", 86400 + 2 * 3600 + 30 * 60 + 15), ("PT168H", 7 * 86400),
])
def test_parse_duration_valid(value, seconds):
    assert project_config.parse_duration(value) == seconds


@pytest.mark.parametrize("value", [
    None, "", " ", "P", "PT", "7D", "P7", "p7d", "P0D", "PT0S", "P1M", "P1Y", "P1W", "P7D\n",
    "PT1.5S", "P-1D", 7, True,
])
def test_parse_duration_invalid(value):
    assert project_config.parse_duration(value) is None


# =========================================================================== deploy.yaml

def test_no_deploy_yaml_uses_legacy_default():
    cfg = project_config.ProjectConfig()
    assert cfg.job_expires_after == legacy.JOB_EXPIRES_AFTER == "P7D"


def test_deploy_yaml_without_key_uses_default():
    cfg = project_config.load_text("project: p\n")
    assert cfg.job_expires_after == project_config.DEFAULT_JOB_EXPIRES_AFTER == "P7D"


def test_deploy_yaml_explicit_value():
    assert project_config.load_text("job_expires_after: PT72H\n").job_expires_after == "PT72H"


@pytest.mark.parametrize("value", ["", "null", "'7 days'", "P0D", "P1M", "7"])
def test_deploy_yaml_invalid_value_is_error(value):
    with pytest.raises(project_config.ProjectConfigError, match="job_expires_after") as e:
        project_config.load_text(f"job_expires_after: {value}\n")
    assert "неизвестные ключи" not in str(e.value)


def test_example_aml_deploy_yaml_sets_expires():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    with open(os.path.join(root, "examples", "aml", "deploy.yaml"), encoding="utf-8") as f:
        assert project_config.load_text(f.read()).job_expires_after == "P7D"


# =========================================================================== jobs-конфиг и схема

def test_loader_accepts_job_expires_after_with_package_schema():
    config = loader.load_and_validate_text(_config(3, "PT72H"), PKG_SCHEMA_TEXT, default_timezone="UTC")
    job_a = config["modules"][0]["jobs"][0]
    assert job_a["expires_after"] == "PT72H"


@pytest.mark.parametrize("value", ["''", "abc", "P0D", "P1M", "null"])
def test_loader_rejects_invalid_job_expires_after(value):
    with pytest.raises(RuntimeError, match="expires_after") as e:
        loader.load_and_validate_text(_config(3, value), PKG_SCHEMA_TEXT, default_timezone="UTC")
    assert "was unexpected" not in str(e.value)


def test_package_schema_has_expires_after_pattern():
    import yaml
    schema = yaml.safe_load(PKG_SCHEMA_TEXT)
    job = schema["properties"]["modules"]["items"]["properties"]["jobs"]["items"]
    assert "pattern" in job["properties"]["expires_after"]


def test_legacy_schema_with_new_key_gives_clear_error():
    with pytest.raises(RuntimeError) as e:
        loader.load_and_validate_text(_config(2, "PT72H"), LEGACY_SCHEMA_TEXT)
    msg = str(e.value)
    assert "expires_after" in msg
    assert "version: 3" in msg
    assert "config.schema.yaml" in msg


def test_legacy_schema_without_new_keys_still_validates():
    loader.load_and_validate_text(_config(2), LEGACY_SCHEMA_TEXT)


def _build_dir(tmp_path, config_text, legacy_schema=True, deploy_yaml=None):
    b = tmp_path / "build"
    (b / "jobs").mkdir(parents=True)
    (b / "jobs" / "config.yaml").write_text(config_text, encoding="utf-8")
    if legacy_schema:
        (b / "jobs" / "config.schema.yaml").write_text(LEGACY_SCHEMA_TEXT, encoding="utf-8")
    if deploy_yaml is not None:
        (b / "deploy.yaml").write_text(deploy_yaml, encoding="utf-8")
    return str(b)


def test_schema_path_v3_config_uses_package_schema_even_with_legacy_file(tmp_path):
    b = _build_dir(tmp_path, _config(3, "PT72H"))
    project = project_config.load_from_dir(b)
    assert project.schema_path(b) == project_config.package_schema_path()
    loader.load_and_validate(project.config_path(b), project.schema_path(b), default_timezone="UTC")


def test_schema_path_v2_config_keeps_legacy_schema(tmp_path):
    b = _build_dir(tmp_path, _config(2))
    project = project_config.load_from_dir(b)
    assert project.schema_path(b) == os.path.join(b, "jobs", "config.schema.yaml")


def test_schema_path_explicit_jobs_schema_wins_for_v3(tmp_path):
    b = _build_dir(tmp_path, _config(3), deploy_yaml="jobs_schema: jobs/config.schema.yaml\n")
    project = project_config.load_from_dir(b)
    assert project.schema_path(b) == os.path.join(b, "jobs", "config.schema.yaml")


# =========================================================================== job_requests

class _Client:
    """Запоминает вызовы; GET jobRequest отдаёт заданный объект с ETag."""

    def __init__(self, full=None):
        self.full = full
        self.calls = []

    def post_json(self, uri, payload, params=None, extra_headers=None):
        self.calls.append(("POST", uri, payload))
        return dict(payload, id="new")

    etag = '"e1"'

    def get_json_with_etag(self, uri):
        self.calls.append(("GET", uri, None))
        if self.full is None:      # 404: ViyaClient.get_json_with_etag -> (None, None)
            return None, None
        return copy.deepcopy(self.full), self.etag

    def put_json(self, uri, payload, etag):
        self.calls.append(("PUT", uri, payload, etag))
        return payload


def test_create_payload_has_expires_after():
    c = _Client()
    job_requests.create(c, "n", "/jobDefinitions/definitions/d", "m/n", managed_by="x", expires_after="P7D")
    (_m, _u, payload), = c.calls
    assert payload["expiresAfter"] == "P7D"


def _req(expires=None, with_key=True):
    r = _managed("r1", "job_a", "/jobDefinitions/definitions/da", "mod1/job_a")
    if with_key:
        r["expiresAfter"] = expires
    return r


@pytest.mark.parametrize("current", ["P7D", "PT168H"])
def test_ensure_expires_same_value_no_requests(current):
    c = _Client(_req(current))
    assert job_requests.ensure_expires(c, _req(current), "P7D", log=_silent) is None
    assert c.calls == []


def test_ensure_expires_missing_in_list_item_reads_full_object():
    c = _Client(_req("P7D"))
    assert job_requests.ensure_expires(c, _req(with_key=False), "P7D", log=_silent) is None
    assert [x[0] for x in c.calls] == ["GET"]


@pytest.mark.parametrize("current", [None, "PT72H", "garbage"])
def test_ensure_expires_differs_puts_with_etag(current):
    c = _Client(_req(current))
    action = job_requests.ensure_expires(c, _req(current), "P7D", log=_silent)
    assert action == "expires_updated"
    put = [x for x in c.calls if x[0] == "PUT"]
    assert len(put) == 1
    _m, uri, payload, etag = put[0]
    assert uri == "/jobExecution/jobRequests/r1"
    assert etag == '"e1"'
    assert payload["expiresAfter"] == "P7D"
    # на месте: тот же id, ссылка и метки, ничего не удаляется и не создаётся
    assert payload["id"] == "r1"
    assert payload["properties"] == _req()["properties"]
    assert {x[0] for x in c.calls} <= {"GET", "PUT"}


def test_ensure_expires_request_gone_between_list_and_get():
    c = _Client(None)
    with pytest.raises(RuntimeError, match="не найден"):
        job_requests.ensure_expires(c, _req(None), "P7D", log=_silent)
    assert [x[0] for x in c.calls] == ["GET"]


def test_ensure_expires_without_etag_does_not_put():
    c = _Client(_req(None))
    c.etag = None
    with pytest.raises(RuntimeError, match="ETag"):
        job_requests.ensure_expires(c, _req(None), "P7D", log=_silent)
    assert [x[0] for x in c.calls] == ["GET"]


def test_ensure_expires_dry_run_no_put():
    c = _Client(_req(None))
    assert job_requests.ensure_expires(c, _req(None), "P7D", dry_run=True, log=_silent) == "would_update_expires"
    assert [x[0] for x in c.calls if x[0] != "GET"] == []


# =========================================================================== отчёт

def test_report_counts_and_prints_request_action():
    r = Report()
    r.add_job_result("mod1", "job_a", "skipped", "skipped", request_action="expires_updated")
    r.add_job_result("mod1", "job_b", "skipped", None)
    assert r.summary["request_expires_updated"] == 1
    assert r.summary["request_would_update_expires"] == 0
    assert r.modules[0]["jobs"][0]["request_action"] == "expires_updated"
    assert r.modules[0]["jobs"][1]["request_action"] is None
    assert "jobRequest=expires_updated" in r.to_text()


def test_report_dry_run_action():
    r = Report(dry_run=True)
    r.add_job_result("mod1", "job_a", "skipped", "skipped", request_action="would_update_expires")
    assert r.summary["request_would_update_expires"] == 1
    assert "jobRequest=would_update_expires" in r.to_text()


# =========================================================================== deploy.run целиком

class StatefulViya(FakeViya):
    """FakeViya, который запоминает jobRequest'ы и расписания (для повторных прогонов) и умеет
    GET/PUT одного jobRequest с ETag."""

    def _req(self, rid):
        for r in self.reqs:
            if r["id"] == rid:
                return r
        return None

    def _get(self, path, flt, context):
        m = re.match(r"^/jobExecution/jobRequests/([^/]+)$", path)
        if m:
            r = self._req(m.group(1))
            if r is None:
                context.status_code = 404
                return {}
            context.headers["ETag"] = f'"etag-{r["id"]}-{r.get("version", 1)}"'
            return copy.deepcopy(r)
        return super()._get(path, flt, context)

    def _mutate(self, method, path, request, context):
        m = re.match(r"^/jobExecution/jobRequests/([^/]+)$", path)
        if m and method == "PUT":
            r = self._req(m.group(1))
            assert request.headers.get("If-Match") == f'"etag-{r["id"]}-{r.get("version", 1)}"'
            body = request.json()
            r.clear()
            r.update(body, version=body.get("version", 1) + 1)
            return copy.deepcopy(r)
        if m and method == "DELETE":
            self.reqs = [r for r in self.reqs if r["id"] != m.group(1)]
            context.status_code = 204
            return {}
        m = re.match(r"^/scheduler/jobs/([^/]+)$", path)
        if m and method == "DELETE":
            self.scheds = [s for s in self.scheds if s["id"] != m.group(1)]
            context.status_code = 204
            return {}
        result = super()._mutate(method, path, request, context)
        if method == "POST" and path == "/jobExecution/jobRequests":
            self.reqs.append(copy.deepcopy(result))
        if method == "POST" and path == "/scheduler/jobs":
            self.scheds.append(copy.deepcopy(result))
        return result


def _aml_state(expires=None):
    """Viya после деплоя инструментом v2 (срока у jobRequest нет)."""
    fake = StatefulViya()
    fake.add_folder("aml", "AML")
    fake.add_folder("jobs", "Jobs", "aml")
    fake.add_folder("mod1", "mod1", "jobs")
    fake.add_def("da", JOB_A, "mod1")
    fake.add_def("db", JOB_B, "mod1")
    req = _managed("ra", "job_a", "/jobDefinitions/definitions/da", "mod1/job_a")
    req["expiresAfter"] = expires
    fake.reqs.append(req)
    fake.scheds.append(_sched("sa", "job_a", "ra", DAILY_0300_MSK))
    return fake


def _mutations(requests_mock, start=0):
    return [
        (r.method, urlparse(r.url).path)
        for r in requests_mock.request_history[start:]
        if r.method in {"POST", "PUT", "PATCH", "DELETE"}
        and not (r.method == "POST" and urlparse(r.url).path == TOKEN_PATH)
    ]


def _run(requests_mock, tmp_path, fake, config_text, dry_run=False, deploy_yaml=None, schema_text=None,
         allow_delete_orphans=False, log=_silent):
    requests_mock.register_uri(rm.ANY, rm.ANY, json=fake.handle)
    b = tmp_path / "build"
    (b / "jobs").mkdir(parents=True, exist_ok=True)
    (b / "jobs" / "config.yaml").write_text(config_text, encoding="utf-8")
    if schema_text is not None:
        (b / "jobs" / "config.schema.yaml").write_text(schema_text, encoding="utf-8")
    if deploy_yaml is not None:
        (b / "deploy.yaml").write_text(deploy_yaml, encoding="utf-8")
    env = tmp_path / "aml-deploy.env"
    env.write_text(ENV_TEXT, encoding="utf-8")
    settings = resolve_settings(custom_config_root=str(tmp_path), env_file=str(env))
    return viya_deploy.run(settings, dry_run=dry_run, build_dir=str(b), allow_delete_orphans=allow_delete_orphans,
                           report_prefix=str(tmp_path / "rep"), log=log)


def _job(report, name):
    for module in report.modules:
        for j in module["jobs"]:
            if j["job_name"] == name:
                return j
    raise KeyError(name)


def test_first_deploy_updates_expires_in_place_then_idempotent(requests_mock, tmp_path):
    """Сборка v2 без deploy.yaml (AML как есть): 1-й деплой — один PUT срока, повторные — 0 изменений."""
    fake = _aml_state(expires=None)

    report = _run(requests_mock, tmp_path, fake, _config(2), schema_text=LEGACY_SCHEMA_TEXT)
    assert _mutations(requests_mock) == [("PUT", "/jobExecution/jobRequests/ra")]
    assert fake._req("ra")["expiresAfter"] == "P7D"
    assert [s["id"] for s in fake.scheds] == ["sa"]          # расписание не тронуто
    assert _job(report, "job_a")["request_action"] == "expires_updated"
    assert _job(report, "job_a")["schedule_action"] == "skipped"
    assert report.summary["request_expires_updated"] == 1
    assert report.summary["failed"] == 0

    for _ in range(4):
        start = len(requests_mock.request_history)
        report = _run(requests_mock, tmp_path, fake, _config(2), schema_text=LEGACY_SCHEMA_TEXT)
        assert _mutations(requests_mock, start) == []
        assert _job(report, "job_a")["request_action"] is None
        assert report.summary["request_expires_updated"] == 0


def test_dry_run_reports_would_update_without_mutations(requests_mock, tmp_path):
    fake = _aml_state(expires=None)
    report = _run(requests_mock, tmp_path, fake, _config(2), dry_run=True)
    assert _mutations(requests_mock) == []
    assert _job(report, "job_a")["request_action"] == "would_update_expires"
    assert report.summary["request_would_update_expires"] == 1
    assert "would_update_expires" in report.to_text()
    assert fake._req("ra")["expiresAfter"] is None


def test_project_and_job_override(requests_mock, tmp_path):
    """deploy.yaml задаёт свой срок, джоб переопределяет его через expires_after."""
    fake = _aml_state(expires="PT72H")
    report = _run(requests_mock, tmp_path, fake, _config(3, "PT2H"),
                  deploy_yaml="default_timezone: Europe/Moscow\njob_expires_after: PT72H\n")
    assert _mutations(requests_mock) == [("PUT", "/jobExecution/jobRequests/ra")]
    assert fake._req("ra")["expiresAfter"] == "PT2H"
    assert _job(report, "job_a")["request_action"] == "expires_updated"


def test_project_value_matches_no_update(requests_mock, tmp_path):
    fake = _aml_state(expires="PT72H")
    _run(requests_mock, tmp_path, fake, _config(3),
         deploy_yaml="default_timezone: Europe/Moscow\njob_expires_after: PT72H\n")
    assert _mutations(requests_mock) == []


def test_new_job_request_created_with_expires_and_definition_payload_clean(requests_mock, tmp_path):
    fake = StatefulViya()
    _run(requests_mock, tmp_path, fake, _config(3, "PT2H"), deploy_yaml="default_timezone: UTC\n")
    posts = [(urlparse(r.url).path, r.json()) for r in requests_mock.request_history if r.method == "POST"
             and urlparse(r.url).path != TOKEN_PATH]
    reqs = [p for path, p in posts if path == "/jobExecution/jobRequests"]
    assert len(reqs) == 1 and reqs[0]["expiresAfter"] == "PT2H"
    defs = [p for path, p in posts if path == "/jobDefinitions/definitions"]
    assert defs and all("expires_after" not in d for d in defs)
    # повторный прогон — без изменений (срок уже совпадает)
    start = len(requests_mock.request_history)
    _run(requests_mock, tmp_path, fake, _config(3, "PT2H"), deploy_yaml="default_timezone: UTC\n")
    assert _mutations(requests_mock, start) == []


def test_invalid_job_expires_fails_before_viya(requests_mock, tmp_path):
    with pytest.raises(RuntimeError, match="expires_after") as e:
        _run(requests_mock, tmp_path, StatefulViya(), _config(3, "P0D"), deploy_yaml="default_timezone: UTC\n")
    assert "was unexpected" not in str(e.value)
    assert requests_mock.request_history == []


def test_invalid_project_expires_fails_before_viya(requests_mock, tmp_path):
    with pytest.raises(project_config.ProjectConfigError, match="job_expires_after") as e:
        _run(requests_mock, tmp_path, StatefulViya(), _config(3),
             deploy_yaml="default_timezone: UTC\njob_expires_after: ''\n")
    assert "неизвестные ключи" not in str(e.value)
    assert requests_mock.request_history == []


def test_legacy_schema_v2_config_with_new_key_fails_before_viya(requests_mock, tmp_path):
    with pytest.raises(RuntimeError, match="version: 3"):
        _run(requests_mock, tmp_path, StatefulViya(), _config(2, "PT2H"), schema_text=LEGACY_SCHEMA_TEXT)
    assert requests_mock.request_history == []


def test_v3_config_with_new_key_ignores_legacy_schema_in_build(requests_mock, tmp_path):
    fake = _aml_state(expires=None)
    report = _run(requests_mock, tmp_path, fake, _config(3, "PT2H"), schema_text=LEGACY_SCHEMA_TEXT,
                  deploy_yaml="default_timezone: Europe/Moscow\n")
    assert report.summary["failed"] == 0
    assert fake._req("ra")["expiresAfter"] == "PT2H"


# =========================================================================== build: та же схема, что на сервере

def _git_repo(tmp_path, files):
    import subprocess
    repo = str(tmp_path / "repo")
    os.makedirs(repo)

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    git("init", "-q")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    git("config", "commit.gpgsign", "false")
    for rel, text in files.items():
        path = os.path.join(repo, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    git("add", "-A")
    git("commit", "-q", "-m", "init")
    return repo


def test_build_v3_config_with_new_key_uses_package_schema(tmp_path):
    from amldeploy import build
    repo = _git_repo(tmp_path, {
        "env/a.sas": "x",
        "jobs/config.yaml": _config(3, "PT2H"),
        "jobs/config.schema.yaml": LEGACY_SCHEMA_TEXT,
        "deploy.yaml": "default_timezone: UTC\n",
    })
    path = build.run_build(repo, build_name="b", git_ref="HEAD", out_dir=str(tmp_path / "out"), log=_silent)
    assert os.path.isfile(path)


def test_build_v2_config_with_new_key_and_legacy_schema_fails_clearly(tmp_path):
    from amldeploy import build
    repo = _git_repo(tmp_path, {
        "env/a.sas": "x",
        "jobs/config.yaml": _config(2, "PT2H"),
        "jobs/config.schema.yaml": LEGACY_SCHEMA_TEXT,
    })
    with pytest.raises(RuntimeError, match="version: 3"):
        build.run_build(repo, build_name="b", git_ref="HEAD", out_dir=str(tmp_path / "out"), log=_silent)


# =========================================================================== наши сироты тоже получают срок

def _with_orphan(fake, expires=None):
    """Наш jobRequest (managedBy проекта), jobKey которого нет в конфиге, с расписанием."""
    orphan = _managed("orph", "gone", "/jobDefinitions/definitions/deleted", "oldmod/gone")
    orphan["expiresAfter"] = expires
    fake.reqs.append(orphan)
    fake.scheds.append(_sched("s-orph", "gone", "orph", DAILY_0300_MSK))
    return fake


def test_orphan_without_expires_gets_project_default(requests_mock, tmp_path):
    fake = _with_orphan(_aml_state(expires="P7D"))
    report = _run(requests_mock, tmp_path, fake, _config(2))
    assert _mutations(requests_mock) == [("PUT", "/jobExecution/jobRequests/orph")]
    assert fake._req("orph")["expiresAfter"] == "P7D"
    assert [s["id"] for s in fake.scheds] == ["sa", "s-orph"]     # расписание сироты не тронуто
    assert report.summary["request_expires_updated"] == 1
    assert report.orphan_requests_expires == [{"id": "orph", "name": "gone", "action": "expires_updated"}]
    text = report.to_text()
    assert "срок хранения" in text and "gone" in text and "expires_updated" in text

    start = len(requests_mock.request_history)
    report = _run(requests_mock, tmp_path, fake, _config(2))
    assert _mutations(requests_mock, start) == []
    assert report.orphan_requests_expires == []


def test_orphan_gets_project_value_not_job_override(requests_mock, tmp_path):
    fake = _with_orphan(_aml_state(expires="PT2H"))
    _run(requests_mock, tmp_path, fake, _config(3, "PT2H"),
         deploy_yaml="default_timezone: Europe/Moscow\njob_expires_after: PT72H\n")
    assert _mutations(requests_mock) == [("PUT", "/jobExecution/jobRequests/orph")]
    assert fake._req("orph")["expiresAfter"] == "PT72H"


def test_orphan_dry_run_only_reported(requests_mock, tmp_path):
    fake = _with_orphan(_aml_state(expires="P7D"))
    report = _run(requests_mock, tmp_path, fake, _config(2), dry_run=True)
    assert _mutations(requests_mock) == []
    assert report.orphan_requests_expires == [{"id": "orph", "name": "gone", "action": "would_update_expires"}]
    assert report.summary["request_would_update_expires"] == 1
    assert report.to_dict()["orphan_requests_expires"] == report.orphan_requests_expires


def test_orphan_deleted_with_allow_delete_orphans_without_put(requests_mock, tmp_path):
    fake = _with_orphan(_aml_state(expires="P7D"))
    report = _run(requests_mock, tmp_path, fake, _config(2), allow_delete_orphans=True)
    muts = _mutations(requests_mock)
    assert ("DELETE", "/jobExecution/jobRequests/orph") in muts
    assert not [m for m in muts if m[0] == "PUT"]
    assert report.orphan_requests_expires == []


def test_orphan_put_failure_is_reported_not_fatal(requests_mock, tmp_path):
    fake = _with_orphan(_aml_state(expires="P7D"))
    orig = fake._get

    def gone(path, flt, context):
        if path == "/jobExecution/jobRequests/orph":
            context.status_code = 404
            return {}
        return orig(path, flt, context)
    fake._get = gone
    report = _run(requests_mock, tmp_path, fake, _config(2))
    (entry,) = report.orphan_requests_expires
    assert entry["action"] == "error" and "не найден" in entry["error"]
    assert report.summary["failed"] == 1


def test_expires_after_on_job_without_schedule_warns(requests_mock, tmp_path):
    config = _config(3).replace(
        '        code: "proc print data=sashelp.class; run;"\n',
        '        code: "proc print data=sashelp.class; run;"\n        expires_after: PT2H\n')
    lines = []
    _run(requests_mock, tmp_path, _aml_state(expires="P7D"), config,
         deploy_yaml="default_timezone: Europe/Moscow\n", log=lambda *a, **k: lines.append(" ".join(map(str, a))))
    assert _mutations(requests_mock) == []
    warn = [line for line in lines if "expires_after" in line and "job_b" in line]
    assert warn and "расписани" in warn[0]
