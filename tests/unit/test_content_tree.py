"""
Фаза 2: дерево content/ (зеркало SAS Content от root_folder_path) — разбор из каталога сборки и из git-ref,
типы по суффиксам (*.job/, *.report/, остальные файлы + *.meta.yaml), Content-Type по расширению, ошибки.
"""
import json
import os
import subprocess

import pytest

from amldeploy import content_tree
from amldeploy.content_tree import ContentError

FIXTURES = os.path.join(os.path.dirname(__file__), "..", "fixtures", "viya35", "phase2")


def report_content():
    with open(os.path.join(FIXTURES, "report_content.json"), encoding="utf-8") as f:
        return json.load(f)["body"]


def write_tree(root, files):
    for rel, data in files.items():
        path = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))


BASIC = {
    "Reports/Sales.report/content.json": json.dumps({"@element": "SASReport", "label": "Sales"}),
    "Reports/Weird.report/report.yaml": "name: \"Client's report: Q1?\"\n",
    "Reports/Weird.report/content.json": json.dumps({"@element": "SASReport"}),
    "Reports/data/limits.csv": b"a;b\n1;2\n",
    "Reports/data/blob.bin": b"\x00\x01\xff",
    "Reports/data/odd.dat": b"x",
    "Reports/data/odd.dat.meta.yaml": "content_type: text/plain\n",
    "ETL/load_x.job/job.yaml": "description: d\nschedule: {type: daily, every: 1, at: '03:00'}\n",
    "ETL/load_x.job/code.sas": "%put hi;\n",
    "readme.txt": "hello",
    ".gitkeep": "",
    "Reports/.DS_Store": "junk",
}


def test_scan_dir_types_by_suffix(tmp_path):
    write_tree(str(tmp_path / "content"), BASIC)
    tree = content_tree.scan_dir(str(tmp_path / "content"))

    reports = {(r.folder, r.name) for r in tree.reports}
    assert reports == {("Reports", "Sales"), ("Reports", "Client's report: Q1?")}
    sales = next(r for r in tree.reports if r.name == "Sales")
    assert sales.content == {"@element": "SASReport", "label": "Sales"}
    assert sales.data == BASIC["Reports/Sales.report/content.json"].encode("utf-8")
    assert sales.source == "Reports/Sales.report"

    files = {(f.folder, f.name): f for f in tree.files}
    assert sorted(files) == [("", "readme.txt"), ("Reports/data", "blob.bin"), ("Reports/data", "limits.csv"),
                             ("Reports/data", "odd.dat")]
    assert files[("Reports/data", "limits.csv")].data == b"a;b\n1;2\n"
    assert files[("Reports/data", "limits.csv")].content_type == "text/csv"
    assert files[("Reports/data", "blob.bin")].content_type == "application/octet-stream"
    assert files[("Reports/data", "odd.dat")].content_type == "text/plain"   # из *.meta.yaml
    assert files[("", "readme.txt")].content_type == "text/plain"

    assert tree.jobs == {"ETL": [{"name": "load_x", "description": "d", "code": "%put hi;\n",
                                  "schedule": {"type": "daily", "every": 1, "at": "03:00"}}]}
    assert tree.job_sources == {("ETL", "load_x"): "ETL/load_x.job"}
    assert tree.folders == ["ETL", "Reports", "Reports/data"]
    # имена в папке — для cleanup джобов (наши объекты в той же папке не «лишние»)
    assert tree.names_in("Reports") == {"Sales", "Client's report: Q1?", "data"}
    assert tree.names_in("") == {"readme.txt", "ETL", "Reports"}


def test_scan_dir_missing_is_none(tmp_path):
    assert content_tree.scan_dir(str(tmp_path / "nope")) is None


