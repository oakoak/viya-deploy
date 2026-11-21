"""
CRUD jobRequest'ов. jobRequest — обёртка над jobDefinition, необходимая, чтобы job можно было
запускать/ставить на расписание. properties.managedBy + properties.jobKey — наша метка, по которой
отличаем свои объекты от созданных вручную в UI и однозначно связываем с job'ом из конфига
(module/job_name), т.к. на один jobDefinition может существовать много jobRequest.

Значение managedBy — из проектного конфига (deploy.yaml: managed_by), дефолт — legacy-метка v2,
чтобы объекты, созданные инструментом v2, оставались «нашими». Формат jobKey не меняется.

expiresAfter (фаза 1.5) — срок хранения запусков: по завершении запуска Viya ставит ему
expirationTimeStamp = конец + expiresAfter и потом удаляет запуск вместе с логом. Запуски по
расписанию (scheduler -> POST /jobRequests/{id}/jobs без тела) берут срок из jobRequest. При
создании срок кладётся в payload; у существующего jobRequest с другим сроком — PUT с ETag на месте
(ensure_expires): id не меняется, расписание, ссылающееся на jobRequest, не трогается (проба P5).
"""
from amldeploy import legacy, project_config

MANAGED_BY = legacy.MANAGED_BY


def build_job_key(folder_name, job_name):
    return f"{folder_name}/{job_name}"


def _get_property(item, name):
    for prop in item.get("properties") or []:
        if prop.get("name") == name:
            return prop.get("value")
    return None


def find_all_managed(client, managed_by=MANAGED_BY):
    """Все jobRequest'ы, помеченные нашей меткой managedBy (по всему окружению)."""
    return client.get_all_items("/jobExecution/jobRequests", params={"filter": f"eq(properties.managedBy,'{managed_by}')"})


def find_all_by_job_definition_uri(client, job_definition_uri):
    return client.get_all_items("/jobExecution/jobRequests", params={"filter": f"eq(jobDefinitionUri,'{job_definition_uri}')"})


def find_managed_by_key(client, job_key, managed_by=MANAGED_BY):
    """Найти наш jobRequest по составному ключу module/job_name. Ошибка, если найдено больше одного."""
    matches = [i for i in find_all_managed(client, managed_by) if _get_property(i, "jobKey") == job_key]
    if len(matches) > 1:
        raise RuntimeError(f"Найдено более одного управляемого jobRequest с jobKey='{job_key}': {[m['id'] for m in matches]}")
    return matches[0] if matches else None


def request_uri(request_id):
    return f"/jobExecution/jobRequests/{request_id}"


def create(client, name, job_definition_uri, job_key, managed_by=MANAGED_BY, expires_after=None):
    payload = {
        "name": name,
        "jobDefinitionUri": job_definition_uri,
        "properties": [
            {"name": "managedBy", "value": managed_by},
            {"name": "jobKey", "value": job_key},
        ],
    }
    if expires_after is not None:
        payload["expiresAfter"] = expires_after
    return client.post_json("/jobExecution/jobRequests", payload)


def delete_request(client, request_id):
    return client.delete(request_uri(request_id))


def expires_matches(current, expected):
    """Совпадает ли срок: сравниваются длительности (P7D == PT168H), чтобы возможная нормализация
    значения сервером не давала вечного обновления. Нечитаемое/пустое текущее значение — не совпадает."""
    current_seconds = project_config.parse_duration(current)
    return current_seconds is not None and current_seconds == project_config.parse_duration(expected)


def ensure_expires(client, request, expires_after, dry_run=False, log=print):
    """Привести expiresAfter существующего jobRequest к expires_after. Возвращает None (совпадает),
    'expires_updated' (PUT на месте) или 'would_update_expires' (dry-run, изменяющих запросов нет).

    Ошибка (RuntimeError): jobRequest исчез между list и GET (404) или GET не вернул ETag.
    Элемент списка /jobExecution/jobRequests может не содержать expiresAfter — тогда и для PUT
    читается полный объект с ETag (GET допустим и в dry-run)."""
    name = request.get("name")
    if "expiresAfter" in request and expires_matches(request.get("expiresAfter"), expires_after):
        return None
    uri = request_uri(request["id"])
    full, etag = client.get_json_with_etag(uri)
    if full is None:
        raise RuntimeError(f"jobRequest '{name}' (id={request['id']}) не найден при обновлении срока "
                           f"хранения: удалён между чтением списка и GET")
    current = full.get("expiresAfter")
    if expires_matches(current, expires_after):
        return None
    if dry_run:
        log(f"[dry-run] jobRequest '{name}': будет обновлён срок хранения запусков "
            f"expiresAfter {current!r} -> {expires_after!r}")
        return "would_update_expires"
    if not etag:
        raise RuntimeError(f"jobRequest '{name}' (id={request['id']}): Viya не вернула ETag, срок хранения "
                           f"не обновлён (PUT без If-Match не отправляется)")
    updated = dict(full)
    updated["expiresAfter"] = expires_after
    client.put_json(uri, updated, etag)
    log(f"[jobRequest] '{name}': срок хранения запусков expiresAfter {current!r} -> {expires_after!r}")
    return "expires_updated"


def ensure(client, name, job_definition_uri, job_key, dry_run=False, log=print, managed_by=MANAGED_BY,
           expires_after=None):
    """Найти-или-создать наш jobRequest для job'а. Пересоздаёт, если он ссылается на другой jobDefinition.
    Новый jobRequest создаётся с expires_after (если задан); срок существующего приводит ensure_expires."""
    existing = find_managed_by_key(client, job_key, managed_by)
    if existing is not None and existing.get("jobDefinitionUri") == job_definition_uri:
        log(f"[jobRequest] '{name}': уже существует (id={existing['id']})")
        return existing, False

    if dry_run:
        verb = "будет пересоздан (устаревшая ссылка на jobDefinition)" if existing is not None else "будет создан"
        log(f"[dry-run] jobRequest '{name}': {verb}")
        return existing, True

    if existing is not None:
        log(f"[jobRequest] '{name}': ссылается на устаревший jobDefinition, пересоздаю")
        delete_request(client, existing["id"])

    created = create(client, name, job_definition_uri, job_key, managed_by, expires_after=expires_after)
    log(f"[jobRequest] '{name}': создан (id={created['id']})")
    return created, True
