"""Фаза 4: preflight load-джобов — serverId, caslib, «ошибка → 0 изменяющих запросов», dry-run."""
import json

import pytest

from amldeploy.viya import preflight
from fake_viya_load import (FakeViya, LOAD_CONFIG, caslib, fixture, gets, mutations, run_deploy)


def _errors(report):
    return report.to_dict()["preflight"]["errors"]


# ---------- serverId ----------

def test_server_id_from_env_file(requests_mock, tmp_path):
    fake = FakeViya().standard()
    fake.add_server("cas-other", [fixture("caslibs", "caslib_ora_core.json"), fixture("caslibs", "caslib_public.json")])
    report = run_deploy(requests_mock, tmp_path, fake, env_extra="VIYA_CAS_SERVER=cas-other\n", dry_run=True)
    pre = report.to_dict()["preflight"]
    assert pre["server_id"] == "cas-other" and pre["server_source"] == "env"
    assert report.summary["failed"] == 0
    assert "/casManagement/servers" not in gets(requests_mock)  # список не нужен
    assert "cas-other" in report.to_text()


def test_server_id_single_server(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), dry_run=True)
    pre = report.to_dict()["preflight"]
    assert pre["server_id"] == "cas-test" and pre["server_source"] == "single"
    assert report.summary["failed"] == 0


@pytest.mark.parametrize("dry_run", [False, True])
def test_server_id_several_servers_is_error(requests_mock, tmp_path, dry_run):
    fake = FakeViya().standard()
    fake.add_server("cas-other")
    report = run_deploy(requests_mock, tmp_path, fake, dry_run=dry_run)
    assert mutations(requests_mock) == []
    assert report.summary["failed"] > 0
    assert any("несколько" in e and "VIYA_CAS_SERVER" in e for e in _errors(report))


def test_server_id_no_servers_is_error(requests_mock, tmp_path):
    fake = FakeViya().standard()
    fake.servers = []
    report = run_deploy(requests_mock, tmp_path, fake)
    assert mutations(requests_mock) == []
    assert any("пустой" in e for e in _errors(report))


def test_server_id_from_env_must_exist(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), env_extra="VIYA_CAS_SERVER=nope\n")
    assert mutations(requests_mock) == []
    assert any("nope" in e and "не найден" in e for e in _errors(report))


def test_server_id_resolved_once_per_run(requests_mock, tmp_path):
    run_deploy(requests_mock, tmp_path, FakeViya().standard(), dry_run=True)
    assert gets(requests_mock).count("/casManagement/servers") == 1


# ---------- caslib ----------

def test_dbms_caslib_classification_on_stand_fixtures():
    ora = fixture("caslibs", "caslib_ora_core.json")
    public = fixture("caslibs", "caslib_public.json")
    assert preflight.is_dbms_caslib(ora) and not preflight.is_file_caslib(ora)
    assert preflight.is_file_caslib(public) and not preflight.is_dbms_caslib(public)
    for t in ("DNFS", "hdfs", "S3", ""):
        assert not preflight.is_dbms_caslib({"type": t})


def _config(source_lib="ORA_CORE", target_lib="Public", in_memory_only=False):
    return LOAD_CONFIG.replace("source: {caslib: ORA_CORE, table: T_A}", f"source: {{caslib: {source_lib}, table: T_A}}") \
        .replace("target: {caslib: Public}", f"target: {{caslib: {target_lib}}}"
                 + (f"\n          in_memory_only: true" if in_memory_only else ""))


@pytest.mark.parametrize("source_lib,target_lib,in_memory_only,needle", [
    ("NO_LIB", "Public", False, "caslib-источник 'NO_LIB' не найден"),
    ("Public", "Public", False, "нужен DBMS-caslib"),
    ("ORA_CORE", "NO_LIB", False, "caslib-приёмник 'NO_LIB' не найден"),
    ("ORA_CORE", "ORA_CORE", False, "нужен файловый"),
])
def test_caslib_checks(requests_mock, tmp_path, source_lib, target_lib, in_memory_only, needle):
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(),
                        config_text=_config(source_lib, target_lib, in_memory_only))
    assert mutations(requests_mock) == []
    assert any(needle in e and e.startswith("LOAD/load_a") for e in _errors(report)), _errors(report)


