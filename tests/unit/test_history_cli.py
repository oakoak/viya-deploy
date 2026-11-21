"""CLI cleanup-history: разбор аргументов и передача в history.run (метка — из deploy.yaml активной сборки)."""
import pytest

from amldeploy import cli
from amldeploy.viya import history


def test_parse_cleanup_history_args():
    a = cli.build_parser().parse_args(["cleanup-history", "--older-than", "P30D", "--limit", "5", "--dry-run"])
    assert (a.command, a.older_than, a.limit, a.dry_run) == ("cleanup-history", "P30D", 5, True)


def test_older_than_is_required(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["cleanup-history"])


def test_common_flags_accepted_after_subcommand_and_before():
    p = cli.build_parser()
    a = p.parse_args(["cleanup-history", "--older-than", "P7D", "--env-file", "/x.env", "--insecure"])
    assert a.env_file == "/x.env" and a.insecure is True
    b = p.parse_args(["--env-file", "/y.env", "--insecure", "cleanup-history", "--older-than", "P7D"])
    assert b.env_file == "/y.env" and b.insecure is True  # значение до команды не затирается дефолтом


def test_bad_duration_rejected_by_parser(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["cleanup-history", "--older-than", "7d"])
    assert "ISO 8601" in capsys.readouterr().err


@pytest.mark.parametrize("bad", ["0", "-3", "x"])
def test_bad_limit_rejected_by_parser(bad):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["cleanup-history", "--older-than", "P7D", "--limit", bad])


@pytest.mark.parametrize("failed, rc", [(0, 0), (2, 1)])
def test_main_calls_history_run(tmp_path, monkeypatch, failed, rc):
    seen = {}

    def fake_run(settings, older_than, limit=None, dry_run=False, managed_by=None, log=print):
        seen.update(root=settings.root, env=settings.env_file_path, insecure=settings.insecure,
                    older_than=older_than, limit=limit, dry_run=dry_run, managed_by=managed_by)
        return history.Result(total=3, planned=3, deleted=3 - failed, failed=failed)

    monkeypatch.setattr(history, "run", fake_run)
    code = cli.main(["--root", str(tmp_path), "cleanup-history", "--older-than", "PT72H", "--limit", "10",
                     "--dry-run", "--env-file", str(tmp_path / "v.env"), "--insecure", "--managed-by", "x_deploy"])
    assert code == rc
    assert seen == {"root": str(tmp_path), "env": str(tmp_path / "v.env"), "insecure": True,
                    "older_than": "PT72H", "limit": 10, "dry_run": True, "managed_by": "x_deploy"}


def test_run_takes_managed_by_from_active_build(tmp_path, monkeypatch):
    from amldeploy.settings import resolve_settings
    build = tmp_path / "build" / "b1"
    build.mkdir(parents=True)
    (build / "deploy.yaml").write_text("managed_by: fraud_deploy\n", encoding="utf-8")
    (tmp_path / "current").symlink_to(build)
    (tmp_path / "viya-deploy.env").write_text("", encoding="utf-8")
    seen = {}
    monkeypatch.setattr(history, "load_env", lambda path: {"path": path})
    monkeypatch.setattr(history.ViyaClient, "from_env",
                        classmethod(lambda cls, env, insecure=False, log=print: ("client", insecure)))

    def fake_cleanup(client, managed_by, older_than, limit=None, dry_run=False, log=print, audit=None, **kw):
        seen.update(client=client, managed_by=managed_by, older_than=older_than, limit=limit, dry_run=dry_run)
        audit("cleanup-history-plan", "OK", "x")
        return history.Result()

    monkeypatch.setattr(history, "cleanup", fake_cleanup)
    history.run(resolve_settings(str(tmp_path), insecure=True), "P7D", limit=3, dry_run=False, log=lambda *a: None)
    assert seen == {"client": ("client", True), "managed_by": "fraud_deploy", "older_than": "P7D",
                    "limit": 3, "dry_run": False}
    assert "cleanup-history-plan" in (tmp_path / "logs" / "deploy.log").read_text(encoding="utf-8")


def _stub_viya(monkeypatch, seen):
    monkeypatch.setattr(history, "load_env", lambda path: {})

    def from_env(cls, env, insecure=False, log=print):
        seen["viya_called"] = True
        return "client"
    monkeypatch.setattr(history.ViyaClient, "from_env", classmethod(from_env))

    def fake_cleanup(client, managed_by, older_than, **kw):
        seen["mb"] = managed_by
        return history.Result()
    monkeypatch.setattr(history, "cleanup", fake_cleanup)


def _settings(root):
    from amldeploy.settings import resolve_settings
    return resolve_settings(str(root))


