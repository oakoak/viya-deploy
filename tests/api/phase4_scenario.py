"""
Api-сценарий фазы 4 (load-джобы, preflight, --adopt, --takeover-id) на dev-стенде. ПИШЕТ в Viya, только
scratch: SAS Content /Environment/__aml_deploy_tests_<uid>, CAS-таблицы Public.ZZ_P4*_<uid>, свои jobRequest
(метка managedBy=amldeploy_p4_<uid>), свои расписания и запуски, имитация чужого загрузчика (jobRequest
EXPLORER-PROXY с именем ZZ_P4_DE_<uid>). Чужие объекты не трогаются. Шаг s8 удаляет всё своё и проверяет.

Инструмент запускается как настоящий CLI (`python -m amldeploy` через runpy) в подпроцессе; в подпроцессе
requests.Session.request обёрнут счётчиком: каждый HTTP-запрос (метод, путь, код) пишется в jsonl, так
считаются изменяющие запросы (POST/PUT/PATCH/DELETE, кроме получения токена).

Рабочий каталог (конфиги, custom_config, отчёты) — вне репозитория, по умолчанию /tmp/p4scen:
    python3 tests/api/phase4_scenario.py --env-file tests/aml-deploy.local.env --insecure setup
    python3 tests/api/phase4_scenario.py ... s1   # ... s8; all — все шаги подряд
Состояние между шагами — <work>/state.json.
"""
import argparse
import datetime
import json
import os
import runpy
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
SRC = os.path.join(REPO, "src")
FIXTURE_DE = os.path.join(REPO, "tests", "fixtures", "viya35", "data_explorer_jobrequest.json")

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
SOURCE_CASLIB = "ORA_CORE"
SOURCE_TABLE = "FSC_TRANSACTION_STATUS_DIM"
TARGET_CASLIB = "Public"
SCHED_AT = "22:47"  # daily, далеко от времени прогона (UTC)

# ---------------------------------------------------------------- подпроцесс CLI со счётчиком запросов


def _cli_child(reqlog, argv):
    sys.path.insert(0, SRC)
    import requests

    orig = requests.Session.request

    def counted(self, method, url, *a, **kw):
        resp = None
        try:
            resp = orig(self, method, url, *a, **kw)
            return resp
        finally:
            path = url.split("://", 1)[-1]
            path = path[path.find("/"):] if "/" in path else path
            with open(reqlog, "a", encoding="utf-8") as f:
                f.write(json.dumps({"method": method.upper(), "path": path.split("?")[0],
                                    "status": getattr(resp, "status_code", None)}) + "\n")

    requests.Session.request = counted
    sys.argv = ["viya-deploy"] + argv
    runpy.run_module("amldeploy", run_name="__main__", alter_sys=True)


# ---------------------------------------------------------------- состояние и окружение

S = {}       # state.json
CTX = {}     # args, client


def work(*p):
    return os.path.join(CTX["work"], *p)


def save_state():
    with open(work("state.json"), "w", encoding="utf-8") as f:
        json.dump(S, f, ensure_ascii=False, indent=1)


def load_state():
    with open(work("state.json"), encoding="utf-8") as f:
        S.update(json.load(f))


def client():
    if "client" not in CTX:
        sys.path.insert(0, SRC)
        from amldeploy.env_file import load_env
        from amldeploy.viya.client import ViyaClient
        CTX["client"] = ViyaClient.from_env(load_env(CTX["env_file"]), insecure=CTX["insecure"], log=lambda *a: None)
    return CTX["client"]


def req(method, uri, body=None, etag=None, params=None, accept="application/json, application/vnd.sas.error+json",
        content_type="application/json"):
    c = client()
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


def out(text=""):
    print(text, flush=True)
    with open(work("scenario.log"), "a", encoding="utf-8") as f:
        f.write(text + "\n")


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=1, default=str)


# ---------------------------------------------------------------- конфиги


def job_a():
    return {"name": f"p4_load_a_{S['uid']}", "description": "phase4 scenario A",
            "load": {"source": {"caslib": SOURCE_CASLIB, "table": SOURCE_TABLE},
                     "target": {"caslib": TARGET_CASLIB, "table": S["tables"]["A"]}, "in_memory_only": False},
            "schedule": {"type": "daily", "every": 1, "at": SCHED_AT}}


