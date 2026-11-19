"""
Безопасность и атомарность release/switch/build (REVIEW.md: A1, A3, B4 — файловая часть).

A1: имя сборки валидируется в одном месте (names.py) и применяется в build/switch/release;
    итоговый путь обязан лежать внутри build_root.
A3: release не удаляет активную сборку; распаковка идёт в build/.incoming-*, затем rename.
B4: release/switch --dry-run ничего не меняют на диске.
"""
import os
import re

import pytest

from amldeploy import archive, build, cli, names, release
from amldeploy.settings import resolve_settings
from amldeploy.version import FORMAT_VERSION

from amldeploy.project_config import package_schema_path

_REPO_SCHEMA = package_schema_path()

VALID_CONFIG = f"""\
version: {FORMAT_VERSION}
root_folder_path: /Environment
modules:
  - folder_name: M
    jobs:
      - name: J
        code: "proc print data=sashelp.class; run;"
"""


def _quiet(*_a, **_k):
    pass


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _make_archive(tmp_path, top, build_name=None, marker="new", config_text=VALID_CONFIG,
                  fname=None, commit="c0ffee1234567890"):
    """Архив build-<top>.tar.gz; BUILD_NAME в BUILD_INFO можно подменить (build_name)."""
    content = tmp_path / f"content-{top.replace('/', '_')}-{marker}"
    _write(str(content / "env" / "a.sas"), marker)
    _write(str(content / "env" / "run.sh"), "#!/bin/sh\n")
    with open(_REPO_SCHEMA, "r", encoding="utf-8") as f:
        _write(str(content / "jobs" / "config.schema.yaml"), f.read())
    _write(str(content / "jobs" / "config.yaml"), config_text)
    info = archive.format_build_info(build_name if build_name is not None else top, commit,
                                     "2026-01-01T00:00:00Z")
    out = tmp_path / "dist" / (fname or f"build-{marker}.tar.gz")
    return archive.write_archive(str(out), top, str(content), info)


def _make_build(root, name, marker="old"):
    build_dir = os.path.join(root, "build", name)
    _write(os.path.join(build_dir, "env", "a.sas"), marker)
    _write(os.path.join(build_dir, "jobs", "config.yaml"), VALID_CONFIG)
    with open(_REPO_SCHEMA, "r", encoding="utf-8") as f:
        _write(os.path.join(build_dir, "jobs", "config.schema.yaml"), f.read())
    _write(os.path.join(build_dir, "BUILD_INFO"), archive.format_build_info(name, "c", "d"))
    return build_dir


def _snapshot(root):
    """Полный снимок дерева: пути, тип, содержимое файлов, цели симлинков."""
    snap = {}
    for dirpath, dirs, files in os.walk(root):
        for d in dirs:
            p = os.path.join(dirpath, d)
            rel = os.path.relpath(p, root)
            snap[rel] = ("link", os.readlink(p)) if os.path.islink(p) else ("dir",)
        for fn in files:
            p = os.path.join(dirpath, fn)
            rel = os.path.relpath(p, root)
            if os.path.islink(p):
                snap[rel] = ("link", os.readlink(p))
            else:
                snap[rel] = ("file", _read(p))
    return snap


def _hidden_leftovers(build_root):
    return [e for e in os.listdir(build_root) if e.startswith((".incoming-", ".trash-"))]


# --------------------------------------------------------------------------- A1: names


@pytest.mark.parametrize("name", ["b1", "feature_x", "v1.2.3", "Release-2026_01", "a", "9x"])
def test_valid_build_names(name):
    assert names.validate_build_name(name) == name


@pytest.mark.parametrize("name", [
    "", ".", "..", "../x", "../../victim", "a/b", "/abs", ".hidden", "-x", "_x",
    "a b", "a\nb", "x/../y", "a\\b", "имя", "a:b", ".current", ".incoming-1",
])
def test_invalid_build_names_rejected(name):
    with pytest.raises(names.BuildNameError):
        names.validate_build_name(name)


