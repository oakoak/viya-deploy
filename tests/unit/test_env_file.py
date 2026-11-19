import pytest

from amldeploy import env_file


def test_parse_basic():
    text = "a=1\nb = two \n# comment\n\nc=with=eq\n"
    values = env_file.parse_env(text)
    assert values == {"a": "1", "b": "two", "c": "with=eq"}


def test_parse_skips_comments_blank_and_no_eq():
    text = "# only comment\n   \nnoeqhere\nkey=val\n"
    assert env_file.parse_env(text) == {"key": "val"}


def test_empty_value_is_valid_not_missing():
    values = env_file.parse_env("SOME_EMPTY_KEY=\nx=1\n")
    assert "SOME_EMPTY_KEY" in values
    assert values["SOME_EMPTY_KEY"] == ""
    # require: ключ есть -> возвращает пустую строку, не падает
    assert env_file.require(values, "SOME_EMPTY_KEY") == ""


def test_require_missing_raises_keyerror():
    with pytest.raises(KeyError):
        env_file.require({"a": "1"}, "b")


def test_require_nonempty():
    values = {"pass": "", "host": "h"}
    assert env_file.require_nonempty(values, "host") == "h"
    with pytest.raises(ValueError):
        env_file.require_nonempty(values, "pass")
    with pytest.raises(KeyError):
        env_file.require_nonempty(values, "absent")


def test_load_env_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        env_file.load_env(str(tmp_path / "nope.env"))


def test_load_env_roundtrip(tmp_path):
    p = tmp_path / "aml-deploy.env"
    p.write_text("k1=v1\nk2=v2\n", encoding="utf-8")
    assert env_file.load_env(str(p)) == {"k1": "v1", "k2": "v2"}


def test_legacy_keys_are_kept_for_v2_env():
    # legacy v2: старые имена ключей остаются распознаваемыми (см. viya_connection)
    assert env_file.LEGACY_VIYA_KEYS == (
        "AML_DEPLOY_VIYA_TENANT", "AML_DEPLOY_VIYA_HOST", "AML_DEPLOY_VIYA_USER", "AML_DEPLOY_VIYA_PASSWORD",
    )


def test_legacy_keys_are_defined_in_legacy_module():
    # все legacy-значения v2 записаны в одном модуле; env_file только реэкспортирует их
    from amldeploy import legacy
    assert legacy.VIYA_KEYS == env_file.LEGACY_VIYA_KEYS
    assert legacy.KEY_VIYA_TENANT is env_file.LEGACY_KEY_VIYA_TENANT
    assert legacy.KEY_VIYA_HOST is env_file.LEGACY_KEY_VIYA_HOST
    assert legacy.KEY_VIYA_USER is env_file.LEGACY_KEY_VIYA_USER
    assert legacy.KEY_VIYA_PASSWORD is env_file.LEGACY_KEY_VIYA_PASSWORD


def test_load_env_then_connection_roundtrip(tmp_path):
    p = tmp_path / "viya-deploy.env"
    p.write_text("VIYA_URL=https://v.example/\nVIYA_USER=u\nVIYA_PASSWORD=a=b&c\n", encoding="utf-8")
    conn = env_file.viya_connection(env_file.load_env(str(p)), path=str(p), log=lambda *_: None)
    assert (conn.url, conn.user, conn.password) == ("https://v.example", "u", "a=b&c")
