"""
Фаза 2: deploy.yaml (root_folder_path, content_dir), сведение jobs-конфига и дерева content/
в одну модель, запрет короткого пути /My Folder, build и release --dry-run с деревом content/.
"""
import os
import subprocess
import tarfile

import pytest

from amldeploy import build, project_config
from amldeploy.project_config import ProjectConfigError
from amldeploy.viya.config import model as model_mod
from test_content_tree import write_tree


def _quiet(*_a, **_k):
    pass


JOBS_V3 = """\
version: 3
root_folder_path: /Env/Proj
modules:
  - folder_name: ETL
    jobs:
      - name: a
        code: "%put a;"
"""

DEPLOY = """\
project: p
content_dirs: [content, jobs]
root_folder_path: /Env/Proj
default_timezone: UTC
"""


# --------------------------------------------------------------------------- deploy.yaml


def test_deploy_yaml_content_keys():
    p = project_config.load_text(DEPLOY)
    assert p.root_folder_path == "/Env/Proj"
    assert p.content_dir == "content"


def test_defaults_without_content_keys():
    p = project_config.load_text("project: p\n")
    assert p.root_folder_path is None
    assert p.content_dir == "content"
    assert p.content_root("/b") is None            # content не в content_dirs -> дерева нет
    p = project_config.load_text("content_dirs: [content]\n")
    assert p.content_root("/b") == os.path.join("/b", "content")


def test_content_only_project_does_not_need_jobs_config_in_content_dirs():
    p = project_config.load_text("content_dirs: [content]\nroot_folder_path: /Env\n")
    assert p.content_dirs == ["content"]


@pytest.mark.parametrize("text, message", [
    ("root_folder_path: Env\n", "root_folder_path"),
    ("root_folder_path: ''\n", "root_folder_path"),
    ("root_folder_path: /My Folder/x\n", "/Users/<user>/My Folder"),
    ("root_folder_path: /My Folder\n", "/Users/<user>/My Folder"),
    ("content_dirs: [jobs]\ncontent_dir: content\n", "content_dir"),
    ("content_dir: /abs\n", "content_dir"),
])
def test_deploy_yaml_content_errors(text, message):
    with pytest.raises(ProjectConfigError, match=message.replace("/", "/").replace("<", "<")):
        project_config.load_text(text)


def test_full_my_folder_path_is_ok():
    p = project_config.load_text("root_folder_path: /Users/admin_x/My Folder/proj\n")
    assert p.root_folder_path == "/Users/admin_x/My Folder/proj"


def test_jobs_config_root_my_folder_is_error(tmp_path):
    from amldeploy.viya.config.loader import load_and_validate_text
    with open(project_config.package_schema_path(), encoding="utf-8") as f:
        schema = f.read()
    with pytest.raises(RuntimeError, match="/Users/<user>/My Folder"):
        load_and_validate_text(JOBS_V3.replace("/Env/Proj", "/My Folder/Proj"), schema, default_timezone="UTC")


# --------------------------------------------------------------------------- сведение источников


def _build(tmp_path, deploy=DEPLOY, jobs=JOBS_V3, content=None):
    b = str(tmp_path / "b")
    files = {"deploy.yaml": deploy}
    if jobs is not None:
        files["jobs/config.yaml"] = jobs
    for rel, data in (content or {}).items():
        files["content/" + rel] = data
    write_tree(b, files)
    return b


def _load(build_dir):
    project = project_config.load_from_dir(build_dir)
    return model_mod.load_from_build(project, build_dir)


def test_content_jobs_merge_into_modules(tmp_path):
    b = _build(tmp_path, content={"ETL/b.job/job.yaml": "description: B\n", "ETL/b.job/code.sas": "%put b;",
                                  "NEW/Sub/c.job/job.yaml": "code: '%put c;'\n"})
    m = _load(b)
    modules = {mod["folder_name"]: [j["name"] for j in mod["jobs"]] for mod in m.config["modules"]}
    assert modules == {"ETL": ["a", "b"], "NEW/Sub": ["c"]}
    b_job = m.config["modules"][0]["jobs"][1]
    # те же дефолты, что у jobs-конфига
    assert b_job == {"name": "b", "description": "B", "code": "%put b;", "type": "Compute", "parameters": []}
    assert m.root_folder_path == "/Env/Proj"
    assert m.build_folders() == {"", "ETL", "NEW", "NEW/Sub"}


