"""
Фаза 2: reconcile отчётов VA и файлов SAS Content (create / update / skip / delete), ETag/If-Match,
412 (перечитать, сравнить, один повтор) и 428, владение (всё дерево под root_folder_path рекурсивно, кроме
ярлыков и служебных файлов джобов; без дерева content/ уборки нет), dry-run, идемпотентность и отчёт деплоя. Viya — FakeContentViya (поведение по фикстурам aml3).
"""
import copy
import json
import os
from urllib.parse import parse_qs, urlparse

import pytest

from amldeploy.settings import resolve_settings
from amldeploy.viya import content as content_mod
from amldeploy.viya import deploy as viya_deploy
from fake_viya_content import REPORT_CONTENT_MEDIA, FakeContentViya
from fake_viya_load import ENV_TEXT, mutations
from test_content_tree import report_content, write_tree

DEPLOY = """\
project: p2
content_dirs: [content]
root_folder_path: /Env/P2
default_timezone: UTC
"""

CSV = b"code;limit\nA;100\n"


def _silent(*_a, **_k):
    return None


def base_content():
    return {"Reports/Sales.report/content.json": json.dumps(report_content(), ensure_ascii=False, indent=1),
            "Reports/limits.csv": CSV}


def fake_env():
    fake = FakeContentViya()
    fake.add_folder("env", "Env")
    fake.add_folder("p2", "P2", "env")
    return fake


def run(requests_mock, tmp_path, fake, content=None, deploy=DEPLOY, jobs=None, dry_run=False, log=_silent, **kw):
    build_dir = tmp_path / "b"
    if build_dir.exists():
        import shutil
        shutil.rmtree(str(build_dir))
    files = {"deploy.yaml": deploy}
    files.update({"content/" + k: v for k, v in (base_content() if content is None else content).items()})
    if jobs:
        files["jobs/config.yaml"] = jobs
    write_tree(str(build_dir), files)
    fake.install(requests_mock)
    env = tmp_path / "viya-deploy.env"
    env.write_text(ENV_TEXT, encoding="utf-8")
    settings = resolve_settings(custom_config_root=str(tmp_path), env_file=str(env))
    return viya_deploy.run(settings, dry_run=dry_run, report_prefix=str(tmp_path / "rep"), log=log,
                           build_dir=str(build_dir), **kw)


def content_actions(report):
    return {(c["kind"], c["path"], c["name"]): c["action"] for c in report.content}


def folder_id(fake, name):
    return next(f["id"] for f in fake.folders.values() if f["name"] == name)


# --------------------------------------------------------------------------- create / skip / update


def test_create_report_and_file(requests_mock, tmp_path):
    fake = fake_env()
    report = run(requests_mock, tmp_path, fake)
    assert report.summary["failed"] == 0, report.to_dict()
    assert content_actions(report) == {("report", "Reports", "Sales"): "created",
                                       ("file", "Reports", "limits.csv"): "created"}
    assert report.summary["report_created"] == 1 and report.summary["file_created"] == 1

    reports_folder = folder_id(fake, "Reports")
    hist = requests_mock.request_history
    post_rep = next(r for r in hist if r.method == "POST" and urlparse(r.url).path == "/reports/reports")
    assert parse_qs(urlparse(post_rep.url).query)["parentFolderUri"] == [f"/folders/folders/{reports_folder}"]
    assert post_rep.headers["Content-Type"].startswith("application/vnd.sas.report+json")
    assert json.loads(post_rep.body) == {"name": "Sales"}
    put = next(r for r in hist if r.method == "PUT")
    assert put.headers["Content-Type"] == REPORT_CONTENT_MEDIA
    assert "If-Match" not in put.headers          # первый PUT content после POST — без If-Match
    assert put.body == base_content()["Reports/Sales.report/content.json"].encode("utf-8")   # как есть (Q3)

    post_file = next(r for r in hist if r.method == "POST" and urlparse(r.url).path == "/files/files")
    assert parse_qs(urlparse(post_file.url).query)["parentFolderUri"] == [f"/folders/folders/{reports_folder}"]
    assert post_file.headers["Content-Type"] == "text/csv"
    assert 'filename="limits.csv"' in post_file.headers["Content-Disposition"]
    assert post_file.body == CSV
    assert fake.file_by_name("limits.csv")["data"] == CSV


