"""
Пробы P1–P5 для фаз 1.5 и 4 (см. план). ПИШЕТ в Viya: scratch-папка /Environment/__aml_deploy_tests_<uid>,
jobRequest с меткой managedBy=amldeploy_probe, запуски; всё удаляется в конце.

  P1  properties у job definition: POST -> GET -> PUT -> GET, фильтр по properties
  P2  как сервер возвращает параметры casl-определения (нормализация для идемпотентности)
  P3  casl-джоб без serverId (с `session server;` и без)
  P4  PUT Compute -> casl на месте
  P5  expiresAfter: PUT на существующий jobRequest, срок у запуска и файла лога, удаление после истечения;
      PUT expirationTimeStamp файлу лога (запасной вариант housekeeping)
  P6  ручной DELETE запуска — удаляется ли лог; фильтры/сортировка/пагинация /jobExecution/jobs
      (только чтение чужого; удаляются только свои запуски)  -> --only p6

Ответы пишутся в --out (по умолчанию tests/fixtures/viya35/probes), сводка — в stdout.

    python tests/api/phase_probes.py --env-file tests/aml-deploy.local.env --insecure [--p5-wait-min 20]
"""
import argparse
import datetime
import json
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from amldeploy.env_file import load_env  # noqa: E402
from amldeploy.viya import folders  # noqa: E402
from amldeploy.viya.client import ViyaClient  # noqa: E402
from conftest import _delete_folder_tree  # noqa: E402

MANAGED = "amldeploy_probe"
SERVER = "cas-aml3-default"
CASL_OK = 'session server;\nprint "probe ok";\n'
CASL_NO_SESSION = 'print "probe without session";\ntableExists result=r / caslib="Public" name="NO_SUCH";\nprint r;\n'

state = {"out": None, "client": None, "requests": [], "jobs": [], "files": []}


def req(method, uri, body=None, etag=None, params=None, accept="application/json, application/vnd.sas.error+json",
        content_type="application/json"):
    c = state["client"]
    headers = {"Authorization": f"Bearer {c.token}", "Accept": accept}
    if body is not None:
        headers["Content-Type"] = content_type
    if etag:
        headers["If-Match"] = etag
    r = c.session.request(method, f"{c.host}{uri}", json=body, params=params, headers=headers, timeout=c.timeout)
    try:
        data = r.json()
    except ValueError:
        data = r.text
    return r.status_code, data, r.headers