def job_b():
    return {"name": f"p4_load_b_{S['uid']}",
            "load": {"source": {"caslib": SOURCE_CASLIB, "table": SOURCE_TABLE},
                     "target": {"caslib": TARGET_CASLIB, "table": S["tables"]["B"]}, "in_memory_only": True},
            "schedule": {"type": "daily", "every": 1, "at": SCHED_AT}}


def job_c():
    return {"name": f"p4_load_c_{S['uid']}",
            "load": {"source": {"caslib": SOURCE_CASLIB, "table": SOURCE_TABLE},
                     "target": {"caslib": TARGET_CASLIB, "table": S["tables"]["C"]}}}


def job_d_bad():
    return {"name": f"p4_load_d_{S['uid']}",
            "load": {"source": {"caslib": f"NO_SUCH_LIB_{S['uid']}".upper(), "table": SOURCE_TABLE},
                     "target": {"caslib": TARGET_CASLIB, "table": S["tables"]["D"]}},
            "schedule": {"type": "daily", "every": 1, "at": SCHED_AT}}


def write_config(jobs):
    import yaml
    cfg = {"version": 3, "root_folder_path": S["root_path"], "modules": [{"folder_name": "LOAD", "jobs": jobs}]}
    path = os.path.join(S["build_dir"], "jobs", "config.yaml")
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
    out(f"[config] {path}: джобы {[j['name'] for j in jobs]}")


# ---------------------------------------------------------------- запуск CLI


