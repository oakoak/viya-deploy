"""
Api-сценарий фазы 2 (отчёты VA и файлы SAS Content из дерева content/) на dev-стенде Viya 3.5. ПИШЕТ в Viya,
только scratch: SAS Content /Environment/__aml_deploy_tests_<uid>. Внутри scratch: Project — root_folder_path
проекта (всё под ним управляется сборкой, решение владельца 2026-11-21), Other — соседняя папка вне корня
проекта (чужой отчёт), Probe — для пробы нормализации (тоже вне корня). Чужие объекты стенда не трогаются. Шаг s8
удаляет весь scratch и проверяет. Агент-исполнитель фазы этот сценарий НЕ запускал — его запускает оркестратор/владелец.

Инструмент запускается как настоящий CLI (`python -m amldeploy` через runpy) в подпроцессе; в подпроцессе
requests.Session.request обёрнут счётчиком: каждый HTTP-запрос (метод, путь, код) пишется в jsonl, так
считаются изменяющие запросы (POST/PUT/PATCH/DELETE, кроме получения токена). Шаги 4 и 7 работают в процессе
сценария (функции amldeploy.viya.content + прямые запросы), чтобы вклиниться между GET и PUT.

Шаги:
  setup  scratch-корень, рабочий каталог, сборка с content/ (deploy.yaml: root_folder_path <scratch>/Project)
  s1     dry-run (0 изменений, папки не созданы), затем деплой отчётов и CSV -> create; проверка имён, типов
  s2     ещё 2 деплоя -> 0 изменяющих запросов, всё skipped
  s3     меняем отчёт и CSV -> update (If-Match), затем повтор -> 0 изменений
  s4     412: параллельная правка между GET и PUT (отчёт и файл); правка «тем же содержимым» -> skipped;
         информационно: PUT content без If-Match у существующего отчёта (ждём 428)
  s5     чужой отчёт в <scratch>/Other (вне корня проекта) не трогается (деплой с --allow-delete)
  s6     --allow-delete убирает всё дерево под корнем: лишние отчёт и файл во вложенной подпапке Reports/Sub
         (она есть в сборке) и в папке Stray (её нет в сборке) -> удалены, сами папки целы, Stray — в
         content_folders_not_in_build; служебный файл джоба (typeDefName=file_jobForm) в Reports и чужой отчёт в
         Other -> целы; сначала --dry-run (предохранитель --max-delete: 4 удаления < 20, не срабатывает)
  s7     нормализация: PUT content -> GET content (дважды), какие поля сервер меняет; совпадает ли
         normalize(PUT) с normalize(GET), хватает ли content.REPORT_VOLATILE_KEYS
  s8     очистка всего scratch и проверка

Рабочий каталог (сборка, custom_config, отчёты) — вне репозитория, по умолчанию /tmp/p2scen:
    python3 tests/api/phase2_scenario.py --env-file tests/aml-deploy.local.env --insecure setup
    python3 tests/api/phase2_scenario.py ... s1   # ... s8; all — все шаги подряд, s8 — в finally (и при Ctrl+C)
Состояние между шагами — <work>/state.json.

Что именно проверяет сценарий (непроверенные offline допущения):
  A1  POST /reports/reports?parentFolderUri=… с телом {name} (Content-Type application/vnd.sas.report+json)
      создаёт пустой отчёт в папке; первый PUT content без If-Match проходит (не 428);
  A2  PUT content с Content-Type application/vnd.sas.report.content+json и Accept тем же принимается;
  A3  POST /files/files?parentFolderUri=… (тело — байты, Content-Type файла, Content-Disposition) создаёт файл с
      нужным именем, в том числе не-ASCII (filename*=UTF-8''…), и contentType = присланному;
  A4  PUT /files/files/{id}/content с If-Match = ETag из GET content принимается, ETag меняется;
  A5  устаревший If-Match -> 412; PUT без If-Match у существующего объекта -> 428;
  A6  DELETE /reports/reports/{id} и /files/files/{id}: GET объекта сразу -> 404, из members папки объект уходит
      (с задержкой — проверка ждёт до MEMBERS_WAIT с, опрос каждые MEMBERS_POLL с);
  A7  поля, которые сервер меняет при PUT/GET content, покрыты REPORT_VOLATILE_KEYS;
  A8  content с источником, которого нет на стенде (Public.ZZ_EXAMPLE), сохраняется без ошибки.
"""
import argparse
import copy
import json
import os
import runpy
import shutil
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
SRC = os.path.join(REPO, "src")
EXAMPLE_REPORT = os.path.join(REPO, "examples", "content", "content", "Reports", "Example.report", "content.json")

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
REPORT_MEDIA = "application/vnd.sas.report+json"
REPORT_CONTENT_MEDIA = "application/vnd.sas.report.content+json"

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