def test_repeat_deploy_has_no_changes(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    for _ in range(3):
        requests_mock.reset_mock()
        report = run(requests_mock, tmp_path, fake)
        assert mutations(requests_mock) == []
        assert set(content_actions(report).values()) == {"skipped"}
        assert report.summary["report_created"] == report.summary["report_updated"] == 0
        assert report.summary["file_created"] == report.summary["file_updated"] == 0


def test_lookup_by_members_filter_and_uri(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake, content={"Reports/c.report/report.yaml": "name: \"Client's report\"\n",
                                                "Reports/c.report/content.json": "{}"})
    requests_mock.reset_mock()
    run(requests_mock, tmp_path, fake, content={"Reports/c.report/report.yaml": "name: \"Client's report\"\n",
                                                "Reports/c.report/content.json": "{}"})
    filters = [parse_qs(urlparse(r.url).query).get("filter", [None])[0] for r in requests_mock.request_history
               if r.method == "GET" and urlparse(r.url).path.endswith("/members")]
    assert "and(eq(name,'Client''s report'),eq(contentType,'report'))" in filters   # B5
    rid = fake.report_by_name("Client's report")["id"]
    paths = [urlparse(r.url).path for r in requests_mock.request_history]
    assert f"/reports/reports/{rid}/content" in paths            # id объекта из uri, не id члена (m-…)
    assert not any("/m-" in p for p in paths)
    assert "/reports/reports" not in paths   # глобальный поиск /reports/reports?filter= не используется


def test_update_changed_report_and_file(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    rep = fake.report_by_name("Sales")
    etag_before = f'"reports-{rep["id"]}-{rep["n"]}"'
    changed = report_content()
    changed["label"] = "Sales v2"
    content = {"Reports/Sales.report/content.json": json.dumps(changed, ensure_ascii=False),
               "Reports/limits.csv": CSV + b"B;200\n"}
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=content)
    assert report.summary["failed"] == 0, report.to_dict()
    assert content_actions(report) == {("report", "Reports", "Sales"): "updated",
                                       ("file", "Reports", "limits.csv"): "updated"}
    puts = [r for r in requests_mock.request_history if r.method == "PUT"]
    assert [urlparse(p.url).path for p in puts] == [f"/reports/reports/{rep['id']}/content",
                                                    f"/files/files/{fake.file_by_name('limits.csv')['id']}/content"]
    assert puts[0].headers["If-Match"] == etag_before
    assert puts[1].headers["Content-Type"] == "text/csv" and puts[1].headers["If-Match"]
    assert fake.report_by_name("Sales")["content"]["label"] == "Sales v2"
    assert fake.file_by_name("limits.csv")["data"] == CSV + b"B;200\n"
    requests_mock.reset_mock()
    run(requests_mock, tmp_path, fake, content=content)
    assert mutations(requests_mock) == []


def test_volatile_fields_do_not_cause_update(requests_mock, tmp_path):
    """В репозитории content.json со старыми dateModified/history (как выгружен) — сервер отдаёт свои."""
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    rep = fake.report_by_name("Sales")
    rep["content"]["dateModified"] = "2030-01-01T00:00:00Z"
    rep["content"]["createdLocale"] = "de"
    rep["content"]["history"] = {"x": 1}
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake)
    assert mutations(requests_mock) == []
    assert content_actions(report)[("report", "Reports", "Sales")] == "skipped"
    # без нормализации content в Viya и в сборке различаются (иначе тест ничего не проверяет)
    assert report_content()["dateModified"] != "2030-01-01T00:00:00Z"
    assert rep["content"] != report_content()


def test_normalization_constant_and_fixture():
    a = report_content()
    assert content_mod.normalize_report_content(a) == content_mod.normalize_report_content(copy.deepcopy(a))
    present = [k for k in content_mod.REPORT_VOLATILE_KEYS if k in a]
    assert sorted(present) == sorted(content_mod.REPORT_VOLATILE_KEYS)   # все поля списка есть в фикстуре
    b = copy.deepcopy(a)
    for k in content_mod.REPORT_VOLATILE_KEYS:
        b[k] = "changed"
    assert content_mod.normalize_report_content(a) == content_mod.normalize_report_content(b)
    for key in ("label", "nextUniqueNameIndex", "xmlns", "@element"):
        c = copy.deepcopy(a)
        c[key] = "other"
        assert content_mod.normalize_report_content(a) != content_mod.normalize_report_content(c), key
    d = copy.deepcopy(a)
    d["dataDefinitions"][0]["businessItems"][0]["name"] = "bi99"
    assert content_mod.normalize_report_content(a) != content_mod.normalize_report_content(d)


# --------------------------------------------------------------------------- 412 / 428 / ETag


def _changed_content():
    changed = report_content()
    changed["label"] = "Sales v2"
    return {"Reports/Sales.report/content.json": json.dumps(changed, ensure_ascii=False), "Reports/limits.csv": CSV}


def _foreign_edit(label):
    def hook(fake):
        rep = fake.report_by_name("Sales")
        rep["content"]["label"] = label
        rep["n"] += 1
    return hook


def test_412_reread_differs_retry_once(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    rid = fake.report_by_name("Sales")["id"]
    fake.after_get[f"/reports/reports/{rid}/content"] = _foreign_edit("foreign")  # правка между GET и PUT
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=_changed_content())
    assert report.summary["failed"] == 0, report.to_dict()
    puts = [r for r in requests_mock.request_history if r.method == "PUT"]
    assert len(puts) == 2 and puts[0].headers["If-Match"] != puts[1].headers["If-Match"]
    assert content_actions(report)[("report", "Reports", "Sales")] == "updated"
    assert fake.report_by_name("Sales")["content"]["label"] == "Sales v2"
    entry = next(c for c in report.content if c["name"] == "Sales")
    assert "412" in entry["note"]


def test_412_reread_equal_is_skip(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    rid = fake.report_by_name("Sales")["id"]
    fake.after_get[f"/reports/reports/{rid}/content"] = _foreign_edit("Sales v2")  # кто-то залил то же самое
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=_changed_content())
    assert report.summary["failed"] == 0
    assert len([r for r in requests_mock.request_history if r.method == "PUT"]) == 1
    assert content_actions(report)[("report", "Reports", "Sales")] == "skipped"


def test_412_twice_is_error_not_overwrite(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    rid = fake.report_by_name("Sales")["id"]
    fake.put_status[f"/reports/reports/{rid}/content"] = [412, 412]
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=_changed_content())
    assert report.summary["failed"] == 1
    entry = next(c for c in report.content if c["name"] == "Sales")
    assert entry["action"] is None and "412" in entry["error"]
    assert len([r for r in requests_mock.request_history if r.method == "PUT"]) == 2
    assert fake.report_by_name("Sales")["content"]["label"] != "Sales v2"
    # ошибка одного объекта не останавливает остальные
    assert content_actions(report)[("file", "Reports", "limits.csv")] == "skipped"


def test_428_is_error(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    fid = fake.file_by_name("limits.csv")["id"]
    fake.put_status[f"/files/files/{fid}/content"] = [428]
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content={"Reports/limits.csv": b"new"})
    assert report.summary["failed"] == 1
    entry = next(c for c in report.content if c["name"] == "limits.csv")
    assert "428" in entry["error"]