def test_scan_git_matches_dir(tmp_path):
    repo = str(tmp_path / "r")
    write_tree(os.path.join(repo, "content"), BASIC)
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"], ["add", "-A"], ["commit", "-q", "-m", "c"]):
        subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.DEVNULL)
    a = content_tree.scan_dir(os.path.join(repo, "content"))
    b = content_tree.scan_git(repo, "HEAD", "content")
    assert content_tree.describe(a) == content_tree.describe(b)
    assert content_tree.scan_git(repo, "HEAD", "nope") is None


def test_load_job_from_job_yaml(tmp_path):
    write_tree(str(tmp_path), {"LOAD/l.job/job.yaml":
                               "load:\n  source: {caslib: ORA_CORE, table: T}\n  target: {caslib: Public}\n"})
    tree = content_tree.scan_dir(str(tmp_path))
    assert tree.jobs["LOAD"][0] == {"name": "l", "load": {"source": {"caslib": "ORA_CORE", "table": "T"},
                                                          "target": {"caslib": "Public"}}}


@pytest.mark.parametrize("files, message", [
    ({"A/x.job/job.yaml": "code: 'a'\n", "A/x.job/code.sas": "b"}, "code.sas"),
    ({"A/x.job/job.yaml": "load: {source: {caslib: A, table: B}, target: {caslib: C}}\n",
      "A/x.job/code.sas": "b"}, "code.sas"),
    ({"A/x.job/code.sas": "b"}, "job.yaml"),
    ({"A/x.job/job.yaml": "- a\n"}, "job.yaml"),
    ({"A/x.job/job.yaml": "name: other\ncode: a\n"}, "name"),
    ({"A/x.job/job.yaml": "code: a\n", "A/x.job/extra.txt": "z"}, "extra.txt"),
    ({"A/x.job/job.yaml": "code: a\n", "A/x.job/sub/y.sas": "z"}, "sub"),
    ({"x.job/job.yaml": "code: a\n"}, "подпапк"),
    ({"R/x.report/report.yaml": "name: X\n"}, "content.json"),
    ({"R/x.report/content.json": "{not json"}, "JSON"),
    ({"R/x.report/content.json": "[1]"}, "объект"),
    ({"R/x.report/content.json": "{}", "R/x.report/report.yaml": "title: X\n"}, "title"),
    ({"R/x.report/content.json": "{}", "R/x.report/report.yaml": "name: 'a/b'\n"}, "name"),
    ({"R/x.report/content.json": "{}", "R/x.report/notes.md": "z"}, "notes.md"),
    ({"F/a.csv.meta.yaml": "content_type: text/csv\n"}, "a.csv"),
    ({"F/a.csv": "1", "F/a.csv.meta.yaml": "owner: me\n"}, "owner"),
    ({"F/a.csv": "1", "F/a.csv.meta.yaml": "content_type: ''\n"}, "content_type"),
    ({"F/X": "1", "F/X.report/content.json": "{}"}, "X"),
    ({"F/X.report/content.json": "{}", "F/X/a.csv": "1"}, "X"),
    ({"F/a.report/content.json": "{}", "F/b.report/content.json": "{}",
      "F/b.report/report.yaml": "name: a\n"}, "a"),
])
def test_tree_errors(tmp_path, files, message):
    write_tree(str(tmp_path), files)
    with pytest.raises(ContentError, match=message):
        content_tree.scan_dir(str(tmp_path))


@pytest.mark.parametrize("name, expected", [
    ("a.csv", "text/csv"), ("A.CSV", "text/csv"), ("x.txt", "text/plain"), ("x.json", "application/json"),
    ("x.sas", "text/plain"), ("x.png", "image/png"), ("x.html", "text/html"), ("x.unknownext", "application/octet-stream"),
    ("noext", "application/octet-stream"),
])
def test_content_type_by_extension(name, expected):
    assert content_tree.content_type_for(name) == expected


def test_fixture_report_is_valid_tree_report(tmp_path):
    write_tree(str(tmp_path), {"R/r.report/content.json": json.dumps(report_content(), ensure_ascii=False)})
    tree = content_tree.scan_dir(str(tmp_path))
    assert tree.reports[0].content["@element"] == "SASReport"