def test_build_name_error_is_runtime_error():
    # cli и вызывающий код ловят RuntimeError — ошибка имени должна быть того же семейства
    assert issubclass(names.BuildNameError, RuntimeError)


def test_build_dir_inside_root(tmp_path):
    root = str(tmp_path / "build")
    os.makedirs(root)
    path = names.build_dir(root, "b1")
    assert os.path.dirname(path) == os.path.realpath(root)
    assert os.path.basename(path) == "b1"


def test_build_dir_rejects_symlink_escaping_root(tmp_path):
    root = tmp_path / "build"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(str(outside), str(root / "evil"))
    with pytest.raises(names.BuildNameError):
        names.build_dir(str(root), "evil")


# --------------------------------------------------------------------------- A1: build


def test_build_rejects_invalid_explicit_name_before_git(tmp_path):
    # repo_root не существует: если бы до валидации дошло дело до git, упало бы иначе
    with pytest.raises(names.BuildNameError):
        build.run_build(str(tmp_path / "no-repo"), build_name="..", log=_quiet)


@pytest.mark.parametrize("bad", ["..", "../x", ".hidden", "a b"])
def test_build_rejects_invalid_explicit_names(tmp_path, bad):
    with pytest.raises(names.BuildNameError):
        build.run_build(str(tmp_path / "no-repo"), build_name=bad, log=_quiet)


def test_build_explicit_name_slash_replaced_then_valid(monkeypatch, tmp_path):
    calls = {}

    def fake_build_from_git(git_ref, build_name, *a, **k):
        calls["name"] = build_name
        return "/x/build-%s.tar.gz" % build_name

    monkeypatch.setattr(build, "_git", lambda args, repo_root: "deadbeef")
    monkeypatch.setattr(build, "_validate_config", lambda *a, **k: None)
    monkeypatch.setattr(build, "_check_content_dirs", lambda *a, **k: None)
    monkeypatch.setattr(build.project_config, "load_from_git",
                        lambda *a, **k: build.project_config.ProjectConfig())
    monkeypatch.setattr(archive, "build_from_git", fake_build_from_git)
    build.run_build(str(tmp_path), build_name="feature/x", log=_quiet)
    assert calls["name"] == "feature_x"


def test_branch_name_giving_invalid_build_name_is_clear_error(monkeypatch, tmp_path):
    monkeypatch.setattr(build, "_git", lambda args, repo_root: "release/v1+hotfix")
    with pytest.raises(names.BuildNameError) as ei:
        build.derive_build_name("HEAD", str(tmp_path))
    msg = str(ei.value)
    assert "release/v1+hotfix" in msg
    assert "-n" in msg


def test_branch_name_slash_replaced(monkeypatch, tmp_path):
    monkeypatch.setattr(build, "_git", lambda args, repo_root: "feature/abc-1")
    assert build.derive_build_name("HEAD", str(tmp_path)) == "feature_abc-1"


# --------------------------------------------------------------------------- A1: switch


@pytest.mark.parametrize("bad", ["..", "../x", ".current", "a/b"])
def test_switch_rejects_invalid_name(tmp_path, bad):
    root = str(tmp_path / "cc")
    _make_build(root, "b1")
    os.makedirs(os.path.join(root, "x"))  # ../x существует относительно build/
    s = resolve_settings(custom_config_root=root)
    before = _snapshot(root)
    with pytest.raises(names.BuildNameError):
        release.switch_to_build(s, bad, log=_quiet)
    assert _snapshot(root) == before


# --------------------------------------------------------------------------- A1: release


def test_release_rejects_traversal_build_name_and_keeps_victim(tmp_path):
    root = str(tmp_path / "cc")
    os.makedirs(os.path.join(root, "build"))
    victim = tmp_path / "victim"
    _write(str(victim / "keep.txt"), "precious")
    arch = _make_archive(tmp_path, "b1", build_name="../../victim")
    s = resolve_settings(custom_config_root=root)
    before = _snapshot(root)

    with pytest.raises(names.BuildNameError):
        release.deploy_archive(s, arch, log=_quiet)

    assert _read(str(victim / "keep.txt")) == "precious"
    snap = _snapshot(root)
    snap.pop(os.path.join("logs", "deploy.log"), None)
    snap.pop("logs", None)
    assert snap == before


