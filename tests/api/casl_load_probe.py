"""
Проба провайдера casl для джобов загрузки таблиц в CAS (фаза 4, вариант 3). ПИШЕТ в Viya.

Что делает (всё в scratch-папке /Environment/__aml_deploy_tests_<uid> и таблице Public.ZZ_DEPLOY_CASL_<uid>):
  1. casl job definition с параметрами-дефолтами + jobRequest БЕЗ arguments -> запуск, статус, лог,
     таблица в CAS (global, rowCount), файл .sashdat;
  2. запуск того же определения с arguments-переопределением на несуществующую таблицу -> ждём failed;
  3. очистка: casl-джоб drop + deleteSource, удаление jobRequest и папки.

Запуск (из корня репозитория):
    python tests/api/casl_load_probe.py --env-file tests/aml-deploy.local.env --insecure \
        --source-caslib ORA_CORE --source-table FSC_TRANSACTION_STATUS_DIM --target-caslib Public
"""
import argparse
import json
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from amldeploy.env_file import load_env  # noqa: E402
from amldeploy.viya import folders, job_definitions, job_requests  # noqa: E402
from amldeploy.viya.client import ViyaClient  # noqa: E402
from conftest import _delete_folder_tree  # noqa: E402

LOAD_CODE = """session server;

/* Загрузка через session-таблицу <dest>__STG: глобальная таблица не трогается до успешного load+save */
stg = destinationTable || "__STG";
print "load " || sourceCasLib || "." || sourceTable || " -> " || destinationCasLib || "." || destinationTable;

loadTable status=rc / caslib=sourceCasLib path=sourceTable
          casOut={caslib=destinationCasLib name=stg replace=true};
checkStatus(rc, "Error loading staging table", 2);

if persist == true then do;
   save status=rc / caslib=destinationCasLib name=destinationTable || ".sashdat"
        table={caslib=destinationCasLib name=stg} replace=true;
   checkStatus(rc, "Error saving table", 3);
end;

dropTableIfExists(destinationCasLib, destinationTable);
dropTableIfExists(destinationCasLib, destinationTable);
promote status=rc / caslib=destinationCasLib name=stg targetLib=destinationCasLib target=destinationTable drop=true;
checkStatus(rc, "Error promoting table", 4);
print "done";

function checkStatus(rc, logMessage, errorCode);
   if rc.statusCode != 0 then do;
      print logMessage;
      print "UserErrorCode: " || errorCode;
      exit 1;
   end;
end func;

function dropTableIfExists(casLib, casTable);
   tableExists result=r / caslib=casLib name=casTable;
   if r.exists != 0 then do;
      print "Dropping table: " || casLib || "." || casTable;
      dropTable status=rc / caslib=casLib name=casTable quiet=true;
      checkStatus(rc, "Error dropping table", 5);
   end;
end func;
"""

CLEANUP_CODE = """session server;
fileInfo result=r / caslib=destinationCasLib path=destinationTable || ".sashdat";
print r;
dropTable / caslib=destinationCasLib name=destinationTable quiet=true;
dropTable / caslib=destinationCasLib name=destinationTable || "__STG" quiet=true;
deleteSource / caslib=destinationCasLib source=destinationTable || ".sashdat" quiet=true;
print "cleanup done";
"""


def _param(name, ptype, default, label=None):
    return {"version": 1, "name": name, "type": ptype, "defaultValue": default, "label": label or name, "required": False}


def _submit(client, payload):
    return client.post_json("/jobExecution/jobs", payload)


def _wait(client, job_id, timeout_s=600):
    deadline = time.time() + timeout_s
    while True:
        job = client.get_json(f"/jobExecution/jobs/{job_id}")
        if job["state"] not in ("pending", "running") or time.time() > deadline:
            return job
        time.sleep(3)


def _log(client, job):
    loc = job.get("logLocation")
    if not loc:
        return "<нет logLocation>"
    r = client.session.get(f"{client.host}{loc}/content", timeout=client.timeout,
                           headers={"Authorization": f"Bearer {client.token}", "Accept": "*/*"})
    return f"[{r.status_code}] {r.text}"


def _report(client, title, job):
    print(f"\n===== {title}: state={job['state']} id={job['id']}")
    print(json.dumps({k: job.get(k) for k in ("error", "results", "elapsedTime", "logLocation")}, ensure_ascii=False, indent=1))
    print("--- log ---")
    print(_log(client, job)[:6000])