def test_same_job_in_both_sources_is_error(tmp_path):
    b = _build(tmp_path, content={"ETL/a.job/job.yaml": "code: x\n"})
    with pytest.raises(RuntimeError, match=r"ETL/a.*jobs/config\.yaml.*content/ETL/a\.job"):
        _load(b)


def test_content_job_schema_error_names_source(tmp_path):
    b = _build(tmp_path, content={"ETL/b.job/job.yaml": "code: x\nfoo: 1\n"})
    with pytest.raises(RuntimeError, match=r"(?s)content/ETL/b\.job/job\.yaml.*foo"):
        _load(b)


def test_content_job_schedule_needs_timezone(tmp_path):
    b = _build(tmp_path, deploy=DEPLOY.replace("default_timezone: UTC\n", ""), jobs=None,
               content={"ETL/b.job/job.yaml": "code: x\nschedule: {type: hourly, every: 1}\n"})
    with pytest.raises(RuntimeError, match="timezone"):
        _load(b)


def test_root_mismatch_is_error(tmp_path):
    b = _build(tmp_path, deploy=DEPLOY.replace("/Env/Proj", "/Env/Other"), content={"Reports/a.csv": "1"})
    with pytest.raises(RuntimeError, match="root_folder_path"):
        _load(b)


def test_content_only_project(tmp_path):
    b = _build(tmp_path, deploy="content_dirs: [content]\nroot_folder_path: /Env/P\n", jobs=None,
               content={"R/x.report/content.json": "{}"})
    m = _load(b)
    assert m.config["modules"] == [] and m.root_folder_path == "/Env/P"
    assert [r.name for r in m.content.reports] == ["x"]


def test_content_without_root_is_error(tmp_path):
    b = _build(tmp_path, deploy="content_dirs: [content]\n", jobs=None, content={"R/x.report/content.json": "{}"})
    with pytest.raises(RuntimeError, match="root_folder_path"):
        _load(b)


def test_no_jobs_config_and_no_content_is_error(tmp_path):
    b = _build(tmp_path, deploy="content_dirs: [content]\nroot_folder_path: /Env\n", jobs=None)
    with pytest.raises(RuntimeError, match="jobs/config.yaml"):
        _load(b)


def test_duplicate_load_target_across_sources(tmp_path):
    jobs = JOBS_V3 + ("      - name: l1\n        load: {source: {caslib: ORA, table: T}, target: {caslib: Public}}\n")
    b = _build(tmp_path, jobs=jobs, content={
        "LOAD/l2.job/job.yaml": "load: {source: {caslib: ORA, table: T}, target: {caslib: PUBLIC}}\n"})
    with pytest.raises(RuntimeError, match="PUBLIC.T"):
        _load(b)


def test_v2_build_without_deploy_yaml_unchanged(tmp_path):
    b = str(tmp_path / "b")
    write_tree(b, {"jobs/config.yaml": JOBS_V3.replace("version: 3", "version: 2"),
                   "content/R/x.report/content.json": "{}"})   # content не в legacy content_dirs
    m = _load(b)
    assert m.content is None


# --------------------------------------------------------------------------- build / release --dry-run


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _repo(tmp_path, content):
    repo = str(tmp_path / "repo")
    write_tree(repo, dict({"deploy.yaml": DEPLOY, "jobs/config.yaml": JOBS_V3},
                          **{"content/" + k: v for k, v in content.items()}))
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"], ["add", "-A"], ["commit", "-q", "-m", "c"]):
        _git(repo, *args)
    return repo


def test_build_packs_and_validates_content(tmp_path):
    repo = _repo(tmp_path, {"Reports/r.report/content.json": "{}", "Reports/data/a.csv": b"1;2\n"})
    path = build.run_build(repo, build_name="b1", out_dir=str(tmp_path / "out"), log=_quiet)
    with tarfile.open(path) as t:
        names = t.getnames()
    assert "b1/content/Reports/r.report/content.json" in names
    assert "b1/content/Reports/data/a.csv" in names


def test_build_fails_on_bad_content(tmp_path):
    repo = _repo(tmp_path, {"ETL/a.job/job.yaml": "code: x\n"})   # дубль джоба из jobs/config.yaml
    with pytest.raises(RuntimeError, match="ETL/a"):
        build.run_build(repo, build_name="b1", out_dir=str(tmp_path / "out"), log=_quiet)
    assert not os.path.exists(str(tmp_path / "out"))


