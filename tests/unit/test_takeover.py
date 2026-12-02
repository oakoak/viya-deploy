"""Фаза 4: чужие загрузчики той же таблицы-приёмника (Data Explorer / casl) и --takeover-id.
Data Explorer — на фикстуре реального jobRequest со стенда (tests/fixtures/viya35/data_explorer_jobrequest.json)."""
import json

from amldeploy.viya import preflight
from fake_viya_load import FakeViya, fixture, mutations, run_deploy

DE = fixture("data_explorer_jobrequest.json")
DE_ID = DE["id"]


def _with_de(schedule=True):
    fake = FakeViya().standard()
    fake.add_req(DE)
    if schedule:
        fake.add_sched("s-de", "AML_CORE_INTEGRATION", DE_ID)
    return fake


def _pre(report):
    return report.to_dict()["preflight"]


def test_fixture_is_data_explorer_proxy_without_secrets():
    assert DE["createdByApplication"] == "dataMovement"
    assert DE["jobDefinition"]["type"] == "EXPLORER-PROXY"
    assert DE["arguments"]["%VAR-destinationCasLib"] == "Public"
    assert "password" not in json.dumps(DE).lower()
    assert preflight.request_kind(DE, DE["jobDefinition"]) == preflight.KIND_DATA_EXPLORER


def test_data_explorer_on_same_target_is_error(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, _with_de())
    assert mutations(requests_mock) == []
    errors = _pre(report)["errors"]
    assert len(errors) == 1, errors
    e = errors[0]
    # регистр не учитывается: в конфиге public/aml_core_integration, у DE — Public/AML_CORE_INTEGRATION
    assert e.startswith("LOAD/load_b")
    for needle in (DE["name"], DE_ID, "admin_aml3", "Data Explorer", "расписание: есть", f"--takeover-id {DE_ID}"):
        assert needle in e, needle
    assert report.summary["failed"] == 1


def test_data_explorer_list_without_arguments_is_read_in_full(requests_mock, tmp_path):
    """Элемент списка /jobExecution/jobRequests может быть сокращённым — тогда читается полный объект."""
    fake = _with_de(schedule=False)
    real_get = fake._get

    def short_list(path, flt, context):
        out = real_get(path, flt, context)
        if path == "/jobExecution/jobRequests":
            for item in out["items"]:
                item.pop("arguments", None)
                item.pop("jobDefinition", None)
        return out
    fake._get = short_list
    report = run_deploy(requests_mock, tmp_path, fake)
    assert mutations(requests_mock) == []
    assert "расписание: нет" in _pre(report)["errors"][0]


def test_casl_request_on_system_definition_by_defaults_is_error(requests_mock, tmp_path):
    fake = FakeViya().standard()
    fake.add_def("sys", {"name": "Import Table - Data Feeder (v3)", "type": "casl", "createdBy": "sas.SASDataExplorer",
                         "parameters": [{"name": "%VAR-destinationCasLib", "defaultValue": "PUBLIC"},
                                        {"name": "%VAR-destinationTable", "defaultValue": "t_a"}]})
    fake.add_req({"id": "cr1", "name": "manual casl", "createdBy": "bob",
                  "jobDefinitionUri": "/jobDefinitions/definitions/sys", "arguments": {}})
    report = run_deploy(requests_mock, tmp_path, fake)
    assert mutations(requests_mock) == []
    (e,) = _pre(report)["errors"]
    assert e.startswith("LOAD/load_a") and "cr1" in e and "casl" in e


def test_other_table_and_our_requests_are_ignored(requests_mock, tmp_path):
    fake = FakeViya().standard()
    other = json.loads(json.dumps(DE))
    other["id"] = "de-other"
    other["arguments"]["%VAR-destinationTable"] = "SOMETHING_ELSE"
    fake.add_req(other)
    report = run_deploy(requests_mock, tmp_path, fake, dry_run=True)
    assert report.summary["failed"] == 0, _pre(report)


