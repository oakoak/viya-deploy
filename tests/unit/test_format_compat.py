"""
Формат v3 и обратная совместимость с работающим AML-деплоем (фаза 1, исполнитель B).

Обязательные критерии плана:
- AML-конфиг v2 без deploy.yaml -> те же managedBy/jobKey и Europe/Moscow, план деплоя без create
  при совпадающем состоянии Viya;
- switch на v2-сборку (BUILD_INFO FORMAT_VERSION=2, config version 2) деплоится;
- build в репозитории, где инструмент НЕ лежит в подкаталоге deploy/.
"""
import os
import subprocess
from urllib.parse import parse_qs, urlparse

import pytest
import requests_mock as rm

from amldeploy import archive, build, cli, legacy, project_config, release
from amldeploy.settings import resolve_settings
from amldeploy.version import FORMAT_VERSION, SUPPORTED_FORMAT_VERSIONS
from amldeploy.viya import job_requests, orphans, scheduler
from amldeploy.viya.config import loader

# фейковая Viya из тестов dry-run (tests/unit в sys.path при сборе pytest)
from test_viya_dry_run import ENV_TEXT, JOB_A, JOB_B, TOKEN_PATH, FakeViya, _managed, _sched

_PKG_SCHEMA_TEXT = open(project_config.package_schema_path(), encoding="utf-8").read()

