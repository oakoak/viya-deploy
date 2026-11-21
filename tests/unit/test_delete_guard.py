"""
Решения владельца 2026-11-21:
1) лишние подпапки папок модулей джобов не удаляются (ни пустые, ни непустые) — только в отчёте, по общему правилу
   «папки инструмент не удаляет» (content_folders_not_in_build);
2) предохранитель от массового удаления: если деплой с --allow-delete / --allow-delete-orphans собирается удалить больше
   --max-delete объектов (дефолт 20), он не удаляет ничего (ошибка в отчёте, failed -> rc=1). Подсчёт — до первого
   DELETE по всем шагам: лишние job definitions модулей, отчёты, файлы, jobRequest-сироты (вместе с расписанием — один
   объект).
"""
import json

import pytest

from amldeploy import cli
from amldeploy.viya import deploy as viya_deploy
from fake_viya_load import mutations
from test_content_deploy import DEPLOY, JOBS, JOBS_JOBS_ONLY_DEPLOY, fake_env, folder_id, run

WITH_JOBS_DEPLOY = DEPLOY.replace("content_dirs: [content]", "content_dirs: [content, jobs]")


def deletes(requests_mock):
    return [m for m in mutations(requests_mock) if m[0] == "DELETE"]


# --------------------------------------------------------------------------- 1. подпапки модулей не удаляются


def test_empty_module_subfolder_is_not_deleted_but_reported(requests_mock, tmp_path):
    fake = fake_env()
    run(requests_mock, tmp_path, fake, content={}, deploy=JOBS_JOBS_ONLY_DEPLOY, jobs=JOBS)
    fake.add_folder("junk", "junk", folder_id(fake, "Reports"))
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content={}, deploy=JOBS_JOBS_ONLY_DEPLOY, jobs=JOBS,
                 allow_delete=True)
    assert report.summary["failed"] == 0, report.to_dict()
    assert deletes(requests_mock) == []
    assert "junk" in fake.folders
    data = report.to_dict()
    assert data["unexpected_members"] == {} and data["would_delete"] == [] and data["deleted"] == []
    assert data["content_folders_not_in_build"] == ["Reports/junk"]
    assert "empty_folders" not in data
    assert "Reports/junk" in report.to_text() and "не удаляются" in report.to_text()


@pytest.mark.parametrize("dry_run", [False, True])
def test_nonempty_module_subfolder_is_not_deleted_but_reported(requests_mock, tmp_path, dry_run):
    fake = fake_env()
    run(requests_mock, tmp_path, fake, content={}, deploy=JOBS_JOBS_ONLY_DEPLOY, jobs=JOBS)
    fake.add_folder("stuff", "stuff", folder_id(fake, "Reports"))
    fake.add_def("jd-in-sub", {"name": "nested_job", "type": "Compute", "code": "x"}, "stuff")
    fake.add_folder("deeper", "deeper", "stuff")
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, content={}, deploy=JOBS_JOBS_ONLY_DEPLOY, jobs=JOBS,
                 allow_delete=True, dry_run=dry_run)
    assert report.summary["failed"] == 0, report.to_dict()
    assert deletes(requests_mock) == []
    assert {"stuff", "deeper"} <= set(fake.folders) and "jd-in-sub" in fake.defs
    data = report.to_dict()
    assert data["unexpected_members"] == {} and data["would_delete"] == []
    assert data["content_folders_not_in_build"] == ["Reports/stuff"]


def test_module_subfolder_listed_once_when_content_step_also_walks_it(requests_mock, tmp_path):
    """С деревом content/ шаг content тоже видит эту подпапку как «нет в сборке»: в отчёте она один раз; её отчёты
    шаг content убирает как обычно, сама папка остаётся."""
    fake = fake_env()
    run(requests_mock, tmp_path, fake, deploy=WITH_JOBS_DEPLOY, jobs=JOBS)
    fake.add_folder("stuff", "stuff", folder_id(fake, "Reports"))
    fake.add_report("old-rep", "Old", "stuff", {"@element": "SASReport"})
    requests_mock.reset_mock()
    report = run(requests_mock, tmp_path, fake, deploy=WITH_JOBS_DEPLOY, jobs=JOBS, allow_delete=True)
    assert report.summary["failed"] == 0, report.to_dict()
    assert deletes(requests_mock) == [("DELETE", "/reports/reports/old-rep")]
    assert "stuff" in fake.folders
    assert report.to_dict()["content_folders_not_in_build"] == ["Reports/stuff"]


def test_find_empty_subfolders_removed():
    from amldeploy.viya import cleanup
    assert not hasattr(cleanup, "find_empty_subfolders")


# --------------------------------------------------------------------------- 2. предохранитель


def _foreign_defs(fake, n, folder="Reports"):
    fid = folder_id(fake, folder)
    for i in range(n):
        fake.add_def(f"jd-{i:02d}", {"name": f"foreign_{i:02d}", "type": "Compute", "code": "x"}, fid)