def test_file_412_retry(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    f = fake.file_by_name("limits.csv")

    def edit(fk):
        fk.files[f["id"]]["data"] = b"foreign"
        fk.files[f["id"]]["n"] += 1
    fake.after_get[f"/files/files/{f['id']}/content"] = edit
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content={"Reports/limits.csv": b"mine"})
    assert report.summary["failed"] == 0, report.to_dict()
    assert fake.file_by_name("limits.csv")["data"] == b"mine"
    assert len([r for r in requests_mock.request_history if r.method == "PUT"]) == 2


def test_missing_etag_is_error_without_put(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    rid = fake.report_by_name("Sales")["id"]
    fake.no_etag.add(f"/reports/reports/{rid}/content")
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=_changed_content())
    assert report.summary["failed"] == 1
    assert [m for m in mutations(requests_mock) if m[0] == "PUT"] == []
    assert "ETag" in next(c for c in report.content if c["name"] == "Sales")["error"]


def test_report_content_read_with_content_accept(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    gets = [r for r in requests_mock.request_history
            if r.method == "GET" and urlparse(r.url).path.endswith("/content")
            and "/reports/" in urlparse(r.url).path]
    assert gets == []   # при создании content не читается
    # при повторе — только с Accept content
    requests_mock.reset_mock()
    run(requests_mock, tmp_path, fake)
    gets = [r for r in requests_mock.request_history
            if r.method == "GET" and urlparse(r.url).path.endswith("/content") and "/reports/" in r.url]
    assert gets and all(g.headers["Accept"] == REPORT_CONTENT_MEDIA for g in gets)


# --------------------------------------------------------------------------- владение и удаление


def _with_foreign(fake):
    """Соседняя папка /Env/Other (вне root_folder_path /Env/P2) с чужим отчётом; в Reports — чужой отчёт, файл,
    служебные файлы джоба (typeDefName) и job definition."""
    run_folder = folder_id(fake, "Reports")
    fake.add_folder("other", "Other", "env")
    fake.add_report("foreign-other", "Foreign", "other", {"@element": "SASReport"})
    fake.add_report("foreign-in", "Old report", run_folder, {"@element": "SASReport"})
    fake.add_file("old-csv", "old.csv", run_folder, b"x", "text/csv")
    fake.add_file("form", "job_form", run_folder, b"<html/>", "text/html", typeDefName="file_jobForm")
    fake.add_file("prompts", "job_prompts", run_folder, b"{}", "application/json", typeDefName="file_jobPrompts")
    fake.add_file("other-typed", "custom", run_folder, b"{}", "application/json", typeDefName="file_somethingElse")
    fake.add_def("jd", {"name": "some_job", "type": "Compute", "code": "x"}, run_folder)


def test_unexpected_listed_without_allow_delete(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    _with_foreign(fake)
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake)
    assert mutations(requests_mock) == []
    data = report.to_dict()
    assert sorted((m["kind"], m["name"]) for m in data["content_unexpected"]["Reports"]) == [
        ("file", "old.csv"), ("report", "Old report")]
    assert "Other" not in data["content_unexpected"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_allow_delete_removes_only_ours(requests_mock, tmp_path, dry_run):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    _with_foreign(fake)
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, allow_delete=True, dry_run=dry_run)
    muts = mutations(requests_mock)
    if dry_run:
        assert muts == []
        assert sorted((d["kind"], d["name"]) for d in report.to_dict()["would_delete"]) == [
            ("file", "old.csv"), ("report", "Old report")]
        assert report.summary["report_would_delete"] == 1 and report.summary["file_would_delete"] == 1
        assert "foreign-in" in fake.reports
        return
    assert sorted(muts) == [("DELETE", "/files/files/old-csv"), ("DELETE", "/reports/reports/foreign-in")]
    assert "foreign-other" in fake.reports                     # соседняя папка вне root_folder_path
    assert {"form", "prompts", "other-typed"} <= set(fake.files)  # служебные файлы джобов — никогда
    assert "jd" in fake.defs                                   # job definition контент-шаг не удаляет
    assert report.summary["report_deleted"] == 1 and report.summary["file_deleted"] == 1
    assert content_actions(report)[("report", "Reports", "Old report")] == "deleted"


def test_delete_failure_is_error(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    _with_foreign(fake)
    fake.deny_delete["/reports/reports/foreign-in"] = 403
    report = run(requests_mock, tmp_path, fake, allow_delete=True)
    assert report.summary["failed"] == 1
    assert "foreign-in" in fake.reports and "old-csv" not in fake.files


def test_folder_missing_in_build_is_emptied_of_reports_but_kept(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    report = run(requests_mock, tmp_path, fake, content={"Other/keep.csv": b"1"}, allow_delete=True)
    assert report.summary["failed"] == 0, report.to_dict()
    assert fake.report_by_name("Sales") is None and fake.file_by_name("limits.csv") is None
    assert "Reports" in [f["name"] for f in fake.folders.values()]          # папки не удаляются (п.4)
    assert report.to_dict()["content_folders_not_in_build"] == ["Reports"]
    assert "Reports" in report.to_text()


# --------------------------------------------------------------------------- dry-run


def test_dry_run_new_project_no_mutations(requests_mock, tmp_path):
    fake = fake_env()
    report = run(requests_mock, tmp_path, fake, dry_run=True, allow_delete=True)
    assert mutations(requests_mock) == []
    assert content_actions(report) == {("report", "Reports", "Sales"): "created",
                                       ("file", "Reports", "limits.csv"): "created"}
    assert "Reports" not in [f["name"] for f in fake.folders.values()]


def test_dry_run_update_no_mutations(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=_changed_content(), dry_run=True)
    assert mutations(requests_mock) == []
    assert content_actions(report)[("report", "Reports", "Sales")] == "updated"
    assert report.summary["report_updated"] == 1


# --------------------------------------------------------------------------- отчёт и конфиг


def test_report_text_and_json(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    text = open(str(tmp_path / "rep.txt"), encoding="utf-8").read()
    assert "--- Отчёты и файлы ---" in text
    assert "[report] Reports/Sales: created" in text
    assert "[file] Reports/limits.csv: created" in text
    data = json.load(open(str(tmp_path / "rep.json"), encoding="utf-8"))
    assert data["summary"]["report_created"] == 1
    assert {c["name"] for c in data["content"]} == {"Sales", "limits.csv"}


def test_my_folder_root_is_error_before_viya(requests_mock, tmp_path):
    fake = fake_env()
    with pytest.raises(RuntimeError, match="/Users/<user>/My Folder"):
        run(requests_mock, tmp_path, fake, deploy=DEPLOY.replace("/Env/P2", "/My Folder/P2"))
    assert requests_mock.request_history == []


# --------------------------------------------------------------------------- джобы из content/ и cleanup джобов


JOBS = """\
version: 3
root_folder_path: /Env/P2
modules:
  - folder_name: Reports
    jobs:
      - name: j1
        code: "%put j1;"
"""


def test_content_job_and_jobs_cleanup_keep_our_content(requests_mock, tmp_path):
    fake = fake_env()
    content = dict(base_content())
    content["Reports/j2.job/job.yaml"] = "description: from content\n"
    content["Reports/j2.job/code.sas"] = "%put j2;"
    deploy = DEPLOY.replace("content_dirs: [content]", "content_dirs: [content, jobs]")
    report = run(requests_mock, tmp_path, fake, content=content, deploy=deploy, jobs=JOBS)
    assert report.summary["failed"] == 0, report.to_dict()
    defs = {d["name"]: d for d in fake.defs.values()}
    assert defs["j2"]["code"] == "%put j2;" and defs["j2"]["description"] == "from content"
    # cleanup модуля Reports (jobs) с --allow-delete: наши отчёт и файл в той же папке не «лишние»
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=content, deploy=deploy, jobs=JOBS, allow_delete=True)
    assert mutations(requests_mock) == []
    assert report.to_dict()["unexpected_members"] == {}


def test_jobs_cleanup_never_deletes_typed_files_and_leaves_reports_to_content_step(requests_mock, tmp_path):
    fake = fake_env()
    deploy = DEPLOY.replace("content_dirs: [content]", "content_dirs: [content, jobs]")
    run(requests_mock, tmp_path, fake, content={}, deploy=deploy, jobs=JOBS)
    _with_foreign(fake)
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content={}, deploy=deploy, jobs=JOBS, allow_delete=True)
    deleted = sorted(mutations(requests_mock))
    # джобовый cleanup удаляет чужой job definition (как раньше); отчёты/файлы — не его дело, а шаг content без
    # дерева content/ в сборке уборку не выполняет; служебные файлы джобов не удаляются никогда
    assert deleted == [("DELETE", "/jobDefinitions/definitions/jd")], deleted
    assert {"form", "prompts", "other-typed", "old-csv"} <= set(fake.files) and "foreign-in" in fake.reports
    assert report.summary["failed"] == 0


# --------------------------------------------------------------------------- ревью кода фазы 2 (A0, 1–14)


FIXTURES_P2 = os.path.join(os.path.dirname(__file__), "..", "fixtures", "viya35", "phase2")


def _fixture_members(name="folder_members.json"):
    with open(os.path.join(FIXTURES_P2, name), encoding="utf-8") as f:
        return {m["name"]: m for m in json.load(f)["body"]["items"]}


def _kept(report, folder):
    return {(m["kind"], m["name"]): m for m in report.to_dict().get("content_kept", {}).get(folder, [])}


def test_a0_plain_file_and_member_kind_on_fixture():
    from amldeploy.viya import folders
    members = _fixture_members()
    assert all(m["type"] == "child" for m in members.values())       # поле type в фикстуре есть
    plain = members["ttst.sas"]
    assert "typeDefName" not in plain and folders.is_plain_file(plain)
    created = dict(plain, typeDefName="file")                           # так Files API ставит при POST (A0)
    assert folders.is_plain_file(created) and not folders.is_job_service_file(created)
    for name, tdn in (("test2", "file_jobForm"), ("test_promt", "file_jobPrompts")):
        assert members[name]["typeDefName"] == tdn
        assert not folders.is_plain_file(members[name]) and folders.is_job_service_file(members[name])
    assert folders.service_type(members["test2"]) == "file_jobForm"
    assert folders.service_type(created) is None
    # для известных префиксов uri решает префикс, а не contentType
    assert folders.member_kind({"contentType": "folder", "uri": "/files/files/x"}) == "file"
    assert folders.member_kind({"contentType": "file", "uri": "/reports/reports/x"}) == "report"
    assert folders.member_kind({"contentType": "dataPlan", "uri": "/dataPlans/plans/x"}) == "dataPlan"
    assert folders.member_kind({"uri": "/folders/folders/x"}) == "folder"


@pytest.mark.parametrize("dry_run", [False, True])
def test_a0_our_created_file_removed_from_build_is_deleted(requests_mock, tmp_path, dry_run):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    ours = fake.file_by_name("limits.csv")
    assert ours["typeDefName"] == "file"                     # фейк — как настоящая Viya
    fake.add_file("form", "job_form", folder_id(fake, "Reports"), b"<html/>", "text/html", typeDefName="file_jobForm")
    requests_mock.reset_mock()
    content = {"Reports/Sales.report/content.json": base_content()["Reports/Sales.report/content.json"]}
    report = run(requests_mock, tmp_path, fake, content=content, allow_delete=True, dry_run=dry_run)
    assert report.summary["failed"] == 0, report.to_dict()
    data = report.to_dict()
    assert [(m["kind"], m["name"]) for m in data["content_unexpected"]["Reports"]] == [("file", "limits.csv")]
    kept = _kept(report, "Reports")
    assert "file_jobForm" in kept[("file", "job_form")]["reason"]
    assert "job_form" in report.to_text() and "file_jobForm" in report.to_text()
    if dry_run:
        assert mutations(requests_mock) == []
        assert [(d["kind"], d["name"]) for d in data["would_delete"]] == [("file", "limits.csv")]
        return
    assert mutations(requests_mock) == [("DELETE", f"/files/files/{ours['id']}")]
    assert "form" in fake.files


def _foreign_everywhere(fake, sub_parent="Reports"):
    """Чужие отчёты и файлы в папке модуля джобов Reports, в подпапке <sub_parent>/Sub и в папке Extra, которой
    нет в сборке; ярлык и служебный файл джоба в Reports; чужой отчёт в соседней /Env/Other (вне корня)."""
    reports = folder_id(fake, "Reports")
    fake.add_folder("extra", "Extra", "p2")
    sub = next((f["id"] for f in fake.folders.values() if f["name"] == "Sub"), None)
    if sub is None:
        sub = "sub"
        fake.add_folder(sub, "Sub", folder_id(fake, sub_parent))
    fake.add_folder("other", "Other", "env")
    fake.add_report("foreign-in", "Old report", reports, {"@element": "SASReport"})
    fake.add_file("old-csv", "old.csv", reports, b"x", "text/csv", typeDefName="file")
    fake.add_report("sub-rep", "Sub report", sub, {"@element": "SASReport"})
    fake.add_file("extra-csv", "extra.csv", "extra", b"x", "text/csv")
    fake.add_report("foreign-other", "Foreign", "other", {"@element": "SASReport"})
    fake.add_file("form", "job_form", reports, b"<html/>", "text/html", typeDefName="file_jobForm")
    fake.references.append({"folder": reports, "name": "Shortcut", "contentType": "report",
                            "uri": "/reports/reports/foreign-other"})


@pytest.mark.parametrize("deploy, content", [
    (DEPLOY.replace("content_dirs: [content]", "content_dirs: [jobs]"), None),     # content/ не упаковывается
    (DEPLOY.replace("content_dirs: [content]", "content_dirs: [content, jobs]"), {".gitkeep": ""}),  # пустое
])
def test_no_content_tree_no_content_cleanup_even_with_allow_delete(requests_mock, tmp_path, deploy, content):
    """Защита от пустой сборки (аналог защиты 0 джобов; валидация фазы 2, №4): без дерева content/ (AML только с
    джобами) отчёты и файлы не удаляются даже с --allow-delete, дерево под корнем не обходится вообще (0 GET members
    вне папок модулей, ошибки листинга не возникают), причина — в отчёте (content_cleanup_skipped), лишних нет."""
    fake = fake_env()
    run(requests_mock, tmp_path, fake, content=content or {}, deploy=deploy, jobs=JOBS)
    # подпапка — не в папке модуля: лишние подпапки модуля убирает (как в v2) cleanup джобов, это не шаг content
    _foreign_everywhere(fake, sub_parent="Extra")
    fake.deny_get["/folders/folders/extra/members"] = 403       # обход дерева дал бы ошибку листинга (rc=1)
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=content or {}, deploy=deploy, jobs=JOBS, allow_delete=True)
    assert report.summary["failed"] == 0, report.to_dict()       # rc=0
    assert [m for m in mutations(requests_mock) if m[0] == "DELETE"] == []
    module = folder_id(fake, "Reports")
    # листинги папок целиком (без filter): только папка модуля; поиск подпапок по пути — фильтром по имени
    walked = [urlparse(r.url).path for r in requests_mock.request_history
              if r.method == "GET" and urlparse(r.url).path.endswith("/members") and "filter" not in r.qs]
    assert walked == [f"/folders/folders/{module}/members"], walked
    data = report.to_dict()
    skipped = data["content_cleanup_skipped"]
    assert "content/" in skipped and "--allow-delete" in skipped and "не обходится" in skipped
    assert skipped in report.to_text()
    assert data["would_delete"] == []
    assert data["content_unexpected"] == {} and data["content_folders_not_in_build"] == []
    assert "удаляются только с --allow-delete" not in report.to_text()


def test_v1_tree_with_only_job_dirs_does_not_clean_reports_and_files(requests_mock, tmp_path):
    """Валидация фазы 2, №1: дерево content/ только из каталогов *.job/ — отчётов и файлов в сборке нет, уборка
    отчётов и файлов под корнем не выполняется даже с --allow-delete (content_cleanup_skipped)."""
    fake = fake_env()
    content = {"Reports/j2.job/job.yaml": "code: '%put j2;'\n"}
    run(requests_mock, tmp_path, fake, content=content)
    _foreign_everywhere(fake, sub_parent="Extra")   # подпапки модуля — политика cleanup джобов, не шаг content
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=content, allow_delete=True)
    assert report.summary["failed"] == 0, report.to_dict()
    assert [m for m in mutations(requests_mock) if m[0] == "DELETE"] == []
    assert {"foreign-in", "sub-rep"} <= set(fake.reports) and {"old-csv", "extra-csv"} <= set(fake.files)
    data = report.to_dict()
    assert data["content_cleanup_skipped"] and data["content_unexpected"] == {}
    assert [j["job_name"] for m in data["modules"] for j in m["jobs"]] == ["j2"]


