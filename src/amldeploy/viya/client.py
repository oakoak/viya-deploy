"""
SAS Viya REST-клиент: авторизация (OAuth password grant) + HTTP-хелперы с пагинацией по links.next.

Инициализация ленивая: клиент создаётся только когда команда реально идёт в Viya
(deploy / release / switch без --no-viya). Импорт модуля сайд-эффектов не имеет.

API-запросы идут через один requests.Session (пул соединений, verify, повторы); получение токена —
через его копию без urllib3 Retry (см. _token_session).
- TLS (A4): проверка включена по умолчанию; VIYA_CA_BUNDLE задаёт свой CA; отключается только явно
  (VIYA_VERIFY_TLS=false или --insecure) с громким предупреждением. Глобального
  urllib3.disable_warnings нет: InsecureRequestWarning подавляется только внутри запросов этой
  сессии, когда проверка отключена явно. verify берётся только из сессии: REQUESTS_CA_BUNDLE /
  CURL_CA_BUNDLE окружения его не перекрывают (прокси из окружения работают как обычно).
- Токен (A5): форма передаётся через data=dict, поэтому пароль с & = + % # кодируется корректно.
  client_id/secret — из env (дефолт env_file.DEFAULT_CLIENT_ID, без секрета), Basic-авторизация.
- Сеть (B3): таймаут VIYA_TIMEOUT на каждый запрос. Повторы (3, экспоненциальная пауза) при ошибках
  соединения и 502/503/504 — для GET (urllib3 Retry на адаптере) и для получения токена (только цикл
  в fetch_token, итого не более 4 попыток). API-запросы POST/PUT/DELETE при ответах сервера
  (включая 5xx) не повторяются; при ошибке УСТАНОВКИ соединения (запрос ещё не отправлен) urllib3
  повторяет любой метод — это безопасно.
"""
import base64
import os
import time
import warnings

import requests
import urllib3
from requests.adapters import HTTPAdapter
from requests.sessions import merge_setting
from urllib3.util.retry import Retry

from amldeploy.env_file import KEY_VIYA_CA_BUNDLE, KEY_VIYA_VERIFY_TLS, viya_connection

_ACCEPT = "application/json, application/vnd.sas.job.definition+json"

RETRY_TOTAL = 3
RETRY_BACKOFF = 0.5
RETRY_STATUSES = (502, 503, 504)
_sleep = time.sleep  # подменяется в тестах


class _Session(requests.Session):
    """Session, которая:
    - берёт verify только из себя (или из явного verify= запроса), но не из окружения: requests при
      trust_env подставляет REQUESTS_CA_BUNDLE/CURL_CA_BUNDLE поверх session.verify, и тогда
      VIYA_CA_BUNDLE, VIYA_VERIFY_TLS=false и --insecure молча игнорировались бы. Прокси, .netrc и
      прочие настройки окружения по-прежнему применяются;
    - при отключённой проверке TLS подавляет InsecureRequestWarning только на время своих запросов
      (а не глобально на весь процесс)."""

    def merge_environment_settings(self, url, proxies, stream, verify, cert):
        settings = super().merge_environment_settings(url, proxies, stream, verify, cert)
        settings["verify"] = merge_setting(verify, self.verify)
        return settings

    def request(self, *args, **kwargs):
        if self.verify is False:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
                return super().request(*args, **kwargs)
        return super().request(*args, **kwargs)


def _make_retry():
    return Retry(
        total=RETRY_TOTAL,
        backoff_factor=RETRY_BACKOFF,
        status_forcelist=RETRY_STATUSES,
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,  # после исчерпания вернуть последний ответ -> raise_for_status
    )


def _resolve_verify(conn, insecure, log):
    if insecure or not conn.verify_tls:
        reason = "флаг --insecure" if insecure else f"{KEY_VIYA_VERIFY_TLS}=false"
        log("!" * 78)
        log(f"[tls] ВНИМАНИЕ: проверка TLS-сертификата Viya ОТКЛЮЧЕНА ({reason}). Пароль и токен уходят")
        log(f"[tls] по каналу без проверки подлинности сервера. Используйте {KEY_VIYA_CA_BUNDLE}=<путь к CA>.")
        if conn.ca_bundle:
            log(f"[tls] {KEY_VIYA_CA_BUNDLE} задан, но игнорируется.")
        log("!" * 78)
        return False
    if conn.ca_bundle:
        if not os.path.exists(conn.ca_bundle):
            raise FileNotFoundError(f"{KEY_VIYA_CA_BUNDLE}: файл/каталог CA не найден: {conn.ca_bundle}")
        return conn.ca_bundle
    return True


def _mount(session, retries):
    adapter = HTTPAdapter(max_retries=retries)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def build_session(verify):
    session = _Session()
    session.verify = verify
    return _mount(session, _make_retry())