def test_release_rejects_invalid_top_dir(tmp_path):
    root = str(tmp_path / "cc")
    arch = _make_archive(tmp_path, ".hidden", build_name="ok")
    s = resolve_settings(custom_config_root=root)
    with pytest.raises(names.BuildNameError):
        release.deploy_archive(s, arch, log=_quiet)
    assert not os.path.exists(os.path.join(root, "build", "ok"))


# --------------------------------------------------------------------------- A3


def test_release_extracts_via_incoming_in_build_root(monkeypatch, tmp_path):
    root = str(tmp_path / "cc")
    arch = _make_archive(tmp_path, "b1")
    s = resolve_settings(custom_config_root=root)
    seen = []
    real_extract = archive.extract_archive

    def spy(archive_path, dest_parent):
        seen.append(dest_parent)
        return real_extract(archive_path, dest_parent)

    monkeypatch.setattr(archive, "extract_archive", spy)
    release.deploy_archive(s, arch, log=_quiet)

    assert len(seen) == 1
    dest = seen[0]
    assert os.path.realpath(os.path.dirname(dest)) == os.path.realpath(s.build_root)
    assert os.path.basename(dest).startswith(".incoming-")
    assert not os.path.exists(dest)
    assert _read(os.path.join(s.build_root, "b1", "env", "a.sas")) == "new"
    assert os.access(os.path.join(s.build_root, "b1", "env", "run.sh"), os.X_OK)
    assert os.path.realpath(s.current_link) == os.path.realpath(os.path.join(s.build_root, "b1"))
    assert _hidden_leftovers(s.build_root) == []


def test_release_replaces_existing_inactive_build(tmp_path):
    root = str(tmp_path / "cc")
    _make_build(root, "b1", marker="old")
    _make_build(root, "b2", marker="active")
    s = resolve_settings(custom_config_root=root)
    release.switch_to_build(s, "b2", log=_quiet)

    arch = _make_archive(tmp_path, "b1", marker="new")
    assert release.deploy_archive(s, arch, log=_quiet) == "b1"

    assert _read(os.path.join(s.build_root, "b1", "env", "a.sas")) == "new"
    assert os.path.realpath(s.current_link) == os.path.realpath(os.path.join(s.build_root, "b1"))
    assert _hidden_leftovers(s.build_root) == []


def _release_active_again(tmp_path, **archive_kw):
    """b1 активна; release архива той же сборки b1. Возвращает (settings, имя, снимок старой b1, лог)."""
    root = str(tmp_path / "cc")
    _make_build(root, "b1", marker="active")
    s = resolve_settings(custom_config_root=root)
    release.switch_to_build(s, "b1", log=_quiet)
    old_b1 = _snapshot(os.path.join(s.build_root, "b1"))
    arch = _make_archive(tmp_path, "b1", marker="new", **archive_kw)
    lines = []
    name = release.deploy_archive(s, arch, log=lambda m: lines.append(str(m)))
    return s, name, old_b1, lines


def _assert_installed_as(s, name, old_b1, lines):
    assert names.is_valid_build_name(name)
    # новая сборка — под фактическим именем, current и маркер указывают на неё
    assert _read(os.path.join(s.build_root, name, "env", "a.sas")) == "new"
    assert os.access(os.path.join(s.build_root, name, "env", "run.sh"), os.X_OK)
    assert os.readlink(s.current_link) == os.path.join("build", name)
    assert _read(os.path.join(s.build_root, release.CURRENT_MARKER)) == name
    # старая активная сборка не тронута — остаётся для отката (switch b1)
    assert _snapshot(os.path.join(s.build_root, "b1")) == old_b1
    assert _hidden_leftovers(s.build_root) == []
    # пользователь видит фактическое имя
    assert any(name in l and "b1" in l for l in lines)
    assert any(f"Активная сборка: {name}" in l for l in lines)


