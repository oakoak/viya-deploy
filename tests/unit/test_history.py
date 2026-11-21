"""
cleanup-history (фаза 1.5, «Накопленное»): удаление старых запусков НАШИХ джобов.

Факты пробы P6 (aml3, tests/fixtures/viya35/probes/p6_*.json), на которые опирается команда:
- фильтр `eq(jobRequest.properties.managedBy,'…')` по /jobExecution/jobs работает (метка встроена в запуск);
- `lt(creationTimeStamp,'…')`, `not(in(state,'pending','running'))`, sortBy и start/limit работают;
- ручной DELETE /jobExecution/jobs/{id} удаляет и лог (GET logLocation -> 404 сразу).

Viya эмулируется фейком поверх requests-mock: фильтр разбирается фейком, но клиент всё равно перепроверяет
метку, состояние и дату сам (фейк умеет «сломать» серверный фильтр).
"""
import copy
import datetime
import json
import os
import re
from urllib.parse import parse_qs, urlparse

import pytest
import requests
import requests_mock as rm

from amldeploy.viya import history
from amldeploy.viya.client import ViyaClient

HOST = "https://viya.example.local"
FIXTURES = os.path.join(os.path.dirname(__file__), "..", "fixtures", "viya35", "probes")
NOW = datetime.datetime(2026, 11, 21, 12, 0, 0, tzinfo=datetime.timezone.utc)
UTC = datetime.timezone.utc


def _load(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)


TEMPLATE = _load("p6_jobs_page.json")["items"][0]


def make_job(job_id, created, managed_by="deploy_job", state="failed"):
    item = copy.deepcopy(TEMPLATE)
    item["id"] = job_id
    item["state"] = state
    item["creationTimeStamp"] = created
    item["logLocation"] = f"/files/files/log-{job_id}"
    item["jobRequest"]["properties"] = [{"name": "managedBy", "value": managed_by},
                                        {"name": "jobKey", "value": "M/j"}]
    return item