def _foreign_reports(fake, n, folder="Reports"):
    fid = folder_id(fake, folder)
    for i in range(n):
        fake.add_report(f"rep-{i:02d}", f"Old {i:02d}", fid, {"@element": "SASReport"})


def _foreign_files(fake, n, folder="Reports"):
    fid = folder_id(fake, folder)
    for i in range(n):
        fake.add_file(f"file-{i:02d}", f"old_{i:02d}.csv", fid, b"x", "text/csv")


def _orphans(fake, n):
    for i in range(n):
        fake.add_req({"id": f"orph-{i:02d}", "name": f"gone_{i:02d}",
                      "jobDefinitionUri": f"/jobDefinitions/definitions/gone{i}",
                      "properties": [{"name": "managedBy", "value": "deploy_job"},
                                     {"name": "jobKey", "value": f"Old/gone_{i:02d}"}]})
        fake.add_sched(f"s-orph-{i:02d}", f"gone_{i:02d}", f"orph-{i:02d}")


def _prepared(requests_mock, tmp_path, reports=0, files=0, defs=0, orphans=0):
    fake = fake_env()
    run(requests_mock, tmp_path, fake, deploy=WITH_JOBS_DEPLOY, jobs=JOBS)
    _foreign_reports(fake, reports)
    _foreign_files(fake, files)
    _foreign_defs(fake, defs)
    _orphans(fake, orphans)
    requests_mock.reset_mock()
    return fake


def _run(requests_mock, tmp_path, fake, **kw):
    kw.setdefault("allow_delete", True)
    return run(requests_mock, tmp_path, fake, deploy=WITH_JOBS_DEPLOY, jobs=JOBS, **kw)


def test_default_limit_is_20():
    assert viya_deploy.DEFAULT_MAX_DELETE == 20


def test_21_candidates_default_limit_blocks_all_deletes(requests_mock, tmp_path):
    fake = _prepared(requests_mock, tmp_path, reports=21)
    logs = []
    report = _run(requests_mock, tmp_path, fake, log=lambda *a, **_k: logs.append(" ".join(map(str, a))))
    assert deletes(requests_mock) == []
    assert len([r for r in fake.reports if r.startswith("rep-")]) == 21
    assert report.summary["failed"] >= 1                         # rc=1
    data = report.to_dict()
    guard = data["delete_guard"]
    assert guard["blocked"] is True and guard["count"] == 21 and guard["limit"] == 20
    assert guard["by_kind"] == {"report": 21}
    assert "21" in guard["message"] and "--max-delete" in guard["message"]
    assert data["deleted"] == [] and data["summary"]["report_deleted"] == 0
    # список лишних по-прежнему в отчёте — по нему владелец решает
    assert len(data["content_unexpected"]["Reports"]) == 21
    assert guard["message"] in report.to_text()
    assert any("21" in line and "--max-delete" in line for line in logs)
    saved = json.loads((tmp_path / "rep.json").read_text(encoding="utf-8"))
    assert saved["delete_guard"]["blocked"] is True and saved["summary"]["failed"] >= 1


def test_exactly_limit_is_allowed(requests_mock, tmp_path):
    fake = _prepared(requests_mock, tmp_path, reports=20)
    report = _run(requests_mock, tmp_path, fake)
    assert len(deletes(requests_mock)) == 20
    assert report.summary["failed"] == 0, report.to_dict()
    assert report.to_dict()["delete_guard"]["blocked"] is False


def test_max_delete_25_allows_21(requests_mock, tmp_path):
    fake = _prepared(requests_mock, tmp_path, reports=21)
    report = _run(requests_mock, tmp_path, fake, max_delete=25)
    assert len(deletes(requests_mock)) == 21
    assert report.summary["failed"] == 0, report.to_dict()
    assert report.summary["report_deleted"] == 21
    assert not [r for r in fake.reports if r.startswith("rep-")]


def test_max_delete_0_forbids_any_delete(requests_mock, tmp_path):
    fake = _prepared(requests_mock, tmp_path, reports=1, defs=1)
    report = _run(requests_mock, tmp_path, fake, max_delete=0, allow_delete_orphans=True)
    assert deletes(requests_mock) == []
    assert report.summary["failed"] >= 1
    guard = report.to_dict()["delete_guard"]
    assert guard["blocked"] is True and guard["count"] == 2 and guard["limit"] == 0
    assert "запрещено" in guard["message"]


def test_max_delete_0_without_candidates_is_ok(requests_mock, tmp_path):
    fake = _prepared(requests_mock, tmp_path)
    report = _run(requests_mock, tmp_path, fake, max_delete=0, allow_delete_orphans=True)
    assert report.summary["failed"] == 0, report.to_dict()
    assert deletes(requests_mock) == []