def test_run_without_current_and_without_flag_fails_before_viya(tmp_path, monkeypatch):
    seen = {}
    _stub_viya(monkeypatch, seen)
    with pytest.raises(history.CleanupError, match="--managed-by"):
        history.run(_settings(tmp_path), "P7D", log=lambda *a: None)
    assert "viya_called" not in seen


def test_run_without_current_uses_explicit_flag(tmp_path, monkeypatch):
    seen = {}
    _stub_viya(monkeypatch, seen)
    history.run(_settings(tmp_path), "P7D", managed_by="fraud_deploy", log=lambda *a: None)
    assert seen["mb"] == "fraud_deploy"


def test_explicit_flag_overrides_deploy_yaml(tmp_path, monkeypatch):
    seen = {}
    _stub_viya(monkeypatch, seen)
    _make_build(tmp_path, "managed_by: fraud_deploy\n")
    history.run(_settings(tmp_path), "P7D", managed_by="other_deploy", log=lambda *a: None)
    assert seen["mb"] == "other_deploy"


def test_run_v2_build_without_deploy_yaml_warns_and_uses_legacy_label(tmp_path, monkeypatch):
    seen, lines = {}, []
    _stub_viya(monkeypatch, seen)
    _make_build(tmp_path, None)
    history.run(_settings(tmp_path), "P7D", log=lines.append)
    assert seen["mb"] == "deploy_job"
    assert any("ВНИМАНИЕ" in ln and "deploy.yaml" in ln and "deploy_job" in ln for ln in lines)


@pytest.mark.parametrize("bad", ["a'b", "", "-x", "a b"])
def test_bad_managed_by_rejected(tmp_path, monkeypatch, bad):
    seen = {}
    _stub_viya(monkeypatch, seen)
    with pytest.raises(history.CleanupError):
        history.run(_settings(tmp_path), "P7D", managed_by=bad, log=lambda *a: None)
    assert "viya_called" not in seen
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["cleanup-history", "--older-than", "P7D", "--managed-by", bad])


def test_parser_rejects_older_than_below_one_day(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["cleanup-history", "--older-than", "PT12H"])
    assert "P1D" in capsys.readouterr().err


def test_main_reports_cleanup_error_without_traceback(tmp_path, monkeypatch, capsys):
    def fake_run(*a, **kw):
        raise history.CleanupStopped("токен истёк: перезапустите", history.Result(deleted=5))
    monkeypatch.setattr(history, "run", fake_run)
    assert cli.main(["--root", str(tmp_path), "cleanup-history", "--older-than", "P7D"]) == 1
    assert "перезапустите" in capsys.readouterr().err


def _make_build(root, deploy_yaml, jobs_yaml=None):
    build = root / "build" / "b1"
    build.mkdir(parents=True)
    if deploy_yaml is not None:
        (build / "deploy.yaml").write_text(deploy_yaml, encoding="utf-8")
    if jobs_yaml is not None:
        (build / "jobs").mkdir()
        (build / "jobs" / "config.yaml").write_text(jobs_yaml, encoding="utf-8")
    (root / "current").symlink_to(build)
    return build


JOBS_YAML = """\
version: 3
root_folder_path: /P/Jobs
modules:
  - folder_name: M
    jobs:
      - name: long_kept
        code: "x"
        expires_after: P60D
      - name: plain
        code: "y"
"""


@pytest.mark.parametrize("older_than, expected, unexpected", [
    ("P14D", ["M/long_kept (P60D)", "M/plain (P30D)"], []),
    ("P45D", ["M/long_kept (P60D)"], ["M/plain"]),
    ("P90D", [], ["M/long_kept", "M/plain"]),
])
def test_warns_when_job_retention_longer_than_older_than(tmp_path, monkeypatch, older_than, expected, unexpected):
    seen, lines = {}, []
    _stub_viya(monkeypatch, seen)
    _make_build(tmp_path, "managed_by: fraud_deploy\njob_expires_after: P30D\n", JOBS_YAML)
    history.run(_settings(tmp_path), older_than, log=lines.append)
    warn = [ln for ln in lines if "expires_after" in ln and "ВНИМАНИЕ" in ln]
    if expected:
        assert len(warn) == 1
        for name in expected:
            assert name in warn[0]
        for name in unexpected:
            assert name not in warn[0]
    else:
        assert warn == []
    assert seen["mb"] == "fraud_deploy"


def test_unreadable_jobs_config_does_not_block(tmp_path, monkeypatch):
    seen, lines = {}, []
    _stub_viya(monkeypatch, seen)
    _make_build(tmp_path, "managed_by: fraud_deploy\n", "modules: [: broken")
    history.run(_settings(tmp_path), "P7D", log=lines.append)
    assert seen["mb"] == "fraud_deploy"
