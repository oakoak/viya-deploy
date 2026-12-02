"""Фаза 4: деплой load-джобов — payload через load_jobs.render_definition, идемпотентность,
чужое определение без метки и --adopt (PUT на месте), регрессия Compute."""
from amldeploy import legacy
from amldeploy.viya import load_jobs
from fake_viya_load import FakeViya, mutations, run_deploy

COMPUTE_CONFIG = """\
version: 3
root_folder_path: /Env
modules:
  - folder_name: LOAD
    jobs:
      - name: load_a
        code: "proc options; run;"
        schedule: {type: daily, every: 1, at: "03:30", timezone: UTC}
"""


def _jobs(report):
    return {j["job_name"]: j for m in report.modules for j in m["jobs"]}


def _defs_by_name(fake):
    return {d["name"]: d for d in fake.defs.values()}


def _expected(name, source_table, target_lib, target_table, server="cas-test"):
    job = {"name": name, "load": {"source": {"caslib": "ORA_CORE", "table": source_table},
                                  "target": {"caslib": target_lib, "table": target_table}}}
    return load_jobs.render_definition(job, server, legacy.MANAGED_BY, f"LOAD/{name}")


def test_created_definition_is_rendered_casl_payload(requests_mock, tmp_path):
    fake = FakeViya().standard()
    report = run_deploy(requests_mock, tmp_path, fake)
    assert report.summary["failed"] == 0, report.to_dict()
    defs = _defs_by_name(fake)
    exp_a = _expected("load_a", "T_A", "Public", "T_A")
    for key in ("name", "description", "type", "code", "parameters", "properties"):
        assert defs["load_a"][key] == exp_a[key], key
    assert "load" not in defs["load_a"] and "schedule" not in defs["load_a"]
    assert load_jobs.labels(defs["load_b"])["jobKey"] == "LOAD/load_b"
    # jobRequest и расписание — существующий конвейер (наша метка, scheduler)
    assert sorted(r["name"] for r in fake.reqs) == ["load_a", "load_b"]
    assert len(fake.scheds) == 2


def test_five_deploys_one_create_then_four_skips(requests_mock, tmp_path):
    fake = FakeViya().standard()
    first = run_deploy(requests_mock, tmp_path, fake)
    jobs = _jobs(first)
    assert {n: (j["definition_action"], j["schedule_action"]) for n, j in jobs.items()} == {
        "load_a": ("created", "created"), "load_b": ("created", "created")}
    assert mutations(requests_mock).count(("POST", "/jobDefinitions/definitions")) == 2
    versions = {d["id"]: d["version"] for d in fake.defs.values()}
    req_ids = sorted(r["id"] for r in fake.reqs)
    sched_ids = sorted(s["id"] for s in fake.scheds)

    for _ in range(4):
        requests_mock.reset_mock()
        report = run_deploy(requests_mock, tmp_path, fake)
        assert mutations(requests_mock) == [], mutations(requests_mock)
        assert report.summary["failed"] == 0
        for j in _jobs(report).values():
            assert j["definition_action"] == "skipped"
            assert j["schedule_action"] == "skipped"
            assert j["request_action"] is None
    assert {d["id"]: d["version"] for d in fake.defs.values()} == versions
    assert sorted(r["id"] for r in fake.reqs) == req_ids
    assert sorted(s["id"] for s in fake.scheds) == sched_ids


def test_our_definition_with_old_template_is_updated_in_place(requests_mock, tmp_path):
    fake = FakeViya().standard()
    run_deploy(requests_mock, tmp_path, fake)
    did = _defs_by_name(fake)["load_a"]["id"]
    fake.defs[did]["properties"] = [p if p["name"] != "loadTemplateVersion" else dict(p, value="0")
                                    for p in fake.defs[did]["properties"]]
    requests_mock.reset_mock()
    report = run_deploy(requests_mock, tmp_path, fake)
    assert _jobs(report)["load_a"]["definition_action"] == "updated"
    assert ("PUT", f"/jobDefinitions/definitions/{did}") in mutations(requests_mock)
    assert load_jobs.labels(fake.defs[did])["loadTemplateVersion"] == load_jobs.LOAD_TEMPLATE_VERSION


def _foreign_compute(fake):
    """Своё v2-определение Compute (без properties) + наш jobRequest с расписанием — переход code: -> load:."""
    fake.add_def("old", {"name": "load_a", "type": "Compute", "description": "", "code": "proc options; run;",
                         "parameters": [], "createdBy": "someone"}, "mod")
    fake.add_req({"id": "r-old", "name": "load_a", "jobDefinitionUri": "/jobDefinitions/definitions/old",
                  "expiresAfter": "P7D",
                  "properties": [{"name": "managedBy", "value": legacy.MANAGED_BY},
                                 {"name": "jobKey", "value": "LOAD/load_a"}]})
    fake.add_sched("s-old", "load_a", "r-old")