def test_release_of_active_build_installs_under_commit_suffix(tmp_path):
    s, name, old_b1, lines = _release_active_again(tmp_path)
    assert name == "b1-c0ffee12"
    _assert_installed_as(s, name, old_b1, lines)


def test_release_of_active_build_by_symlink_without_marker(tmp_path):
    root = str(tmp_path / "cc")
    _make_build(root, "b1", marker="active")
    s = resolve_settings(custom_config_root=root)
    release.switch_to_build(s, "b1", log=_quiet)
    os.remove(os.path.join(s.build_root, release.CURRENT_MARKER))

    arch = _make_archive(tmp_path, "b1", marker="new")
    name = release.deploy_archive(s, arch, log=_quiet)
    assert name == "b1-c0ffee12"
    assert _read(os.path.join(s.build_root, "b1", "env", "a.sas")) == "active"
    assert os.readlink(s.current_link) == os.path.join("build", name)


def test_release_of_active_build_commit_suffix_collision_uses_timestamp(tmp_path):
    root = str(tmp_path / "cc")
    _make_build(root, "b1-c0ffee12", marker="older")  # такой же коммит уже ставили раньше
    s, name, old_b1, lines = _release_active_again(tmp_path)
    assert re.fullmatch(r"b1-\d{14}", name), name
    _assert_installed_as(s, name, old_b1, lines)
    assert _read(os.path.join(s.build_root, "b1-c0ffee12", "env", "a.sas")) == "older"


def test_release_of_active_build_without_commit_uses_timestamp(tmp_path):
    s, name, old_b1, lines = _release_active_again(tmp_path, commit="")
    assert re.fullmatch(r"b1-\d{14}", name), name
    _assert_installed_as(s, name, old_b1, lines)


def test_release_cleans_incoming_on_failure(monkeypatch, tmp_path):
    root = str(tmp_path / "cc")
    _make_build(root, "b1", marker="old")
    s = resolve_settings(custom_config_root=root)
    arch = _make_archive(tmp_path, "b1", marker="new")

    def broken_extract(archive_path, dest_parent):
        _write(os.path.join(dest_parent, "b1", "env", "partial.sas"), "x")
        raise RuntimeError("boom")

    monkeypatch.setattr(archive, "extract_archive", broken_extract)
    with pytest.raises(RuntimeError, match="boom"):
        release.deploy_archive(s, arch, log=_quiet)

    assert _hidden_leftovers(s.build_root) == []
    assert _read(os.path.join(s.build_root, "b1", "env", "a.sas")) == "old"
    assert not os.path.lexists(s.current_link)


def test_list_builds_ignores_service_dirs(tmp_path):
    root = str(tmp_path / "cc")
    _make_build(root, "b1")
    os.makedirs(os.path.join(root, "build", ".incoming-abc"))
    os.makedirs(os.path.join(root, "build", ".trash-abc"))
    s = resolve_settings(custom_config_root=root)
    assert release.list_builds(s, log=_quiet) == ["b1"]


# --------------------------------------------------------------------------- B4: release --dry-run


def test_release_dry_run_does_not_touch_disk(tmp_path):
    root = str(tmp_path / "cc")
    _make_build(root, "b1", marker="active")
    s = resolve_settings(custom_config_root=root)
    release.switch_to_build(s, "b1", log=_quiet)
    before = _snapshot(root)

    arch = _make_archive(tmp_path, "b2", marker="new")
    seen = {}

    def viya_step(config_path, schema_path, build_dir):
        seen["build_dir"] = build_dir
        seen["config"] = config_path
        seen["schema"] = schema_path
        seen["text"] = _read(config_path)
        assert os.path.isfile(schema_path)
        return 0

    name, rc = release.dry_run_archive(s, arch, viya_step=viya_step, log=_quiet)

    assert name == "b2"
    assert rc == 0
    assert _snapshot(root) == before
    assert seen["text"] == VALID_CONFIG
    # конфиг брался из временной распаковки архива, а не из build/ или current
    assert not os.path.realpath(seen["config"]).startswith(os.path.realpath(root) + os.sep)
    assert not os.path.exists(seen["config"])


