"""
Единая точка входа viya-deploy (алиас aml-deploy для совместимости) с подкомандами:
  build              собрать архив (content_dirs) из git     [dev/CI]
  list               показать распакованные сборки           [сервер]
  switch <name>      переключиться на сборку (+ Viya)         [сервер]
  release <archive>  распаковать, переключить, задеплоить     [сервер]
  deploy             только деплой job'ов/расписаний в Viya   [сервер]

Пути (env-файл, logs, build, current) выводятся из корня custom_config, который передаёт
лаунчер (--root / --custom-config-root) или, по умолчанию, текущий каталог; что лежит в сборке, задаёт
её deploy.yaml. Переменные окружения не нужны.
"""
import argparse
import os
import sys

from amldeploy import build as build_mod
from amldeploy import release as release_mod
from amldeploy.settings import resolve_settings

PROG = "viya-deploy"
PROG_ALIASES = ("viya-deploy", "aml-deploy")  # aml-deploy — имя v2, оставлено для совместимости


def _prog_name():
    """Имя в usage/help — как инструмент вызвали (console script или лаунчер bin/*), иначе viya-deploy."""
    name = os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    return name if name in PROG_ALIASES else PROG


def _find_repo_root(start=None):
    d = os.path.abspath(start or os.getcwd())
    while True:
        if os.path.isdir(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return os.path.abspath(start or os.getcwd())
        d = parent


def _add_common(p):
    p.add_argument("--root", "--custom-config-root", dest="custom_config_root", default=None,
                   help="корень custom_config на сервере (обычно передаётся лаунчером); по умолчанию текущий каталог")
    p.add_argument("--env-file", default=None,
                   help="путь к env-файлу (по умолчанию <custom_config>/viya-deploy.env, иначе aml-deploy.env)")
    p.add_argument("--insecure", action="store_true",
                   help="НЕ проверять TLS-сертификат Viya (небезопасно; лучше VIYA_CA_BUNDLE в env-файле)")


def build_parser():
    p = argparse.ArgumentParser(prog=_prog_name(),
                                description="Сборка и разворачивание контента SAS Viya: архив из git, "
                                            "установка на сервер, деплой job'ов и расписаний")
    _add_common(p)
    sub = p.add_subparsers(dest="command", required=True)

    pb = sub.add_parser("build", help="собрать архив (content_dirs из deploy.yaml) из git")
    pb.add_argument("-n", "--name", default=None, help="имя сборки (по умолчанию — имя git-ветки)")
    pb.add_argument("-r", "--ref", default="HEAD", help="git-ref (по умолчанию HEAD)")
    pb.add_argument("-o", "--out", default=None,
                    help="каталог для архива (по умолчанию <repo>/<dist_dir> из deploy.yaml, дефолт dist)")

    sub.add_parser("list", help="показать распакованные сборки и активную")

    ps = sub.add_parser("switch", help="переключиться на распакованную сборку")
    ps.add_argument("name")
    ps.add_argument("--no-viya", action="store_true", help="не передеплоивать job'ы/расписания в Viya")
    ps.add_argument("--dry-run", action="store_true",
                    help="ничего не менять: проверить сборку, Viya-шаг в dry-run на её конфиге")

    pr = sub.add_parser("release", help="распаковать архив, переключить симлинки, задеплоить Viya")
    pr.add_argument("archive")
    pr.add_argument("--no-viya", action="store_true", help="не деплоить job'ы/расписания в Viya")
    pr.add_argument("--dry-run", action="store_true",
                    help="ничего не менять на диске: проверить архив и конфиг из него, Viya-шаг в dry-run")

    pd = sub.add_parser("deploy", help="только деплой job'ов/расписаний в Viya по текущему jobs/config.yaml")
    pd.add_argument("--dry-run", action="store_true")
    pd.add_argument("--allow-delete", action="store_true")
    pd.add_argument("--allow-delete-orphans", action="store_true")

    return p


def _run_viya(settings, dry_run=False, allow_delete=False, allow_delete_orphans=False,
              config_path=None, schema_path=None, build_dir=None):
    from amldeploy.viya import deploy as viya_deploy
    kwargs = {}
    if build_dir:  # иначе deploy.run берёт сборку custom_config/current и её deploy.yaml
        kwargs = {"config_path": config_path, "schema_path": schema_path, "build_dir": build_dir}
    report = viya_deploy.run(
        settings, dry_run=dry_run, allow_delete=allow_delete, allow_delete_orphans=allow_delete_orphans,
        **kwargs
    )
    return 1 if report.summary["failed"] else 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    settings = resolve_settings(args.custom_config_root, args.env_file, insecure=args.insecure)

    if args.command == "build":
        build_mod.run_build(_find_repo_root(), args.name, args.ref, args.out, settings=settings)
        return 0

    if args.command == "list":
        release_mod.list_builds(settings)
        return 0

    if args.command == "switch":
        release_mod.switch_to_build(settings, args.name, dry_run=args.dry_run)
        if args.no_viya:
            return 0
        if args.dry_run:
            # симлинк не переключён — смотрим целевую сборку (её deploy.yaml и конфиг), а не текущую
            from amldeploy import project_config
            build_dir = os.path.join(settings.build_root, args.name)
            project = project_config.load_from_dir(build_dir)
            return _run_viya(settings, dry_run=True,
                             config_path=project.config_path(build_dir),
                             schema_path=project.schema_path(build_dir), build_dir=build_dir)
        return _run_viya(settings)

    if args.command == "release":
        if args.dry_run:
            viya_step = None
            if not args.no_viya:
                def viya_step(config_path, schema_path, build_dir):
                    return _run_viya(settings, dry_run=True, config_path=config_path,
                                     schema_path=schema_path, build_dir=build_dir)
            _name, rc = release_mod.dry_run_archive(settings, args.archive, viya_step=viya_step)
            return rc
        release_mod.deploy_archive(settings, args.archive)
        if args.no_viya:
            return 0
        return _run_viya(settings)

    if args.command == "deploy":
        return _run_viya(
            settings, dry_run=args.dry_run,
            allow_delete=args.allow_delete, allow_delete_orphans=args.allow_delete_orphans,
        )

    return 2


if __name__ == "__main__":
    sys.exit(main())
