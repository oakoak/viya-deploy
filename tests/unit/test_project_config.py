"""
Проектный конфиг deploy.yaml (фаза 1, исполнитель B): загрузка, дефолты legacy-v2, валидация,
чтение из git-ref (build) и из каталога сборки (сервер), выбор схемы jobs-конфига.
"""
import os
import subprocess

import pytest

from amldeploy import legacy, project_config
from amldeploy.project_config import ProjectConfigError

_EXAMPLE_SCHEMA = os.path.join(os.path.dirname(__file__), "..", "..", "examples", "aml", "jobs",
                               "config.schema.yaml")


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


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


# --------------------------------------------------------------------------- legacy


def test_legacy_values_live_in_one_module():
    assert legacy.MANAGED_BY == "deploy_job"
    assert legacy.DEFAULT_TIMEZONE_V2 == "Europe/Moscow"
    assert legacy.CONTENT_DIRS == ["env", "jobs"]
    assert legacy.JOBS_CONFIG == "jobs/config.yaml"
    assert legacy.JOBS_SCHEMA == "jobs/config.schema.yaml"


# --------------------------------------------------------------------------- дефолты и разбор


def test_missing_file_gives_legacy_defaults(tmp_path):
    p = project_config.load_from_dir(str(tmp_path))
    assert p.exists is False
    assert p.project is None
    assert p.content_dirs == ["env", "jobs"]
    assert p.jobs_config == "jobs/config.yaml"
    assert p.jobs_schema is None
    assert p.dist_dir == "dist"
    assert p.managed_by == "deploy_job"
    assert p.default_timezone is None


def test_defaults_are_not_shared_between_instances(tmp_path):
    a = project_config.load_from_dir(str(tmp_path))
    a.content_dirs.append("x")
    assert project_config.load_from_dir(str(tmp_path)).content_dirs == ["env", "jobs"]
    assert legacy.CONTENT_DIRS == ["env", "jobs"]


def test_empty_file_gives_defaults(tmp_path):
    _write(str(tmp_path / "deploy.yaml"), "# пусто\n")
    p = project_config.load_from_dir(str(tmp_path))
    assert p.exists is True
    assert p.content_dirs == ["env", "jobs"]
    assert p.managed_by == "deploy_job"


def test_full_file_parsed():
    p = project_config.load_text(
        "project: fraud\n"
        "content_dirs: [sas, jobs]\n"
        "jobs_config: jobs/deploy/config.yaml\n"
        "jobs_schema: jobs/deploy/schema.yaml\n"
        "dist_dir: out/dist\n"
        "managed_by: fraud_deploy\n"
        "default_timezone: Europe/Samara\n"
    )
    assert p.exists is True
    assert p.project == "fraud"
    assert p.content_dirs == ["sas", "jobs"]
    assert p.jobs_config == "jobs/deploy/config.yaml"
    assert p.jobs_schema == "jobs/deploy/schema.yaml"
    assert p.dist_dir == "out/dist"
    assert p.managed_by == "fraud_deploy"
    assert p.default_timezone == "Europe/Samara"


def test_explicit_null_jobs_schema_allowed():
    assert project_config.load_text("jobs_schema: null\n").jobs_schema is None