def req(method, uri, body=None, data=None, etag=None, params=None, accept="application/json, application/vnd.sas.error+json",
        content_type="application/json", headers=None):
    """Прямой запрос: JSON (body) или байты (data). Возвращает (status, данные|текст|байты, заголовки)."""
    c = client()
    h = {"Authorization": f"Bearer {c.token}", "Accept": accept}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if data is not None:
        h["Content-Type"] = content_type
    if etag:
        h["If-Match"] = etag
    if headers:
        h.update(headers)
    r = c.session.request(method, f"{c.host}{uri}", data=data, params=params, headers=h, timeout=c.timeout)
    ctype = r.headers.get("Content-Type", "")
    if "json" in ctype:
        try:
            return r.status_code, r.json(), r.headers
        except ValueError:
            pass
    return r.status_code, (r.text if ctype.startswith("text") or not r.content else r.content), r.headers


def out(text=""):
    print(text, flush=True)
    with open(work("scenario.log"), "a", encoding="utf-8") as f:
        f.write(text + "\n")


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=1, default=str)


def check(cond, label):
    out(f"  [{'OK' if cond else 'FAIL'}] {label}")
    S.setdefault("checks", []).append({"label": label, "ok": bool(cond)})
    save_state()
    return cond


# ---------------------------------------------------------------- сборка (дерево content/)

REPORT_A = "P2 report"
REPORT_B = "P2 Client's report"      # апостроф — B5 на реальном сервере
CSV = "p2_limits.csv"
CSV_RU = "п2_лимиты.csv"             # не-ASCII имя — Content-Disposition filename*


def base_report():
    with open(EXAMPLE_REPORT, encoding="utf-8") as f:
        content = json.load(f)
    content["label"] = f"P2 scenario {S['uid']}"
    return content