def test_release_dry_run_validates_content(tmp_path):
    from amldeploy import release
    from amldeploy.content_tree import ContentError
    from amldeploy.settings import resolve_settings
    repo = _repo(tmp_path, {"R/x.report/content.json": "{}"})
    path = build.run_build(repo, build_name="b2", out_dir=str(tmp_path / "out"), log=_quiet)
    settings = resolve_settings(custom_config_root=str(tmp_path / "cc"))
    assert release.dry_run_archive(settings, path, log=_quiet) == ("b2", 0)

    # тот же архив, но content.json испорчен (build бы его не пропустил) -> dry-run останавливается
    unpacked = str(tmp_path / "u")
    with tarfile.open(path) as t:
        t.extractall(unpacked)
    write_tree(unpacked, {"b2/content/R/x.report/content.json": "{broken"})
    bad = str(tmp_path / "bad.tar.gz")
    with tarfile.open(bad, "w:gz") as t:
        t.add(os.path.join(unpacked, "b2"), arcname="b2")
    with pytest.raises(ContentError, match="JSON"):
        release.dry_run_archive(settings, bad, log=_quiet)


def test_cleanup_history_warns_about_content_job_retention(tmp_path):
    from amldeploy.viya import history
    b = _build(tmp_path, content={"ETL/b.job/job.yaml": "code: x\nexpires_after: P30D\n"})
    project = project_config.load_from_dir(b)
    lines = []
    history._warn_longer_retention(project, b, "P1D", lines.append)
    assert any("ETL/b (P30D)" in line for line in lines), lines


def test_example_content_project_loads():
    example = os.path.join(os.path.dirname(__file__), "..", "..", "examples", "content")
    m = _load(example)
    assert m.root_folder_path == "/Public/Example"
    assert sorted(r.name for r in m.content.reports) == ["Client's report", "Example"]
    assert [(f.folder, f.name, f.content_type) for f in m.content.files] == [("Reports/data", "limits.csv", "text/csv")]
    assert [(mod["folder_name"], [j["name"] for j in mod["jobs"]]) for mod in m.config["modules"]] == [("ETL", ["hello"])]


# --------------------------------------------------------------------------- ревью кода фазы 2 (1, 4, 7, 12)


def test_managed_folders_key_removed_with_hint():
    """Ключ managed_folders убран (решение владельца 2026-11-21): теперь это неизвестный ключ с подсказкой."""
    with pytest.raises(ProjectConfigError, match=r"неизвестные ключи: managed_folders.*root_folder_path"):
        project_config.load_text("managed_folders: [Reports]\n")


def _commit(tmp_path, deploy, content):
    repo = str(tmp_path / "repo")
    write_tree(repo, dict({"deploy.yaml": deploy, "jobs/config.yaml": JOBS_V3},
                          **{"content/" + k: v for k, v in content.items()}))
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"], ["add", "-A"], ["commit", "-q", "-m", "c"]):
        _git(repo, *args)
    return repo


def test_build_without_content_tree_is_ok_when_content_dir_is_default(tmp_path):
    repo = _commit(tmp_path, DEPLOY, {".gitkeep": ""})
    build.run_build(repo, build_name="b1", out_dir=str(tmp_path / "out"), log=_quiet)
    b = _build(tmp_path, content={".gitkeep": ""})
    assert _load(b).content is None


@pytest.mark.parametrize("content", [{".gitkeep": ""}, {}])
def test_build_explicit_content_dir_without_tree_is_error(tmp_path, content):
    deploy = DEPLOY + "content_dir: content\n"
    repo = _commit(tmp_path, deploy, content)
    with pytest.raises(RuntimeError, match="content_dir"):
        build.run_build(repo, build_name="b1", out_dir=str(tmp_path / "out"), log=_quiet)
    assert not os.path.exists(str(tmp_path / "out"))


def test_load_explicit_content_dir_without_tree_is_error(tmp_path):
    b = _build(tmp_path, deploy=DEPLOY + "content_dir: content\n", content={".gitkeep": ""})
    with pytest.raises(RuntimeError, match="content_dir.*задан явно"):
        _load(b)