def test_content_dir_explicit_without_tree_is_error_before_viya(requests_mock, tmp_path):
    fake = fake_env()
    deploy = DEPLOY.replace("content_dirs: [content]", "content_dirs: [content, jobs]") + "content_dir: content\n"
    with pytest.raises(RuntimeError, match="content_dir"):
        run(requests_mock, tmp_path, fake, deploy=deploy, jobs=JOBS, content={".gitkeep": ""})
    assert requests_mock.request_history == []


def test_managed_folders_key_is_unknown(requests_mock, tmp_path):
    fake = fake_env()
    with pytest.raises(RuntimeError, match="managed_folders"):
        run(requests_mock, tmp_path, fake, deploy=DEPLOY + "managed_folders: [Reports]\n")
    assert requests_mock.request_history == []


def _foreign_managed_request(fake):
    """jobRequest другого проекта с той же меткой managedBy=deploy_job (для нас — «сирота»)."""
    fake.add_req({"id": "r-other", "name": "other", "jobDefinitionUri": "/jobDefinitions/definitions/x",
                  "properties": [{"name": "managedBy", "value": "deploy_job"}, {"name": "jobKey", "value": "X/y"}]})
    fake.add_sched("s-other", "other", "r-other")


@pytest.mark.parametrize("allow", [False, True])
def test_2_content_only_project_does_not_touch_job_requests(requests_mock, tmp_path, allow):
    fake = fake_env()
    _foreign_managed_request(fake)
    report = run(requests_mock, tmp_path, fake, allow_delete_orphans=allow)
    assert report.summary["failed"] == 0, report.to_dict()
    touched = [m for m in mutations(requests_mock) if "/jobExecution/" in m[1] or "/scheduler/" in m[1]]
    assert touched == []
    assert any(r["id"] == "r-other" for r in fake.reqs) and any(s["id"] == "s-other" for s in fake.scheds)
    # анализ показывается
    assert [r["name"] for r in report.to_dict()["orphans"]["our_orphan_requests"]] == ["other"]
    assert "джобов нет" in report.to_text()


