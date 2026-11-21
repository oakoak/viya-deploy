"""
Подкоманда build: собирает архив из git-ref: каталоги content_dirs + deploy.yaml (если есть) +
BUILD_INFO. Выполняется на dev/CI-машине (нужен git) в корне репозитория контента любого
проекта (инструмент не обязан лежать в подкаталоге deploy/). Имя сборки по умолчанию — имя
текущей git-ветки (слеши -> '_').

Всё читается из git-ref, а не из рабочей копии: deploy.yaml, jobs-конфиг и схема, дерево content/. Проверка
jobs-конфига (схема, version из SUPPORTED_FORMAT_VERSIONS, timezone) и дерева content/ (фаза 2) выполняется
ДО записи архива. Дерево content/ проверяется по распакованному `git archive` (тот же каталог, из которого
пишется архив), а не по blob'ам: байты, которые проверил scan, — ровно те, что попадут в сборку
(git archive — с -c core.autocrlf=false -c core.eol=lf, archive.GIT_ARCHIVE_CONFIG).
Архив по умолчанию пишется в <repo>/<dist_dir> (deploy.yaml, дефолт dist); -o переопределяет.
"""
import datetime
import os
import subprocess

from amldeploy import archive
from amldeploy import audit_log
from amldeploy import legacy
from amldeploy import names
from amldeploy import project_config


def _git(args, repo_root):
    result = subprocess.run(
        ["git", *args], cwd=repo_root, check=True, stdout=subprocess.PIPE,
        encoding="utf-8",
    )
    return result.stdout.strip()


def derive_build_name(git_ref, repo_root):
    name = _git(["rev-parse", "--abbrev-ref", git_ref], repo_root)
    if not name or name == "HEAD":
        raise RuntimeError(
            f"Не удалось определить имя ветки для '{git_ref}'. Задайте имя сборки явно (-n/--name)."
        )
    build_name = name.replace("/", "_")
    if not names.is_valid_build_name(build_name):
        raise names.BuildNameError(
            f"Имя ветки '{name}' даёт недопустимое имя сборки '{build_name}' "
            f"(шаблон {names.BUILD_NAME_PATTERN}, '/' заменяется на '_'). "
            f"Задайте имя сборки явно (-n/--name)."
        )
    return build_name


def _check_content_dirs(repo_root, git_ref, project):
    """Каждый каталог из content_dirs должен быть каталогом в git-ref — иначе git archive упал бы
    с невнятной ошибкой pathspec."""
    problems = []
    for d in project.content_dirs:
        kind = project_config.git_path_type(repo_root, git_ref, d)
        if kind != "tree":
            problems.append(f"'{d}' ({'нет в git-ref' if kind is None else 'не каталог'})")
    if problems:
        raise RuntimeError(
            f"content_dirs из {project.source}: в '{git_ref}' нет каталогов: {', '.join(problems)}"
        )


def _schema_text(repo_root, git_ref, project, config_version=None):
    """Схема jobs-конфига — та же, что потом выберет сервер (ProjectConfig.schema_path):
    jobs_schema из ref -> legacy jobs/config.schema.yaml, если он есть в ref, упаковывается и
    конфиг не version 3+ -> схема из пакета. Возвращает (текст, откуда)."""
    rel = project.jobs_schema
    if rel is None and project.legacy_schema_applies(config_version) and \
            project_config.git_path_type(repo_root, git_ref, legacy.JOBS_SCHEMA) == "blob":
        rel = legacy.JOBS_SCHEMA
    if rel is None:
        path = project_config.package_schema_path()
        with open(path, "r", encoding="utf-8") as f:
            return f.read(), "схема из пакета"
    if project_config.git_path_type(repo_root, git_ref, rel) != "blob":
        raise RuntimeError(f"jobs_schema '{rel}' не найдена в git-ref '{git_ref}'")
    return project_config.git_show(repo_root, git_ref, rel), f"{git_ref}:{rel}"


def _validate_config(repo_root, git_ref, project, log, packed_dir):
    """Проверка jobs-конфига из git-ref (schema + бизнес-правила + version + timezone) и дерева content/
    (content_tree, сведение с jobs-конфигом — viya/config/model.py) ДО записи архива. Дерево — из packed_dir
    (распакованный git archive, из него же пишется архив); jobs-конфиг — из git-ref (YAML от eol не зависит).
    Jobs-конфига может не быть, если есть дерево content/."""
    from amldeploy.viya.config import model as model_mod
    from amldeploy.viya.config.loader import load_and_validate_text
    jobs = None
    if project_config.git_path_type(repo_root, git_ref, project.jobs_config) == "blob":
        config_text = project_config.git_show(repo_root, git_ref, project.jobs_config)
        schema_text, schema_source = _schema_text(repo_root, git_ref, project,
                                                  project_config.config_version_from_text(config_text))
        jobs = load_and_validate_text(config_text, schema_text, default_timezone=project.default_timezone)
        log(f"[config] {project.jobs_config} провалидирован ({schema_source}; version, timezone)")
    model = model_mod.load_from_packed(project, packed_dir, jobs, missing_jobs=f"{git_ref}:{project.jobs_config}")
    if model.content is not None:
        tree = model.content
        log(f"[content] {project.content_dir}/ провалидирован: отчётов {len(tree.reports)}, файлов "
            f"{len(tree.files)}, джобов {sum(len(v) for v in tree.jobs.values())}")


def run_build(repo_root, build_name=None, git_ref="HEAD", out_dir=None, log=print, settings=None):
    if build_name:
        build_name = names.validate_build_name(build_name.replace("/", "_"), source="-n/--name")
    else:
        build_name = derive_build_name(git_ref, repo_root)

    project = project_config.load_from_git(repo_root, git_ref)
    if project.exists:
        log(f"[project] {project.source}: проект '{project.project or '-'}', "
            f"content_dirs={project.content_dirs}, managed_by={project.managed_by}")
    else:
        log(f"[project] {project_config.PROJECT_FILE} в '{git_ref}' нет — legacy-дефолты "
            f"(content_dirs={project.content_dirs})")
    out_dir = out_dir or os.path.join(repo_root, *project.dist_dir.split("/"))

    commit = _git(["rev-parse", git_ref], repo_root)
    date_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    _check_content_dirs(repo_root, git_ref, project)

    log(f"Сборка '{build_name}' из {git_ref} ({commit})...")
    try:
        extra = [project_config.PROJECT_FILE] if project.exists else []
        archive_path = archive.build_from_git(
            git_ref, build_name, commit, date_iso, out_dir, repo_root, content_dirs=project.content_dirs,
            extra_files=extra, validate=lambda packed: _validate_config(repo_root, git_ref, project, log, packed))
        log(f"Готово: {archive_path}")
        log("Перенесите архив на сервер и разверните через: viya-deploy release <archive>")

        # Логировать в audit-лог если settings передан
        if settings:
            details = audit_log.format_build_info_for_log(build_name, commit, date_iso)
            audit_log.log_action("build", "OK", details, settings.audit_log_path, log=log)

        return archive_path
    except Exception as e:
        if settings:
            audit_log.log_action("build", "FAIL", str(e), settings.audit_log_path, log=log)
        raise