def test_in_memory_only_allows_non_file_target(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(),
                        config_text=_config("ORA_CORE", "ORA_CORE", in_memory_only=True), dry_run=True)
    assert report.summary["failed"] == 0, _errors(report)


def test_caslib_names_case_insensitive_and_cached(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), dry_run=True)
    assert report.summary["failed"] == 0
    caslib_gets = [p for p in gets(requests_mock) if "/caslibs/" in p]
    # ORA_CORE и Public/public — по одному GET
    assert len(caslib_gets) == 2, caslib_gets


# ---------- «ошибка → 0 изменяющих запросов» ----------

COMPUTE_FIRST = """\
version: 3
root_folder_path: /Env
modules:
  - folder_name: COMPUTE
    jobs:
      - name: job_c
        code: "proc options; run;"
""" + LOAD_CONFIG.split("modules:\n", 1)[1]


def test_preflight_error_in_second_job_sends_no_mutations(requests_mock, tmp_path):
    """Первый (Compute) и второй (load_a) джобы корректны, ошибка только в load_b — но папка COMPUTE ещё не
    создана, определения не созданы: preflight идёт до первого изменяющего запроса."""
    cfg = COMPUTE_FIRST.replace("source: {caslib: ORA_CORE, table: AML_CORE_INTEGRATION}",
                                "source: {caslib: MISSING_LIB, table: AML_CORE_INTEGRATION}")
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), config_text=cfg)
    assert mutations(requests_mock) == []
    assert report.summary["failed"] == 1
    assert [e.split(":")[0] for e in _errors(report)] == ["LOAD/load_b"]
    text = report.to_text()
    assert "PREFLIGHT" in text.upper() and "MISSING_LIB" in text
    assert report.modules == []  # до деплоя джобов не дошли


def test_control_valid_config_does_mutate(requests_mock, tmp_path):
    """Контроль фейка: без ошибок тот же конфиг создаёт папку и определения."""
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), config_text=COMPUTE_FIRST)
    assert report.summary["failed"] == 0, report.to_dict()
    muts = mutations(requests_mock)
    assert ("POST", "/folders/folders") in muts
    assert muts.count(("POST", "/jobDefinitions/definitions")) == 3


def test_dry_run_runs_preflight_and_sends_no_mutations(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), dry_run=True)
    assert mutations(requests_mock) == []
    assert any("/caslibs/" in p for p in gets(requests_mock))
    assert report.summary["failed"] == 0
    assert report.summary["created"] == 2


def test_dry_run_with_preflight_error_fails(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), config_text=_config("NO_LIB"), dry_run=True)
    assert mutations(requests_mock) == []
    assert report.summary["failed"] > 0


def test_no_load_jobs_no_cas_requests(requests_mock, tmp_path):
    cfg = COMPUTE_FIRST.split("  - folder_name: LOAD")[0]
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), config_text=cfg, dry_run=True)
    assert report.summary["failed"] == 0
    assert not any(p.startswith("/casManagement") for p in gets(requests_mock))


def test_adopt_unknown_job_is_error(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), adopt=["LOAD/nope"])
    assert mutations(requests_mock) == []
    assert any("--adopt LOAD/nope" in e for e in _errors(report))


def test_adopt_compute_job_is_error(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, FakeViya().standard(), config_text=COMPUTE_FIRST,
                        adopt=["COMPUTE/job_c"])
    assert mutations(requests_mock) == []
    assert any("не load-джоб" in e for e in _errors(report))


# ---------- casManager-фильтр ----------