def _cleanup_table(client, server_id, caslib, table):
    # %VAR-аргументы попадают в CASL только для параметров, объявленных в определении
    params = [_param("serverId", "CHARACTER", server_id),
              _param("%VAR-destinationCasLib", "CHARACTER", caslib),
              _param("%VAR-destinationTable", "CHARACTER", table)]
    cleanup = {"name": f"cleanup_{table}", "type": "casl", "code": CLEANUP_CODE, "parameters": params}
    try:
        job = _submit(client, {"jobDefinition": cleanup, "arguments": {
            "serverId": server_id, "%VAR-destinationCasLib": caslib, "%VAR-destinationTable": table}})
        _report(client, "3. очистка (встроенное casl-определение)", _wait(client, job["id"]))
    except Exception as e:  # noqa: BLE001
        print(f"!!! очистка таблицы не удалась: {e}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--insecure", action="store_true")
    ap.add_argument("--server-id", default="cas-aml3-default")
    ap.add_argument("--source-caslib")
    ap.add_argument("--source-table")
    ap.add_argument("--target-caslib", required=True)
    ap.add_argument("--cleanup-table", help="только удалить таблицу и .sashdat из --target-caslib (после сбоя)")
    args = ap.parse_args()

    client = ViyaClient.from_env(load_env(args.env_file), insecure=args.insecure)
    if args.cleanup_table:
        _cleanup_table(client, args.server_id, args.target_caslib, args.cleanup_table)
        return
    uid = uuid.uuid4().hex[:8]
    root_path = f"/Environment/__aml_deploy_tests_{uid}"
    target_table = f"ZZ_DEPLOY_CASL_{uid}".upper()
    defaults = {
        "serverId": args.server_id,
        "%VAR-sourceCasLib": args.source_caslib,
        "%VAR-sourceTable": args.source_table,
        "%VAR-destinationCasLib": args.target_caslib,
        "%VAR-destinationTable": target_table,
        "%VAR-persist": "1",
    }
    definition = {
        "name": f"load_probe_{uid}",
        "description": "casl load probe (amldeploy tests)",
        "type": "casl",
        "code": LOAD_CODE,
        "parameters": [_param(k, "NUMERIC" if k == "%VAR-persist" else "CHARACTER", v) for k, v in defaults.items()],
    }
    request = None
    try:
        folder_uri = folders.ensure_folder_path(client, root_path, log=print)
        created = job_definitions.create(client, folder_uri, definition)
        def_uri = f"/jobDefinitions/definitions/{created['id']}"
        print(f"definition {def_uri}; target {args.target_caslib}.{target_table}")

        request = job_requests.create(client, definition["name"], def_uri, f"PROBE_{uid}/load", managed_by="amldeploy_probe")
        job = client.post_json(f"/jobExecution/jobRequests/{request['id']}/jobs", {})
        job = _wait(client, job["id"])
        _report(client, "1. jobRequest без arguments (дефолты из определения)", job)

        info = client.session.get(
            f"{client.host}/casManagement/servers/{args.server_id}/caslibs/{args.target_caslib}/tables/{target_table}",
            headers={"Authorization": f"Bearer {client.token}", "Accept": "application/json"}, timeout=client.timeout)
        body = info.json() if info.ok else info.text
        if isinstance(body, dict):
            body = {k: body.get(k) for k in ("name", "scope", "rowCount", "columnCount", "sourceTableName", "sourceCaslibName", "state")}
        print(f"\n===== таблица в CAS: HTTP {info.status_code} {body}")

        job = _submit(client, {"jobDefinitionUri": def_uri, "arguments": {**defaults, "%VAR-sourceTable": "NO_SUCH_TABLE_" + uid}})
        _report(client, "2. arguments-переопределение, несуществующая таблица (ждём failed)", _wait(client, job["id"]))
    finally:
        _cleanup_table(client, args.server_id, args.target_caslib, target_table)
        if request:
            try:
                job_requests.delete_request(client, request["id"])
            except Exception as e:  # noqa: BLE001
                print(f"!!! jobRequest {request['id']} не удалён: {e}")
        folder = folders.get_folder_by_path(client, root_path)
        if folder:
            _delete_folder_tree(client, f"/folders/folders/{folder['id']}")
        print(f"\nочистка: папка {root_path} удалена")


if __name__ == "__main__":
    main()
