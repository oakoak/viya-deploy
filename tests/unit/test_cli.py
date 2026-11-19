"""CLI: алиас --root, нейтральные описания, prog из имени вызова (viya-deploy / aml-deploy)."""
import pytest

from amldeploy import cli


def test_root_is_alias_of_custom_config_root():
    a = cli.build_parser().parse_args(["--root", "/srv/cc", "list"])
    b = cli.build_parser().parse_args(["--custom-config-root", "/srv/cc", "list"])
    assert a.custom_config_root == b.custom_config_root == "/srv/cc"


def test_main_passes_root_alias_to_settings(tmp_path, monkeypatch):
    seen = {}

    def fake_list(settings, log=print):
        seen["root"] = settings.root

    monkeypatch.setattr(cli.release_mod, "list_builds", fake_list)
    assert cli.main(["--root", str(tmp_path), "list"]) == 0
    assert seen["root"] == str(tmp_path)


@pytest.mark.parametrize("argv0, prog", [
    ("/opt/tool/venv/bin/viya-deploy", "viya-deploy"),
    ("/opt/tool/venv/bin/aml-deploy", "aml-deploy"),
    ("/opt/tool/src/amldeploy/__main__.py", "viya-deploy"),
    ("-m", "viya-deploy"),
    ("", "viya-deploy"),
])
def test_prog_follows_invocation_name(monkeypatch, argv0, prog):
    monkeypatch.setattr(cli.sys, "argv", [argv0])
    assert cli.build_parser().prog == prog


def test_help_is_project_neutral(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--help"])
    out = capsys.readouterr().out
    assert "AML" not in out
    assert "--root" in out and "SAS Viya" in out
