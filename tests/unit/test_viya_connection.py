"""Фаза 1, исполнитель A: подключение к Viya (env-ключи VIYA_*, TLS A4, кодирование пароля A5,
таймауты и повторы B3, имя env-файла, флаг --insecure)."""
import base64
import os
import subprocess
import sys
import warnings
from urllib.parse import parse_qs

import pytest
import requests

from amldeploy import env_file
from amldeploy.settings import resolve_settings
from amldeploy.viya import client as client_mod
from amldeploy.viya.client import ViyaClient

URL = "https://viya.example.local"
TOKEN_URL = f"{URL}/SASLogon/oauth/token"
NEW_ENV = {
    "VIYA_URL": URL,
    "VIYA_USER": "u",
    "VIYA_PASSWORD": "p",
}
LEGACY_ENV = {
    "AML_DEPLOY_VIYA_TENANT": "aml3",
    "AML_DEPLOY_VIYA_HOST": "example.local",
    "AML_DEPLOY_VIYA_USER": "lu",
    "AML_DEPLOY_VIYA_PASSWORD": "lp",
}


def _quiet(*_args, **_kwargs):
    pass


class _Log:
    def __init__(self):
        self.lines = []

    def __call__(self, msg=""):
        self.lines.append(str(msg))

    @property
    def text(self):
        return "\n".join(self.lines)


# ---------------------------------------------------------------- env_file.viya_connection

def test_new_keys_with_defaults():
    conn = env_file.viya_connection(dict(NEW_ENV), log=_quiet)
    assert conn.url == URL
    assert conn.user == "u"
    assert conn.password == "p"
    assert conn.client_id == "sas.cli"
    assert conn.client_secret == ""
    assert conn.ca_bundle is None
    assert conn.verify_tls is True
    assert conn.timeout == 60
    assert conn.legacy is False


def test_new_keys_explicit_values():
    env = dict(NEW_ENV, VIYA_URL=URL + "/", VIYA_CLIENT_ID="my.app", VIYA_CLIENT_SECRET="s3",
               VIYA_CA_BUNDLE="/etc/ca.pem", VIYA_VERIFY_TLS="false", VIYA_TIMEOUT="12.5")
    conn = env_file.viya_connection(env, log=_quiet)
    assert conn.url == URL  # хвостовой '/' убран
    assert conn.client_id == "my.app"
    assert conn.client_secret == "s3"
    assert conn.ca_bundle == "/etc/ca.pem"
    assert conn.verify_tls is False
    assert conn.timeout == 12.5


@pytest.mark.parametrize("raw,expected", [
    ("true", True), ("TRUE", True), ("1", True), ("yes", True), ("Yes", True),
    ("false", False), ("False", False), ("0", False), ("no", False), ("", True),
])
def test_verify_tls_values(raw, expected):
    conn = env_file.viya_connection(dict(NEW_ENV, VIYA_VERIFY_TLS=raw), log=_quiet)
    assert conn.verify_tls is expected


@pytest.mark.parametrize("raw", ["off", "nope", "2", "tru"])
def test_verify_tls_invalid_raises(raw):
    with pytest.raises(ValueError, match="VIYA_VERIFY_TLS"):
        env_file.viya_connection(dict(NEW_ENV, VIYA_VERIFY_TLS=raw), log=_quiet)


@pytest.mark.parametrize("raw", ["abc", "0", "-5"])
def test_timeout_invalid_raises(raw):
    with pytest.raises(ValueError, match="VIYA_TIMEOUT"):
        env_file.viya_connection(dict(NEW_ENV, VIYA_TIMEOUT=raw), log=_quiet)


@pytest.mark.parametrize("raw", ["viya.example.local", "ftp://viya", "https://"])
def test_url_requires_http_scheme(raw):
    with pytest.raises(ValueError, match="VIYA_URL"):
        env_file.viya_connection(dict(NEW_ENV, VIYA_URL=raw), log=_quiet)


def test_http_url_allowed():
    conn = env_file.viya_connection(dict(NEW_ENV, VIYA_URL="http://viya:8080/"), log=_quiet)
    assert conn.url == "http://viya:8080"


def test_new_keys_require_user_and_password():
    env = dict(NEW_ENV)
    del env["VIYA_PASSWORD"]
    with pytest.raises(KeyError, match="VIYA_PASSWORD"):
        env_file.viya_connection(env, log=_quiet)
    with pytest.raises(ValueError, match="VIYA_USER"):
        env_file.viya_connection(dict(NEW_ENV, VIYA_USER=""), log=_quiet)