@pytest.mark.parametrize("text,match", [
    ("projekt: x\n", "projekt"),                                  # неизвестный ключ
    ("- a\n- b\n", "словарь|mapping"),                            # не mapping
    ("content_dirs: []\n", "content_dirs"),
    ("content_dirs: env\n", "content_dirs"),
    ("content_dirs: [env, env]\n", "content_dirs"),
    ("content_dirs: [env/sub]\n", "content_dirs"),
    ("content_dirs: [..]\n", "content_dirs"),
    ("content_dirs: [.git]\n", "content_dirs"),
    ("content_dirs: [BUILD_INFO]\n", "content_dirs"),
    ("content_dirs: [deploy.yaml]\n", "content_dirs"),
    ("content_dirs: ['']\n", "content_dirs"),
    ("content_dirs: [1]\n", "content_dirs"),
    ("jobs_config: /abs/config.yaml\n", "jobs_config"),
    ("jobs_config: jobs/../config.yaml\n", "jobs_config"),
    ("jobs_config: 'jobs\\\\config.yaml'\n", "jobs_config"),
    ("jobs_config: 'C:/x/config.yaml'\n", "jobs_config"),
    ("jobs_config: other/config.yaml\n", "jobs_config"),            # вне content_dirs
    ("jobs_config: jobs\n", "jobs_config"),                         # сам каталог, не файл в нём
    ("jobs_schema: other/schema.yaml\n", "jobs_schema"),            # вне content_dirs
    ("jobs_schema: ../schema.yaml\n", "jobs_schema"),
    ("dist_dir: /tmp/dist\n", "dist_dir"),
    ("dist_dir: ../dist\n", "dist_dir"),
    ("dist_dir: ''\n", "dist_dir"),
    ("managed_by: \"x'y\"\n", "managed_by"),                        # кавычка сломала бы фильтр Viya
    ("managed_by: ''\n", "managed_by"),
    ("managed_by: 5\n", "managed_by"),
    ("project: 'a b'\n", "project"),
    ("default_timezone: 3\n", "default_timezone"),
    ("default_timezone: ''\n", "default_timezone"),
    # '$' в re.match пропускает завершающий '\n' — нужен полный матч
    ('managed_by: "deploy_job\\n"\n', "managed_by"),
    ("managed_by: |\n  deploy_job\n", "managed_by"),
    ('project: "x\\n"\n', "project"),
    ('content_dirs: [jobs, "env\\n"]\n', "content_dirs"),
])
def test_invalid_values_rejected(text, match):
    with pytest.raises(ProjectConfigError, match=match):
        project_config.load_text(text)


def test_error_names_source():
    with pytest.raises(ProjectConfigError, match="somewhere/deploy.yaml"):
        project_config.load_text("bogus: 1\n", source="somewhere/deploy.yaml")


def test_unknown_timezone_rejected():
    if project_config.known_timezones() is None:
        pytest.skip("нет zoneinfo (Python 3.8 без backports) — проверка timezone мягкая")
    with pytest.raises(ProjectConfigError, match="default_timezone"):
        project_config.load_text("default_timezone: Mars/Olympus\n")


def test_empty_timezone_db_means_check_unavailable(monkeypatch):
    """Windows без tzdata: available_timezones() == set() — проверка недоступна, а не «всё неизвестно»."""
    monkeypatch.setattr(project_config, "_available_timezones", lambda: set())
    assert project_config.load_text("default_timezone: Europe/Moscow\n").default_timezone == "Europe/Moscow"
    assert project_config.known_timezones() is None


def test_missing_zoneinfo_means_check_unavailable(monkeypatch):
    monkeypatch.setattr(project_config, "_available_timezones", None)
    assert project_config.load_text("default_timezone: Mars/Olympus\n").default_timezone == "Mars/Olympus"
    assert project_config.known_timezones() is None


def test_known_timezones_used_when_available(monkeypatch):
    monkeypatch.setattr(project_config, "_available_timezones", lambda: {"UTC"})
    assert project_config.known_timezones() == {"UTC"}
    with pytest.raises(ProjectConfigError, match="default_timezone"):
        project_config.load_text("default_timezone: Europe/Moscow\n")


def test_invalid_yaml_rejected():
    with pytest.raises(ProjectConfigError):
        project_config.load_text("content_dirs: [a\n")


def test_dot_slash_normalized():
    p = project_config.load_text("content_dirs: [sas]\njobs_config: ./sas/jobs.yaml\n")
    assert p.jobs_config == "sas/jobs.yaml"


# --------------------------------------------------------------------------- git-ref


