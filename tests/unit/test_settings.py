import os

import pytest

from amldeploy import legacy
from amldeploy.settings import resolve_settings


def test_default_paths_relative_to_root(tmp_path):
    root = str(tmp_path / "custom_config")
    s = resolve_settings(custom_config_root=root)
    assert s.env_file_path == os.path.join(s.root, "viya-deploy.env")
    assert s.build_root == os.path.join(s.root, "build")
    # env/ и jobs/ читаются через единый симлинк current -> build/<name>
    assert s.current_link == os.path.join(s.root, "current")
    assert s.env_path == os.path.join(s.root, "current", "env")
    assert s.jobs_path == os.path.join(s.root, "current", "jobs")
    assert s.logs_dir == os.path.join(s.root, "logs")
    assert s.audit_log_path == os.path.join(s.root, "logs", "deploy.log")


def test_no_hardcoded_jobs_config_paths(tmp_path):
    # путь к jobs-конфигу и схеме задаёт deploy.yaml сборки (project_config), а не settings
    s = resolve_settings(custom_config_root=str(tmp_path))
    assert not hasattr(s, "jobs_config_path")
    assert not hasattr(s, "jobs_schema_path")


def test_audit_log_legacy_name_kept_if_exists(tmp_path):
    # legacy v2: если на сервере уже пишется logs/aml_deploy.log — продолжаем писать в него
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / legacy.AUDIT_LOG_NAME).write_text("old\n", encoding="utf-8")
    s = resolve_settings(custom_config_root=str(tmp_path))
    assert s.audit_log_path == os.path.join(str(tmp_path), "logs", "aml_deploy.log")


def test_audit_log_new_name_wins_if_both_exist(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "aml_deploy.log").write_text("old\n", encoding="utf-8")
    (logs / "deploy.log").write_text("new\n", encoding="utf-8")
    s = resolve_settings(custom_config_root=str(tmp_path))
    assert s.audit_log_path == os.path.join(str(tmp_path), "logs", "deploy.log")


def test_legacy_file_names_live_in_legacy_module():
    assert legacy.ENV_FILE_NAME == "aml-deploy.env"
    assert legacy.AUDIT_LOG_NAME == "aml_deploy.log"


def test_env_file_override(tmp_path):
    root = str(tmp_path / "custom_config")
    override = str(tmp_path / "local" / "viya-deploy.local.env")
    s = resolve_settings(custom_config_root=root, env_file=override)
    assert s.env_file_path == os.path.abspath(override)
    # остальные пути всё равно от корня
    assert s.build_root == os.path.join(s.root, "build")


def test_default_root_is_cwd_when_none(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    s = resolve_settings()
    assert s.root == os.path.abspath(str(tmp_path))