@pytest.mark.parametrize("flt,expected", [
    (None, True), ("", True),
    ("eq(sourceTableName,'T_A')", True), ("eq(sourceTableName,'t_a.csv')", True),
    ("eq(sourceTableName,'OTHER')", False),
    ("in(sourceTableName,'X','T_A')", True),
    ("startsWith(sourceTableName,'T_')", True), ("endsWith(sourceTableName,'.csv')", preflight.FILTER_FILE_MASK),
    ("endsWith(sourceTableName,'_B')", False),
    ("contains(sourceTableName,'_A')", True),
    ("and(startsWith(sourceTableName,'T'),eq(sourceTableName,'T_B'))", False),
    ("or(eq(sourceTableName,'X'),eq(sourceTableName,'T_A'))", True),
    ("weird stuff", None), ("between(sourceTableName,'A','Z')", None),
])
def test_cas_manager_filter(flt, expected):
    assert preflight.filter_matches_table(flt, "T_A") is expected


CM = fixture("casmanager_jobrequests.json")


def _cm_fake(server_name=None, mutate=None):
    """Образцы casManager со стенда (Import/Load/Unload cas-shared-default Public data)."""
    fake = FakeViya().standard()
    for d in CM["definitions"]:
        fake.add_def(d["id"], d)
    for r in CM["jobRequests"]:
        r = json.loads(json.dumps(r))
        if server_name or mutate:
            opts = json.loads(r["arguments"]["options"])
            for sel in opts["selectors"]:
                if server_name:
                    sel["serverName"] = server_name
            if mutate:
                mutate(r, opts)
            r["arguments"]["options"] = json.dumps(opts)
        fake.add_req(r)
    return fake


def test_casmanager_fixture_kind():
    for r in CM["jobRequests"]:
        d = next(x for x in CM["definitions"] if r["jobDefinitionUri"].endswith(x["id"]))
        assert preflight.request_kind(r, d) == preflight.KIND_CAS_MANAGER
        # тип определения важнее createdByApplication
        assert preflight.request_kind(dict(r, createdByApplication="dataMovement"), d) == preflight.KIND_CAS_MANAGER


def test_casmanager_samples_on_other_cas_server_are_skipped(requests_mock, tmp_path):
    """На стенде образцы смотрят на cas-shared-default, а выбран другой сервер -> без предупреждений,
    одна строка «пропущено N селекторов на другой CAS-сервер»."""
    report = run_deploy(requests_mock, tmp_path, _cm_fake(), dry_run=True)
    assert report.summary["failed"] == 0
    pre = report.to_dict()["preflight"]
    assert pre["warnings"] == []
    # Import и Load (outputCaslib=Public) x 2 джоба на Public; у Unload outputCaslib нет
    assert any("пропущено 4" in n and "cas-shared-default" in n for n in pre["notes"]), pre["notes"]
    assert "пропущено 4" in report.to_text()


def test_casmanager_samples_on_selected_server_warn_with_file_mask_note(requests_mock, tmp_path):
    report = run_deploy(requests_mock, tmp_path, _cm_fake(server_name="cas-test"), dry_run=True)
    assert report.summary["failed"] == 0
    warnings = report.to_dict()["preflight"]["warnings"]
    assert len(warnings) == 4, warnings  # Import + Load на каждый из двух джобов
    for w in warnings:
        assert "системный образец" in w and "маска файлов — не сопоставлялась" in w
        assert "не разобран" not in w
    assert "Unload" not in " ".join(warnings)


def test_casmanager_filter_and_flags(requests_mock, tmp_path):
    def mutate(r, opts):
        if r["name"].startswith("Sample: Load"):
            opts["enabled"] = False
            opts["selectors"][0]["filter"] = "startsWith(tableReference.sourceTableName,'T_')"
        elif r["name"].startswith("Sample: Import"):
            opts["selectors"][0]["filter"] = "eq(name,'ZZZ.csv')"
    report = run_deploy(requests_mock, tmp_path, _cm_fake(server_name="cas-test", mutate=mutate), dry_run=True)
    assert report.summary["failed"] == 0
    warnings = report.to_dict()["preflight"]["warnings"]
    assert len(warnings) == 1, warnings
    w = warnings[0]
    assert "LOAD/load_a" in w and "Sample: Load" in w
    assert "системный образец" in w and "enabled:false" in w and "без расписания" in w
    assert "ПРЕДУПРЕЖДЕНИЕ" in report.to_text()