def test_load_from_git_reads_committed_version(tmp_path):
    repo = str(tmp_path / "repo")
    _init_repo(repo, {"deploy.yaml": "managed_by: committed\n", "jobs/x": "1"})
    _write(os.path.join(repo, "deploy.yaml"), "managed_by: working_copy\n")
    p = project_config.load_from_git(repo, "HEAD")
    assert p.exists is True
    assert p.managed_by == "committed"


def test_load_from_git_missing_file_gives_defaults(tmp_path):
    repo = str(tmp_path / "repo")
    _init_repo(repo, {"jobs/x": "1"})
    _write(os.path.join(repo, "deploy.yaml"), "managed_by: not_committed\n")
    p = project_config.load_from_git(repo, "HEAD")
    assert p.exists is False
    assert p.managed_by == "deploy_job"


def test_load_from_git_bad_ref_is_error(tmp_path):
    repo = str(tmp_path / "repo")
    _init_repo(repo, {"jobs/x": "1"})
    with pytest.raises(RuntimeError, match="no-such-ref"):
        project_config.load_from_git(repo, "no-such-ref")


def test_load_from_git_invalid_file_is_error(tmp_path):
    repo = str(tmp_path / "repo")
    _init_repo(repo, {"deploy.yaml": "content_dirs: []\n"})
    with pytest.raises(ProjectConfigError, match="deploy.yaml"):
        project_config.load_from_git(repo, "HEAD")


# --------------------------------------------------------------------------- пути в сборке


def test_package_schema_exists_and_matches_aml_example():
    path = project_config.package_schema_path()
    assert os.path.isfile(path)
    with open(path, encoding="utf-8") as a, open(_EXAMPLE_SCHEMA, encoding="utf-8") as b:
        assert a.read() == b.read()


def test_build_paths_legacy_schema_in_build(tmp_path):
    build_dir = str(tmp_path / "b")
    _write(os.path.join(build_dir, "jobs", "config.schema.yaml"), "x")
    p = project_config.load_from_dir(build_dir)
    assert p.config_path(build_dir) == os.path.join(build_dir, "jobs", "config.yaml")
    assert p.schema_path(build_dir) == os.path.join(build_dir, "jobs", "config.schema.yaml")


def test_build_paths_package_schema_when_no_legacy(tmp_path):
    build_dir = str(tmp_path / "b")
    os.makedirs(build_dir)
    p = project_config.load_from_dir(build_dir)
    assert p.schema_path(build_dir) == project_config.package_schema_path()


def test_build_paths_legacy_schema_ignored_outside_content_dirs(tmp_path):
    # jobs/ не упаковывается этим проектом — значит jobs/config.schema.yaml не из сборки
    build_dir = str(tmp_path / "b")
    _write(os.path.join(build_dir, "deploy.yaml"), "content_dirs: [sas]\njobs_config: sas/jobs.yaml\n")
    _write(os.path.join(build_dir, "jobs", "config.schema.yaml"), "x")
    p = project_config.load_from_dir(build_dir)
    assert p.config_path(build_dir) == os.path.join(build_dir, "sas", "jobs.yaml")
    assert p.schema_path(build_dir) == project_config.package_schema_path()


def test_build_paths_explicit_schema(tmp_path):
    build_dir = str(tmp_path / "b")
    _write(os.path.join(build_dir, "deploy.yaml"), "jobs_schema: jobs/my.schema.yaml\n")
    _write(os.path.join(build_dir, "jobs", "config.schema.yaml"), "legacy")
    p = project_config.load_from_dir(build_dir)
    assert p.schema_path(build_dir) == os.path.join(build_dir, "jobs", "my.schema.yaml")


def test_aml_example_deploy_yaml_is_valid():
    example = os.path.join(os.path.dirname(__file__), "..", "..", "examples", "aml")
    p = project_config.load_from_dir(example)
    assert p.exists is True
    assert p.project == "aml"
    assert p.content_dirs == ["env", "jobs"]
    assert p.managed_by == "deploy_job"
    assert p.default_timezone == "Europe/Moscow"
