"""
Разбор env-файла инструмента (KEY=VALUE). Это ОТДЕЛЬНЫЙ файл только для деплой-тулинга
(по умолчанию custom_config/viya-deploy.env, legacy v2 — см. legacy.ENV_FILE_NAME), он не разделяется
с SAS-рантаймом и не зависит от переменных окружения процесса.

Формат:
  - одна пара KEY=VALUE на строку;
  - строки, начинающиеся с '#', и пустые строки — пропускаются;
  - строки без '=' — игнорируются;
  - значение берётся до конца строки (split по первому '='), пробелы по краям обрезаются;
  - '=' внутри значения сохраняется.

Пустое значение (KEY=) ВАЛИДНО и отличается от «ключ отсутствует» (см. require / require_nonempty).

Реквизиты подключения к Viya (viya_connection):
  VIYA_URL            base URL Viya, http(s)://..., хвостовой '/' убирается   (обязателен*)
  VIYA_USER           логин                                                   (обязателен*)
  VIYA_PASSWORD       пароль                                                  (обязателен*)
  VIYA_CLIENT_ID      OAuth client id, дефолт sas.cli
  VIYA_CLIENT_SECRET  OAuth client secret, дефолт пусто
  VIYA_CA_BUNDLE      путь к CA-сертификату(ам) для проверки TLS
  VIYA_VERIFY_TLS     true/false/1/0/yes/no, дефолт true
  VIYA_TIMEOUT        таймаут одного HTTP-запроса, секунды, дефолт 60
Прочие ключи среды:
  VIYA_CAS_SERVER     имя CAS-сервера для load-джобов (serverId casl-определения); не задан —
                      единственный сервер из GET /casManagement/servers, несколько — ошибка preflight
* Если VIYA_URL нет, но есть legacy-ключи v2 (legacy.VIYA_KEYS: tenant/host/user/password), URL строится как
  https://<tenant>.<host>, логин/пароль берутся из legacy-ключей, выводится предупреждение.
"""
import collections
import os

from amldeploy import legacy

# Ключи подключения к Viya
KEY_VIYA_URL = "VIYA_URL"
KEY_VIYA_USER = "VIYA_USER"
KEY_VIYA_PASSWORD = "VIYA_PASSWORD"
KEY_VIYA_CLIENT_ID = "VIYA_CLIENT_ID"
KEY_VIYA_CLIENT_SECRET = "VIYA_CLIENT_SECRET"
KEY_VIYA_CA_BUNDLE = "VIYA_CA_BUNDLE"
KEY_VIYA_VERIFY_TLS = "VIYA_VERIFY_TLS"
KEY_VIYA_TIMEOUT = "VIYA_TIMEOUT"
KEY_VIYA_CAS_SERVER = "VIYA_CAS_SERVER"  # CAS-сервер load-джобов (viya/preflight.py)

DEFAULT_CLIENT_ID = "sas.cli"  # публичный CLI-клиент Viya без секрета
DEFAULT_CLIENT_SECRET = ""
DEFAULT_TIMEOUT = 60

# legacy v2: ключи старого env-файла (определены в amldeploy/legacy.py, здесь — реэкспорт)
LEGACY_KEY_VIYA_TENANT = legacy.KEY_VIYA_TENANT
LEGACY_KEY_VIYA_HOST = legacy.KEY_VIYA_HOST
LEGACY_KEY_VIYA_USER = legacy.KEY_VIYA_USER
LEGACY_KEY_VIYA_PASSWORD = legacy.KEY_VIYA_PASSWORD
LEGACY_VIYA_KEYS = legacy.VIYA_KEYS

_TRUE = ("true", "1", "yes")
_FALSE = ("false", "0", "no")

ViyaConnection = collections.namedtuple("ViyaConnection", [
    "url", "user", "password", "client_id", "client_secret", "ca_bundle", "verify_tls", "timeout", "legacy",
])


def parse_env(text):
    values = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def load_env(path):
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Env-файл инструмента не найден: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return parse_env(f.read())


