"""Фаза 4: флаги --adopt/--takeover-id в CLI и preflight до переключения current в release/switch."""
import os

import pytest

from amldeploy import archive, cli
from amldeploy.viya import deploy as viya_deploy
from amldeploy.viya.reporting import Report
from fake_viya_load import ENV_TEXT, LOAD_CONFIG, FakeViya, mutations

COMPUTE_CONFIG = """\
version: 3
root_folder_path: /Env
modules:
  - folder_name: C
    jobs:
      - name: job_c
        code: "proc options; run;"
"""


def _archive(tmp_path, config_text, name="rel1"):
    content = tmp_path / ("content-" + name)
    (content / "jobs").mkdir(parents=True)
    (content / "jobs" / "config.yaml").write_text(config_text, encoding="utf-8")
    path = str(tmp_path / f"build-{name}.tar.gz")
    archive.write_archive(path, name, str(content), archive.format_build_info(name, "c1", "2026-01-01T00:00:00Z"))
    return path


def _root(tmp_path):
    root = tmp_path / "custom_config"
    root.mkdir(exist_ok=True)
    (root / "viya-deploy.env").write_text(ENV_TEXT, encoding="utf-8")
    return str(root)


# ---------- разбор флагов ----------

@pytest.mark.parametrize("command", [["deploy"], ["release", "a.tgz"], ["switch", "b1"]])
def test_adopt_and_takeover_flags_are_repeatable(command):
    args = cli.build_parser().parse_args(command + ["--adopt", "M/a", "--adopt", "M/b", "--takeover-id", "x1",
                                                    "--takeover-id", "x2"])
    assert args.adopt == ["M/a", "M/b"]
    assert args.takeover_id == ["x1", "x2"]


def test_flags_default_empty():
    args = cli.build_parser().parse_args(["deploy"])
    assert args.adopt == [] and args.takeover_id == []


def test_deploy_passes_flags_and_preflight_error_is_nonzero(monkeypatch, tmp_path):
    calls = []

    def fake_run(settings, **kw):
        calls.append(kw)
        r = Report()
        r.set_preflight({"errors": ["boom"]})
        return r
    monkeypatch.setattr(viya_deploy, "run", fake_run)
    rc = cli.main(["--root", _root(tmp_path), "deploy", "--adopt", "M/a", "--takeover-id", "x1"])
    assert rc == 1
    assert calls[0]["adopt"] == ["M/a"] and calls[0]["takeover_ids"] == ["x1"]


# ---------- release: preflight до переключения current ----------

def test_release_preflight_error_does_not_switch_current(monkeypatch, tmp_path):
    root = _root(tmp_path)
    calls = []

    def fake_run(settings, **kw):
        calls.append(kw)
        r = Report()
        if kw.get("preflight_only"):
            assert not os.path.lexists(os.path.join(root, "current")), "current переключён до preflight"
            r.set_preflight({"errors": ["caslib missing"]})
        return r
    monkeypatch.setattr(viya_deploy, "run", fake_run)
    rc = cli.main(["--root", root, "release", _archive(tmp_path, LOAD_CONFIG), "--adopt", "LOAD/load_a"])
    assert rc == 1
    assert not os.path.lexists(os.path.join(root, "current"))
    assert len(calls) == 1 and calls[0]["preflight_only"] is True and calls[0]["adopt"] == ["LOAD/load_a"]
    assert calls[0]["build_dir"].endswith(os.path.join("build", "rel1"))
    audit = open(os.path.join(root, "logs", "deploy.log"), encoding="utf-8").read()
    assert "FAIL" in audit and "preflight" in audit.lower()


def test_release_preflight_ok_switches_then_deploys(monkeypatch, tmp_path):
    root = _root(tmp_path)
    calls = []

    def fake_run(settings, **kw):
        calls.append((kw.get("preflight_only", False), os.path.lexists(os.path.join(root, "current"))))
        return Report()
    monkeypatch.setattr(viya_deploy, "run", fake_run)
    rc = cli.main(["--root", root, "release", _archive(tmp_path, LOAD_CONFIG)])
    assert rc == 0
    assert calls == [(True, False), (False, True)]


def test_release_preflight_end_to_end_no_mutations(requests_mock, tmp_path):
    """Настоящий deploy.run на фейке: два CAS-сервера -> preflight падает, current не создан, 0 изменений."""
    root = _root(tmp_path)
    fake = FakeViya().standard()
    fake.add_server("cas-other")
    fake.install(requests_mock)
    rc = cli.main(["--root", root, "release", _archive(tmp_path, LOAD_CONFIG)])
    assert rc == 1
    assert not os.path.lexists(os.path.join(root, "current"))
    assert mutations(requests_mock) == []
    assert os.path.isdir(os.path.join(root, "build", "rel1"))  # сборка распакована, но не активна


def test_release_compute_only_does_not_contact_viya_before_switch(requests_mock, tmp_path):
    root = _root(tmp_path)
    fake = FakeViya()
    fake.install(requests_mock)
    calls = []
    real_run = viya_deploy.run

    def spy(settings, **kw):
        calls.append(len(requests_mock.request_history))
        return real_run(settings, **kw)
    import amldeploy.viya.deploy as mod
    mod_run, mod.run = mod.run, spy
    try:
        rc = cli.main(["--root", root, "release", _archive(tmp_path, COMPUTE_CONFIG), "--no-viya"])
        assert rc == 0 and calls == []  # --no-viya: ни preflight, ни деплоя
        rc = cli.main(["--root", root, "release", _archive(tmp_path, COMPUTE_CONFIG, name="rel2")])
    finally:
        mod.run = mod_run
    assert rc == 0
    assert calls[0] == 0  # preflight-проход без load-джобов в Viya не ходил
    assert os.readlink(os.path.join(root, "current")) == os.path.join("build", "rel2")


def test_switch_preflight_error_does_not_switch(monkeypatch, tmp_path):
    root = _root(tmp_path)
    build = os.path.join(root, "build", "b1", "jobs")
    os.makedirs(build)
    open(os.path.join(build, "config.yaml"), "w", encoding="utf-8").write(LOAD_CONFIG)

    def fake_run(settings, **kw):
        r = Report()
        if kw.get("preflight_only"):
            r.set_preflight({"errors": ["x"]})
        return r
    monkeypatch.setattr(viya_deploy, "run", fake_run)
    assert cli.main(["--root", root, "switch", "b1"]) == 1
    assert not os.path.lexists(os.path.join(root, "current"))