def test_legacy_keys_build_url_and_warn():
    log = _Log()
    conn = env_file.viya_connection(dict(LEGACY_ENV), log=log)
    assert conn.url == "https://aml3.example.local"
    assert (conn.user, conn.password) == ("lu", "lp")
    assert conn.legacy is True
    # TLS по умолчанию включён и для legacy-файла
    assert conn.verify_tls is True
    assert "VIYA_URL" in log.text and "VIYA_CA_BUNDLE" in log.text


def test_legacy_keys_combine_with_new_tls_keys():
    env = dict(LEGACY_ENV, VIYA_CA_BUNDLE="/etc/ca.pem", VIYA_TIMEOUT="5")
    conn = env_file.viya_connection(env, log=_quiet)
    assert conn.ca_bundle == "/etc/ca.pem"
    assert conn.timeout == 5


def test_new_url_wins_over_legacy():
    log = _Log()
    conn = env_file.viya_connection(dict(LEGACY_ENV, **NEW_ENV), log=log)
    assert conn.url == URL and conn.user == "u" and conn.legacy is False


def test_no_url_and_no_legacy_raises():
    with pytest.raises(KeyError, match="VIYA_URL"):
        env_file.viya_connection({"VIYA_USER": "u", "VIYA_PASSWORD": "p"}, log=_quiet)


# ---------------------------------------------------------------- client: токен (A5) и TLS (A4)

def _token_ok(requests_mock):
    requests_mock.post(TOKEN_URL, json={"access_token": "tok"})


def test_password_with_special_chars_is_form_encoded(requests_mock):
    _token_ok(requests_mock)
    password = "a&b=c+d%e#f g"
    ViyaClient.from_env(dict(NEW_ENV, VIYA_PASSWORD=password), log=_quiet)
    req = requests_mock.last_request
    assert req.headers["Content-Type"] == "application/x-www-form-urlencoded"
    form = parse_qs(req.text, keep_blank_values=True, strict_parsing=True)
    assert form == {"grant_type": ["password"], "username": ["u"], "password": [password]}


def test_token_basic_auth_from_env(requests_mock):
    _token_ok(requests_mock)
    ViyaClient.from_env(dict(NEW_ENV, VIYA_CLIENT_ID="my.app", VIYA_CLIENT_SECRET="s3"), log=_quiet)
    auth = requests_mock.last_request.headers["Authorization"]
    assert auth == "Basic " + base64.b64encode(b"my.app:s3").decode()


def test_token_basic_auth_default_sas_cli(requests_mock):
    _token_ok(requests_mock)
    ViyaClient.from_env(dict(NEW_ENV), log=_quiet)
    auth = requests_mock.last_request.headers["Authorization"]
    assert auth == "Basic " + base64.b64encode(b"sas.cli:").decode()


def test_verify_enabled_by_default(requests_mock):
    _token_ok(requests_mock)
    log = _Log()
    client = ViyaClient.from_env(dict(NEW_ENV), log=log)
    assert client.session.verify is True
    assert requests_mock.last_request.verify is True
    assert "TLS" not in log.text


def test_verify_uses_ca_bundle(requests_mock, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("dummy", encoding="utf-8")
    _token_ok(requests_mock)
    client = ViyaClient.from_env(dict(NEW_ENV, VIYA_CA_BUNDLE=str(ca)), log=_quiet)
    assert client.session.verify == str(ca)
    assert requests_mock.last_request.verify == str(ca)


def test_missing_ca_bundle_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError, match="VIYA_CA_BUNDLE"):
        ViyaClient.from_env(dict(NEW_ENV, VIYA_CA_BUNDLE=str(tmp_path / "nope.pem")), log=_quiet)


def test_verify_tls_false_disables_with_loud_warning(requests_mock):
    _token_ok(requests_mock)
    log = _Log()
    client = ViyaClient.from_env(dict(NEW_ENV, VIYA_VERIFY_TLS="false"), log=log)
    assert client.session.verify is False
    assert requests_mock.last_request.verify is False
    assert "ВНИМАНИЕ" in log.text and "TLS" in log.text


