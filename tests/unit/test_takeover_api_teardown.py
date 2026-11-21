"""tests/api/conftest.py::_delete_folder_tree: повтор удаления папки, явное предупреждение, если не удалилась."""
import importlib.util
import os

API_CONFTEST = os.path.join(os.path.dirname(__file__), "..", "api", "conftest.py")


def _load():
    spec = importlib.util.spec_from_file_location("api_conftest_for_test", API_CONFTEST)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._sleep = lambda *_: None
    return mod


class _Client:
    def __init__(self, fail_times):
        self.fail_times = fail_times
        self.deletes = []
        self.exists = True

    def get_all_items(self, uri, params=None):
        return []

    def delete(self, uri):
        self.deletes.append(uri)
        if len(self.deletes) > self.fail_times:
            self.exists = False
        return True

    def get_json(self, uri, params=None):
        return {"id": "f"} if self.exists else None


def test_folder_delete_is_retried_until_gone():
    mod = _load()
    client = _Client(fail_times=2)
    assert mod._delete_folder_tree(client, "/folders/folders/f") is True
    assert client.deletes == ["/folders/folders/f"] * 3


def test_folder_not_deleted_is_reported(capsys):
    mod = _load()
    client = _Client(fail_times=99)
    assert mod._delete_folder_tree(client, "/folders/folders/f") is False
    assert len(client.deletes) == mod.FOLDER_DELETE_ATTEMPTS
    assert "не удалена" in capsys.readouterr().out