def test_4_build_archive_bytes_equal_scanned_bytes_with_autocrlf(tmp_path, monkeypatch):
    """`* text=auto` + core.autocrlf=true: git archive без -c core.autocrlf=false отдал бы CRLF, а проверка по
    blob'ам видела бы LF. Байты в архиве должны совпадать с тем, что проверил scan, и быть байтами коммита."""
    from amldeploy import content_tree
    repo = str(tmp_path / "repo")
    csv = b"code;limit\nA;100\n"
    report = b'{\n "@element": "SASReport",\n "label": "x"\n}\n'
    write_tree(repo, {"deploy.yaml": DEPLOY, "jobs/config.yaml": JOBS_V3, ".gitattributes": "* text=auto\n",
                      "content/Reports/a.csv": csv, "content/Reports/r.report/content.json": report})
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"], ["config", "core.autocrlf", "true"],
                 ["add", "-A"], ["commit", "-q", "-m", "c"]):
        _git(repo, *args)
    scanned = {}
    real_scan = content_tree.scan

    def spy(paths, read):
        tree = real_scan(paths, read)
        scanned.update({f.source: f.data for f in tree.files})
        scanned.update({r.source + "/content.json": r.data for r in tree.reports})
        return tree
    monkeypatch.setattr(content_tree, "scan", spy)
    path = build.run_build(repo, build_name="b1", out_dir=str(tmp_path / "out"), log=_quiet)
    with tarfile.open(path) as t:
        packed = {rel: t.extractfile(f"b1/content/{rel}").read() for rel in scanned}
    assert set(scanned) == {"Reports/a.csv", "Reports/r.report/content.json"}
    assert packed == scanned
    assert packed["Reports/a.csv"] == csv and packed["Reports/r.report/content.json"] == report


def test_7_jobs_config_folder_with_trailing_slash_is_duplicate(tmp_path):
    jobs = JOBS_V3.replace("folder_name: ETL", "folder_name: ETL/")
    b = _build(tmp_path, jobs=jobs, content={"ETL/a.job/job.yaml": "code: x\n"})
    with pytest.raises(RuntimeError, match=r"ETL/a.*оставьте один источник"):
        _load(b)


def test_12_cleanup_history_without_jobs_config_is_silent(tmp_path):
    from amldeploy.viya import history
    b = _build(tmp_path, deploy="content_dirs: [content]\nroot_folder_path: /Env/P\n", jobs=None,
               content={"ETL/b.job/job.yaml": "code: x\nexpires_after: P30D\n"})
    project = project_config.load_from_dir(b)
    lines = []
    history._warn_longer_retention(project, b, "P1D", lines.append)
    assert not any("не прочитан" in line for line in lines), lines
    assert any("ETL/b (P30D)" in line for line in lines), lines


@pytest.mark.parametrize("folder_name, content", [
    ("ETL", {"ETL/a": b"x"}),                                                  # файл с именем джоба
    ("ETL/", {"ETL/a.report/content.json": '{"@element": "SASReport"}'}),       # отчёт; 'ETL/' == 'ETL'
])
def test_v5_job_name_equal_to_report_or_file_in_folder_is_error(tmp_path, folder_name, content):
    """Валидация фазы 2, №5: имя джоба (jobs-конфиг или content/) и отчёта/файла content/ в одной папке совпадают —
    ошибка при сборке (до упаковки) и на сервере (до запросов в Viya)."""
    jobs = JOBS_V3.replace("folder_name: ETL", f"folder_name: {folder_name}")
    b = _build(tmp_path, jobs=jobs, content=content)
    with pytest.raises(RuntimeError, match=r"ETL.*'a'.*уникальны"):
        _load(b)


def test_v5_same_name_in_other_folder_is_ok(tmp_path):
    b = _build(tmp_path, content={"Other/a": b"x"})
    assert _load(b).content is not None


def test_v3_expected_names_in_module_folder_include_nested_build_folders(tmp_path):
    jobs = JOBS_V3 + "  - folder_name: ETL/Sub/Deep\n    jobs:\n      - name: d\n        code: x\n"
    m = _load(_build(tmp_path, jobs=jobs, content={"ETL/r.report/content.json": '{"@element": "SASReport"}',
                                                   "ETL/Files/x.csv": b"1"}))
    assert m.expected_names_in("ETL/") == {"r", "Sub", "Files"}            # джобы модуля добавляет deploy.py
    assert m.expected_names_in("ETL/Sub") == {"Deep"}
    assert m.has_content_objects