def test_foreign_definition_without_label_is_error(requests_mock, tmp_path):
    fake = FakeViya().standard()
    _foreign_compute(fake)
    for dry_run in (False, True):
        requests_mock.reset_mock()
        report = run_deploy(requests_mock, tmp_path, fake, dry_run=dry_run)
        assert mutations(requests_mock) == []
        errors = report.to_dict()["preflight"]["errors"]
        assert len(errors) == 1 and errors[0].startswith("LOAD/load_a")
        assert "--adopt LOAD/load_a" in errors[0] and "someone" in errors[0]
        assert report.summary["failed"] == 1


def test_adopt_updates_foreign_definition_in_place(requests_mock, tmp_path):
    fake = FakeViya().standard()
    _foreign_compute(fake)
    report = run_deploy(requests_mock, tmp_path, fake, adopt=["LOAD/load_a"])
    assert report.summary["failed"] == 0, report.to_dict()
    muts = mutations(requests_mock)
    assert ("PUT", "/jobDefinitions/definitions/old") in muts
    assert muts.count(("POST", "/jobDefinitions/definitions")) == 1  # только load_b
    d = fake.defs["old"]
    assert d["type"] == "casl" and d["folder"] == "mod"
    assert load_jobs.labels(d) == load_jobs.labels(_expected("load_a", "T_A", "Public", "T_A"))
    assert _jobs(report)["load_a"]["definition_action"] == "updated"
    # повтор без --adopt: определение уже с меткой -> всё «без изменений»
    requests_mock.reset_mock()
    again = run_deploy(requests_mock, tmp_path, fake)
    assert mutations(requests_mock) == []
    assert again.summary["failed"] == 0
    assert {j["definition_action"] for j in _jobs(again).values()} == {"skipped"}


def test_foreign_properties_survive_adopt(requests_mock, tmp_path):
    fake = FakeViya().standard()
    _foreign_compute(fake)
    fake.defs["old"]["properties"] = [{"name": "owner", "value": "team-x"}]
    run_deploy(requests_mock, tmp_path, fake, adopt=["LOAD/load_a"])
    props = {p["name"]: p["value"] for p in fake.defs["old"]["properties"]}
    assert props["owner"] == "team-x" and props["managedBy"] == legacy.MANAGED_BY


def test_compute_jobs_unaffected_by_label_rule(requests_mock, tmp_path):
    """Регрессия: Compute-джоб с одноимённым определением без метки обновляется как раньше, без --adopt,
    и CAS не опрашивается; 5 деплоев -> 1 update, затем 4 x skip."""
    fake = FakeViya().standard()
    fake.add_def("c1", {"name": "load_a", "type": "Compute", "description": "", "code": "old", "parameters": []},
                 "mod")
    first = run_deploy(requests_mock, tmp_path, fake, config_text=COMPUTE_CONFIG)
    assert first.summary["failed"] == 0
    assert _jobs(first)["load_a"]["definition_action"] == "updated"
    assert first.to_dict()["preflight"]["server_id"] is None
    assert not any("/casManagement" in r.url for r in requests_mock.request_history)
    for _ in range(4):
        requests_mock.reset_mock()
        report = run_deploy(requests_mock, tmp_path, fake, config_text=COMPUTE_CONFIG)
        assert mutations(requests_mock) == []
        assert _jobs(report)["load_a"]["definition_action"] == "skipped"
        assert _jobs(report)["load_a"]["schedule_action"] == "skipped"


def test_dry_run_load_jobs_plan(requests_mock, tmp_path):
    fake = FakeViya().standard()
    report = run_deploy(requests_mock, tmp_path, fake, dry_run=True)
    assert mutations(requests_mock) == []
    assert {j["definition_action"] for j in _jobs(report).values()} == {"created"}
    # после реального деплоя dry-run показывает «без изменений»
    run_deploy(requests_mock, tmp_path, fake)
    requests_mock.reset_mock()
    report = run_deploy(requests_mock, tmp_path, fake, dry_run=True)
    assert mutations(requests_mock) == []
    assert {j["definition_action"] for j in _jobs(report).values()} == {"skipped"}
    assert {j["schedule_action"] for j in _jobs(report).values()} == {"skipped"}