def save(name, data):
    with open(os.path.join(state["out"], f"{name}.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)


def strip(d):
    return {k: v for k, v in d.items() if k != "links"} if isinstance(d, dict) else d


def wait_job(job_id, timeout_s=300):
    deadline = time.time() + timeout_s
    while True:
        _, job, _ = req("GET", f"/jobExecution/jobs/{job_id}")
        if not isinstance(job, dict) or job.get("state") not in ("pending", "running") or time.time() > deadline:
            return job
        time.sleep(3)


def log_text(job):
    loc = job.get("logLocation") if isinstance(job, dict) else None
    if not loc:
        return None
    _, text, _ = req("GET", f"{loc}/content", accept="*/*")
    return text


def run_def(def_uri, arguments=None):
    st, job, _ = req("POST", "/jobExecution/jobs", {"jobDefinitionUri": def_uri, "arguments": arguments or {}})
    if st >= 300:
        return {"submit_status": st, "body": job}
    state["jobs"].append(job["id"])
    job = wait_job(job["id"])
    return {"state": job.get("state"), "error": job.get("error"), "log": (log_text(job) or "")[:1500]}


def casl_def(name, params, code=CASL_OK):
    return {"name": name, "type": "casl", "code": code, "parameters": params}


def param(name, ptype, default):
    return {"version": 1, "name": name, "type": ptype, "defaultValue": default, "label": name, "required": False}


def p1(folder_uri, uid):
    print("\n=== P1 properties у job definition")
    body = {"name": f"p1_{uid}", "type": "Compute", "code": "%put probe;", "parameters": [],
            "properties": [{"name": "managedBy", "value": MANAGED}, {"name": "jobKey", "value": f"PROBE/p1_{uid}"}]}
    st, created, _ = req("POST", "/jobDefinitions/definitions", body, params={"parentFolderUri": folder_uri})
    print("POST", st, "properties в ответе:", created.get("properties") if isinstance(created, dict) else created)
    uri = f"/jobDefinitions/definitions/{created['id']}"
    st, got, h = req("GET", uri)
    save("p1_get_after_post", strip(got))
    print("GET", st, "properties:", got.get("properties"))
    got["properties"] = [{"name": "managedBy", "value": MANAGED}, {"name": "jobKey", "value": f"PROBE/p1_{uid}"},
                         {"name": "loadTemplateVersion", "value": "1"}]
    st, put, _ = req("PUT", uri, got, etag=h.get("ETag"))
    print("PUT", st, put if st >= 300 else "")
    st, got2, _ = req("GET", uri)
    save("p1_get_after_put", strip(got2))
    print("GET после PUT", st, "properties:", got2.get("properties"), "version:", got2.get("version"))
    st, flt, _ = req("GET", "/jobDefinitions/definitions", params={"filter": f"eq(properties.managedBy,'{MANAGED}')"})
    print("filter eq(properties.managedBy)", st, "count:", flt.get("count") if isinstance(flt, dict) else flt)


def p2(folder_uri, uid):
    print("\n=== P2 нормализация параметров casl-определения")
    params = [param("serverId", "CHARACTER", SERVER), param("%VAR-sourceCasLib", "CHARACTER", "ORA_CORE"),
              param("%VAR-sourceTable", "CHARACTER", "FSC_TRANSACTION_STATUS_DIM"),
              param("%VAR-destinationCasLib", "CHARACTER", "Public"),
              param("%VAR-destinationTable", "CHARACTER", f"ZZ_P2_{uid}".upper()), param("%VAR-persist", "NUMERIC", "1")]
    sent = casl_def(f"p2_{uid}", params)
    st, created, _ = req("POST", "/jobDefinitions/definitions", sent, params={"parentFolderUri": folder_uri})
    st, got, _ = req("GET", f"/jobDefinitions/definitions/{created['id']}")
    save("p2_casl_definition_sent", sent)
    save("p2_casl_definition_get", strip(got))
    print("code совпадает:", got.get("code") == sent["code"], "| description:", repr(got.get("description")))
    for s_p, g_p in zip(sent["parameters"], got.get("parameters") or []):
        diff = {k: (s_p.get(k), g_p.get(k)) for k in set(s_p) | set(g_p) if s_p.get(k) != g_p.get(k)}
        print("  ", s_p["name"], "отличия (sent, got):", diff or "нет")
    if len(sent["parameters"]) != len(got.get("parameters") or []):
        print("  !!! число параметров:", len(sent["parameters"]), "->", len(got.get("parameters") or []))


def p3(folder_uri, uid):
    print("\n=== P3 casl без serverId")
    for tag, code in (("with_session", CASL_OK), ("no_session", CASL_NO_SESSION)):
        st, created, _ = req("POST", "/jobDefinitions/definitions", casl_def(f"p3_{tag}_{uid}", [], code),
                             params={"parentFolderUri": folder_uri})
        res = run_def(f"/jobDefinitions/definitions/{created['id']}")
        save(f"p3_{tag}", res)
        print(tag, "->", res.get("state"), res.get("error"), "\n", (res.get("log") or "")[:600])


def p4(folder_uri, uid):
    print("\n=== P4 PUT Compute -> casl")
    st, created, _ = req("POST", "/jobDefinitions/definitions",
                         {"name": f"p4_{uid}", "type": "Compute", "code": "%put probe;", "parameters": []},
                         params={"parentFolderUri": folder_uri})
    uri = f"/jobDefinitions/definitions/{created['id']}"
    st, got, h = req("GET", uri)
    got.update(casl_def(f"p4_{uid}", [param("serverId", "CHARACTER", SERVER)]))
    st, put, _ = req("PUT", uri, got, etag=h.get("ETag"))
    print("PUT", st, put if st >= 300 else "")
    save("p4_put_response", {"status": st, "body": strip(put)})
    st, got2, _ = req("GET", uri)
    print("GET type:", got2.get("type"), "| id тот же:", got2.get("id") == created["id"])
    if got2.get("type") == "casl":
        res = run_def(uri)
        print("запуск ->", res.get("state"), res.get("error"))


def p5(folder_uri, uid, wait_min):
    print("\n=== P5 expiresAfter")
    st, created, _ = req("POST", "/jobDefinitions/definitions",
                         casl_def(f"p5_{uid}", [param("serverId", "CHARACTER", SERVER)]), params={"parentFolderUri": folder_uri})
    def_uri = f"/jobDefinitions/definitions/{created['id']}"
    st, jr, _ = req("POST", "/jobExecution/jobRequests", {
        "name": f"p5_{uid}", "jobDefinitionUri": def_uri,
        "properties": [{"name": "managedBy", "value": MANAGED}, {"name": "jobKey", "value": f"PROBE/p5_{uid}"}]})
    state["requests"].append(jr["id"])
    jr_uri = f"/jobExecution/jobRequests/{jr['id']}"
    st, got, h = req("GET", jr_uri)
    print("jobRequest создан, expiresAfter =", got.get("expiresAfter"))
    got["expiresAfter"] = "PT2M"
    st, put, _ = req("PUT", jr_uri, got, etag=h.get("ETag"))
    st, got2, _ = req("GET", jr_uri)
    save("p5_jobrequest_after_put", strip(got2))
    print("PUT expiresAfter", st, "-> GET expiresAfter =", got2.get("expiresAfter"), "| id тот же:", got2.get("id") == jr["id"])

    st, job, _ = req("POST", f"{jr_uri}/jobs", {})
    job = wait_job(job["id"])
    state["jobs"].append(job["id"])
    log_loc = job.get("logLocation")
    _, logf, _ = req("GET", log_loc) if log_loc else (None, {}, None)
    save("p5_job", strip(job))
    save("p5_log_file", strip(logf))
    print("запуск:", job.get("state"), "| expirationTimeStamp:", job.get("expirationTimeStamp"),
          "| endTimeStamp:", job.get("endTimeStamp"))
    print("файл лога:", log_loc, "| expirationTimeStamp:", (logf or {}).get("expirationTimeStamp"),
          "| parentUri:", (logf or {}).get("parentUri"))

    st, job_b, _ = req("POST", "/jobExecution/jobs", {"jobDefinitionUri": def_uri})
    job_b = wait_job(job_b["id"])
    state["jobs"].append(job_b["id"])
    loc_b = job_b.get("logLocation")
    if loc_b:
        st, fb, hb = req("GET", loc_b)
        exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        fb["expirationTimeStamp"] = exp
        st, put, _ = req("PUT", loc_b, fb, etag=hb.get("ETag"), content_type="application/vnd.sas.file+json")
        st2, fb2, _ = req("GET", loc_b)
        print("P5b PUT expirationTimeStamp файлу лога:", st, "-> GET:", fb2.get("expirationTimeStamp") if isinstance(fb2, dict) else fb2,
              "" if st < 300 else put)

    deadline = time.time() + wait_min * 60
    while time.time() < deadline:
        sj, _, _ = req("GET", f"/jobExecution/jobs/{job['id']}")
        sl, _, _ = req("GET", log_loc) if log_loc else (404, None, None)
        print(f"  {datetime.datetime.now(datetime.timezone.utc):%H:%M:%S}Z запуск HTTP {sj}, лог HTTP {sl}", flush=True)
        if sj == 404 and sl == 404:
            print("P5 итог: запуск и лог удалены автоматически")
            return
        time.sleep(60)
    print(f"P5 итог: за {wait_min} мин запуск/лог не удалены (см. статусы выше)")


def _coll_summary(st, data, own_ids=()):
    """Сводка ответа коллекции без чужих данных: статус, count, ключи элементов, id только своих."""
    if not isinstance(data, dict) or st >= 300:
        msg = data.get("message") if isinstance(data, dict) else str(data)[:300]
        return {"status": st, "error": msg, "errorCode": data.get("errorCode") if isinstance(data, dict) else None}
    items = data.get("items") or []
    return {"status": st, "count": data.get("count"), "start": data.get("start"), "limit": data.get("limit"),
            "n_items": len(items), "item_keys": sorted(items[0].keys()) if items else [],
            "embedded_jobRequest": bool(items and isinstance(items[0].get("jobRequest"), dict)),
            "own_ids": [i.get("id") for i in items if i.get("id") in own_ids],
            "creationTimeStamps": [i.get("creationTimeStamp") for i in items][:20],
            "states": [i.get("state") for i in items][:20],
            "next_link": next((lk.get("uri") for lk in data.get("links") or [] if lk.get("rel") == "next"), None)}


def p6(folder_uri, uid):
    print("\n=== P6 ручной DELETE запуска и лог; фильтры /jobExecution/jobs")
    st, created, _ = req("POST", "/jobDefinitions/definitions",
                         casl_def(f"p6_{uid}", [param("serverId", "CHARACTER", SERVER)]), params={"parentFolderUri": folder_uri})
    def_uri = f"/jobDefinitions/definitions/{created['id']}"
    st, jr, _ = req("POST", "/jobExecution/jobRequests", {
        "name": f"p6_{uid}", "jobDefinitionUri": def_uri,
        "properties": [{"name": "managedBy", "value": MANAGED}, {"name": "jobKey", "value": f"PROBE/p6_{uid}"}]})
    state["requests"].append(jr["id"])
    jr_uri = f"/jobExecution/jobRequests/{jr['id']}"
    jobs = []
    for _ in range(3):
        st, job, _ = req("POST", f"{jr_uri}/jobs", {})
        state["jobs"].append(job["id"])
        job = wait_job(job["id"])
        if job.get("logLocation"):
            state["files"].append((job["logLocation"], job["id"]))
        jobs.append(job)
        time.sleep(1.5)  # разные creationTimeStamp
    own = {j["id"] for j in jobs}
    print("запуски:", [(j["id"], j.get("state"), j.get("creationTimeStamp")) for j in jobs])

    # --- b) фильтры (сначала, пока все 3 запуска живы)
    results = {}

    def coll(tag, params):
        st, data, _ = req("GET", "/jobExecution/jobs", params=params)
        results[tag] = {"params": params, **_coll_summary(st, data, own)}
        r = results[tag]
        print(f"  {tag}: HTTP {st} count={r.get('count')} own={r.get('own_ids')} {r.get('error') or ''}")
        return data

    t_mid = jobs[1]["creationTimeStamp"]
    coll("no_filter_limit1", {"limit": 1})
    coll("lt_creation_mid", {"filter": f"and(lt(creationTimeStamp,'{t_mid}'),eq(jobRequest.id,'{jr['id']}'))", "limit": 10})
    coll("lt_creation_only", {"filter": f"lt(creationTimeStamp,'2020-01-01T00:00:00.000Z')", "limit": 1})
    coll("lt_creation_now", {"filter": f"lt(creationTimeStamp,'{t_mid}')", "limit": 1})
    for tag, flt in (
            ("eq_jobRequest_properties_managedBy", f"eq(jobRequest.properties.managedBy,'{MANAGED}')"),
            ("eq_properties_managedBy", f"eq(properties.managedBy,'{MANAGED}')"),
            ("eq_jobRequest_id", f"eq(jobRequest.id,'{jr['id']}')"),
            ("eq_jobRequest_name", f"eq(jobRequest.name,'p6_{uid}')"),
            ("eq_jobRequestId", f"eq(jobRequestId,'{jr['id']}')"),
            ("eq_jobRequestUri", f"eq(jobRequestUri,'{jr_uri}')"),
            ("eq_jobRequest_jobDefinitionUri", f"eq(jobRequest.jobDefinitionUri,'{def_uri}')"),
            ("eq_jobDefinitionUri", f"eq(jobDefinitionUri,'{def_uri}')"),
            ("eq_createdBy", f"eq(createdBy,'{jobs[0].get('createdBy')}')"),
            ("eq_state", "eq(state,'completed')"),
            ("in_state", "in(state,'pending','running')"),
            ("eq_id", f"eq(id,'{jobs[0]['id']}')"),
    ):
        coll(tag, {"filter": flt, "limit": 10 if "managedBy" in tag or "jobRequest" in tag or tag == "eq_id" else 1})
    coll("sort_asc_limit2", {"sortBy": "creationTimeStamp:ascending", "limit": 2,
                             "filter": f"eq(jobRequest.id,'{jr['id']}')"})
    coll("sort_desc_limit2", {"sortBy": "creationTimeStamp:descending", "limit": 2,
                              "filter": f"eq(jobRequest.id,'{jr['id']}')"})
    coll("page_start1_limit1", {"sortBy": "creationTimeStamp:ascending", "start": 1, "limit": 1,
                                "filter": f"eq(jobRequest.id,'{jr['id']}')"})
    coll("sort_global_asc_limit1", {"sortBy": "creationTimeStamp:ascending", "limit": 1})
    t_last = jobs[2]["creationTimeStamp"]
    cleanup_flt = (f"and(eq(jobRequest.properties.managedBy,'{MANAGED}'),lt(creationTimeStamp,'{t_last}'),"
                   "not(in(state,'pending','running')))")
    page = coll("cleanup_filter_asc_limit1", {"filter": cleanup_flt, "sortBy": "creationTimeStamp:ascending", "limit": 1})
    save("p6_jobs_page", page)  # сырая страница коллекции (только наш запуск) — фикстура для unit-тестов
    coll("cleanup_filter_start1", {"filter": cleanup_flt, "sortBy": "creationTimeStamp:ascending", "start": 1, "limit": 1})
    coll("terminal_states_in", {"filter": f"and(eq(jobRequest.id,'{jr['id']}'),in(state,'completed','failed','canceled'))",
                                "limit": 10})
    coll("count_deploy_job_running", {"filter": "and(eq(jobRequest.properties.managedBy,'deploy_job'),"
                                                "in(state,'pending','running'))", "limit": 1})
    coll("count_deploy_job_before_2026-09-01", {
        "filter": "and(eq(jobRequest.properties.managedBy,'deploy_job'),lt(creationTimeStamp,'2026-09-01T00:00:00.000Z'),"
                  "not(in(state,'pending','running')))", "limit": 1})
    for tag, flt in (("count_deploy_job_jobRequest_properties", "eq(jobRequest.properties.managedBy,'deploy_job')"),
                     ("count_deploy_job_properties", "eq(properties.managedBy,'deploy_job')")):
        coll(tag, {"filter": flt, "limit": 1})
    # если фильтр по встроенной метке не работает — сколько у нас jobRequest с меткой deploy_job
    st, d, _ = req("GET", "/jobExecution/jobRequests", params={"filter": "eq(properties.managedBy,'deploy_job')", "limit": 50})
    results["jobRequests_deploy_job"] = {"status": st, "count": d.get("count") if isinstance(d, dict) else None,
                                         "ids": [i["id"] for i in (d.get("items") or [])] if isinstance(d, dict) else []}
    for rid in results["jobRequests_deploy_job"]["ids"]:
        coll(f"count_deploy_job_by_jr_{rid[:8]}", {"filter": f"eq(jobRequest.id,'{rid}')", "limit": 1})
    save("p6_filters", results)

    # --- a) ручной DELETE запуска -> лог?
    victim = jobs[0]
    loc = victim.get("logLocation")
    sl0, logf, _ = req("GET", loc) if loc else (None, None, None)
    st_del, del_body, _ = req("DELETE", f"/jobExecution/jobs/{victim['id']}")
    checks = []
    for delay in (0, 5, 30, 90):
        time.sleep(delay)
        sj, _, _ = req("GET", f"/jobExecution/jobs/{victim['id']}")
        sl, _, _ = req("GET", loc) if loc else (None, None, None)
        checks.append({"after_s": delay, "job_status": sj, "log_status": sl})
        print(f"  после DELETE (+{delay}s): запуск HTTP {sj}, лог HTTP {sl}")
        if sl == 404:
            break
    save("p6_delete_job", {"job": strip(victim), "log_file_before": strip(logf), "log_status_before": sl0,
                           "delete_status": st_del, "delete_body": del_body if st_del >= 300 else None,
                           "checks": checks})
    print("P6a итог:", "лог удалён вместе с запуском" if checks[-1]["log_status"] == 404 else "ЛОГ ОСТАЛСЯ")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--insecure", action="store_true")
    ap.add_argument("--out", default="tests/fixtures/viya35/probes")
    ap.add_argument("--p5-wait-min", type=int, default=20)
    ap.add_argument("--only", nargs="*", default=["p1", "p2", "p3", "p4", "p5"])
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    state["out"] = args.out
    client = state["client"] = ViyaClient.from_env(load_env(args.env_file), insecure=args.insecure, log=lambda *a: None)
    uid = uuid.uuid4().hex[:8]
    root_path = f"/Environment/__aml_deploy_tests_{uid}"
    try:
        folder_uri = folders.ensure_folder_path(client, root_path, log=lambda *a: None)
        for name in args.only:
            try:
                fn = globals()[name]
                fn(folder_uri, uid, args.p5_wait_min) if name == "p5" else fn(folder_uri, uid)
            except Exception as e:  # noqa: BLE001
                print(f"!!! {name} упал: {type(e).__name__}: {e}")
    finally:
        for job_id in state["jobs"]:
            req("DELETE", f"/jobExecution/jobs/{job_id}")
        for loc, job_id in state["files"]:  # логи своих запусков, если остались (только с parentUri = наш запуск)
            sl, f, _ = req("GET", loc)
            if sl == 200 and isinstance(f, dict) and f.get("parentUri") == f"/jobExecution/jobs/{job_id}":
                req("DELETE", loc)
        for rid in state["requests"]:
            client.delete(f"/jobExecution/jobRequests/{rid}")
        folder = folders.get_folder_by_path(client, root_path)
        if folder:
            _delete_folder_tree(client, f"/folders/folders/{folder['id']}")
        print(f"\nочистка: запуски {len(state['jobs'])}, jobRequest {len(state['requests'])}, папка {root_path}")


if __name__ == "__main__":
    main()