def require(values, key, path=None):
    """Значение ключа; ошибка только если ключа НЕТ (пустая строка — валидна)."""
    if key not in values:
        where = f" в {path}" if path else ""
        raise KeyError(f"В env-файле не задан обязательный параметр '{key}'{where}")
    return values[key]


def require_nonempty(values, key, path=None):
    """Значение ключа; ошибка если ключа нет ИЛИ значение пустое. Для реквизитов (пароли, хосты)."""
    value = require(values, key, path)
    if value == "":
        where = f" в {path}" if path else ""
        raise ValueError(f"Параметр '{key}' пуст{where}, а требуется непустое значение")
    return value


def _parse_bool(values, key, default):
    raw = values.get(key, "").strip()
    if raw == "":
        return default
    low = raw.lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    raise ValueError(f"Параметр '{key}'='{raw}' не распознан: ожидается true/false (1/0, yes/no)")


def _parse_timeout(values, key, default):
    raw = values.get(key, "").strip()
    if raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"Параметр '{key}'='{raw}' должен быть числом секунд") from None
    if value <= 0:
        raise ValueError(f"Параметр '{key}'='{raw}' должен быть больше нуля")
    return int(value) if value.is_integer() else value


def _normalize_url(raw, key):
    url = raw.strip().rstrip("/")
    scheme, sep, rest = url.partition("://")
    if not sep or scheme.lower() not in ("http", "https") or not rest:
        raise ValueError(f"Параметр '{key}'='{raw}' должен быть URL вида https://host[:port][/path]")
    return url


def viya_connection(values, path=None, log=print):
    """Нормализованные реквизиты подключения к Viya (ViyaConnection) из разобранного env-файла."""
    if KEY_VIYA_URL in values:
        url = _normalize_url(require_nonempty(values, KEY_VIYA_URL, path), KEY_VIYA_URL)
        user = require_nonempty(values, KEY_VIYA_USER, path)
        password = require_nonempty(values, KEY_VIYA_PASSWORD, path)
        legacy = False
    elif LEGACY_KEY_VIYA_TENANT in values or LEGACY_KEY_VIYA_HOST in values:
        # legacy v2: https://<tenant>.<host>
        url = _normalize_url("https://{}.{}".format(
            require_nonempty(values, LEGACY_KEY_VIYA_TENANT, path),
            require_nonempty(values, LEGACY_KEY_VIYA_HOST, path),
        ), LEGACY_KEY_VIYA_HOST)
        user = require_nonempty(values, LEGACY_KEY_VIYA_USER, path)
        password = require_nonempty(values, LEGACY_KEY_VIYA_PASSWORD, path)
        legacy = True
        where = f" ({path})" if path else ""
        log(f"[env] ПРЕДУПРЕЖДЕНИЕ: env-файл в старом формате v2 ({LEGACY_KEY_VIYA_TENANT}/...){where}; URL собран как {url}. "
            f"Перейдите на {KEY_VIYA_URL}/{KEY_VIYA_USER}/{KEY_VIYA_PASSWORD}. Проверка TLS включена: "
            f"если сертификат Viya самоподписанный, укажите {KEY_VIYA_CA_BUNDLE}=<путь к CA>.")
    else:
        where = f" в {path}" if path else ""
        raise KeyError(f"В env-файле не задан '{KEY_VIYA_URL}'{where} "
                       f"(и нет legacy-ключей {LEGACY_KEY_VIYA_TENANT}/{LEGACY_KEY_VIYA_HOST})")

    ca_bundle = values.get(KEY_VIYA_CA_BUNDLE, "").strip() or None
    client_id = values.get(KEY_VIYA_CLIENT_ID, "").strip() or DEFAULT_CLIENT_ID
    client_secret = values.get(KEY_VIYA_CLIENT_SECRET, DEFAULT_CLIENT_SECRET)
    return ViyaConnection(
        url=url, user=user, password=password,
        client_id=client_id, client_secret=client_secret,
        ca_bundle=ca_bundle,
        verify_tls=_parse_bool(values, KEY_VIYA_VERIFY_TLS, True),
        timeout=_parse_timeout(values, KEY_VIYA_TIMEOUT, DEFAULT_TIMEOUT),
        legacy=legacy,
    )
