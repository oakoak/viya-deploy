"""Критерий фазы 1: в src/ и bin/ нет захардкоженных привязок к конкретному проекту (AML).

legacy-значения формата v2 допустимы только в amldeploy/legacy.py; sas.cli — только как дефолт
VIYA_CLIENT_ID в env_file.py.
"""
import os
import re

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
LEGACY = os.path.join("src", "amldeploy", "legacy.py")
ENV_FILE = os.path.join("src", "amldeploy", "env_file.py")


def _files():
    for top in ("src", "bin"):
        for dirpath, dirnames, filenames in os.walk(os.path.join(ROOT, top)):
            dirnames[:] = [d for d in dirnames if d != "__pycache__" and not d.endswith(".egg-info")]
            for name in filenames:
                if name.endswith((".pyc", ".config")):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, "r", encoding="utf-8") as f:
                    yield os.path.relpath(path, ROOT), f.read().splitlines()


def _hits(pattern, allowed=()):
    rx = re.compile(pattern)
    return ["{}:{}: {}".format(rel, i, line.strip())
            for rel, lines in _files() if rel not in allowed
            for i, line in enumerate(lines, 1) if rx.search(line)]


@pytest.mark.parametrize("pattern", [r"aml3", r"/opt/sas", r"verify=False", r"deploy/dist"])
def test_forbidden_everywhere(pattern):
    assert _hits(pattern) == []


@pytest.mark.parametrize("pattern", [r"deploy_job", r"AML_DEPLOY_", r"Europe/Moscow", r'\["env", "jobs"\]'])
def test_legacy_values_only_in_legacy_module(pattern):
    assert _hits(pattern, allowed=(LEGACY,)) == []


def test_sas_cli_only_as_client_id_default():
    hits = _hits(r"sas\.cli")
    assert hits and all(h.startswith(ENV_FILE + ":") for h in hits), hits
    assert any('DEFAULT_CLIENT_ID = "sas.cli"' in h for h in hits)