def test_sum_over_kinds_blocks_before_first_delete(requests_mock, tmp_path):
    """6 job definitions модуля (шаг модулей — первый по порядку) + 6 отчётов + 4 файла + 5 сирот с расписаниями = 21:
    ни одного DELETE, хотя каждого вида меньше порога; сирота с расписанием — один объект."""
    fake = _prepared(requests_mock, tmp_path, reports=6, files=4, defs=6, orphans=5)
    report = _run(requests_mock, tmp_path, fake, allow_delete_orphans=True)
    assert deletes(requests_mock) == []
    assert report.summary["failed"] >= 1
    guard = report.to_dict()["delete_guard"]
    assert guard["count"] == 21 and guard["blocked"] is True
    assert guard["by_kind"] == {"member": 6, "report": 6, "file": 4, "jobRequest (orphan)": 5}
    assert len([d for d in fake.defs if d.startswith("jd-")]) == 6 and len(fake.reqs) >= 5
    # сироты не удалены — им, как и без --allow-delete-orphans, приводится срок хранения
    assert {e["name"] for e in report.to_dict()["orphan_requests_expires"]} == {f"gone_{i:02d}" for i in range(5)}


def test_sum_over_kinds_within_limit_deletes_everything(requests_mock, tmp_path):
    fake = _prepared(requests_mock, tmp_path, reports=6, files=4, defs=6, orphans=5)
    report = _run(requests_mock, tmp_path, fake, allow_delete_orphans=True, max_delete=21)
    assert report.summary["failed"] == 0, report.to_dict()
    dels = deletes(requests_mock)
    # 21 объект: сирота — DELETE расписания + DELETE jobRequest
    assert len(dels) == 6 + 6 + 4 + 5 * 2
    assert not [d for d in fake.defs if d.startswith("jd-")] and not [r for r in fake.reqs if r["id"].startswith("orph")]
    assert len(report.to_dict()["deleted"]) == 21


def test_dry_run_guard_reports_would_fail(requests_mock, tmp_path):
    fake = _prepared(requests_mock, tmp_path, reports=11, defs=10)
    report = _run(requests_mock, tmp_path, fake, dry_run=True)
    assert mutations(requests_mock) == []
    data = report.to_dict()
    guard = data["delete_guard"]
    assert guard["blocked"] is True and guard["count"] == 21
    assert "dry-run" in guard["message"]
    assert data["would_delete"] == []                       # реальный прогон не удалил бы ничего
    assert report.summary["failed"] >= 1                     # rc=1 и в dry-run
    assert guard["message"] in report.to_text()


def test_dry_run_within_limit_lists_would_delete(requests_mock, tmp_path):
    fake = _prepared(requests_mock, tmp_path, reports=11, defs=10)
    report = _run(requests_mock, tmp_path, fake, dry_run=True, max_delete=21)
    assert mutations(requests_mock) == []
    assert report.summary["failed"] == 0, report.to_dict()
    assert len(report.to_dict()["would_delete"]) == 21


def test_no_delete_flags_no_guard(requests_mock, tmp_path):
    fake = _prepared(requests_mock, tmp_path, reports=30)
    report = _run(requests_mock, tmp_path, fake, allow_delete=False, max_delete=0)
    assert report.summary["failed"] == 0, report.to_dict()
    assert report.to_dict()["delete_guard"] is None
    assert len(report.to_dict()["content_unexpected"]["Reports"]) == 30


# --------------------------------------------------------------------------- CLI


def test_cli_max_delete_passed_to_deploy(monkeypatch, tmp_path):
    seen = {}

    class _R:
        summary = {"failed": 0}

    def fake_run(settings, **kw):
        seen.update(kw)
        return _R()

    monkeypatch.setattr(viya_deploy, "run", fake_run)
    assert cli.main(["--root", str(tmp_path), "deploy", "--allow-delete", "--max-delete", "25"]) == 0
    assert seen["max_delete"] == 25
    seen.clear()
    assert cli.main(["--root", str(tmp_path), "deploy", "--max-delete", "0"]) == 0
    assert seen["max_delete"] == 0
    seen.clear()
    assert cli.main(["--root", str(tmp_path), "deploy"]) == 0
    assert seen["max_delete"] == viya_deploy.DEFAULT_MAX_DELETE


@pytest.mark.parametrize("value", ["-1", "x"])
def test_cli_max_delete_rejects_bad_values(value):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["deploy", "--max-delete", value])


def test_cli_rc_nonzero_when_guard_blocks(requests_mock, tmp_path, monkeypatch):
    _prepared(requests_mock, tmp_path, reports=21)
    real_run = viya_deploy.run

    def wrapped(settings, **kw):
        kw.pop("config_path", None)
        kw.pop("schema_path", None)
        return real_run(settings, build_dir=str(tmp_path / "b"), report_prefix=str(tmp_path / "rep"),
                        log=lambda *a, **k: None, **kw)

    monkeypatch.setattr(viya_deploy, "run", wrapped)
    env = tmp_path / "viya-deploy.env"
    assert cli.main(["--root", str(tmp_path), "--env-file", str(env), "deploy", "--allow-delete"]) == 1
    assert deletes(requests_mock) == []
    assert cli.main(["--root", str(tmp_path), "--env-file", str(env), "deploy", "--allow-delete",
                     "--max-delete", "21"]) == 0
    assert len(deletes(requests_mock)) == 21