def test_takeover_deletes_after_successful_deploy_with_backup(requests_mock, tmp_path):
    fake = _with_de()
    report = run_deploy(requests_mock, tmp_path, fake, takeover_ids=[DE_ID])
    assert report.summary["failed"] == 0, report.to_dict()
    muts = mutations(requests_mock)
    i_sched = muts.index(("DELETE", "/scheduler/jobs/s-de"))
    i_req = muts.index(("DELETE", f"/jobExecution/jobRequests/{DE_ID}"))
    # порядок: наш джоб создан (определение, jobRequest, расписание) -> расписание -> jobRequest
    assert muts.count(("POST", "/jobDefinitions/definitions")) == 2
    last_post = max(i for i, m in enumerate(muts) if m[0] == "POST")
    assert last_post < i_sched < i_req
    assert all(r["id"] != DE_ID for r in fake.reqs) and all(s["id"] != "s-de" for s in fake.scheds)

    (t,) = report.to_dict()["takeovers"]
    assert t["status"] == "deleted" and t["id"] == DE_ID and t["job_key"] == "LOAD/load_b"
    assert t["backup"]["jobRequest"]["arguments"] == DE["arguments"]
    assert [j["id"] for j in t["backup"]["schedulerJobs"]] == ["s-de"]
    text = report.to_text()
    assert DE_ID in text and "удал" in text.lower()
    # резервная копия — и в audit-логе
    audit = (tmp_path / "logs" / "deploy.log").read_text(encoding="utf-8")
    backup_lines = [ln for ln in audit.splitlines() if "takeover-backup" in ln]
    assert len(backup_lines) == 1 and DE_ID in backup_lines[0] and "s-de" in backup_lines[0]
    assert any("takeover-delete" in ln and "OK" in ln for ln in audit.splitlines())
    # и в файле отчёта
    saved = json.loads((tmp_path / "rep.json").read_text(encoding="utf-8"))
    assert saved["takeovers"][0]["backup"]["jobRequest"]["id"] == DE_ID


def test_takeover_delete_403_is_nonzero_and_reported(requests_mock, tmp_path):
    fake = _with_de()
    fake.deny_delete[f"/jobExecution/jobRequests/{DE_ID}"] = 403
    report = run_deploy(requests_mock, tmp_path, fake, takeover_ids=[DE_ID])
    assert report.summary["failed"] >= 1
    (t,) = report.to_dict()["takeovers"]
    assert t["status"] == "failed" and "403" in t["error"]
    assert t["backup"]["jobRequest"]["id"] == DE_ID  # копия снята до попытки удаления
    assert "403" in report.to_text() and "ОШИБКА" in report.to_text()
    audit = (tmp_path / "logs" / "deploy.log").read_text(encoding="utf-8")
    assert any("takeover-delete" in ln and "FAIL" in ln for ln in audit.splitlines())


def test_takeover_skipped_when_our_deploy_failed(requests_mock, tmp_path):
    fake = _with_de()
    fake.fail_create.add("load_b")
    report = run_deploy(requests_mock, tmp_path, fake, takeover_ids=[DE_ID])
    assert report.summary["failed"] >= 1
    assert not any(m[0] == "DELETE" for m in mutations(requests_mock))
    assert any(r["id"] == DE_ID for r in fake.reqs)
    (t,) = report.to_dict()["takeovers"]
    assert t["status"] == "skipped"


def test_takeover_repeat_is_already_done(requests_mock, tmp_path):
    fake = _with_de()
    run_deploy(requests_mock, tmp_path, fake, takeover_ids=[DE_ID])
    requests_mock.reset_mock()
    report = run_deploy(requests_mock, tmp_path, fake, takeover_ids=[DE_ID])
    assert report.summary["failed"] == 0, report.to_dict()
    assert mutations(requests_mock) == []
    (t,) = report.to_dict()["takeovers"]
    assert t["status"] == "already_done"
    text = report.to_text()
    assert "уже выполнено" in text and "-> None" not in text
    assert any(DE_ID in w and "опечатка" in w for w in _pre(report)["warnings"])


def test_takeover_dry_run_lists_only(requests_mock, tmp_path):
    fake = _with_de()
    report = run_deploy(requests_mock, tmp_path, fake, takeover_ids=[DE_ID], dry_run=True)
    assert mutations(requests_mock) == []
    assert report.summary["failed"] == 0
    (t,) = report.to_dict()["takeovers"]
    assert t["status"] == "would_delete" and t["has_schedule"] is True
    assert DE_ID in report.to_text()


def test_takeover_object_changed_after_preflight_is_not_deleted(requests_mock, tmp_path):
    fake = _with_de()

    def touch(f):
        for r in f.reqs:
            if r["id"] == DE_ID:
                r["modifiedTimeStamp"] = "2026-11-21T23:59:59.000Z"
    fake.after_get[f"/jobExecution/jobRequests/{DE_ID}"] = touch  # срабатывает после GET в preflight
    report = run_deploy(requests_mock, tmp_path, fake, takeover_ids=[DE_ID])
    assert report.summary["failed"] >= 1
    assert not any(m[0] == "DELETE" for m in mutations(requests_mock))
    (t,) = report.to_dict()["takeovers"]
    assert t["status"] == "failed" and "изменён" in t["error"]


