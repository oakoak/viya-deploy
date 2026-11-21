from amldeploy.viya import job_definitions as jd


def test_content_matches_true_ignores_extra_server_keys():
    expected = {"name": "a", "description": "d", "type": "Compute", "code": "c", "parameters": []}
    existing = dict(expected, id="123", version=7, creationTimeStamp="x")
    assert jd.content_matches(existing, expected)


def test_content_matches_false_on_code_change():
    expected = {"name": "a", "type": "Compute", "code": "c1"}
    existing = {"name": "a", "type": "Compute", "code": "c2"}
    assert not jd.content_matches(existing, expected)


def test_content_matches_false_on_parameters_change():
    expected = {"name": "a", "parameters": [{"name": "p", "type": "CHARACTER"}]}
    existing = {"name": "a", "parameters": []}
    assert not jd.content_matches(existing, expected)


def test_content_matches_missing_optional_both_absent():
    expected = {"name": "a", "code": "c"}
    existing = {"name": "a", "code": "c"}  # description/type/parameters отсутствуют в обоих
    assert jd.content_matches(existing, expected)


class _MembersClient:
    def __init__(self, items):
        self.items = items
        self.calls = []

    def get_all_items(self, path, params=None):
        self.calls.append((path, params))
        return list(self.items)


def test_find_job_in_folder_filters_by_name_and_content_type_b5_and_child_only():
    """Валидация фазы 2, №5: фильтр and(eq(name,…),eq(contentType,'jobDefinition')) с экранированием (B5);
    ярлык (type=reference) и объект другого типа с тем же именем — не наш джоб."""
    job = {"name": "it's", "contentType": "jobDefinition", "type": "child", "uri": "/jobDefinitions/definitions/1"}
    items = [job,
             {"name": "it's", "contentType": "jobDefinition", "type": "reference",
              "uri": "/jobDefinitions/definitions/out"},
             {"name": "it's", "contentType": "report", "type": "child", "uri": "/reports/reports/r"}]
    client = _MembersClient(items)
    assert jd.find_job_in_folder(client, "/folders/folders/f", "it's") == job
    assert client.calls == [("/folders/folders/f/members",
                             {"filter": "and(eq(name,'it''s'),eq(contentType,'jobDefinition'))"})]


def test_find_job_in_folder_two_children_is_error():
    items = [{"name": "a", "contentType": "jobDefinition", "uri": f"/jobDefinitions/definitions/{i}"} for i in (1, 2)]
    import pytest
    with pytest.raises(RuntimeError, match="более одного"):
        jd.find_job_in_folder(_MembersClient(items), "/folders/folders/f", "a")