def _takeover_build(tmp_path):
    write_tree(str(tmp_path), {"deploy.yaml": "content_dirs: [content]\nroot_folder_path: /Env\n"
                                              "default_timezone: UTC\n",
                               "content/Reports/limits.csv": CSV})


@pytest.mark.parametrize("failure", ["http500", "connection"])
def test_3_content_failure_after_takeovers_report_written(requests_mock, tmp_path, failure):
    import requests
    from fake_viya_load import fixture, run_deploy
    de = fixture("data_explorer_jobrequest.json")
    fake = FakeContentViya().standard()
    fake.add_req(de)
    fake.add_sched("s-de", "AML_CORE_INTEGRATION", de["id"])
    fake.add_folder("rep", "Reports", "root")
    if failure == "http500":
        fake.deny_get["/folders/folders/rep/members"] = 500
    else:
        fake.raise_on_get["/folders/folders/rep/members"] = requests.ConnectionError("connection reset")
    _takeover_build(tmp_path)
    report = run_deploy(requests_mock, tmp_path, fake, takeover_ids=[de["id"]])
    assert report.summary["failed"] >= 1
    (t,) = report.to_dict()["takeovers"]
    assert t["status"] == "deleted"                                     # takeovers выполнены
    errors = [c for c in report.content if c.get("error")]
    assert errors, report.to_dict()
    saved = json.loads((tmp_path / "rep.json").read_text(encoding="utf-8"))   # отчёт записан
    assert saved["summary"]["failed"] >= 1 and saved["takeovers"][0]["status"] == "deleted"
    # шаг content — после takeovers
    paths = [(r.method, urlparse(r.url).path) for r in requests_mock.request_history]
    i_take = paths.index(("DELETE", f"/jobExecution/jobRequests/{de['id']}"))
    i_members = paths.index(("GET", "/folders/folders/rep/members"))
    assert i_take < i_members