def test_takeover_id_of_non_loader_is_error(requests_mock, tmp_path):
    fake = FakeViya().standard()
    fake.add_def("cm", {"name": "CAS Load Manager", "type": "casManager", "parameters": []})
    fake.add_req({"id": "cm1", "name": "cm", "createdBy": "bob", "jobDefinitionUri": "/jobDefinitions/definitions/cm",
                  "arguments": {"options": '{"selectors": [{"outputCaslib": "Public"}]}'}})
    report = run_deploy(requests_mock, tmp_path, fake, takeover_ids=["cm1"])
    assert mutations(requests_mock) == []
    assert any("--takeover-id cm1" in e for e in _pre(report)["errors"])


def test_takeover_unknown_id_is_already_done_with_warning(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), takeover_ids=["no-such-id"])
    assert report.summary["failed"] == 0
    (t,) = report.to_dict()["takeovers"]
    assert t["status"] == "already_done"
    warnings = _pre(report)["warnings"]
    assert any("no-such-id" in w and "не найден" in w and "опечатка" in w for w in warnings), warnings
    text = report.to_text()
    assert "-> None" not in text and "jobRequest id=no-such-id: уже выполнено" in text


def test_takeover_deletes_all_schedules_of_request(requests_mock, tmp_path):
    fake = _with_de()
    fake.add_sched("s-de2", "AML_CORE_INTEGRATION second", DE_ID)
    report = run_deploy(requests_mock, tmp_path, fake, takeover_ids=[DE_ID])
    assert report.summary["failed"] == 0, report.to_dict()
    muts = mutations(requests_mock)
    assert ("DELETE", "/scheduler/jobs/s-de") in muts and ("DELETE", "/scheduler/jobs/s-de2") in muts
    assert muts.index(("DELETE", "/scheduler/jobs/s-de2")) < muts.index(("DELETE", f"/jobExecution/jobRequests/{DE_ID}"))
    (t,) = report.to_dict()["takeovers"]
    assert sorted(j["id"] for j in t["backup"]["schedulerJobs"]) == ["s-de", "s-de2"]
    assert not fake.scheds or all(DE_ID not in s["request"]["uri"] for s in fake.scheds)


# ---------- --adopt: чужие jobRequest на принимаемом определении ----------

def _adopt_state():
    from amldeploy import legacy
    fake = FakeViya().standard()
    fake.add_def("old", {"name": "load_a", "type": "Compute", "description": "", "code": "proc options; run;",
                         "parameters": [], "createdBy": "someone"}, "mod")
    # наш старый jobRequest (метка проекта + jobKey) — не чужой
    fake.add_req({"id": "r-ours", "name": "load_a", "jobDefinitionUri": "/jobDefinitions/definitions/old",
                  "expiresAfter": "P7D",
                  "properties": [{"name": "managedBy", "value": legacy.MANAGED_BY},
                                 {"name": "jobKey", "value": "LOAD/load_a"}]})
    # чужой jobRequest на том же определении, со своим расписанием
    fake.add_req({"id": "r-foreign", "name": "manual run", "createdBy": "bob",
                  "jobDefinitionUri": "/jobDefinitions/definitions/old", "arguments": {}})
    fake.add_sched("s-foreign", "manual run", "r-foreign")
    return fake


def test_adopt_with_foreign_request_on_definition_is_error(requests_mock, tmp_path):
    fake = _adopt_state()
    report = run_deploy(requests_mock, tmp_path, fake, adopt=["LOAD/load_a"])
    assert mutations(requests_mock) == []
    errors = _pre(report)["errors"]
    assert len(errors) == 1, errors
    e = errors[0]
    assert e.startswith("LOAD/load_a") and "r-foreign" in e and "bob" in e and "--takeover-id r-foreign" in e
    assert "расписание: есть" in e and "r-ours" not in e


def test_adopt_with_takeover_of_foreign_request(requests_mock, tmp_path):
    fake = _adopt_state()
    report = run_deploy(requests_mock, tmp_path, fake, adopt=["LOAD/load_a"], takeover_ids=["r-foreign"])
    assert report.summary["failed"] == 0, report.to_dict()
    muts = mutations(requests_mock)
    i_put = muts.index(("PUT", "/jobDefinitions/definitions/old"))
    assert i_put < muts.index(("DELETE", "/scheduler/jobs/s-foreign")) < muts.index(
        ("DELETE", "/jobExecution/jobRequests/r-foreign"))
    assert fake.defs["old"]["type"] == "casl"
    assert all(r["id"] != "r-foreign" for r in fake.reqs)
    (t,) = report.to_dict()["takeovers"]
    assert t["status"] == "deleted" and t["job_key"] == "LOAD/load_a"
    assert t["backup"]["jobRequest"]["id"] == "r-foreign"

    requests_mock.reset_mock()
    again = run_deploy(requests_mock, tmp_path, fake)
    assert again.summary["failed"] == 0, again.to_dict()
    assert mutations(requests_mock) == []