def test_file_mask_filter_is_reported_as_mask():
    assert preflight.filter_matches_table("or(endsWith(name,'.csv'), endsWith(name,'.CSV'))", "T_A") \
        is preflight.FILTER_FILE_MASK
    assert preflight.filter_matches_table("or(endsWith(name,'.csv'), eq(name,'T_A'))", "T_A") is True


# ---------- ошибки чтения в preflight -> строка ошибки, без трассировки ----------

def test_http_error_while_reading_caslib_is_preflight_error(requests_mock, tmp_path):
    fake = FakeViya().standard()
    fake.deny_get["/casManagement/servers/cas-test/caslibs/ORA_CORE"] = 403
    report = run_deploy(requests_mock, tmp_path, fake)
    assert mutations(requests_mock) == []
    assert report.summary["failed"] >= 1
    errors = _errors(report)
    assert any("403" in e for e in errors), errors
    assert (tmp_path / "rep.json").exists()


def test_http_error_while_listing_requests_is_preflight_error(requests_mock, tmp_path):
    fake = FakeViya().standard()
    fake.deny_get["/jobExecution/jobRequests"] = 500
    report = run_deploy(requests_mock, tmp_path, fake, dry_run=True)
    assert mutations(requests_mock) == []
    assert any("500" in e for e in _errors(report)), _errors(report)


def test_duplicate_definitions_in_folder_is_preflight_error(requests_mock, tmp_path):
    fake = FakeViya().standard()
    job = {"name": "load_a", "type": "Compute", "code": "x", "parameters": []}
    fake.add_def("d1", job, "mod")
    fake.add_def("d2", job, "mod")
    report = run_deploy(requests_mock, tmp_path, fake, adopt=["LOAD/load_a"])
    assert mutations(requests_mock) == []
    assert any("более одного" in e for e in _errors(report)), _errors(report)


# ---------- наш jobRequest-сирота на таблице-приёмнике ----------

def test_own_orphan_loader_of_target_table_is_warning(requests_mock, tmp_path):
    """load-джоб переименован: прежний наш jobRequest (jobKey не из конфига) грузит ту же таблицу ->
    предупреждение с id, jobKey и подсказкой --allow-delete-orphans; деплой проходит."""
    fake = FakeViya().standard()
    old_config = LOAD_CONFIG.replace("name: load_a", "name: load_old")
    first = run_deploy(requests_mock, tmp_path, fake, config_text=old_config)
    assert first.summary["failed"] == 0
    old = [r for r in fake.reqs
           if any(p.get("name") == "jobKey" and p.get("value") == "LOAD/load_old" for p in r.get("properties") or [])]
    assert len(old) == 1

    report = run_deploy(requests_mock, tmp_path, fake)  # load_old -> load_a
    assert report.summary["failed"] == 0
    pre = report.to_dict()["preflight"]
    assert pre["errors"] == []
    hits = [w for w in pre["warnings"] if old[0]["id"] in w]
    assert len(hits) == 1, pre["warnings"]
    assert "LOAD/load_old" in hits[0] and "LOAD/load_a" in hits[0] and "--allow-delete-orphans" in hits[0]


def test_no_own_orphan_no_warning(requests_mock, tmp_path):
    fake = FakeViya().standard()
    assert run_deploy(requests_mock, tmp_path, fake).summary["failed"] == 0
    report = run_deploy(requests_mock, tmp_path, fake)
    assert report.summary["failed"] == 0
    assert report.to_dict()["preflight"]["warnings"] == []