def test_3_precondition_failed_on_first_put_is_object_error(requests_mock, tmp_path):
    """412 на первом PUT content после POST (PreconditionFailed не HTTPError) — ошибка объекта, а не падение."""
    fake = fake_env()
    fake.add_folder("rep", "Reports", "p2")
    fake.put_status["/reports/reports/rep1/content"] = [412]
    report = run(requests_mock, tmp_path, fake)
    entry = next(c for c in report.content if c["name"] == "Sales")
    assert entry["action"] is None and "412" in entry["error"]
    assert content_actions(report)[("file", "Reports", "limits.csv")] == "created"
    assert (tmp_path / "rep.json").exists()


def test_5a_references_are_skipped_and_reported(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake)
    fake.add_folder("other", "Other", "env")                     # вне root_folder_path
    fake.add_report("foreign-other", "Foreign", "other", {"@element": "SASReport"})
    reports = folder_id(fake, "Reports")
    # ярлык с именем нашего отчёта и ярлык на чужой отчёт
    fake.references.append({"folder": reports, "name": "Sales", "contentType": "report",
                            "uri": "/reports/reports/foreign-other"})
    fake.references.append({"folder": reports, "name": "Shortcut", "contentType": "report",
                            "uri": "/reports/reports/foreign-other"})
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, allow_delete=True)
    assert report.summary["failed"] == 0, report.to_dict()
    assert mutations(requests_mock) == []
    assert "foreign-other" in fake.reports
    assert content_actions(report)[("report", "Reports", "Sales")] == "skipped"
    kept = _kept(report, "Reports")
    assert "ярлык" in kept[("report", "Shortcut")]["reason"]
    assert "Reports" not in report.to_dict()["content_unexpected"]


def test_5b_service_file_with_our_name_is_error_not_put(requests_mock, tmp_path):
    fake = fake_env()
    fake.add_folder("rep", "Reports", "p2")
    fake.add_file("svc", "limits.csv", "rep", b"<html/>", "text/html", typeDefName="file_jobForm")
    report = run(requests_mock, tmp_path, fake)
    entry = next(c for c in report.content if c["name"] == "limits.csv")
    assert entry["action"] is None and "file_jobForm" in entry["error"]
    assert not [m for m in mutations(requests_mock) if m[1].startswith("/files/")]
    assert fake.files["svc"]["data"] == b"<html/>"


def test_6_root_folder_by_path_not_by_name(requests_mock, tmp_path):
    """Одноимённая вложенная папка /X/Env не должна приниматься за корень /Env."""
    fake = FakeContentViya()
    fake.add_folder("x", "X")
    fake.add_folder("nested-env", "Env", "x")
    fake.add_folder("nested-p2", "P2", "nested-env")
    fake.add_folder("env", "Env")
    fake.add_folder("p2", "P2", "env")
    report = run(requests_mock, tmp_path, fake)
    assert report.summary["failed"] == 0, report.to_dict()
    reports = [f for f in fake.folders.values() if f["name"] == "Reports"]
    assert [f["parent"] for f in reports] == ["p2"]
    assert fake.report_by_name("Sales")["folder"] == reports[0]["id"]