CONFIG_V2 = """\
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
CONFIG_V3 = CONFIG_V2.replace("version: 2", "version: 3")

# расписание в Viya ровно такое, какое инструмент v2 создал бы для job_a
DAILY_0300_MSK = [{"recurrence": {"type": "daily", "skipCount": 1}, "hours": "03", "minutes": "00",
                   "timezone": "Europe/Moscow"}]


def _quiet(*_a, **_k):
    pass


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, encoding="utf-8").stdout


def _init_repo(repo, files):
    os.makedirs(repo, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    for rel, text in files.items():
        _write(os.path.join(repo, rel), text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")


def _mutations(requests_mock):
    return [
        (r.method, urlparse(r.url).path)
        for r in requests_mock.request_history
        if r.method in {"POST", "PUT", "PATCH", "DELETE"}
        and not (r.method == "POST" and urlparse(r.url).path == TOKEN_PATH)
    ]


def _aml_state_in_sync():
    """Viya после деплоя инструментом v2: папки, оба definition, jobRequest+расписание у job_a."""
    fake = FakeViya()
    fake.add_folder("aml", "AML")
    fake.add_folder("jobs", "Jobs", "aml")
    fake.add_folder("mod1", "mod1", "jobs")
    fake.add_def("da", JOB_A, "mod1")
    fake.add_def("db", JOB_B, "mod1")
    req = _managed("ra", "job_a", "/jobDefinitions/definitions/da", "mod1/job_a")
    # срок хранения запусков уже проставлен первым деплоем фазы 1.5 (legacy-дефолт P7D);
    # первый деплой на стенде без срока — test_job_expires.py
    req["expiresAfter"] = legacy.JOB_EXPIRES_AFTER
    fake.reqs.append(req)
    fake.scheds.append(_sched("sa", "job_a", "ra", DAILY_0300_MSK))
    return fake


def _v2_build(root, name, config_text=CONFIG_V2, deploy_yaml=None, schema=True):
    """Каталог сборки в формате v2: env/, jobs/config.yaml (+ схема), BUILD_INFO FORMAT_VERSION=2."""
    build_dir = os.path.join(root, "build", name)
    _write(os.path.join(build_dir, "env", "a.sas"), "x")
    _write(os.path.join(build_dir, "jobs", "config.yaml"), config_text)
    if schema:
        _write(os.path.join(build_dir, "jobs", "config.schema.yaml"), _PKG_SCHEMA_TEXT)
    if deploy_yaml is not None:
        _write(os.path.join(build_dir, "deploy.yaml"), deploy_yaml)
    _write(os.path.join(build_dir, "BUILD_INFO"),
           f"BUILD_NAME={name}\nFORMAT_VERSION=2\nTOOL_VERSION=0.1.1\nBUILD_COMMIT=c\nBUILD_DATE=d\n")
    return build_dir


def _env_file(tmp_path):
    env = tmp_path / "aml-deploy.env"
    env.write_text(ENV_TEXT, encoding="utf-8")
    return str(env)


# --------------------------------------------------------------------------- версии


def test_format_versions():
    assert FORMAT_VERSION == 3
    assert SUPPORTED_FORMAT_VERSIONS == (2, 3)


@pytest.mark.parametrize("v", ["2", "3", 2, 3])
def test_check_format_version_accepts_supported(v):
    archive.check_format_version({"FORMAT_VERSION": v})


@pytest.mark.parametrize("v", ["1", "4", None, "", "3.0", "x"])
def test_check_format_version_rejects_other(v):
    with pytest.raises(RuntimeError, match="FORMAT_VERSION|формата"):
        archive.check_format_version({"FORMAT_VERSION": v})


def test_build_info_written_with_v3():
    info = archive.parse_build_info(archive.format_build_info("b", "c", "d"))
    assert info["FORMAT_VERSION"] == "3"


@pytest.mark.parametrize("v", [2, 3])
def test_loader_accepts_supported_versions(v):
    cfg = loader.load_and_validate_text(CONFIG_V2.replace("version: 2", f"version: {v}"),
                                        _PKG_SCHEMA_TEXT, default_timezone="UTC")
    assert cfg["version"] == v


@pytest.mark.parametrize("v", [1, 4])
def test_loader_rejects_unsupported_versions(v):
    with pytest.raises(RuntimeError, match="version"):
        loader.load_and_validate_text(CONFIG_V2.replace("version: 2", f"version: {v}"), _PKG_SCHEMA_TEXT)


# --------------------------------------------------------------------------- timezone


def _schedule(cfg, job="job_a"):
    return next(j for j in cfg["modules"][0]["jobs"] if j["name"] == job)["schedule"]


def test_timezone_v2_without_default_is_legacy_moscow():
    cfg = loader.load_and_validate_text(CONFIG_V2, _PKG_SCHEMA_TEXT)
    assert _schedule(cfg)["timezone"] == legacy.DEFAULT_TIMEZONE_V2 == "Europe/Moscow"


def test_timezone_v3_without_default_is_error():
    with pytest.raises(RuntimeError, match="timezone"):
        loader.load_and_validate_text(CONFIG_V3, _PKG_SCHEMA_TEXT)


@pytest.mark.parametrize("text", [CONFIG_V2, CONFIG_V3])
def test_timezone_project_default_applies(text):
    cfg = loader.load_and_validate_text(text, _PKG_SCHEMA_TEXT, default_timezone="Asia/Yekaterinburg")
    assert _schedule(cfg)["timezone"] == "Asia/Yekaterinburg"


def test_timezone_explicit_schedule_wins():
    text = CONFIG_V3.replace('at: "03:00"', 'at: "03:00"\n          timezone: UTC')
    cfg = loader.load_and_validate_text(text, _PKG_SCHEMA_TEXT, default_timezone="Asia/Yekaterinburg")
    assert _schedule(cfg)["timezone"] == "UTC"


def test_scheduler_requires_timezone():
    with pytest.raises(ValueError, match="timezone"):
        scheduler.build_trigger({"type": "daily", "every": 1, "at": "03:00"})


def test_scheduler_default_timezone_argument():
    t = scheduler.build_trigger({"type": "daily", "every": 1, "at": "03:00"}, default_timezone="UTC")
    assert t["timezone"] == "UTC"


# --------------------------------------------------------------------------- managedBy / jobKey


class _RecClient:
    def __init__(self, items=None):
        self.items = items or []
        self.calls = []

    def get_all_items(self, uri, params=None):
        self.calls.append(("GET", uri, params))
        return self.items

    def post_json(self, uri, payload, params=None):
        self.calls.append(("POST", uri, payload))
        return dict(payload, id="new")


def test_job_key_format_unchanged():
    assert job_requests.build_job_key("WLF", "job") == "WLF/job"


def test_managed_by_default_is_legacy():
    c = _RecClient()
    job_requests.find_all_managed(c)
    job_requests.create(c, "n", "/def", "M/n")
    assert c.calls[0][2] == {"filter": "eq(properties.managedBy,'deploy_job')"}
    assert {"name": "managedBy", "value": "deploy_job"} in c.calls[1][2]["properties"]
    assert {"name": "jobKey", "value": "M/n"} in c.calls[1][2]["properties"]


def test_managed_by_parameter():
    c = _RecClient()
    job_requests.find_all_managed(c, managed_by="proj_x")
    job_requests.create(c, "n", "/def", "M/n", managed_by="proj_x")
    assert c.calls[0][2] == {"filter": "eq(properties.managedBy,'proj_x')"}
    assert {"name": "managedBy", "value": "proj_x"} in c.calls[1][2]["properties"]


def test_orphans_unmanaged_uses_managed_by():
    reqs = [{"id": "a", "properties": [{"name": "managedBy", "value": "deploy_job"}]},
            {"id": "b", "properties": [{"name": "managedBy", "value": "proj_x"}]}]
    c = _RecClient(reqs)
    got = orphans.find_unmanaged_on_our_definitions(c, ["/def"], managed_by="proj_x")
    assert [r["id"] for r in got] == ["a"]
    got_default = orphans.find_unmanaged_on_our_definitions(c, ["/def"])
    assert [r["id"] for r in got_default] == ["b"]


# --------------------------------------------------------------------------- сквозные: switch/deploy


def test_switch_to_v2_build_deploys_without_changes(tmp_path, requests_mock):
    """AML-сборка v2 без deploy.yaml + Viya в том же состоянии -> ни одного изменения в Viya."""
    fake = _aml_state_in_sync()
    requests_mock.register_uri(rm.ANY, rm.ANY, json=fake.handle)
    root = str(tmp_path / "cc")
    _v2_build(root, "old_v2")

    rc = cli.main(["--custom-config-root", root, "--env-file", _env_file(tmp_path), "switch", "old_v2"])

    assert rc == 0
    assert os.path.realpath(os.path.join(root, "current")) == os.path.realpath(
        os.path.join(root, "build", "old_v2"))
    assert _mutations(requests_mock) == []
    # поиск «наших» jobRequest шёл по legacy-метке
    filters = [parse_qs(urlparse(r.url).query).get("filter") for r in requests_mock.request_history
               if urlparse(r.url).path == "/jobExecution/jobRequests"]
    assert ["eq(properties.managedBy,'deploy_job')"] in filters


def test_v2_build_real_deploy_creates_with_legacy_labels(tmp_path, requests_mock):
    """Пустая Viya: созданный jobRequest несёт managedBy=deploy_job, jobKey=<folder>/<job>, MSK."""
    fake = FakeViya()
    requests_mock.register_uri(rm.ANY, rm.ANY, json=fake.handle)
    root = str(tmp_path / "cc")
    _v2_build(root, "old_v2")
    rc = cli.main(["--custom-config-root", root, "--env-file", _env_file(tmp_path), "switch", "old_v2"])
    assert rc == 0
    posts = {urlparse(r.url).path: r.json() for r in requests_mock.request_history if r.method == "POST"
             and urlparse(r.url).path in ("/jobExecution/jobRequests", "/scheduler/jobs")}
    req = posts["/jobExecution/jobRequests"]
    assert {"name": "managedBy", "value": "deploy_job"} in req["properties"]
    assert {"name": "jobKey", "value": "mod1/job_a"} in req["properties"]
    assert posts["/scheduler/jobs"]["triggers"][0]["timezone"] == "Europe/Moscow"


def test_deploy_uses_managed_by_from_build_deploy_yaml(tmp_path, requests_mock):
    """deploy.yaml сборки задаёт другую метку: jobRequest с deploy_job — не наш, создаётся свой."""
    fake = _aml_state_in_sync()
    requests_mock.register_uri(rm.ANY, rm.ANY, json=fake.handle)
    root = str(tmp_path / "cc")
    _v2_build(root, "proj", config_text=CONFIG_V3,
              deploy_yaml="project: other\nmanaged_by: other_proj\ndefault_timezone: UTC\n")
    rc = cli.main(["--custom-config-root", root, "--env-file", _env_file(tmp_path), "switch", "proj"])
    assert rc == 0
    posts = [r.json() for r in requests_mock.request_history if r.method == "POST"
             and urlparse(r.url).path == "/jobExecution/jobRequests"]
    assert len(posts) == 1
    assert {"name": "managedBy", "value": "other_proj"} in posts[0]["properties"]
    sched = [r.json() for r in requests_mock.request_history if r.method == "POST"
             and urlparse(r.url).path == "/scheduler/jobs"]
    assert sched[0]["triggers"][0]["timezone"] == "UTC"


def test_v3_config_without_timezone_fails_before_viya(tmp_path, requests_mock):
    requests_mock.register_uri(rm.ANY, rm.ANY, json=FakeViya().handle)
    root = str(tmp_path / "cc")
    _v2_build(root, "v3", config_text=CONFIG_V3, deploy_yaml="project: p\n")
    with pytest.raises(RuntimeError, match="timezone"):
        cli.main(["--custom-config-root", root, "--env-file", _env_file(tmp_path),
                  "switch", "v3", "--dry-run"])
    assert requests_mock.request_history == []


def test_switch_dry_run_reads_target_build_project(tmp_path, monkeypatch):
    """switch --dry-run: проектный конфиг и пути — из целевой сборки, а не из current."""
    from amldeploy.viya import deploy as viya_deploy
    seen = {}

    class _R:
        summary = {"failed": 0}

    def fake_run(settings, dry_run=False, config_path=None, schema_path=None, build_dir=None, **kw):
        seen.update(dry_run=dry_run, config_path=config_path, schema_path=schema_path, build_dir=build_dir)
        return _R()

    monkeypatch.setattr(viya_deploy, "run", fake_run)
    root = str(tmp_path / "cc")
    b = _v2_build(root, "tgt", config_text=CONFIG_V3, schema=False,
                  deploy_yaml="content_dirs: [env, jobs]\ndefault_timezone: UTC\n")
    assert cli.main(["--custom-config-root", root, "switch", "tgt", "--dry-run"]) == 0
    assert seen["dry_run"] is True
    assert os.path.realpath(seen["build_dir"]) == os.path.realpath(b)
    assert os.path.realpath(seen["config_path"]) == os.path.realpath(os.path.join(b, "jobs", "config.yaml"))
    assert seen["schema_path"] == project_config.package_schema_path()


# --------------------------------------------------------------------------- build вне deploy/


def _new_layout_repo(repo, deploy_yaml=None, extra=None):
    files = {
        "deploy.yaml": deploy_yaml if deploy_yaml is not None else (
            "project: fraud\ncontent_dirs: [sas, jobs]\nmanaged_by: fraud_deploy\n"
            "default_timezone: Europe/Samara\n"),
        "sas/macros/m.sas": "%macro m; %mend;\n",
        "jobs/config.yaml": CONFIG_V3,
        "env/not_packed.sas": "x\n",
        "README.md": "repo\n",
    }
    files.update(extra or {})
    _init_repo(repo, files)


def test_build_new_layout_via_cli_default_dist(tmp_path, monkeypatch):
    repo = str(tmp_path / "content-repo")
    _new_layout_repo(repo)
    monkeypatch.chdir(os.path.join(repo, "sas"))  # запуск из подкаталога: корень ищется по .git

    assert cli.main(["build", "-n", "rel1"]) == 0

    arch = os.path.join(repo, "dist", "build-rel1.tar.gz")
    assert os.path.isfile(arch)
    assert not os.path.exists(os.path.join(repo, "deploy"))
    top, info = archive.read_build_info_from_archive(arch)
    assert info["FORMAT_VERSION"] == "3"
    dest = str(tmp_path / "x")
    archive.extract_archive(arch, dest)
    got = sorted(os.listdir(os.path.join(dest, top)))
    assert got == ["BUILD_INFO", "deploy.yaml", "jobs", "sas"]
    assert os.path.isfile(os.path.join(dest, top, "sas", "macros", "m.sas"))
    # сборка содержит всё, чтобы сервер прочитал проектный конфиг и схему
    p = project_config.load_from_dir(os.path.join(dest, top))
    assert p.managed_by == "fraud_deploy"
    assert p.schema_path(os.path.join(dest, top)) == project_config.package_schema_path()


def test_build_dist_dir_from_project_and_out_override(tmp_path):
    repo = str(tmp_path / "r")
    _new_layout_repo(repo, deploy_yaml="content_dirs: [sas, jobs]\ndist_dir: out/arch\n"
                                       "default_timezone: UTC\n")
    a = build.run_build(repo, build_name="b1", log=_quiet)
    assert os.path.realpath(a) == os.path.realpath(os.path.join(repo, "out", "arch", "build-b1.tar.gz"))
    o = str(tmp_path / "elsewhere")
    a2 = build.run_build(repo, build_name="b2", out_dir=o, log=_quiet)
    assert os.path.realpath(a2) == os.path.realpath(os.path.join(o, "build-b2.tar.gz"))


def test_build_legacy_repo_default_dist_and_v2_config(tmp_path):
    """AML-репо без deploy.yaml, config version 2, схема в jobs/ -> dist/ в корне, BUILD_INFO v3."""
    repo = str(tmp_path / "aml")
    _init_repo(repo, {"env/a.sas": "x\n", "jobs/config.yaml": CONFIG_V2,
                      "jobs/config.schema.yaml": _PKG_SCHEMA_TEXT})
    a = build.run_build(repo, build_name="b", log=_quiet)
    assert os.path.realpath(a) == os.path.realpath(os.path.join(repo, "dist", "build-b.tar.gz"))
    top, info = archive.read_build_info_from_archive(a)
    assert info["FORMAT_VERSION"] == "3"
    dest = str(tmp_path / "x")
    archive.extract_archive(a, dest)
    assert sorted(os.listdir(os.path.join(dest, top))) == ["BUILD_INFO", "env", "jobs"]


def test_build_uses_legacy_schema_from_ref(tmp_path):
    # схема в ref строже пакетной (требует description) -> build обязан валидировать именно по ней
    strict = _PKG_SCHEMA_TEXT.replace("required: [name, code]", "required: [name, code, description]")
    assert strict != _PKG_SCHEMA_TEXT
    repo = str(tmp_path / "aml")
    _init_repo(repo, {"env/a.sas": "x\n", "jobs/config.yaml": CONFIG_V2,
                      "jobs/config.schema.yaml": strict})
    with pytest.raises(RuntimeError, match="description"):
        build.run_build(repo, build_name="b", log=_quiet)


def test_build_uses_jobs_schema_from_project(tmp_path):
    strict = _PKG_SCHEMA_TEXT.replace("required: [name, code]", "required: [name, code, description]")
    repo = str(tmp_path / "r")
    _new_layout_repo(repo, deploy_yaml="content_dirs: [sas, jobs]\njobs_schema: jobs/s.yaml\n"
                                       "default_timezone: UTC\n",
                     extra={"jobs/s.yaml": strict})
    with pytest.raises(RuntimeError, match="description"):
        build.run_build(repo, build_name="b", log=_quiet)


def test_build_missing_content_dir_is_clear_error(tmp_path):
    repo = str(tmp_path / "r")
    _new_layout_repo(repo, deploy_yaml="content_dirs: [sas, jobs, reports]\ndefault_timezone: UTC\n")
    with pytest.raises(RuntimeError, match="reports"):
        build.run_build(repo, build_name="b", log=_quiet)
    assert not os.path.exists(os.path.join(repo, "dist"))


def test_build_v3_config_without_timezone_fails(tmp_path):
    repo = str(tmp_path / "r")
    _new_layout_repo(repo, deploy_yaml="content_dirs: [sas, jobs]\n")
    with pytest.raises(RuntimeError, match="timezone"):
        build.run_build(repo, build_name="b", log=_quiet)


def test_build_rejects_symlink_content_still(tmp_path):
    repo = str(tmp_path / "r")
    _new_layout_repo(repo)
    os.symlink("macros/m.sas", os.path.join(repo, "sas", "link.sas"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "link")
    with pytest.raises(RuntimeError, match="симлинк"):
        build.run_build(repo, build_name="b", log=_quiet)


def test_release_dry_run_new_layout_passes_build_dir(tmp_path):
    repo = str(tmp_path / "r")
    _new_layout_repo(repo)
    arch = build.run_build(repo, build_name="b1", log=_quiet)
    seen = {}

    def viya_step(config_path, schema_path, build_dir):
        seen.update(config=config_path, schema=schema_path,
                    managed_by=project_config.load_from_dir(build_dir).managed_by)
        return 0

    s = resolve_settings(custom_config_root=str(tmp_path / "cc"))
    name, rc = release.dry_run_archive(s, arch, viya_step=viya_step, log=_quiet)
    assert (name, rc) == ("b1", 0)
    assert seen["config"].endswith(os.path.join("jobs", "config.yaml"))
    assert seen["schema"] == project_config.package_schema_path()
    assert seen["managed_by"] == "fraud_deploy"