def run_cli(tag, *cli_args):
    """Запустить `viya-deploy --root <cc> --env-file ... [--insecure] <cli_args>`; вернуть dict с rc, выводом,
    запросами и отчётом (deploy_report[.dry-run].json, если он обновлён этим прогоном)."""
    reqlog = work("out", f"{tag}.requests.jsonl")
    if os.path.exists(reqlog):
        os.remove(reqlog)
    argv = ["--root", S["cc"], "--env-file", CTX["env_file"]] + (["--insecure"] if CTX["insecure"] else []) + list(cli_args)
    before = time.time()
    env = dict(os.environ, PYTHONPATH=SRC)
    p = subprocess.run([sys.executable, os.path.abspath(__file__), "_cli", reqlog, "--"] + argv,
                       cwd=CTX["work"], env=env, capture_output=True, text=True)
    with open(work("out", f"{tag}.out"), "w", encoding="utf-8") as f:
        f.write(p.stdout + ("\n--- stderr ---\n" + p.stderr if p.stderr else ""))
    reqs = []
    if os.path.exists(reqlog):
        with open(reqlog, encoding="utf-8") as f:
            reqs = [json.loads(line) for line in f if line.strip()]
    mut = [r for r in reqs if r["method"] in MUTATING and "/SASLogon/oauth/token" not in r["path"]]
    report = None
    prefix = "deploy_report.dry-run" if "--dry-run" in cli_args else "deploy_report"
    rp = os.path.join(S["cc"], "logs", f"{prefix}.json")
    if os.path.exists(rp) and os.path.getmtime(rp) >= before:
        with open(rp, encoding="utf-8") as f:
            report = json.load(f)
        with open(work("out", f"{tag}.report.json"), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        txt = os.path.join(S["cc"], "logs", f"{prefix}.txt")
        if os.path.exists(txt):
            with open(txt, encoding="utf-8") as f, open(work("out", f"{tag}.report.txt"), "w", encoding="utf-8") as g:
                g.write(f.read())
    res = {"tag": tag, "rc": p.returncode, "requests": len(reqs), "mutating": mut, "report": report,
           "stdout": p.stdout, "stderr": p.stderr}
    out(f"\n$ python3 -m amldeploy {' '.join(a if a != CTX['env_file'] else '<env>' for a in argv)}")
    out(f"  rc={p.returncode}; HTTP-запросов {len(reqs)}, изменяющих (без токена) {len(mut)}: "
        + jdump([f"{r['method']} {r['path']} -> {r['status']}" for r in mut]))
    if report:
        out("  summary: " + json.dumps({k: v for k, v in report["summary"].items() if v}, ensure_ascii=False))
        for m in report["modules"]:
            for j in m["jobs"]:
                out(f"  job {m['folder_name']}/{j['job_name']}: definition={j['definition_action']} "
                    f"schedule={j['schedule_action']} jobRequest={j['request_action']} error={j['error']}")
        pf = report.get("preflight") or {}
        out(f"  preflight: server_id={pf.get('server_id')} ({pf.get('server_source')}), load_jobs={pf.get('load_jobs')}")
        for e in pf.get("errors") or []:
            out(f"  preflight ERROR: {e}")
        for w in pf.get("warnings") or []:
            out(f"  preflight WARN: {w[:300]}")
        for t in report.get("takeovers") or []:
            out(f"  takeover: {jdump({k: v for k, v in t.items() if k != 'backup'})}; backup: {'есть' if t.get('backup') else 'нет'}")
    else:
        out("  (отчёт этим прогоном не записан)")
    if p.stderr.strip():
        out("  stderr: " + p.stderr.strip()[-1500:])
    return res


# ---------------------------------------------------------------- чтение состояния Viya


def folder_uri(path):
    sys.path.insert(0, SRC)
    from amldeploy.viya import folders
    f = folders.get_folder_by_path(client(), path)
    return f"/folders/folders/{f['id']}" if f else None


def definition_in_folder(name):
    from amldeploy.viya import job_definitions, folders
    furi = folder_uri(f"{S['root_path']}/LOAD")
    if not furi:
        return None
    m = job_definitions.find_job_in_folder(client(), furi, name)
    if not m:
        return None
    st, d, h = req("GET", folders.member_uri(m))
    return d if st == 200 else None


def our_requests():
    st, d, _ = req("GET", "/jobExecution/jobRequests",
                   params={"filter": f"eq(properties.managedBy,'{S['managed_by']}')", "limit": 100})
    return d.get("items") or []


def request_by_key(job_name):
    for r in our_requests():
        if any(p.get("name") == "jobKey" and p.get("value") == f"LOAD/{job_name}" for p in r.get("properties") or []):
            st, full, _ = req("GET", f"/jobExecution/jobRequests/{r['id']}")
            return full
    return None


def scheduler_for(request_id):
    from amldeploy.viya import scheduler
    return scheduler.find_for_job_request(client(), request_id)


def snapshot(job_name):
    d = definition_in_folder(job_name) or {}
    r = request_by_key(job_name) or {}
    s = scheduler_for(r["id"]) if r.get("id") else None
    snap = {"def_id": d.get("id"), "def_type": d.get("type"), "def_version": d.get("version"),
            "def_modified": d.get("modifiedTimeStamp"),
            "def_properties": d.get("properties"),
            "serverId": next((p.get("defaultValue") for p in d.get("parameters") or [] if p.get("name") == "serverId"), None),
            "jr_id": r.get("id"), "jr_expiresAfter": r.get("expiresAfter"), "jr_modified": r.get("modifiedTimeStamp"),
            "sched_id": (s or {}).get("id"), "sched_modified": (s or {}).get("modifiedTimeStamp")}
    return snap


def wait_job(job_id, timeout_s=600):
    deadline = time.time() + timeout_s
    while True:
        _, job, _ = req("GET", f"/jobExecution/jobs/{job_id}")
        if not isinstance(job, dict) or job.get("state") not in ("pending", "running") or time.time() > deadline:
            return job
        time.sleep(3)


def log_text(job):
    loc = job.get("logLocation") if isinstance(job, dict) else None
    if not loc:
        return ""
    _, text, _ = req("GET", f"{loc}/content", accept="*/*")
    return text if isinstance(text, str) else json.dumps(text)


def log_lines(text):
    """Лог casl-джоба — JSON-массив {line,type} или текст; вернуть строки."""
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("items") or []
        return [i.get("line", "") if isinstance(i, dict) else str(i) for i in data]
    except (ValueError, TypeError):
        return text.splitlines()


def run_request(request_id, label):
    st, job, _ = req("POST", f"/jobExecution/jobRequests/{request_id}/jobs", {})
    if st >= 300:
        out(f"  !!! {label}: POST jobs HTTP {st} {job}")
        return None
    S.setdefault("runs", []).append(job["id"])
    save_state()
    job = wait_job(job["id"])
    lines = log_lines(log_text(job))
    out(f"  запуск {label}: id={job['id']} state={job.get('state')} elapsed={job.get('elapsedTime')} "
        f"expirationTimeStamp={job.get('expirationTimeStamp')} error={job.get('error')}")
    out("  лог (хвост): " + " | ".join(l for l in lines[-12:] if l.strip()))
    return job


def table_info(table):
    st, d, _ = req("GET", f"/casManagement/servers/{S['server_id']}/caslibs/{TARGET_CASLIB}/tables/{table}")
    if st != 200:
        return {"http": st}
    return {"http": st, **{k: d.get(k) for k in ("name", "scope", "rowCount", "columnCount", "sourceTableName",
                                                 "sourceCaslibName", "state")}}


def casl_exec(code, table, label):
    """Встроенное casl-определение с объявленными параметрами serverId/%VAR-destinationCasLib/%VAR-destinationTable.
    Запуск удаляется сразу после чтения лога."""
    def param(n, v):
        return {"version": 1, "name": n, "type": "CHARACTER", "defaultValue": v, "label": n, "required": False}
    args = {"serverId": S["server_id"], "%VAR-destinationCasLib": TARGET_CASLIB, "%VAR-destinationTable": table}
    body = {"jobDefinition": {"name": f"zz_p4_{label}_{S['uid']}", "type": "casl", "code": code,
                              "parameters": [param(k, v) for k, v in args.items()]}, "arguments": args}
    st, job, _ = req("POST", "/jobExecution/jobs", body)
    if st >= 300:
        return {"state": f"submit HTTP {st}", "lines": [str(job)]}
    S.setdefault("adhoc_runs", []).append(job["id"])
    save_state()
    job = wait_job(job["id"])
    lines = log_lines(log_text(job))
    st_del, _, _ = req("DELETE", f"/jobExecution/jobs/{job['id']}")
    if st_del in (200, 204, 404):
        S["adhoc_runs"].remove(job["id"])
        save_state()
    return {"state": job.get("state"), "lines": lines}


FILEINFO_CODE = """session server;
fileInfo result=r status=rc / caslib=destinationCasLib path=destinationTable || ".sashdat";
print "P4FILEINFO rows=" || dim(r.FileInfo) || " sev=" || rc.severity;
print r;
"""

CLEANUP_CODE = """session server;
dropTable / caslib=destinationCasLib name=destinationTable quiet=true;
dropTable / caslib=destinationCasLib name=destinationTable quiet=true;
dropTable / caslib=destinationCasLib name=destinationTable || "__STG" quiet=true;
deleteSource / caslib=destinationCasLib source=destinationTable || ".sashdat" quiet=true;
print "P4CLEANUP done";
"""


def sashdat_exists(table):
    res = casl_exec(FILEINFO_CODE, table, "fileinfo")
    rows = next((l for l in res["lines"] if "P4FILEINFO" in l), None)
    detail = [l for l in res["lines"] if ".sashdat" in l.lower() and "fileinfo" not in l.lower()][:3]
    exists = None
    if rows:
        try:
            exists = int(rows.split("rows=")[1].split()[0]) > 0
        except ValueError:
            exists = None
    return exists, res["state"], rows, detail


# ---------------------------------------------------------------- шаги


def step_setup():
    uid = uuid.uuid4().hex[:8]
    S.clear()
    S.update({"uid": uid, "root_path": f"/Environment/__aml_deploy_tests_{uid}",
              "managed_by": f"amldeploy_p4_{uid}",
              "tables": {k: f"ZZ_P4{k}_{uid}".upper() for k in "ABCD"},
              "cc": work("cc"), "runs": [], "adhoc_runs": [], "foreign": {}})
    S["build_dir"] = os.path.join(S["cc"], "build", "p4")
    os.makedirs(os.path.join(S["build_dir"], "jobs"), exist_ok=True)
    os.makedirs(work("out"), exist_ok=True)
    with open(os.path.join(S["build_dir"], "deploy.yaml"), "w", encoding="utf-8") as f:
        f.write(f"project: p4scen\ncontent_dirs: [jobs]\njobs_config: jobs/config.yaml\n"
                f"managed_by: {S['managed_by']}\ndefault_timezone: UTC\njob_expires_after: PT1H\n")
    link = os.path.join(S["cc"], "current")
    if os.path.islink(link):
        os.remove(link)
    os.symlink(os.path.join("build", "p4"), link)
    # serverId — как его видит инструмент (для casManagement-запросов сценария)
    st, d, _ = req("GET", "/casManagement/servers")
    S["server_id"] = [s["name"] for s in d.get("items") or []][0]
    save_state()
    out(f"[setup] uid={uid} root={S['root_path']} managed_by={S['managed_by']} tables={S['tables']} "
        f"cc={S['cc']} CAS-серверов на стенде: {len(d.get('items') or [])}")


def step_s1():
    out("\n================ ШАГ 1: load-джоб A, dry-run и деплой")
    write_config([job_a()])
    r = run_cli("s1_dryrun", "deploy", "--dry-run")
    out(f"  в Viya папки {S['root_path']}: {'есть' if folder_uri(S['root_path']) else 'нет'} (после dry-run)")
    r = run_cli("s1_deploy", "deploy")
    snap = snapshot(job_a()["name"])
    S["snap_a1"] = snap
    save_state()
    out("  состояние A после деплоя: " + jdump(snap))
    d = definition_in_folder(job_a()["name"])
    out("  параметры определения: " + jdump([(p["name"], p["type"], p.get("defaultValue")) for p in d.get("parameters") or []]))
    out(f"  code начинается с: {d.get('code', '')[:60]!r}")
    sch = scheduler_for(snap["jr_id"])
    if sch:
        st, full, _ = req("GET", f"/scheduler/jobs/{sch['id']}")
        out("  триггер: " + jdump({k: full["triggers"][0].get(k) for k in ("recurrence", "hours", "minutes", "timezone", "active")}))


def step_s2():
    out("\n================ ШАГ 2: ручной запуск A")
    snap = snapshot(job_a()["name"])
    job = run_request(snap["jr_id"], "A#1")
    out("  таблица: " + jdump(table_info(S["tables"]["A"])))
    out("  .sashdat: " + jdump(sashdat_exists(S["tables"]["A"])))
    job2 = run_request(snap["jr_id"], "A#2 (повтор — replace существующей global-таблицы)")
    out("  таблица после повтора: " + jdump(table_info(S["tables"]["A"])))
    for j in (job, job2):
        if j:
            out(f"  запуск {j['id']}: expirationTimeStamp={j.get('expirationTimeStamp')} endTimeStamp={j.get('endTimeStamp')}")


def step_s3():
    out("\n================ ШАГ 3: ещё 4 деплоя той же конфигурации")
    write_config([job_a()])
    base = snapshot(job_a()["name"])
    out("  до: " + jdump(base))
    for i in range(4):
        run_cli(f"s3_deploy{i + 1}", "deploy")
    after = snapshot(job_a()["name"])
    out("  после: " + jdump(after))
    diff = {k: (base[k], after[k]) for k in base if base[k] != after[k]}
    out("  отличия: " + (jdump(diff) if diff else "нет"))


def step_s4():
    out("\n================ ШАГ 4: load-джоб B in_memory_only=true")
    write_config([job_a(), job_b()])
    run_cli("s4_deploy", "deploy")
    snap = snapshot(job_b()["name"])
    S["snap_b"] = snap
    save_state()
    out("  состояние B: " + jdump(snap))
    d = definition_in_folder(job_b()["name"])
    out("  %VAR-persist = " + str(next((p.get("defaultValue") for p in d["parameters"] if p["name"] == "%VAR-persist"), None)))
    run_request(snap["jr_id"], "B#1")
    out("  таблица: " + jdump(table_info(S["tables"]["B"])))
    out("  .sashdat: " + jdump(sashdat_exists(S["tables"]["B"])))


def step_s5():
    out("\n================ ШАГ 5: чужое определение с именем load-джоба C")
    name = job_c()["name"]
    furi = folder_uri(f"{S['root_path']}/LOAD")
    body = {"name": name, "type": "Compute", "code": "%put foreign definition (phase4 scenario);", "parameters": [],
            "description": "foreign (no label)"}
    st, created, _ = req("POST", "/jobDefinitions/definitions", body, params={"parentFolderUri": furi})
    out(f"  POST чужого определения: HTTP {st} id={created.get('id') if isinstance(created, dict) else created} "
        f"type={created.get('type') if isinstance(created, dict) else ''} properties={created.get('properties') if isinstance(created, dict) else ''}")
    S["foreign"]["definition_c"] = created["id"]
    save_state()
    write_config([job_a(), job_b(), job_c()])
    run_cli("s5_deploy_noadopt", "deploy")
    st, d, _ = req("GET", f"/jobDefinitions/definitions/{created['id']}")
    out(f"  определение после отказа: type={d.get('type')} version={d.get('version')} modified={d.get('modifiedTimeStamp')}")
    run_cli("s5_deploy_adopt", "deploy", "--adopt", f"LOAD/{name}")
    st, d, _ = req("GET", f"/jobDefinitions/definitions/{created['id']}")
    out(f"  определение после --adopt: HTTP {st} id={d.get('id')} (тот же: {d.get('id') == created['id']}) "
        f"type={d.get('type')} version={d.get('version')} properties={d.get('properties')} description={d.get('description')!r}")
    furi_members = [m for m in __import__('amldeploy.viya.folders', fromlist=['x']).get_folder_members(client(), furi)
                    if m.get('name') == name]
    out(f"  в папке определений с именем {name}: {len(furi_members)}")
    run_cli("s5_deploy_repeat", "deploy")


def _foreign_payload():
    with open(FIXTURE_DE, encoding="utf-8") as f:
        fx = json.load(f)
    t = S["tables"]["A"]
    args = dict(fx["arguments"])
    args.update({
        "%VAR-sourceTableSourceName": SOURCE_TABLE, "%VAR-sourceTable": SOURCE_TABLE,
        "%VAR-encodedSourceTable": SOURCE_TABLE, "%VAR-encodedSourceTableSourceName": SOURCE_TABLE,
        "%VAR-sourceTableUri": f"/dataTables/dataSources/cas~fs~{S['server_id']}~fs~{SOURCE_CASLIB}/tables/{SOURCE_TABLE}",
        "%VAR-destinationCasLib": TARGET_CASLIB, "%VAR-encodedDestinationCasLib": TARGET_CASLIB,
        "%VAR-destinationTable": t, "%VAR-encodedDestinationTable": t,
        "%VAR-destinationTableUri": f"/dataTables/dataSources/cas~fs~{S['server_id']}~fs~{TARGET_CASLIB}/tables/{t}",
        "data_explorer_submission_id": str(uuid.uuid4()),
    })
    jd = {k: fx["jobDefinition"][k] for k in ("type", "parameters", "code", "properties")}
    return {"name": f"ZZ_P4_DE_{S['uid']}", "description": "phase4 scenario: imitation of Data Explorer loader",
            "jobDefinition": jd, "arguments": args, "createdByApplication": "dataMovement",
            "properties": [{"name": "data_explorer_job_classification_tag", "value": "DATA_EXPLORER"}]}


def step_s6():
    out("\n================ ШАГ 6: имитация чужого загрузчика (EXPLORER-PROXY) на таблицу A")
    write_config([job_a(), job_b(), job_c()])
    st, jr, _ = req("POST", "/jobExecution/jobRequests", _foreign_payload())
    if st >= 300:
        out(f"  !!! POST jobRequest HTTP {st}: {jr}")
        return
    S["foreign"]["de_request"] = jr["id"]
    save_state()
    st, full, _ = req("GET", f"/jobExecution/jobRequests/{jr['id']}")
    out(f"  чужой jobRequest: id={jr['id']} createdByApplication={full.get('createdByApplication')} "
        f"jobDefinition.type={(full.get('jobDefinition') or {}).get('type')} properties={full.get('properties')} "
        f"destination={full['arguments'].get('%VAR-destinationCasLib')}.{full['arguments'].get('%VAR-destinationTable')}")
    sched = {"name": f"ZZ_P4_DE_{S['uid']}",
             "request": {"uri": f"/jobExecution/jobRequests/{jr['id']}/jobs", "method": "POST",
                         "headers": {"Accept": ["application/vnd.sas.job.execution.job+json"]}},
             "triggers": [{"name": "schedule", "type": "timeevent", "runAs": "", "active": True,
                           "recurrence": {"type": "daily", "startDate": datetime.date.today().isoformat(), "skipCount": 1},
                           "hours": "23", "minutes": "11", "duration": 100, "timezone": "UTC", "maxOccurrence": -1}]}
    st, sj, _ = req("POST", "/scheduler/jobs", sched)
    out(f"  расписание чужого: HTTP {st} id={sj.get('id') if isinstance(sj, dict) else sj}")
    if st < 300:
        S["foreign"]["de_scheduler"] = sj["id"]
        save_state()
    base = snapshot(job_a()["name"])
    out("  наш A до: " + jdump({k: base[k] for k in ("def_id", "def_version", "def_modified", "jr_id", "sched_id")}))

    run_cli("s6_deploy_blocked", "deploy")
    run_cli("s6_dryrun_takeover", "deploy", "--dry-run", "--takeover-id", jr["id"])
    r = run_cli("s6_deploy_takeover", "deploy", "--takeover-id", jr["id"])
    st1, _, _ = req("GET", f"/jobExecution/jobRequests/{jr['id']}")
    st2, _, _ = req("GET", f"/scheduler/jobs/{S['foreign'].get('de_scheduler')}")
    out(f"  после перехвата: GET чужого jobRequest -> {st1}, GET его расписания -> {st2}")
    after = snapshot(job_a()["name"])
    out("  наш A после: " + jdump({k: after[k] for k in ("def_id", "def_version", "def_modified", "jr_id", "sched_id")}))
    for t in (r["report"] or {}).get("takeovers") or []:
        b = t.get("backup") or {}
        out(f"  backup в отчёте: jobRequest.id={(b.get('jobRequest') or {}).get('id')} "
            f"schedulerJob.id={(b.get('schedulerJob') or {}).get('id')}")
    audit = os.path.join(S["cc"], "logs", "deploy.log")
    if os.path.exists(audit):
        with open(audit, encoding="utf-8") as f:
            lines = [l.rstrip() for l in f if "takeover" in l]
        out("  audit-лог (takeover): " + jdump([l[:300] for l in lines]))
    run_cli("s6_deploy_takeover_repeat", "deploy", "--takeover-id", jr["id"])


def step_s7():
    out("\n================ ШАГ 7: ошибочный источник (несуществующий caslib)")
    write_config([job_a(), job_b(), job_c(), job_d_bad()])
    run_cli("s7_dryrun", "deploy", "--dry-run")
    run_cli("s7_deploy", "deploy")
    out(f"  определение D в папке: {'есть' if definition_in_folder(job_d_bad()['name']) else 'нет'}; "
        f"jobRequest D: {'есть' if request_by_key(job_d_bad()['name']) else 'нет'}")
    write_config([job_a(), job_b(), job_c()])


def step_s8():
    out("\n================ ШАГ 8: очистка")
    from amldeploy.viya import scheduler
    sys.path.insert(0, HERE)
    from conftest import _delete_folder_tree
    reqs = our_requests()
    req_ids = [r["id"] for r in reqs]
    if S["foreign"].get("de_request"):
        req_ids.append(S["foreign"]["de_request"])
    all_sched = scheduler.find_all(client())
    sched_ids = [j["id"] for j in all_sched
                 if any(f"/jobExecution/jobRequests/{rid}/" in (j.get("request") or {}).get("uri", "") for rid in req_ids)]
    if S["foreign"].get("de_scheduler"):
        sched_ids.append(S["foreign"]["de_scheduler"])
    for sid in dict.fromkeys(sched_ids):
        st, _, _ = req("DELETE", f"/scheduler/jobs/{sid}")
        out(f"  DELETE /scheduler/jobs/{sid} -> {st}")
    # запуски наших jobRequest (в т.ч. неизвестные сценарию) + свои
    run_ids = set(S.get("runs", [])) | set(S.get("adhoc_runs", []))
    for rid in req_ids:
        st, d, _ = req("GET", "/jobExecution/jobs", params={"filter": f"eq(jobRequest.id,'{rid}')", "limit": 100})
        if st == 200:
            run_ids |= {i["id"] for i in d.get("items") or []}
    for jid in sorted(run_ids):
        st, _, _ = req("DELETE", f"/jobExecution/jobs/{jid}")
        out(f"  DELETE /jobExecution/jobs/{jid} -> {st}")
    for rid in dict.fromkeys(req_ids):
        st, _, _ = req("DELETE", f"/jobExecution/jobRequests/{rid}")
        out(f"  DELETE /jobExecution/jobRequests/{rid} -> {st}")
    root = folder_uri(S["root_path"])
    for attempt in range(5):
        # _delete_folder_tree глотает ошибки; на стенде DELETE папки сразу после удаления её определений
        # может не пройти (наблюдалось 2026-11-21: LOAD осталась пустой) — повторяем с паузой
        root = folder_uri(S["root_path"])
        if not root:
            out(f"  дерево {S['root_path']} удалено (попыток: {attempt})")
            break
        _delete_folder_tree(client(), root)
        time.sleep(3)
    else:
        out(f"  !!! папка {S['root_path']} не удалена за 5 попыток")
    for k, t in S["tables"].items():
        res = casl_exec(CLEANUP_CODE, t, "cleanup")
        out(f"  CAS cleanup {t}: {res['state']} {[l for l in res['lines'] if 'P4CLEANUP' in l]}")

    out("\n  --- проверка")
    st, d, _ = req("GET", "/jobExecution/jobRequests",
                   params={"filter": f"eq(properties.managedBy,'{S['managed_by']}')", "limit": 100})
    out(f"  jobRequest с меткой {S['managed_by']}: {d.get('count')}")
    for rid in dict.fromkeys(req_ids):
        st, _, _ = req("GET", f"/jobExecution/jobRequests/{rid}")
        out(f"  GET jobRequest {rid} -> {st}")
    for sid in dict.fromkeys(sched_ids):
        st, _, _ = req("GET", f"/scheduler/jobs/{sid}")
        out(f"  GET scheduler {sid} -> {st}")
    left = [j["id"] for j in scheduler.find_all(client())
            if any(f"/jobExecution/jobRequests/{rid}/" in (j.get("request") or {}).get("uri", "") for rid in req_ids)]
    out(f"  расписаний, ссылающихся на наши jobRequest: {len(left)}")
    bad = []
    for jid in sorted(run_ids):
        st, _, _ = req("GET", f"/jobExecution/jobs/{jid}")
        if st != 404:
            bad.append((jid, st))
    out(f"  запусков проверено {len(run_ids)}, не 404: {bad}")
    out(f"  папка {S['root_path']}: {'ЕСТЬ' if folder_uri(S['root_path']) else 'нет'}")
    st, d, _ = req("GET", "/jobDefinitions/definitions", params={"filter": f"contains(name,'{S['uid']}')", "limit": 50})
    out(f"  job definitions с uid в имени: {d.get('count') if isinstance(d, dict) else d} "
        f"{[(i.get('name'), i.get('id')) for i in (d.get('items') or [])] if isinstance(d, dict) else ''}")
    for k, t in S["tables"].items():
        out(f"  таблица {t}: {table_info(t)}; .sashdat: {sashdat_exists(t)[0]}")
    for k, t in S["tables"].items():
        out(f"  таблица {t}__STG: {table_info(t + '__STG')}")
    st, d, _ = req("GET", "/jobExecution/jobs", params={"filter": f"contains(jobRequest.name,'{S['uid']}')", "limit": 50})
    out(f"  запуски с uid в имени jobRequest: HTTP {st} count={d.get('count') if isinstance(d, dict) else d}")
    out(f"  незавершённые ad-hoc запуски в state: {S.get('adhoc_runs')}")


STEPS = {"setup": step_setup, "s1": step_s1, "s2": step_s2, "s3": step_s3, "s4": step_s4, "s5": step_s5,
         "s6": step_s6, "s7": step_s7, "s8": step_s8}


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "_cli":
        reqlog = sys.argv[2]
        argv = sys.argv[4:] if sys.argv[3] == "--" else sys.argv[3:]
        return _cli_child(reqlog, argv)
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--insecure", action="store_true")
    ap.add_argument("--work", default="/tmp/p4scen")
    ap.add_argument("steps", nargs="+", choices=list(STEPS) + ["all"])
    args = ap.parse_args()
    CTX.update(env_file=os.path.abspath(args.env_file), insecure=args.insecure, work=os.path.abspath(args.work))
    os.makedirs(CTX["work"], exist_ok=True)
    steps = list(STEPS) if args.steps == ["all"] else args.steps
    if steps[0] != "setup":
        load_state()
    sys.path.insert(0, SRC)
    for name in steps:
        try:
            STEPS[name]()
        finally:
            save_state()


if __name__ == "__main__":
    main()