def test_6_report_with_folder_name_is_not_a_folder(requests_mock, tmp_path):
    fake = fake_env()
    fake.add_report("r-reports", "Reports", "p2", {"@element": "SASReport"})   # отчёт с именем папки
    report = run(requests_mock, tmp_path, fake)
    assert report.summary["failed"] == 0, report.to_dict()
    folder = next(f for f in fake.folders.values() if f["name"] == "Reports")
    assert folder["parent"] == "p2"
    assert fake.report_by_name("Sales")["folder"] == folder["id"]
    assert fake.reports["r-reports"]["folder"] == "p2"


def test_9_file_created_under_other_name_is_deleted(requests_mock, tmp_path):
    fake = fake_env()
    fake.rename_on_create["limits.csv"] = "limits (1).csv"
    report = run(requests_mock, tmp_path, fake)
    entry = next(c for c in report.content if c["name"] == "limits.csv")
    assert entry["action"] is None and "limits (1).csv" in entry["error"]
    deletes = [m for m in mutations(requests_mock) if m[0] == "DELETE"]
    assert len(deletes) == 1 and deletes[0][1].startswith("/files/files/")
    assert fake.file_by_name("limits (1).csv") is None


@pytest.mark.parametrize("dry_run", [False, True])
def test_whole_root_tree_cleanup(requests_mock, tmp_path, dry_run):
    """Решение 2026-11-21: с --allow-delete лишние отчёты и файлы удаляются во всём дереве под root_folder_path
    рекурсивно — в папке модуля джобов, во вложенной подпапке content/, в папке, которой нет в сборке; ярлык,
    служебный файл джоба и соседняя папка вне корня не трогаются; папки не удаляются."""
    fake = fake_env()
    deploy = DEPLOY.replace("content_dirs: [content]", "content_dirs: [content, jobs]")
    content = dict(base_content(), **{"Reports/Sub/keep.csv": CSV})
    run(requests_mock, tmp_path, fake, content=content, deploy=deploy, jobs=JOBS)
    _foreign_everywhere(fake)
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=content, deploy=deploy, jobs=JOBS, allow_delete=True,
                 dry_run=dry_run)
    assert report.summary["failed"] == 0, report.to_dict()
    data = report.to_dict()
    assert data["content_cleanup_skipped"] is None
    expected = [("file", "Extra", "extra.csv"), ("file", "Reports", "old.csv"),
                ("report", "Reports", "Old report"), ("report", "Reports/Sub", "Sub report")]
    action = "would_delete" if dry_run else "deleted"
    assert sorted(k for k, v in content_actions(report).items() if v == action) == expected
    assert data["content_folders_not_in_build"] == ["Extra"]
    kept = _kept(report, "Reports")
    assert set(kept) == {("report", "Shortcut"), ("file", "job_form")}
    if dry_run:
        assert mutations(requests_mock) == []
        assert sorted((d["kind"], d["name"]) for d in data["would_delete"]) == [
            ("file", "extra.csv"), ("file", "old.csv"), ("report", "Old report"), ("report", "Sub report")]
        return
    assert sorted(m for m in mutations(requests_mock)) == [
        ("DELETE", "/files/files/extra-csv"), ("DELETE", "/files/files/old-csv"),
        ("DELETE", "/reports/reports/foreign-in"), ("DELETE", "/reports/reports/sub-rep")]
    assert "foreign-other" in fake.reports and "form" in fake.files
    assert {"extra", "other"} <= set(fake.folders) and fake.report_by_name("Sales") is not None
    assert fake.file_by_name("keep.csv") is not None and fake.report_by_name("Sales") is not None


def test_unexpected_in_nested_folder_listed_without_allow_delete(requests_mock, tmp_path):
    fake = fake_env()
    content = dict(base_content(), **{"Reports/Sub/keep.csv": CSV})
    run(requests_mock, tmp_path, fake, content=content)
    fake.add_report("sub-rep", "Sub report", folder_id(fake, "Sub"), {"@element": "SASReport"})
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content=content)
    assert mutations(requests_mock) == []
    assert [m["name"] for m in report.to_dict()["content_unexpected"]["Reports/Sub"]] == ["Sub report"]
    assert "sub-rep" in fake.reports


def test_13_content_disposition_non_ascii():
    value = content_mod.content_disposition("Лимиты 2026.csv")
    value.encode("latin-1")                                   # заголовок HTTP передаётся
    assert 'filename="?????? 2026.csv"' in value
    assert "filename*=UTF-8''%D0%9B%D0%B8%D0%BC%D0%B8%D1%82%D1%8B%202026.csv" in value
    assert "filename*" not in content_mod.content_disposition("limits.csv")
    assert content_mod.content_disposition('a"b.csv') == 'attachment; filename="a\\"b.csv"'


# --------------------------------------------------------------------------- валидация фазы 2 (№2, 3, 6, 7)


JOBS_JOBS_ONLY_DEPLOY = DEPLOY.replace("content_dirs: [content]", "content_dirs: [jobs]")