def test_release_dry_run_without_viya(tmp_path):
    root = str(tmp_path / "cc")
    s = resolve_settings(custom_config_root=root)
    arch = _make_archive(tmp_path, "b2")
    name, rc = release.dry_run_archive(s, arch, viya_step=None, log=_quiet)
    assert name == "b2" and rc == 0
    assert not os.path.exists(root)


def test_release_dry_run_validates_config(tmp_path):
    root = str(tmp_path / "cc")
    s = resolve_settings(custom_config_root=root)
    arch = _make_archive(tmp_path, "b2", config_text=VALID_CONFIG.replace(
        f"version: {FORMAT_VERSION}", "version: 999"))
    with pytest.raises(RuntimeError, match="version"):
        release.dry_run_archive(s, arch, viya_step=None, log=_quiet)
    assert not os.path.exists(root)


def test_release_dry_run_checks_format_version(tmp_path):
    root = str(tmp_path / "cc")
    s = resolve_settings(custom_config_root=root)
    content = tmp_path / "c"
    _write(str(content / "env" / "a.sas"), "x")
    info = archive.format_build_info("b2", "c", "d").replace(
        f"FORMAT_VERSION={FORMAT_VERSION}", "FORMAT_VERSION=999")
    arch = archive.write_archive(str(tmp_path / "bad.tar.gz"), "b2", str(content), info)
    with pytest.raises(RuntimeError, match="FORMAT_VERSION|Версия формата"):
        release.dry_run_archive(s, arch, viya_step=None, log=_quiet)
    assert not os.path.exists(root)


def test_release_dry_run_rejects_invalid_name(tmp_path):
    s = resolve_settings(custom_config_root=str(tmp_path / "cc"))
    arch = _make_archive(tmp_path, "b2", build_name="../x")
    with pytest.raises(names.BuildNameError):
        release.dry_run_archive(s, arch, viya_step=None, log=_quiet)


def test_release_dry_run_reports_actual_name_for_active_build(tmp_path):
    # dry-run сообщает, под каким именем будет установлена повторная сборка активного имени
    root = str(tmp_path / "cc")
    _make_build(root, "b1")
    s = resolve_settings(custom_config_root=root)
    release.switch_to_build(s, "b1", log=_quiet)
    before = _snapshot(root)
    arch = _make_archive(tmp_path, "b1")
    lines = []
    name, rc = release.dry_run_archive(s, arch, viya_step=None, log=lambda m: lines.append(str(m)))
    assert (name, rc) == ("b1", 0)
    assert any("b1-c0ffee12" in l for l in lines), lines
    assert not any("ВНИМАНИЕ" in l for l in lines), lines
    assert any("current -> build/b1-c0ffee12" in l for l in lines), lines
    assert _snapshot(root) == before


# --------------------------------------------------------------------------- symlink как build/<name>


def test_build_dir_rejects_symlink_inside_root(tmp_path):
    root = tmp_path / "build"
    (root / "b1").mkdir(parents=True)
    os.symlink("b1", str(root / "alias"))  # realpath остаётся внутри build_root
    with pytest.raises(names.BuildNameError, match="симлинк"):
        names.build_dir(str(root), "alias")


def test_switch_rejects_symlinked_build(tmp_path):
    root = str(tmp_path / "cc")
    _make_build(root, "b1")
    os.symlink("b1", os.path.join(root, "build", "alias"))
    s = resolve_settings(custom_config_root=root)
    before = _snapshot(root)
    with pytest.raises(names.BuildNameError):
        release.switch_to_build(s, "alias", log=_quiet)
    assert _snapshot(root) == before