def test_insecure_flag_overrides_ca_bundle(requests_mock, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("dummy", encoding="utf-8")
    _token_ok(requests_mock)
    log = _Log()
    client = ViyaClient.from_env(dict(NEW_ENV, VIYA_CA_BUNDLE=str(ca)), insecure=True, log=log)
    assert client.session.verify is False
    assert "--insecure" in log.text


def test_no_global_insecure_warning_filter():
    # Отдельный интерпретатор: pytest-конфиг проекта сам добавляет фильтры предупреждений.
    code = (
        "import warnings, urllib3\n"
        "import amldeploy.viya.client, amldeploy.viya.deploy\n"
        "bad = [f for f in warnings.filters if f[0] == 'ignore' and f[2] is not None\n"
        "       and issubclass(urllib3.exceptions.InsecureRequestWarning, f[2])\n"
        "       and f[2] is not Warning]\n"
        "print(bad)\n"
    )
    src = os.path.join(os.path.dirname(__file__), "..", "..", "src")
    env = dict(os.environ, PYTHONPATH=os.path.abspath(src), PYTHONWARNINGS="")
    out = subprocess.run([sys.executable, "-c", code], env=env, check=True,
                         stdout=subprocess.PIPE, universal_newlines=True).stdout
    assert out.strip() == "[]", "глобальный disable_warnings(InsecureRequestWarning) запрещён (A4): " + out


def test_insecure_warning_suppressed_only_inside_session(monkeypatch):
    import urllib3
    from amldeploy.viya.client import _Session

    def noisy_request(self, *args, **kwargs):
        warnings.warn("unverified", urllib3.exceptions.InsecureRequestWarning)
        return "resp"

    monkeypatch.setattr(requests.Session, "request", noisy_request)
    with warnings.catch_warnings(record=True) as rec:
        warnings.simplefilter("always")
        insecure = _Session()
        insecure.verify = False
        assert insecure.request("GET", "https://x") == "resp"
        assert rec == []  # внутри небезопасной сессии подавлено
        secure = _Session()
        assert secure.request("GET", "https://x") == "resp"
        assert len(rec) == 1  # в обычной сессии предупреждение видно
        warnings.warn("after", urllib3.exceptions.InsecureRequestWarning)
        assert len(rec) == 2  # и после запроса фильтр не остался глобально


def test_ssl_error_on_token_gives_hint(requests_mock):
    requests_mock.post(TOKEN_URL, exc=requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED"))
    with pytest.raises(RuntimeError) as exc_info:
        ViyaClient.from_env(dict(NEW_ENV), log=_quiet)
    msg = str(exc_info.value)
    assert "VIYA_CA_BUNDLE" in msg and "VIYA_VERIFY_TLS=false" in msg and "--insecure" in msg
    assert requests_mock.call_count == 1  # SSL-ошибка не повторяется


# ---------------------------------------------------------------- B3: таймауты и повторы

@pytest.fixture
def no_sleep(monkeypatch):
    calls = []
    monkeypatch.setattr(client_mod, "_sleep", calls.append)
    return calls


def test_timeout_passed_to_every_request(requests_mock):
    _token_ok(requests_mock)
    client = ViyaClient.from_env(dict(NEW_ENV, VIYA_TIMEOUT="7"), log=_quiet)
    assert requests_mock.last_request.timeout == 7
    requests_mock.get(f"{URL}/a", json={"ok": 1})
    requests_mock.get(f"{URL}/b", json={"items": [], "links": []})
    requests_mock.post(f"{URL}/c", json={})
    requests_mock.put(f"{URL}/d", json={})
    requests_mock.delete(f"{URL}/e", status_code=204)
    client.get_json("/a")
    client.get_json_with_etag("/a")
    client.get_all_items("/b")
    client.post_json("/c", {})
    client.put_json("/d", {}, "etag")
    client.delete("/e")
    assert requests_mock.call_count == 7
    assert all(r.timeout == 7 for r in requests_mock.request_history)


def test_default_timeout_is_60(requests_mock):
    _token_ok(requests_mock)
    ViyaClient.from_env(dict(NEW_ENV), log=_quiet)
    assert requests_mock.last_request.timeout == 60


def test_token_retried_on_5xx(requests_mock, no_sleep):
    requests_mock.post(TOKEN_URL, [
        {"status_code": 503}, {"status_code": 502}, {"json": {"access_token": "tok"}},
    ])
    client = ViyaClient.from_env(dict(NEW_ENV), log=_quiet)
    assert client.token == "tok"
    assert requests_mock.call_count == 3
    assert len(no_sleep) == 2 and no_sleep[0] > 0


def test_token_retried_on_connection_error(requests_mock, no_sleep):
    requests_mock.post(TOKEN_URL, [
        {"exc": requests.exceptions.ConnectionError("refused")}, {"json": {"access_token": "tok"}},
    ])
    assert ViyaClient.from_env(dict(NEW_ENV), log=_quiet).token == "tok"
    assert requests_mock.call_count == 2


def test_token_retries_exhausted(requests_mock, no_sleep):
    requests_mock.post(TOKEN_URL, status_code=504)
    with pytest.raises(requests.exceptions.HTTPError):
        ViyaClient.from_env(dict(NEW_ENV), log=_quiet)
    assert requests_mock.call_count == 4  # 1 попытка + 3 повтора


def test_token_not_retried_on_401(requests_mock, no_sleep):
    requests_mock.post(TOKEN_URL, status_code=401)
    with pytest.raises(requests.exceptions.HTTPError):
        ViyaClient.from_env(dict(NEW_ENV), log=_quiet)
    assert requests_mock.call_count == 1


def test_session_retry_policy_only_get(requests_mock):
    _token_ok(requests_mock)
    client = ViyaClient.from_env(dict(NEW_ENV), log=_quiet)
    for prefix in ("https://", "http://"):
        retry = client.session.get_adapter(prefix + "viya.example.local").max_retries
        assert retry.total == 3
        assert retry.backoff_factor > 0
        assert set(retry.status_forcelist) == {502, 503, 504}
        assert set(m.upper() for m in retry.allowed_methods) == {"GET"}
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            assert not retry._is_method_retryable(method)


def test_api_post_not_retried(requests_mock):
    _token_ok(requests_mock)
    client = ViyaClient.from_env(dict(NEW_ENV), log=_quiet)
    requests_mock.post(f"{URL}/c", [{"status_code": 503}, {"json": {}}])
    with pytest.raises(requests.exceptions.HTTPError):
        client.post_json("/c", {})
    assert len([r for r in requests_mock.request_history if r.url.endswith("/c")]) == 1


# ---------------------------------------------------------------- settings: имя env-файла и insecure

def test_env_file_default_new_name(tmp_path):
    s = resolve_settings(custom_config_root=str(tmp_path))
    assert s.env_file_path == os.path.join(str(tmp_path), "viya-deploy.env")


def test_env_file_falls_back_to_legacy_name(tmp_path):
    (tmp_path / "aml-deploy.env").write_text("", encoding="utf-8")
    s = resolve_settings(custom_config_root=str(tmp_path))
    assert s.env_file_path == os.path.join(str(tmp_path), "aml-deploy.env")


def test_env_file_new_name_wins_when_both_exist(tmp_path):
    (tmp_path / "aml-deploy.env").write_text("", encoding="utf-8")
    (tmp_path / "viya-deploy.env").write_text("", encoding="utf-8")
    s = resolve_settings(custom_config_root=str(tmp_path))
    assert s.env_file_path == os.path.join(str(tmp_path), "viya-deploy.env")


def test_settings_insecure_default_and_explicit(tmp_path):
    assert resolve_settings(custom_config_root=str(tmp_path)).insecure is False
    assert resolve_settings(custom_config_root=str(tmp_path), insecure=True).insecure is True


# ---------------------------------------------------------------- CLI и deploy.run

def test_cli_insecure_flag():
    from amldeploy.cli import build_parser
    assert build_parser().parse_args(["--insecure", "list"]).insecure is True
    assert build_parser().parse_args(["list"]).insecure is False


def test_cli_passes_insecure_to_settings(monkeypatch, tmp_path):
    from amldeploy import cli
    captured = {}

    def fake_resolve(custom_config_root=None, env_file=None, insecure=False):
        captured["insecure"] = insecure
        return resolve_settings(custom_config_root, env_file, insecure=insecure)

    monkeypatch.setattr(cli, "resolve_settings", fake_resolve)
    monkeypatch.setattr(cli.release_mod, "list_builds", lambda settings: None)
    assert cli.main(["--custom-config-root", str(tmp_path), "--insecure", "list"]) == 0
    assert captured["insecure"] is True


class _Stop(Exception):
    pass


@pytest.mark.parametrize("settings_insecure,arg,expected", [
    (False, False, False), (True, False, True), (False, True, True),
])
def test_deploy_run_passes_insecure(monkeypatch, tmp_path, settings_insecure, arg, expected):
    from amldeploy.viya import deploy as deploy_mod
    env = tmp_path / "viya-deploy.env"
    env.write_text("VIYA_URL=https://v\nVIYA_USER=u\nVIYA_PASSWORD=p\n", encoding="utf-8")
    settings = resolve_settings(custom_config_root=str(tmp_path), insecure=settings_insecure)
    captured = {}

    def fake_from_env(env_values, insecure=False, log=print):
        captured["insecure"] = insecure
        captured["url"] = env_values.get("VIYA_URL")
        raise _Stop()

    monkeypatch.setattr(deploy_mod, "load_and_validate", lambda *a, **k: {"root_folder_path": "/x", "modules": []})
    monkeypatch.setattr(deploy_mod.ViyaClient, "from_env", staticmethod(fake_from_env))
    with pytest.raises(_Stop):
        deploy_mod.run(settings, insecure=arg, log=_quiet, config_path="c", schema_path="s")
    assert captured == {"insecure": expected, "url": "https://v"}