def test_v2_module_cleanup_never_deletes_references(requests_mock, tmp_path):
    """Ярлык (type=reference) в папке модуля указывает на объект вне корня: cleanup модулей его не удаляет (иначе
    DELETE по uri ярлыка удалил бы целевой объект), а показывает в отчёте (kept_members) с причиной."""
    fake = fake_env()
    run(requests_mock, tmp_path, fake, content={}, deploy=JOBS_JOBS_ONLY_DEPLOY, jobs=JOBS)
    fake.add_folder("other", "Other", "env")                                   # вне root_folder_path
    fake.add_def("jd-out", {"name": "outside_job", "type": "Compute", "code": "x"}, "other")
    reports = folder_id(fake, "Reports")
    fake.references.append({"folder": reports, "name": "Other link", "contentType": "folder",
                            "uri": "/folders/folders/other"})
    fake.references.append({"folder": reports, "name": "outside_job", "contentType": "jobDefinition",
                            "uri": "/jobDefinitions/definitions/jd-out"})
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content={}, deploy=JOBS_JOBS_ONLY_DEPLOY, jobs=JOBS,
                 allow_delete=True)
    assert report.summary["failed"] == 0, report.to_dict()
    assert [m for m in mutations(requests_mock) if m[0] == "DELETE"] == []
    assert "other" in fake.folders and "jd-out" in fake.defs
    data = report.to_dict()
    assert data["unexpected_members"] == {}
    kept = {m["name"]: m for m in data["kept_members"]["Reports"]}
    assert set(kept) == {"Other link", "outside_job"}
    assert all("ярлык" in m["reason"] for m in kept.values())
    assert kept["Other link"]["uri"] == "/folders/folders/other"
    assert "Other link" in report.to_text()


NESTED_JOBS = JOBS + """\
  - folder_name: Reports/Sub
    jobs:
      - name: j_sub
        code: "%put sub;"
"""


def test_v3_nested_module_folder_is_not_unexpected_in_parent(requests_mock, tmp_path):
    """Модули Reports и Reports/Sub: папка Sub в модуле Reports — из сборки (DeployModel.build_folders), не лишняя."""
    fake = fake_env()
    run(requests_mock, tmp_path, fake, content={}, deploy=JOBS_JOBS_ONLY_DEPLOY, jobs=NESTED_JOBS)
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content={}, deploy=JOBS_JOBS_ONLY_DEPLOY, jobs=NESTED_JOBS,
                 allow_delete=True)
    assert report.summary["failed"] == 0, report.to_dict()
    assert mutations(requests_mock) == []
    assert report.to_dict()["unexpected_members"] == {}


def test_v3_module_delete_error_is_failed_and_run_continues(requests_mock, tmp_path):
    """Ошибка DELETE лишнего объекта модуля — в failed; остальные лишние удаляются, шаг content и анализ сирот
    выполняются, отчёт пишется."""
    fake = fake_env()
    deploy = DEPLOY.replace("content_dirs: [content]", "content_dirs: [content, jobs]")
    run(requests_mock, tmp_path, fake, deploy=deploy, jobs=JOBS)
    reports = folder_id(fake, "Reports")
    fake.add_def("jd-a", {"name": "a_foreign", "type": "Compute", "code": "x"}, reports)
    fake.add_def("jd-b", {"name": "b_foreign", "type": "Compute", "code": "x"}, reports)
    fake.deny_delete["/jobDefinitions/definitions/jd-a"] = 403
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, deploy=deploy, jobs=JOBS, allow_delete=True)
    assert report.summary["failed"] == 1, report.to_dict()
    assert "jd-a" in fake.defs and "jd-b" not in fake.defs
    data = report.to_dict()
    (err,) = data["member_errors"]
    assert err["folder_name"] == "Reports" and err["name"] == "a_foreign" and "403" in err["error"]
    assert [d["name"] for d in data["deleted"] if d["kind"] == "member"] == ["b_foreign"]
    assert content_actions(report)[("report", "Reports", "Sales")] == "skipped"     # шаг content выполнен
    assert data["orphans"] is not None                                               # анализ сирот выполнен
    assert "a_foreign" in report.to_text()
    saved = json.loads((tmp_path / "rep.json").read_text(encoding="utf-8"))
    assert saved["summary"]["failed"] == 1


def test_v6_unexpected_line_without_allow_delete_hint_when_cleanup_skipped():
    from amldeploy.viya.reporting import Report
    report = Report()
    report.set_content_unexpected("Reports", [{"kind": "report", "name": "Old", "uri": "/reports/reports/x"}])
    assert "удаляются только с --allow-delete" in report.to_text()
    report.set_content_cleanup_skipped("уборка пропущена")
    text = report.to_text()
    assert "удаляются только с --allow-delete" not in text and "Old" in text


def test_v7_member_without_uri_is_skipped_with_warning(requests_mock, tmp_path):
    """Член папки без uri не обрывает прогон: уборка (шаг content и модули) его пропускает и показывает в отчёте."""
    fake = fake_env()
    deploy = DEPLOY.replace("content_dirs: [content]", "content_dirs: [content, jobs]")
    run(requests_mock, tmp_path, fake, deploy=deploy, jobs=JOBS)
    reports = folder_id(fake, "Reports")
    original = fake._members

    def members(fid):
        out = original(fid)
        if fid == reports:
            out += [{"id": "m-x", "name": "No uri report", "contentType": "report", "type": "child"},
                    {"id": "m-y", "name": "No uri plan", "contentType": "dataPlan", "type": "child"},
                    {"id": "m-z", "name": "No uri folder", "contentType": "folder", "type": "child"}]
        return out

    fake._members = members
    logs = []
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, deploy=deploy, jobs=JOBS, allow_delete=True,
                 log=lambda *a, **_k: logs.append(" ".join(str(x) for x in a)))
    assert report.summary["failed"] == 0, report.to_dict()
    assert mutations(requests_mock) == []
    data = report.to_dict()
    assert data["unexpected_members"] == {} and data["content_unexpected"] == {}
    kept = _kept(report, "Reports")
    assert "uri" in kept[("report", "No uri report")]["reason"]
    module_kept = {m["name"]: m for m in data["kept_members"]["Reports"]}
    assert set(module_kept) == {"No uri plan", "No uri folder"}
    assert all("uri" in m["reason"] for m in module_kept.values())
    assert any("No uri folder" in line for line in logs)


def test_v7_member_uri_error_is_runtime_error():
    from amldeploy.viya import folders
    with pytest.raises(RuntimeError, match="uri"):
        folders.member_uri({"name": "x", "contentType": "report"})