def test_release_rejects_symlinked_target(tmp_path):
    root = str(tmp_path / "cc")
    _make_build(root, "b1", marker="keep")
    os.symlink("b1", os.path.join(root, "build", "alias"))
    s = resolve_settings(custom_config_root=root)
    before = _snapshot(root)
    arch = _make_archive(tmp_path, "alias", marker="new")
    with pytest.raises(names.BuildNameError):
        release.deploy_archive(s, arch, log=_quiet)
    snap = _snapshot(root)
    snap.pop(os.path.join("logs", "deploy.log"), None)
    snap.pop("logs", None)
    assert snap == before


# --------------------------------------------------------------------------- CLI


class _FakeReport:
    def __init__(self, failed=0):
        self.summary = {"failed": failed}


@pytest.fixture
def fake_viya(monkeypatch):
    from amldeploy.viya import deploy as viya_deploy
    calls = []

    def fake_run(settings, dry_run=False, allow_delete=False, allow_delete_orphans=False,
                 config_path=None, schema_path=None, **kw):
        cfg = config_path or os.path.join(settings.jobs_path, "config.yaml")
        calls.append({
            "dry_run": dry_run, "config_path": config_path, "schema_path": schema_path,
            "config_exists": os.path.isfile(cfg),
            "config_text": _read(cfg) if os.path.isfile(cfg) else None,
        })
        return _FakeReport()

    monkeypatch.setattr(viya_deploy, "run", fake_run)
    return calls


def test_cli_release_dry_run_no_disk_changes(tmp_path, fake_viya):
    root = str(tmp_path / "cc")
    _make_build(root, "b1")
    s = resolve_settings(custom_config_root=root)
    release.switch_to_build(s, "b1", log=_quiet)
    before = _snapshot(root)
    arch = _make_archive(tmp_path, "b2", marker="new")

    rc = cli.main(["--custom-config-root", root, "release", arch, "--dry-run"])

    assert rc == 0
    assert _snapshot(root) == before
    assert len(fake_viya) == 1
    call = fake_viya[0]
    assert call["dry_run"] is True
    assert call["config_exists"] and call["config_text"] == VALID_CONFIG
    assert not os.path.realpath(call["config_path"]).startswith(os.path.realpath(root) + os.sep)


def test_cli_release_dry_run_no_viya(tmp_path, fake_viya):
    root = str(tmp_path / "cc")
    arch = _make_archive(tmp_path, "b2")
    rc = cli.main(["--custom-config-root", root, "release", arch, "--dry-run", "--no-viya"])
    assert rc == 0
    assert fake_viya == []
    assert not os.path.exists(os.path.join(root, "build"))
    assert not os.path.lexists(os.path.join(root, "current"))


def test_cli_release_real_runs_viya_not_dry(tmp_path, fake_viya):
    root = str(tmp_path / "cc")
    arch = _make_archive(tmp_path, "b2")
    rc = cli.main(["--custom-config-root", root, "release", arch])
    assert rc == 0
    assert [c["dry_run"] for c in fake_viya] == [False]
    assert os.path.realpath(os.path.join(root, "current")) == \
        os.path.realpath(os.path.join(root, "build", "b2"))


def test_cli_switch_dry_run_no_disk_changes(tmp_path, fake_viya):
    root = str(tmp_path / "cc")
    _make_build(root, "b1", marker="one")
    _make_build(root, "b2", marker="two")
    s = resolve_settings(custom_config_root=root)
    release.switch_to_build(s, "b1", log=_quiet)
    before = _snapshot(root)

    rc = cli.main(["--custom-config-root", root, "switch", "b2", "--dry-run"])

    assert rc == 0
    assert _snapshot(root) == before
    assert len(fake_viya) == 1
    assert fake_viya[0]["dry_run"] is True
    # Viya dry-run смотрит на конфиг целевой сборки, а не текущей
    assert os.path.realpath(fake_viya[0]["config_path"]) == os.path.realpath(
        os.path.join(root, "build", "b2", "jobs", "config.yaml"))


def test_cli_switch_dry_run_unknown_build(tmp_path, fake_viya):
    root = str(tmp_path / "cc")
    _make_build(root, "b1")
    with pytest.raises(RuntimeError):
        cli.main(["--custom-config-root", root, "switch", "nope", "--dry-run"])
    assert fake_viya == []