def _token_session(session):
    """Та же конфигурация (verify, cert, proxies, trust_env), но адаптер без urllib3 Retry: повторы
    получения токена делает только цикл fetch_token, иначе попытки перемножались бы (до 16)."""
    token_session = _Session()
    token_session.verify = session.verify
    token_session.cert = session.cert
    token_session.proxies = dict(session.proxies)
    token_session.trust_env = session.trust_env
    return _mount(token_session, 0)  # requests: Retry(0, read=False) — без повторов


def fetch_token(conn, session):
    """OAuth password grant. Не более 1 + RETRY_TOTAL попыток при ошибке соединения/таймауте и
    502/503/504 (повторы только здесь, адаптер токен-запроса без Retry); SSL-ошибка — с подсказкой."""
    basic = base64.b64encode(f"{conn.client_id}:{conn.client_secret}".encode("utf-8")).decode("ascii")
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Authorization": f"Basic {basic}",
        "Accept": "application/json",
    }
    data = {"grant_type": "password", "username": conn.user, "password": conn.password}
    url = f"{conn.url}/SASLogon/oauth/token"
    with _token_session(session) as token_session:
        return _fetch_token_loop(conn, token_session, url, headers, data)


def _fetch_token_loop(conn, token_session, url, headers, data):
    attempt = 0
    while True:
        try:
            resp = token_session.post(url, headers=headers, data=data, timeout=conn.timeout)
        except requests.exceptions.SSLError as e:
            raise RuntimeError(
                f"Ошибка TLS при подключении к {conn.url}: {e}. Сертификат Viya не прошёл проверку. "
                f"Укажите CA в {KEY_VIYA_CA_BUNDLE}=<путь к PEM> в env-файле; отключить проверку "
                f"(небезопасно) можно через {KEY_VIYA_VERIFY_TLS}=false или флаг --insecure."
            ) from e
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            if attempt >= RETRY_TOTAL:
                raise
        else:
            if resp.status_code not in RETRY_STATUSES or attempt >= RETRY_TOTAL:
                resp.raise_for_status()
                return resp.json()["access_token"]
        _sleep(RETRY_BACKOFF * (2 ** attempt))
        attempt += 1


class ViyaClient:
    def __init__(self, host, session, token, timeout=60):
        self.host = host
        self.session = session
        self.token = token
        self.timeout = timeout

    @classmethod
    def from_env(cls, env, insecure=False, log=print):
        """env — разобранный env-файл (load_env). insecure=True (флаг --insecure) отключает проверку TLS."""
        conn = viya_connection(env, log=log)
        session = build_session(_resolve_verify(conn, insecure, log))
        token = fetch_token(conn, session)
        return cls(conn.url, session, token, timeout=conn.timeout)

    def _headers(self, extra=None):
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
            "Accept": _ACCEPT,
        }
        if extra:
            headers.update(extra)
        return headers

    def get_json(self, uri, params=None, extra_headers=None):
        """GET по абсолютному uri (относительно host). Возвращает None на 404."""
        resp = self.session.get(f"{self.host}{uri}", params=params, headers=self._headers(extra_headers),
                                timeout=self.timeout)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def get_json_with_etag(self, uri):
        resp = self.session.get(f"{self.host}{uri}", headers=self._headers(), timeout=self.timeout)
        if resp.status_code == 404:
            return None, None
        resp.raise_for_status()
        return resp.json(), resp.headers.get("ETag")

    def post_json(self, uri, payload, params=None, extra_headers=None):
        resp = self.session.post(f"{self.host}{uri}", params=params, json=payload, headers=self._headers(extra_headers),
                                 timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def put_json(self, uri, payload, etag):
        resp = self.session.put(f"{self.host}{uri}", json=payload, headers=self._headers({"If-Match": etag}),
                                timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def delete(self, uri):
        """DELETE по абсолютному uri. True, если удалён или его уже не было (404)."""
        resp = self.session.delete(f"{self.host}{uri}", headers=self._headers(), timeout=self.timeout)
        if resp.status_code in (204, 200, 404):
            return True
        resp.raise_for_status()
        return True

    def get_all_items(self, uri, params=None):
        """Собрать все items коллекции, следуя links.next (не полагаясь на один большой limit)."""
        items = []
        params = dict(params or {})
        params.setdefault("limit", 100)
        next_uri = uri
        next_params = params
        while next_uri is not None:
            resp = self.session.get(f"{self.host}{next_uri}", params=next_params, headers=self._headers(),
                                    timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
            items.extend(data.get("items", []))
            next_uri = None
            for link in data.get("links", []):
                if link.get("rel") == "next":
                    next_uri = link["uri"]
            next_params = None  # next-ссылка уже содержит start/limit
        return items
