"""
Фикстуры для API-тестов против реального SAS Viya.

Гейт: если нет tests/viya-deploy.local.env (или legacy tests/aml-deploy.local.env) с непустыми реквизитами — все тесты этого каталога
пропускаются (skip), поэтому обычный юнит-прогон и CI остаются зелёными без доступа к Viya.

Безопасность: каждый тест работает в УНИКАЛЬНОЙ scratch-папке /Environment/__aml_deploy_tests_<uid>
и с уникальным именем модуля M_<uid>. Teardown удаляет только объекты этого uid — существующий
контент дев-стенда не трогается. allow_delete_orphans в тестах НЕ используется (он глобальный).
"""
import os
import time
import uuid

import pytest
import requests

from amldeploy.env_file import load_env, viya_connection
from amldeploy.viya import folders, job_requests, scheduler
from amldeploy.viya.client import ViyaClient

_TESTS_DIR = os.path.join(os.path.dirname(__file__), "..")
# новое имя приоритетно; legacy v2 — если нового файла нет
LOCAL_ENV_CANDIDATES = (
    os.path.join(_TESTS_DIR, "viya-deploy.local.env"),
    os.path.join(_TESTS_DIR, "aml-deploy.local.env"),
)


def local_env_path():
    """Путь к локальному env-файлу API-тестов: новое имя приоритетно, legacy — fallback; None, если нет."""
    return next((p for p in LOCAL_ENV_CANDIDATES if os.path.isfile(p)), None)


def _local_env():
    path = local_env_path()
    if path is None:
        return None
    env = load_env(path)
    try:
        viya_connection(env, path=path, log=lambda *_: None)
    except (KeyError, ValueError):
        return None  # реквизиты неполные
    return env


@pytest.fixture(scope="session")
def viya_client():
    env = _local_env()
    if env is None:
        pytest.skip("нет tests/viya-deploy.local.env (или aml-deploy.local.env) с реквизитами Viya — API-тесты пропущены")
    try:
        return ViyaClient.from_env(env)
    except (requests.exceptions.RequestException, RuntimeError) as e:
        pytest.skip(f"Viya недоступен ({e}) — API-тесты пропущены")


@pytest.fixture(scope="session", name="local_env_path")
def local_env_path_fixture(viya_client):
    """Тот же env-файл, по которому создан viya_client (для resolve_settings(env_file=...))."""
    return local_env_path()


@pytest.fixture
def scratch(viya_client):
    uid = uuid.uuid4().hex[:8]
    ctx = {
        "client": viya_client,
        "uid": uid,
        "root_path": f"/Environment/__aml_deploy_tests_{uid}",
        "module": f"M_{uid}",
    }
    try:
        yield ctx
    finally:
        _cleanup(viya_client, ctx["root_path"], ctx["module"])


def _cleanup(client, root_path, module):
    # 1) плоские объекты: наши managed jobRequest'ы этого модуля (+ их расписания)
    try:
        for req in job_requests.find_all_managed(client):
            key = next((p.get("value") for p in (req.get("properties") or [])
                        if p.get("name") == "jobKey"), None)
            if key and key.startswith(f"{module}/"):
                try:
                    scheduler.unschedule(client, req["id"], None, log=lambda *_: None)
                except Exception:
                    pass
                try:
                    job_requests.delete_request(client, req["id"])
                except Exception:
                    pass
    except Exception:
        pass

    # 2) дерево scratch-папки (jobDefinition'ы внутри + подпапки + сама папка)
    try:
        folder = folders.get_folder_by_path(client, root_path)
        if folder:
            _delete_folder_tree(client, f"/folders/folders/{folder['id']}")
    except Exception:
        pass


FOLDER_DELETE_ATTEMPTS = 5
FOLDER_DELETE_PAUSE = 3
_sleep = time.sleep


def _delete_folder_tree(client, folder_uri):
    """Удалить папку со всем содержимым. True — папки больше нет; False — не удалилась (с предупреждением)."""
    try:
        members = folders.get_folder_members(client, folder_uri)
    except Exception:
        members = []
    for m in members:
        uri = m.get("uri", "")
        if "/folders/folders/" in uri:
            _delete_folder_tree(client, uri)
        else:
            try:
                client.delete(uri)
            except Exception:
                pass
    # DELETE папки сразу после удаления её содержимого на стенде иногда не проходит (2026-11-21: пустая
    # LOAD осталась) — повторяем с паузой и сообщаем, если папка так и не удалилась
    for attempt in range(FOLDER_DELETE_ATTEMPTS):
        try:
            client.delete(folder_uri)
        except Exception:
            pass
        try:
            if client.get_json(folder_uri) is None:
                return True
        except Exception:
            pass
        if attempt + 1 < FOLDER_DELETE_ATTEMPTS:
            _sleep(FOLDER_DELETE_PAUSE)
    print(f"[teardown] ВНИМАНИЕ: папка {folder_uri} не удалена за {FOLDER_DELETE_ATTEMPTS} попыток — удалите вручную")
    return False