def ts(days_ago, minute=0):
    return (NOW - datetime.timedelta(days=days_ago) + datetime.timedelta(minutes=minute)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")


class FakeJobs:
    """In-memory /jobExecution/jobs: filter (managedBy, lt creationTimeStamp, not active), sortBy asc, start/limit."""

    def __init__(self, m, jobs, honor_filter=True, fail_delete=(), delete_status=500, get_hook=None, delete_hook=None):
        self.jobs = {j["id"]: j for j in jobs}
        self.honor_filter = honor_filter
        self.fail_delete = set(fail_delete)
        self.delete_status = delete_status  # статус для id из fail_delete ("*" — для всех)
        self.get_hook = get_hook            # get_hook(n) перед n-м GET (с 1): может бросить исключение
        self.delete_hook = delete_hook
        self.gets = []
        self.deletes = []
        m.get(re.compile(rf"^{re.escape(HOST)}/jobExecution/jobs(\?.*)?$"), json=self._list)
        m.delete(re.compile(rf"^{re.escape(HOST)}/jobExecution/jobs/[^/?]+$"), status_code=204, text=self._delete)

    def _list(self, request, context):
        q = {k: v[0] for k, v in parse_qs(urlparse(request.url).query).items()}
        self.gets.append(q)
        if self.get_hook:
            status = self.get_hook(len(self.gets))
            if status:
                context.status_code = status
                return {"httpStatusCode": status, "message": "nope"}
        items = list(self.jobs.values())
        if self.honor_filter:
            flt = q.get("filter", "")
            mb = re.search(r"eq\(jobRequest\.properties\.managedBy,'([^']*)'\)", flt)
            lt = re.search(r"lt\(creationTimeStamp,'([^']*)'\)", flt)
            if mb:
                items = [i for i in items if history.managed_by_of(i) == mb.group(1)]
            if lt:
                items = [i for i in items if i["creationTimeStamp"] < lt.group(1)]
            if "not(in(state,'pending','running'))" in flt:
                items = [i for i in items if i["state"] not in ("pending", "running")]
        if q.get("sortBy") == "creationTimeStamp:ascending,id:ascending":
            items.sort(key=lambda i: (i["creationTimeStamp"], i["id"]))
        start, limit = int(q.get("start", 0)), int(q.get("limit", 10))
        return {"count": len(items), "start": start, "limit": limit, "items": items[start:start + limit], "links": []}

    def _delete(self, request, context):
        job_id = urlparse(request.url).path.rsplit("/", 1)[1]
        self.deletes.append(job_id)
        if self.delete_hook:
            self.delete_hook(len(self.deletes))
        if job_id in self.fail_delete or "*" in self.fail_delete:
            context.status_code = self.delete_status
            return "boom"
        if self.jobs.pop(job_id, None) is None:
            context.status_code = 404
        return ""


@pytest.fixture
def client():
    return ViyaClient(HOST, requests.Session(), "tok")


def run(client, **kw):
    kw.setdefault("managed_by", "deploy_job")
    kw.setdefault("older_than", "P7D")
    kw.setdefault("now", NOW)
    kw.setdefault("log", lambda *a: None)
    kw.setdefault("audit", lambda *a: None)
    return history.cleanup(client, **kw)


def old_jobs(n, managed_by="deploy_job"):
    return [make_job(f"j{i:02d}", ts(30, i), managed_by) for i in range(n)]


# --- длительность ISO 8601 и срез

@pytest.mark.parametrize("text, expected", [
    ("P7D", datetime.datetime(2026, 11, 14, 12, tzinfo=UTC)),
    ("PT72H", datetime.datetime(2026, 11, 18, 12, tzinfo=UTC)),
    ("P2W", datetime.datetime(2026, 11, 7, 12, tzinfo=UTC)),
    ("P1DT12H30M", datetime.datetime(2026, 11, 20, 0, 0, tzinfo=UTC) - datetime.timedelta(minutes=30)),
    ("PT90S", datetime.datetime(2026, 11, 21, 11, 58, 30, tzinfo=UTC)),
    ("P1M", datetime.datetime(2026, 10, 21, 12, tzinfo=UTC)),
    ("P1Y", datetime.datetime(2025, 11, 21, 12, tzinfo=UTC)),
    ("p3d", datetime.datetime(2026, 11, 18, 12, tzinfo=UTC)),
])
def test_cutoff_from_iso_duration(text, expected):
    assert history.cutoff(text, NOW) == expected


def test_cutoff_month_clamps_day():
    now = datetime.datetime(2026, 3, 31, 0, 0, tzinfo=UTC)
    assert history.cutoff("P1M", now) == datetime.datetime(2026, 2, 28, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize("bad", ["", "7d", "P", "PT", "P1H", "PT1D", "-P1D", "P1.5D", "P0D", "PT0S", "1 day"])
def test_cutoff_rejects_bad_duration(bad):
    with pytest.raises(ValueError):
        history.cutoff(bad, NOW)


def test_filter_uses_embedded_label_date_and_skips_active():
    flt = history.build_filter("deploy_job", datetime.datetime(2026, 11, 14, 12, tzinfo=UTC))
    assert flt == ("and(eq(jobRequest.properties.managedBy,'deploy_job'),"
                   "lt(creationTimeStamp,'2026-11-14T12:00:00.000Z'),"
                   "not(in(state,'pending','running')))")


def test_label_read_from_real_probe_fixture():
    assert history.managed_by_of(TEMPLATE) == "amldeploy_probe"
    assert history.managed_by_of({"jobRequest": None}) is None
    assert history.managed_by_of({}) is None


# --- dry-run

def test_dry_run_counts_and_never_deletes(client):
    with rm.Mocker() as m:
        fake = FakeJobs(m, old_jobs(5) + [make_job("new", ts(1))])
        audit = []
        res = run(client, dry_run=True, audit=lambda *a: audit.append(a))
    assert fake.deletes == []
    assert all(r.method == "GET" for r in m.request_history)
    assert (res.total, res.planned, res.deleted) == (5, 5, 0)
    assert res.first["id"] == "j00" and res.last["id"] == "j04"
    assert audit == []  # dry-run только считает


def test_dry_run_with_limit_reports_last_planned(client):
    with rm.Mocker() as m:
        fake = FakeJobs(m, old_jobs(5))
        res = run(client, dry_run=True, limit=2)
    assert (res.total, res.planned) == (5, 2)
    assert res.last["id"] == "j01"
    assert fake.deletes == []


# --- удаление

def test_deletes_only_ours_old_and_finished(client):
    jobs = old_jobs(3) + [
        make_job("foreign", ts(30, 10), managed_by="someone_else"),
        make_job("running", ts(30, 11), state="running"),
        make_job("pending", ts(30, 12), state="pending"),
        make_job("fresh", ts(1)),
    ]
    with rm.Mocker() as m:
        fake = FakeJobs(m, jobs, honor_filter=False)  # сервер вернул всё подряд — клиент обязан отсеять
        res = run(client)
    assert sorted(fake.deletes) == ["j00", "j01", "j02"]
    assert res.deleted == 3 and res.skipped == 4 and res.failed == 0


def test_works_in_batches_without_full_listing(client):
    with rm.Mocker() as m:
        fake = FakeJobs(m, old_jobs(7))
        res = run(client, batch_size=3)
    assert res.deleted == 7 and fake.jobs == {}
    assert all(int(q["limit"]) <= 3 for q in fake.gets)
    # составная сортировка (P6: сервер её принимает) — стабильный порядок при равных creationTimeStamp
    assert all(q.get("sortBy") == "creationTimeStamp:ascending,id:ascending" for q in fake.gets)
    assert fake.deletes == [f"j{i:02d}" for i in range(7)]  # от старых к новым


def test_limit_caps_deletions_oldest_first(client):
    with rm.Mocker() as m:
        fake = FakeJobs(m, old_jobs(6))
        res = run(client, limit=4, batch_size=3)
    assert fake.deletes == ["j00", "j01", "j02", "j03"]
    assert res.deleted == 4 and res.planned == 4


def test_rerun_resumes_and_is_idempotent(client):
    with rm.Mocker() as m:
        fake = FakeJobs(m, old_jobs(5))
        first = run(client, limit=2)
        second = run(client)
        third = run(client)
    assert (first.deleted, second.deleted, third.deleted) == (2, 3, 0)
    assert fake.deletes == [f"j{i:02d}" for i in range(5)]
    assert third.total == 0


def test_skipped_items_do_not_block_paging(client):
    """Пропущенные (чужие, если серверный фильтр их всё же вернул) остаются в начале выборки — смещение растёт."""
    jobs = [make_job(f"f{i}", ts(40, i), managed_by="other") for i in range(4)] + old_jobs(3)
    with rm.Mocker() as m:
        fake = FakeJobs(m, jobs, honor_filter=False)
        res = run(client, batch_size=2)
    assert fake.deletes == ["j00", "j01", "j02"]
    assert res.skipped == 4


def test_delete_error_is_counted_and_run_continues(client):
    with rm.Mocker() as m:
        fake = FakeJobs(m, old_jobs(4), fail_delete={"j01"})
        res = run(client, batch_size=2)
    assert res.deleted == 3 and res.failed == 1
    assert "j01" in fake.jobs and len(fake.jobs) == 1


def test_already_gone_job_counts_as_deleted(client):
    """404 на DELETE (удалён параллельно или истёк срок) — не ошибка."""
    with rm.Mocker() as m:
        fake = FakeJobs(m, old_jobs(2))
        real_delete = fake._delete

        def racing(request, context):
            fake.jobs.pop("j00", None)
            return real_delete(request, context)
        m.delete(re.compile(rf"^{re.escape(HOST)}/jobExecution/jobs/[^/?]+$"), status_code=204, text=racing)
        res = run(client)
    assert res.deleted == 2 and res.failed == 0


def test_audit_summary_written_before_first_delete(client):
    events = []
    with rm.Mocker() as m:
        fake = FakeJobs(m, old_jobs(3))
        res = run(client, audit=lambda action, status, details: events.append((action, status, details,
                                                                                  len(fake.deletes))))
    plan = events[0]
    assert plan[0] == "cleanup-history-plan" and plan[3] == 0  # до первого DELETE
    details = plan[2]
    for needle in ("managed_by=deploy_job", "older_than=P7D", "planned=3", "total=3",
                   "first=j00", "last=j02", ts(30, 0), ts(30, 2)):
        assert needle in details
    done = events[-1]
    assert done[0] == "cleanup-history" and done[1] == "OK" and "deleted=3" in done[2]
    assert res.deleted == 3


def test_audit_marks_failures(client):
    events = []
    with rm.Mocker() as m:
        FakeJobs(m, old_jobs(2), fail_delete={"j00"})
        run(client, audit=lambda *a: events.append(a))
    assert events[-1][0] == "cleanup-history" and events[-1][1] == "FAIL" and "failed=1" in events[-1][2]


def test_nothing_to_delete_writes_no_plan_and_no_delete(client):
    events = []
    with rm.Mocker() as m:
        fake = FakeJobs(m, [make_job("fresh", ts(1))])
        res = run(client, audit=lambda *a: events.append(a))
    assert res.total == 0 and fake.deletes == []
    assert [e[0] for e in events] == []


def test_progress_is_printed(client):
    lines = []
    with rm.Mocker() as m:
        FakeJobs(m, old_jobs(5))
        run(client, batch_size=2, log=lines.append)
    progress = [ln for ln in lines if "удалено" in ln]
    assert len(progress) >= 3
    assert "5/5" in progress[-1]


@pytest.mark.parametrize("limit", [0, -1])
def test_limit_must_be_positive(client, limit):
    with pytest.raises(ValueError):
        run(client, limit=limit)


def test_same_timestamp_ordered_by_id(client):
    jobs = [make_job(i, ts(30)) for i in ("c", "a", "b")]
    with rm.Mocker() as m:
        fake = FakeJobs(m, jobs)
        run(client, batch_size=1)
    assert fake.deletes == ["a", "b", "c"]


# --- нижняя граница срока

@pytest.mark.parametrize("bad", ["PT23H", "PT90S", "PT1439M"])
def test_older_than_below_one_day_rejected(client, bad):
    with rm.Mocker() as m:
        FakeJobs(m, old_jobs(1))
        with pytest.raises(ValueError, match="P1D"):
            run(client, older_than=bad)
    assert m.request_history == []


@pytest.mark.parametrize("ok", ["P1D", "PT24H", "PT1440M", "P1M", "P1Y", "P1W"])
def test_older_than_one_day_or_more_accepted(ok):
    history.validate_older_than(ok)


# --- остановки и аудит FAIL

def test_stops_after_consecutive_delete_errors(client):
    events = []
    with rm.Mocker() as m:
        fake = FakeJobs(m, old_jobs(100), fail_delete={"*"}, delete_status=403)
        with pytest.raises(history.CleanupStopped, match="20") as exc:
            run(client, limit=100, audit=lambda *a: events.append(a))
    assert len(fake.deletes) == history.MAX_CONSECUTIVE_ERRORS == 20
    assert exc.value.result.failed == 20 and exc.value.result.deleted == 0
    assert events[-1][0] == "cleanup-history" and events[-1][1] == "FAIL"


def test_error_streak_resets_on_success(client):
    jobs = old_jobs(60)
    with rm.Mocker() as m:
        FakeJobs(m, jobs, fail_delete={j["id"] for j in jobs[::2]}, delete_status=403)
        res = run(client)
    assert res.failed == 30 and res.deleted == 30


def test_401_on_delete_stops_with_restart_hint(client):
    events = []
    with rm.Mocker() as m:
        fake = FakeJobs(m, old_jobs(5), fail_delete={"j02"}, delete_status=401)
        with pytest.raises(history.CleanupStopped, match="перезапустите") as exc:
            run(client, audit=lambda *a: events.append(a))
    assert fake.deletes == ["j00", "j01", "j02"]
    assert exc.value.result.deleted == 2 and exc.value.result.failed == 0
    assert events[-1][1] == "FAIL" and "deleted=2" in events[-1][2]


def test_401_on_page_get_stops_with_restart_hint(client):
    events = []
    with rm.Mocker() as m:
        # GET 1 — сводка, GET 2 — last из плана, GET 3 — первая пачка, GET 4 — вторая
        FakeJobs(m, old_jobs(5), get_hook=lambda n: 401 if n == 4 else None)
        with pytest.raises(history.CleanupStopped, match="перезапустите") as exc:
            run(client, batch_size=2, audit=lambda *a: events.append(a))
    assert exc.value.result.deleted == 2
    assert events[-1][1] == "FAIL"


def test_exception_in_loop_audits_fail_and_propagates(client):
    events = []

    def boom(n):
        if n == 3:
            raise requests.ConnectionError("reset")

    with rm.Mocker() as m:
        FakeJobs(m, old_jobs(5), get_hook=boom)
        with pytest.raises(requests.ConnectionError):
            run(client, batch_size=2, audit=lambda *a: events.append(a))
    assert events[-1][0] == "cleanup-history" and events[-1][1] == "FAIL" and "ConnectionError" in events[-1][2]


def test_keyboard_interrupt_audits_fail_and_propagates(client):
    events = []

    def interrupt(n):
        if n == 2:
            raise KeyboardInterrupt

    with rm.Mocker() as m:
        FakeJobs(m, old_jobs(5), delete_hook=interrupt)
        with pytest.raises(KeyboardInterrupt):
            run(client, audit=lambda *a: events.append(a))
    assert events[-1][1] == "FAIL" and "KeyboardInterrupt" in events[-1][2] and "deleted=1" in events[-1][2]
