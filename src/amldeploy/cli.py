"""
Единая точка входа viya-deploy (алиас aml-deploy для совместимости) с подкомандами:
  build              собрать архив (content_dirs) из git     [dev/CI]
  list               показать распакованные сборки           [сервер]
  switch <name>      переключиться на сборку (+ Viya)         [сервер]
  release <archive>  распаковать, переключить, задеплоить     [сервер]
  deploy             только деплой job'ов/расписаний в Viya   [сервер]
  cleanup-history    удалить старые запуски наших джобов      [сервер]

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

    pc = sub.add_parser("cleanup-history",
                        help="удалить старые запуски наших джобов (по метке managedBy) вместе с логами")
    pc.add_argument("--older-than", required=True, type=_iso_duration, metavar="ДЛИТЕЛЬНОСТЬ",
                    help="ISO 8601: удалять запуски, созданные раньше чем столько назад (P30D, PT72H, P1M)")
    pc.add_argument("--limit", type=_positive_int, default=None, help="удалить не больше N запусков за прогон")
    pc.add_argument("--dry-run", action="store_true", help="только посчитать, ничего не удалять")
    pc.add_argument("--managed-by", type=_label, default=None, metavar="МЕТКА",
                    help="метка managedBy наших запусков; по умолчанию — managed_by из deploy.yaml активной сборки")
    # общие флаги можно поставить и после команды; SUPPRESS — чтобы не затирать значение, данное до неё
    pc.add_argument("--env-file", default=argparse.SUPPRESS, help="путь к env-файлу (как общий флаг)")
    pc.add_argument("--insecure", action="store_true", default=argparse.SUPPRESS,
                    help="НЕ проверять TLS-сертификат Viya (как общий флаг)")

    return p


def _iso_duration(text):
    from amldeploy.viya import history
    try:
        history.validate_older_than(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))
    return text


def _label(text):
    from amldeploy.viya import history
    try:
        return history._check_label(text)
    except history.CleanupError as e:
        raise argparse.ArgumentTypeError(str(e))


def _positive_int(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' — не целое число")
    if value < 1:
        raise argparse.ArgumentTypeError("должно быть больше нуля")
    return value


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

    if args.command == "cleanup-history":
        from amldeploy.viya import history
        try:
            result = history.run(settings, args.older_than, limit=args.limit, dry_run=args.dry_run,
                                 managed_by=args.managed_by)
        except history.CleanupError as e:
            print(f"{_prog_name()} cleanup-history: {e}", file=sys.stderr)
            return 1
        return 1 if result.failed else 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