def write_build(report_label=None, csv_tail=b"", extra=None):
    """Пересобрать каталог сборки: content/Reports/{2 отчёта, 2 CSV}."""
    content_dir = os.path.join(S["build_dir"], "content")
    if os.path.isdir(content_dir):
        shutil.rmtree(content_dir)
    rep = base_report()
    if report_label:
        rep["label"] = report_label
    files = {
        "Reports/a.report/report.yaml": f"name: {json.dumps(REPORT_A)}\n".encode("utf-8"),
        "Reports/a.report/content.json": json.dumps(rep, ensure_ascii=False, indent=1).encode("utf-8"),
        "Reports/b.report/report.yaml": f"name: {json.dumps(REPORT_B)}\n".encode("utf-8"),
        "Reports/b.report/content.json": json.dumps(base_report(), ensure_ascii=False, indent=1).encode("utf-8"),
        f"Reports/{CSV}": b"code;limit\nA;100\n" + csv_tail,
        f"Reports/{CSV_RU}": "код;лимит\nА;1\n".encode("utf-8"),
    }
    files.update(extra or {})
    for rel, data in files.items():
        path = os.path.join(content_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
    out(f"[build] {content_dir}: {sorted(files)}")


# ---------------------------------------------------------------- запуск CLI


def run_cli(tag, *cli_args):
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
    out(f"\n$ python3 -m amldeploy {' '.join(a if a != CTX['env_file'] else '<env>' for a in argv)}")
    out(f"  rc={p.returncode}; HTTP-запросов {len(reqs)}, изменяющих (без токена) {len(mut)}: "
        + jdump([f"{r['method']} {r['path']} -> {r['status']}" for r in mut]))
    if report:
        out("  summary: " + json.dumps({k: v for k, v in report["summary"].items() if v}, ensure_ascii=False))
        for c in report.get("content") or []:
            out(f"  {c['kind']} {c['path']}/{c['name']}: {c['action']}"
                + (f" note={c['note']}" if c.get("note") else "") + (f" ERROR={c['error']}" if c.get("error") else ""))
        if report.get("content_unexpected"):
            out("  лишние: " + jdump(report["content_unexpected"]))
        if report.get("content_folders_not_in_build"):
            out("  папки не из сборки: " + jdump(report["content_folders_not_in_build"]))
        if report.get("content_cleanup_skipped"):
            out("  уборка пропущена: " + report["content_cleanup_skipped"])
        for d in report.get("would_delete") or []:
            out(f"  would_delete: {d}")
        for d in report.get("deleted") or []:
            out(f"  deleted: {d}")
    else:
        out("  (отчёт этим прогоном не записан)")
    if p.stderr.strip():
        out("  stderr: " + p.stderr.strip()[-1500:])
    return {"rc": p.returncode, "mutating": mut, "report": report or {}, "requests": reqs}


def actions(res):
    return {(c["kind"], c["name"]): c["action"] for c in res["report"].get("content") or []}


# ---------------------------------------------------------------- чтение состояния Viya


def folder_uri(path):
    sys.path.insert(0, SRC)
    from amldeploy.viya import folders
    return folders.find_folder_uri(client(), path)


def member(folder_rel, kind, name, base=None):
    """folder_rel — от base (по умолчанию корень проекта root_path)."""
    from amldeploy.viya import content
    furi = folder_uri(f"{base or S['root_path']}/{folder_rel}")
    return content.find_member(client(), furi, kind, name) if furi else None


def report_state(folder_rel, name, base=None):
    m = member(folder_rel, "report", name, base=base)
    if not m:
        return None
    st, body, h = req("GET", f"{m['uri']}/content", accept=REPORT_CONTENT_MEDIA)
    st2, meta, h2 = req("GET", m["uri"], accept=REPORT_MEDIA)
    return {"uri": m["uri"], "member_id": m.get("id"), "etag": h.get("ETag"), "meta_etag": h2.get("ETag"),
            "modified": meta.get("modifiedTimeStamp") if isinstance(meta, dict) else None,
            "label": body.get("label") if isinstance(body, dict) else body, "content": body}


def file_state(folder_rel, name):
    m = member(folder_rel, "file", name)
    if not m:
        return None
    st, meta, h = req("GET", m["uri"])
    st2, data, h2 = req("GET", f"{m['uri']}/content", accept="*/*")
    return {"uri": m["uri"], "name": meta.get("name"), "contentType": meta.get("contentType"),
            "size": meta.get("size"), "etag": h.get("ETag"), "content_etag": h2.get("ETag"),
            "data": data if isinstance(data, (bytes, str)) else json.dumps(data)}


def ensure_folder(path):
    """uri папки по абсолютному пути; недостающие уровни создаются (только внутри scratch)."""
    from amldeploy.viya import folders
    assert path.startswith(S["scratch"] + "/"), path
    return folders.ensure_folder_path(client(), path, log=lambda *a: None)


def create_file_direct(folder_rel, name, data, content_type, type_def=None, base=None):
    """Файл, созданный мимо инструмента (POST /files/files); type_def — typeDefName (служебный файл джоба)."""
    furi = ensure_folder(f"{base or S['root_path']}/{folder_rel}")
    params = {"parentFolderUri": furi}
    if type_def:
        params["typeDefName"] = type_def
    st, f, _ = req("POST", "/files/files", data=data, params=params, content_type=content_type,
                   headers={"Content-Disposition": f'attachment; filename="{name}"'})
    out(f"  POST файла '{name}' в {folder_rel}" + (f" (typeDefName={type_def})" if type_def else "")
        + f": HTTP {st} {f.get('id') if isinstance(f, dict) else f}")
    return f.get("id") if isinstance(f, dict) else None


def create_report_direct(folder_rel, name, label, base=None):
    """Чужой/лишний отчёт, созданный мимо инструмента (POST + PUT content). folder_rel — от base (по умолчанию
    корень проекта root_path)."""
    furi = ensure_folder(f"{base or S['root_path']}/{folder_rel}")
    st, rep, h = req("POST", "/reports/reports", body={"name": name}, params={"parentFolderUri": furi},
                     content_type=REPORT_MEDIA, accept=REPORT_MEDIA)
    out(f"  POST отчёта '{name}' в {folder_rel}: HTTP {st} id={rep.get('id') if isinstance(rep, dict) else rep}")
    content = base_report()
    content["label"] = label
    st2, _, h2 = req("PUT", f"/reports/reports/{rep['id']}/content", data=json.dumps(content).encode("utf-8"),
                     content_type=REPORT_CONTENT_MEDIA, accept=REPORT_CONTENT_MEDIA)
    out(f"  PUT content без If-Match сразу после POST: HTTP {st2}")
    return rep["id"]


# ---------------------------------------------------------------- шаги


def step_setup():
    uid = uuid.uuid4().hex[:8]
    S.clear()
    scratch = f"/Environment/__aml_deploy_tests_{uid}"
    S.update({"uid": uid, "scratch": scratch, "root_path": f"{scratch}/Project",
              "managed_by": f"amldeploy_p2_{uid}", "cc": work("cc"), "checks": [], "direct": {}})
    S["build_dir"] = os.path.join(S["cc"], "build", "p2")
    os.makedirs(S["build_dir"], exist_ok=True)
    os.makedirs(work("out"), exist_ok=True)
    with open(os.path.join(S["build_dir"], "deploy.yaml"), "w", encoding="utf-8") as f:
        f.write(f"project: p2scen\ncontent_dirs: [content]\nroot_folder_path: {S['root_path']}\n"
                f"managed_by: {S['managed_by']}\ndefault_timezone: UTC\n")
    link = os.path.join(S["cc"], "current")
    if os.path.islink(link):
        os.remove(link)
    os.symlink(os.path.join("build", "p2"), link)
    write_build()
    save_state()
    out(f"[setup] uid={uid} root={S['root_path']} cc={S['cc']}")


def step_s1():
    out("\n================ ШАГ 1: dry-run, затем деплой -> create")
    write_build()
    r = run_cli("s1_dryrun", "deploy", "--dry-run")
    check(r["rc"] == 0 and r["mutating"] == [], "dry-run: rc=0, 0 изменяющих запросов")
    check(folder_uri(S["scratch"]) is None, "dry-run: scratch-папка не создана")
    check(set(actions(r).values()) == {"created"}, f"dry-run: всё created {actions(r)}")
    r = run_cli("s1_deploy", "deploy")
    check(r["rc"] == 0, "деплой: rc=0")
    check(actions(r) == {("report", REPORT_A): "created", ("report", REPORT_B): "created",
                         ("file", CSV): "created", ("file", CSV_RU): "created"}, "деплой: 2 отчёта и 2 файла created (A1, A3)")
    a, b = report_state("Reports", REPORT_A), report_state("Reports", REPORT_B)
    check(bool(a) and a["label"] == f"P2 scenario {S['uid']}", f"отчёт '{REPORT_A}' найден, content залит: {a and a['label']}")
    check(bool(b), f"отчёт с апострофом '{REPORT_B}' находится фильтром members (B5)")
    if a:
        check(a["etag"] == a["meta_etag"], f"ETag отчёта и content общий: {a['etag']} / {a['meta_etag']}")
    for name in (CSV, CSV_RU):
        f = file_state("Reports", name)
        out("  файл: " + jdump({k: v for k, v in (f or {}).items() if k != "data"}))
        check(bool(f) and f["name"] == name, f"файл '{name}' создан с этим именем (Content-Disposition)")
        check(bool(f) and (f["contentType"] or "").startswith("text/csv"), f"contentType '{name}' = text/csv")
    S["snap1"] = {"a": a and {k: a[k] for k in ("uri", "etag", "modified")}}
    save_state()


def step_s2():
    out("\n================ ШАГ 2: ещё 2 деплоя -> 0 изменений")
    write_build()
    for i in range(2):
        r = run_cli(f"s2_deploy{i + 1}", "deploy")
        check(r["rc"] == 0 and r["mutating"] == [], f"повтор {i + 1}: 0 изменяющих запросов")
        check(set(actions(r).values()) == {"skipped"}, f"повтор {i + 1}: всё skipped {actions(r)}")
    a = report_state("Reports", REPORT_A)
    check(a and a["etag"] == S["snap1"]["a"]["etag"], f"ETag отчёта не изменился: {a and a['etag']}")


def step_s3():
    out("\n================ ШАГ 3: меняем отчёт и CSV -> update")
    write_build(report_label=f"P2 scenario {S['uid']} v2", csv_tail=b"B;200\n")
    before = report_state("Reports", REPORT_A)
    fbefore = file_state("Reports", CSV)
    r = run_cli("s3_deploy", "deploy")
    check(r["rc"] == 0, "rc=0")
    check(actions(r).get(("report", REPORT_A)) == "updated" and actions(r).get(("file", CSV)) == "updated",
          f"отчёт и CSV updated, остальные skipped: {actions(r)}")
    after = report_state("Reports", REPORT_A)
    fafter = file_state("Reports", CSV)
    check(after["label"].endswith("v2") and after["etag"] != before["etag"], f"content обновлён, ETag {before['etag']} -> {after['etag']}")
    check(fafter["etag"] != fbefore["etag"] and (fafter["data"] or b"").endswith(b"B;200\n" if isinstance(fafter["data"], bytes) else "B;200\n"),
          f"CSV обновлён (A4), ETag {fbefore['etag']} -> {fafter['etag']}")
    r = run_cli("s3_repeat", "deploy")
    check(r["mutating"] == [], "повтор после update: 0 изменений")


def _hooked_client(after_get):
    """Клиент инструмента, у которого после первого GET …/content вызывается after_get() (чужая правка)."""
    from amldeploy.viya.client import ViyaClient
    base = client()
    c = ViyaClient(base.host, base.session, base.token, timeout=base.timeout)
    orig = c.send
    fired = {"n": 0}

    def send(method, uri, **kw):
        resp = orig(method, uri, **kw)
        if method == "GET" and uri.endswith("/content") and not fired["n"]:
            fired["n"] += 1
            after_get()
        return resp
    c.send = send
    return c


def step_s4():
    out("\n================ ШАГ 4: 412 — параллельная правка между GET и PUT")
    from amldeploy import content_tree
    from amldeploy.viya import content
    write_build(report_label=f"P2 scenario {S['uid']} v3", csv_tail=b"C;300\n")
    tree = content_tree.scan_dir(os.path.join(S["build_dir"], "content"))
    item = next(r for r in tree.reports if r.name == REPORT_A)
    furi = folder_uri(f"{S['root_path']}/Reports")
    st0 = report_state("Reports", REPORT_A)

    def foreign_put(label):
        def edit():
            cur = report_state("Reports", REPORT_A)
            body = copy.deepcopy(cur["content"])
            body["label"] = label
            st, _, h = req("PUT", f"{cur['uri']}/content", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                           etag=cur["etag"], content_type=REPORT_CONTENT_MEDIA, accept=REPORT_CONTENT_MEDIA)
            out(f"  чужая правка label={label!r}: PUT с If-Match={cur['etag']} -> HTTP {st}, новый ETag {h.get('ETag')}")
        return edit

    out("  4a: чужая правка отличается -> 412 -> перечитать -> один повтор")
    res = content.deploy_report(_hooked_client(foreign_put("foreign edit")), furi, item, log=out)
    after = report_state("Reports", REPORT_A)
    check(res[0] == "updated" and "412" in (res[1] or ""), f"результат {res}")
    check(after["label"].endswith("v3"), f"итоговый label — наш: {after['label']!r}")

    out("  4b: чужая правка = наше содержимое -> 412 -> перечитать -> совпадает -> skipped")
    write_build(report_label=f"P2 scenario {S['uid']} v4", csv_tail=b"C;300\n")
    tree = content_tree.scan_dir(os.path.join(S["build_dir"], "content"))
    item = next(r for r in tree.reports if r.name == REPORT_A)
    res = content.deploy_report(_hooked_client(foreign_put(f"P2 scenario {S['uid']} v4")), furi, item, log=out)
    check(res[0] == "skipped", f"результат {res} (если 'updated' без 412 — сервер не сменил ETag на PUT с тем же label?)")

    out("  4c: файл — чужая правка между GET и PUT")
    fitem = next(f for f in tree.files if f.name == CSV)

    def foreign_file():
        cur = file_state("Reports", CSV)
        st, _, h = req("PUT", f"{cur['uri']}/content", data=b"foreign;1\n", etag=cur["content_etag"],
                       content_type="text/csv")
        out(f"  чужая правка файла: HTTP {st}, ETag {h.get('ETag')}")
    res = content.deploy_file(_hooked_client(foreign_file), furi, fitem, log=out)
    fafter = file_state("Reports", CSV)
    check(res[0] == "updated" and "412" in (res[1] or ""), f"файл: {res}")
    data = fafter["data"] if isinstance(fafter["data"], bytes) else fafter["data"].encode("utf-8")
    check(data.endswith(b"C;300\n"), "итоговые байты файла — наши")

    out("  4d (информационно, A5): PUT content без If-Match у существующего отчёта")
    cur = report_state("Reports", REPORT_A)
    st, body, _ = req("PUT", f"{cur['uri']}/content", data=json.dumps(cur["content"]).encode("utf-8"),
                      content_type=REPORT_CONTENT_MEDIA, accept=REPORT_CONTENT_MEDIA)
    out(f"  -> HTTP {st} {str(body)[:200]}")
    check(st == 428, "без If-Match -> 428 (если 200/204 — сервер If-Match не требует; клиентская логика от этого не зависит)")
    st, body, _ = req("PUT", f"{cur['uri']}/content", data=json.dumps(cur["content"]).encode("utf-8"),
                      etag='"stale-etag"', content_type=REPORT_CONTENT_MEDIA, accept=REPORT_CONTENT_MEDIA)
    check(st == 412, f"устаревший If-Match -> 412 (получено {st})")
    S["st0_etag"] = st0["etag"]
    save_state()
    write_build(report_label=f"P2 scenario {S['uid']} v4", csv_tail=b"C;300\n")
    r = run_cli("s4_repeat", "deploy")
    check(r["rc"] == 0, f"деплой после проб: {actions(r)}")


def _other_state():
    return report_state("Other", f"Foreign {S['uid']}", base=S["scratch"])


def step_s5():
    out("\n================ ШАГ 5: чужой отчёт в <scratch>/Other — вне корня проекта")
    rid = create_report_direct("Other", f"Foreign {S['uid']}", "foreign", base=S["scratch"])
    S["direct"]["other_report"] = rid
    save_state()
    before = _other_state()
    r = run_cli("s5_deploy_allow_delete", "deploy", "--allow-delete")
    after = _other_state()
    check(r["rc"] == 0, "rc=0")
    check(after is not None and after["etag"] == before["etag"], "чужой отчёт в Other цел, ETag не изменился")
    check(not any("/reports/reports/" + rid in m["path"] for m in r["mutating"]), "к чужому отчёту изменяющих запросов нет")


SUB_CSV = "p2_sub.csv"     # наш файл в Reports/Sub: делает вложенную подпапку частью сборки

MEMBERS_WAIT = 30          # с: список members папки в Viya обновляется после DELETE с задержкой (стенд, s6)
MEMBERS_POLL = 2.5         # с: интервал опроса members


def wait_members(furi, expected, timeout=MEMBERS_WAIT, poll=MEMBERS_POLL):
    """Имена членов папки furi, опрашивая members каждые poll с, пока они не станут равны expected (список имён,
    порядок не важен) или не истечёт timeout. Возвращает (имена, секунд ожидания) — последний увиденный список."""
    from amldeploy.viya import folders
    start = time.time()
    while True:
        names = [m.get("name") for m in folders.get_folder_members(client(), furi)]
        waited = round(time.time() - start, 1)
        if sorted(names) == sorted(expected) or waited >= timeout:
            return names, waited
        time.sleep(poll)


def step_s6():
    out("\n================ ШАГ 6: --allow-delete убирает лишнее во всём дереве под корнем проекта")
    from amldeploy.viya import folders
    uid = S["uid"]
    # та же сборка, что после s4, плюс наш файл во вложенной подпапке Reports/Sub
    write_build(report_label=f"P2 scenario {uid} v4", csv_tail=b"C;300\n",
                extra={f"Reports/Sub/{SUB_CSV}": b"sub;1\n"})
    d = S["direct"]
    d["extra_sub_report"] = create_report_direct("Reports/Sub", f"P2 extra sub {uid}", "extra")
    d["extra_sub_file"] = create_file_direct("Reports/Sub", "p2_extra_sub.txt", b"extra", "text/plain")
    d["extra_stray_report"] = create_report_direct("Stray", f"P2 extra stray {uid}", "extra")
    d["extra_stray_file"] = create_file_direct("Stray", "p2_extra_stray.txt", b"extra", "text/plain")
    d["typed_file"] = create_file_direct("Reports", "p2_job_form", b"<html></html>", "text/html",
                                         type_def="file_jobForm")
    save_state()
    furi = folder_uri(f"{S['root_path']}/Reports")
    listing = folders.get_folder_members(client(), furi)
    fields = ("name", "contentType", "typeDefName", "uri", "type")
    typed = [m for m in listing if m.get("name") == "p2_job_form"]
    out("  член папки служебного файла: " + jdump([{k: m.get(k) for k in fields} for m in typed]))
    check(bool(typed) and typed[0].get("typeDefName") == "file_jobForm", "typeDefName виден в members")
    # A0: файл, созданный POST без typeDefName — Files API, вероятно, сам ставит typeDefName="file"
    sub_uri = folder_uri(f"{S['root_path']}/Reports/Sub")
    plain = [m for m in folders.get_folder_members(client(), sub_uri) if m.get("name") == "p2_extra_sub.txt"]
    out("  член папки обычного файла (POST без typeDefName): " + jdump([{k: m.get(k) for k in fields} for m in plain]))
    check(bool(plain) and folders.is_plain_file(plain[0]),
          f"p2_extra_sub.txt — обычный файл (typeDefName нет или 'file'): {plain[0].get('typeDefName') if plain else None!r}")

    expected_wd = sorted([("file", "p2_extra_stray.txt"), ("file", "p2_extra_sub.txt"),
                          ("report", f"P2 extra stray {uid}"), ("report", f"P2 extra sub {uid}")])
    r = run_cli("s6_dryrun", "deploy", "--allow-delete", "--dry-run")
    wd = sorted((x["kind"], x["name"]) for x in r["report"].get("would_delete") or [])
    check(r["mutating"] == [] and wd == expected_wd, f"dry-run: 0 изменений, будет удалено ровно лишнее: {wd}")
    check(r["report"].get("content_folders_not_in_build") == ["Stray"],
          f"dry-run: папка Stray — «нет в сборке»: {r['report'].get('content_folders_not_in_build')}")
    guard = r["report"].get("delete_guard") or {}
    check(guard.get("count") == 4 and guard.get("blocked") is False,
          f"dry-run: предохранитель — 4 удаления, ниже порога 20: {guard}")
    r = run_cli("s6_deploy", "deploy", "--allow-delete")
    dels = sorted(m["path"] for m in r["mutating"] if m["method"] == "DELETE")
    check(dels == sorted([f"/files/files/{d['extra_sub_file']}", f"/reports/reports/{d['extra_sub_report']}",
                          f"/files/files/{d['extra_stray_file']}", f"/reports/reports/{d['extra_stray_report']}"]),
          f"DELETE только лишних (Reports/Sub и Stray): {dels} (A6)")
    check(not any(p.startswith("/folders/") for p in dels), "папки не удаляются")
    # сам объект после DELETE — 404 сразу (в отличие от members папки, см. ниже)
    for key in ("extra_sub_report", "extra_sub_file", "extra_stray_report", "extra_stray_file"):
        uri = f"/files/files/{d[key]}" if "file" in key else f"/reports/reports/{d[key]}"
        st, _, _ = req("GET", uri)
        check(st == 404, f"GET {uri} ({key}) сразу после деплоя -> 404: {st} (A6)")
    # members папки после DELETE обновляется с задержкой (стенд после c5aa2a1: 204 на DELETE, а GET members сразу
    # после прогона ещё показывал объекты) — ждём до MEMBERS_WAIT с
    sub_names, sub_wait = wait_members(sub_uri, [SUB_CSV])
    stray_uri = folder_uri(f"{S['root_path']}/Stray")
    stray_names, stray_wait = wait_members(stray_uri, []) if stray_uri else (None, 0)
    out(f"  ожидание members: Reports/Sub {sub_wait} с, Stray {stray_wait} с")
    check(sub_names == [SUB_CSV], f"в Reports/Sub остался только наш файл из сборки (ожидание до {MEMBERS_WAIT} с, "
                                  f"прошло {sub_wait} с): {sub_names}")
    check(stray_names == [], f"папка Stray цела и пуста (ожидание до {MEMBERS_WAIT} с, прошло {stray_wait} с): "
                             f"{stray_names}")
    names = [m.get("name") for m in folders.get_folder_members(client(), furi)]
    check("p2_job_form" in names, "служебный файл джоба цел")
    check(_other_state() is not None, "чужой отчёт в Other (вне корня проекта) цел")
    check(all(n in names for n in (REPORT_A, REPORT_B, CSV, CSV_RU)), "наши объекты из сборки на месте")


def _diff(a, b, path=""):
    """Пути, где a и b различаются."""
    if isinstance(a, dict) and isinstance(b, dict):
        out_ = []
        for k in sorted(set(a) | set(b), key=str):
            if k not in a or k not in b:
                out_.append(f"{path}/{k} ({'нет в PUT' if k not in a else 'нет в GET'})")
            else:
                out_ += _diff(a[k], b[k], f"{path}/{k}")
        return out_
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        out_ = []
        for i, (x, y) in enumerate(zip(a, b)):
            out_ += _diff(x, y, f"{path}[{i}]")
        return out_
    return [] if a == b else [path or "/"]


def step_s7():
    out("\n================ ШАГ 7: нормализация — что сервер меняет в content")
    from amldeploy.viya import content
    rid = create_report_direct("Probe", f"P2 probe {S['uid']}", "probe", base=S["scratch"])   # вне корня проекта
    S["direct"]["probe_report"] = rid
    save_state()
    sent = base_report()
    sent["label"] = "probe exact"
    st, _, h = req("GET", f"/reports/reports/{rid}/content", accept=REPORT_CONTENT_MEDIA)
    st, _, h = req("PUT", f"/reports/reports/{rid}/content", data=json.dumps(sent, ensure_ascii=False).encode("utf-8"),
                   etag=h.get("ETag"), content_type=REPORT_CONTENT_MEDIA, accept=REPORT_CONTENT_MEDIA)
    out(f"  PUT content (без volatile-полей, как в сборке): HTTP {st}")
    st1, got1, _ = req("GET", f"/reports/reports/{rid}/content", accept=REPORT_CONTENT_MEDIA)
    time.sleep(2)
    st2, got2, _ = req("GET", f"/reports/reports/{rid}/content", accept=REPORT_CONTENT_MEDIA)
    d_put = _diff(sent, got1)
    d_get = _diff(got1, got2)
    out("  PUT -> GET различия: " + jdump(d_put))
    out("  GET -> GET различия: " + jdump(d_get))
    top = sorted({p.split("/")[1].split("[")[0].split(" ")[0] for p in d_put + d_get if p.count("/") >= 1})
    uncovered = [k for k in top if k not in content.REPORT_VOLATILE_KEYS]
    out(f"  поля верхнего уровня с различиями: {top}; не покрыты REPORT_VOLATILE_KEYS: {uncovered}")
    check(content.normalize_report_content(sent) == content.normalize_report_content(got1),
          "normalize(PUT) == normalize(GET) (A7) — иначе уточнить REPORT_VOLATILE_KEYS списком выше")
    check(content.normalize_report_content(got1) == content.normalize_report_content(got2), "normalize(GET) стабилен")
    S["normalization"] = {"put_get": d_put, "get_get": d_get, "uncovered": uncovered}
    save_state()


def step_s8():
    out("\n================ ШАГ 8: очистка всего scratch")
    sys.path.insert(0, HERE)
    from conftest import _delete_folder_tree
    scratch = S.get("scratch") or S["root_path"]   # state.json старой версии сценария: scratch = root_path
    for attempt in range(5):
        root = folder_uri(scratch)
        if not root:
            out(f"  дерево {scratch} удалено (попыток: {attempt})")
            break
        _delete_folder_tree(client(), root)
        time.sleep(3)
    else:
        out(f"  !!! папка {scratch} не удалена за 5 попыток")
    out("\n  --- проверка")
    for key, rid in (S.get("direct") or {}).items():
        if not rid:
            continue
        uri = f"/files/files/{rid}" if "file" in key else f"/reports/reports/{rid}"
        st, _, _ = req("GET", uri)
        out(f"  GET {uri} ({key}) -> {st}")
        if st != 404:
            st, _, _ = req("DELETE", uri)
            out(f"    DELETE -> {st}")
    check(folder_uri(scratch) is None, f"папки {scratch} нет")
    st, d, _ = req("GET", "/reports/reports", params={"filter": f"contains(name,'{S['uid']}')", "limit": 50})
    left = [(i.get("name"), i.get("id")) for i in (d.get("items") or [])] if isinstance(d, dict) else d
    check(not left, f"отчётов с uid в имени не осталось: {left}")
    fails = [c["label"] for c in S.get("checks") or [] if not c["ok"]]
    out(f"\n  ИТОГ: проверок {len(S.get('checks') or [])}, не пройдено {len(fails)}: " + jdump(fails))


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
    ap.add_argument("--work", default="/tmp/p2scen")
    ap.add_argument("steps", nargs="+", choices=list(STEPS) + ["all"])
    args = ap.parse_args()
    CTX.update(env_file=os.path.abspath(args.env_file), insecure=args.insecure, work=os.path.abspath(args.work))
    os.makedirs(CTX["work"], exist_ok=True)
    all_mode = args.steps == ["all"]
    steps = list(STEPS) if all_mode else args.steps
    if steps[0] != "setup":
        load_state()
    sys.path.insert(0, SRC)
    try:
        for name in steps:
            if all_mode and name == "s8":
                continue  # очистка — в finally ниже, при любом исходе
            try:
                STEPS[name]()
            except Exception as e:  # шаг упал — фиксируем и идём дальше, s8 всё равно уберёт scratch
                out(f"  !!! шаг {name} упал: {type(e).__name__}: {e}")
                S.setdefault("checks", []).append({"label": f"шаг {name} без исключений", "ok": False})
                if not all_mode:
                    raise
            finally:
                save_state()
    finally:
        # режим all: scratch убирается при любом прерывании, включая KeyboardInterrupt и SystemExit
        if all_mode and (S.get("scratch") or S.get("root_path")):
            try:
                step_s8()
            except Exception as e:
                out(f"  !!! очистка s8 упала: {type(e).__name__}: {e} — запустите шаг s8 повторно")
            finally:
                save_state()


if __name__ == "__main__":
    main()
