"""B5: экранирование значений в фильтрах Viya (апостроф удваивается) и raw-запросы клиента фазы 2."""
from urllib.parse import parse_qs, urlparse

import pytest

from amldeploy.viya import filters, folders, job_definitions
from amldeploy.viya.client import PreconditionFailed, PreconditionRequired, ViyaClient

HOST = "https://viya.example.local"


def _client(requests_mock):
    requests_mock.post(f"{HOST}/SASLogon/oauth/token", json={"access_token": "tok"})
    return ViyaClient.from_env({"VIYA_URL": HOST, "VIYA_USER": "u", "VIYA_PASSWORD": "p"}, log=lambda *a: None)


def _filter_of(request):
    return parse_qs(urlparse(request.url).query)["filter"][0]


@pytest.mark.parametrize("value, expected", [
    ("plain", "'plain'"), ("Client's report", "'Client''s report'"), ("''", "''''''"), ("", "''"),
])
def test_quote(value, expected):
    assert filters.quote(value) == expected


def test_eq_and():
    assert filters.eq("name", "Client's") == "eq(name,'Client''s')"
    assert filters.and_(filters.eq("name", "a"), filters.eq("contentType", "report")) == \
        "and(eq(name,'a'),eq(contentType,'report'))"


def test_folder_and_job_lookups_escape(requests_mock):
    client = _client(requests_mock)
    requests_mock.get(f"{HOST}/folders/folders/@item", status_code=404, json={"errorCode": 11512})
    requests_mock.get(f"{HOST}/folders/folders/f1/members", json={"items": [], "links": []})
    # корень — по пути (@item?path=), а не фильтром по имени: тот ищет по всем папкам (№6 ревью фазы 2)
    assert folders.get_root_level_folder(client, "Client's") is None
    assert parse_qs(urlparse(requests_mock.last_request.url).query)["path"] == ["/Client's"]
    folders.get_subfolder(client, "/folders/folders/f1", "O'Brien")
    assert _filter_of(requests_mock.last_request) == "and(eq(name,'O''Brien'),eq(contentType,'folder'))"
    job_definitions.find_job_in_folder(client, "/folders/folders/f1", "it's a job")
    assert _filter_of(requests_mock.last_request) == "and(eq(name,'it''s a job'),eq(contentType,'jobDefinition'))"


def test_get_subfolder_takes_only_child_folder_with_exact_name(requests_mock):
    client = _client(requests_mock)
    items = [{"name": "Data", "contentType": "report", "type": "child", "uri": "/reports/reports/r1"},
             {"name": "Data", "contentType": "folder", "type": "reference", "uri": "/folders/folders/ref"},
             {"name": "Data", "contentType": "folder", "type": "child", "uri": "/folders/folders/real"}]
    requests_mock.get(f"{HOST}/folders/folders/f1/members", json={"items": items, "links": []})
    requests_mock.get(f"{HOST}/folders/folders/real", json={"id": "real", "name": "Data"})
    assert folders.get_subfolder(client, "/folders/folders/f1", "Data")["id"] == "real"


def test_send_raw_bytes_and_per_request_headers(requests_mock):
    client = _client(requests_mock)
    requests_mock.put(f"{HOST}/files/files/x/content", status_code=200, json={})
    resp = client.send("PUT", "/files/files/x/content", data=b"\x00\xffbin", content_type="text/csv",
                       accept="application/json", headers={"If-Match": '"e1"'})
    assert resp.status_code == 200
    req = requests_mock.last_request
    assert req.body == b"\x00\xffbin"
    assert req.headers["Content-Type"] == "text/csv"
    assert req.headers["Accept"] == "application/json"
    assert req.headers["If-Match"] == '"e1"'
    assert req.headers["Authorization"] == "Bearer tok"


def test_send_get_has_no_content_type(requests_mock):
    client = _client(requests_mock)
    requests_mock.get(f"{HOST}/reports/reports/r/content", json={})
    client.send("GET", "/reports/reports/r/content", accept="application/vnd.sas.report.content+json")
    req = requests_mock.last_request
    assert "Content-Type" not in req.headers
    assert req.headers["Accept"] == "application/vnd.sas.report.content+json"


def test_check_precondition_statuses(requests_mock):
    client = _client(requests_mock)
    requests_mock.put(f"{HOST}/a", status_code=412)
    with pytest.raises(PreconditionFailed):
        client.check(client.send("PUT", "/a", data=b"1", content_type="text/plain"))
    requests_mock.put(f"{HOST}/a", status_code=428, text="If-Match required")
    with pytest.raises(PreconditionRequired, match="428"):
        client.check(client.send("PUT", "/a", data=b"1", content_type="text/plain"))
