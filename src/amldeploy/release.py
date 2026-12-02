"""
Разворачивание на сервере: распаковка архива в build/<name>/ и атомарное переключение одного
симлинка custom_config/current -> build/<name> (os.symlink во временную ссылку + os.replace).

Также умеет переключаться между уже распакованными сборками (switch) и показывать список (list).
Деплой job'ов/расписаний в Viya (второй шаг release/switch) подключается отдельно — здесь только
файловая часть.

Безопасность (REVIEW.md A1, A3, B4):
- имя сборки (аргумент switch, BUILD_NAME/верхний каталог архива) проходит names.build_dir —
  шаблон имени + путь внутри build_root;
- архив распаковывается в build/.incoming-<rand> (та же ФС, что и build/<name>), затем os.rename;
  активная сборка никогда не удаляется и не перезаписывается: повторный release активного имени
  ставится в build/<name>-<BUILD_COMMIT[:8]> (или -<YYYYmmddHHMMSS>), затем атомарный swap current;
  старый каталог остаётся для отката (switch <name>);
- dry-run (dry_run_archive, switch_to_build(dry_run=True)) ничего не меняет в custom_config;
- pre_switch_check (deploy_archive): проверка распакованной сборки ДО переключения current — CLI
  передаёт сюда preflight load-джобов (viya/preflight.py). Ненулевой код -> PreflightFailed, current
  не переключается, сборка остаётся в build/<name> неактивной.
"""
import os
import shutil
import tempfile
import time

from amldeploy import archive
from amldeploy import audit_log
from amldeploy import names

INCOMING_PREFIX = ".incoming-"
TRASH_PREFIX = ".trash-"

CURRENT_MARKER = ".current"


class PreflightFailed(RuntimeError):
    """Проверка сборки до переключения current (pre_switch_check) не пройдена."""

def ensure_scripts_executable(build_dir, log=print):
    """Проставить +x всем *.sh в распакованной сборке.

    Репозитории контента часто ведутся на Windows (`core.filemode=false`), поэтому исполняемый бит
    shell-скриптов не застейджен в git — `git archive`/распаковка архива приносят их с правами 644,
    и они не запускаются на сервере без этого шага.
    """
    changed = []
    for root, _dirs, files in os.walk(build_dir):
        for fn in files:
            if not fn.endswith(".sh"):
                continue
            path = os.path.join(root, fn)
            mode = os.stat(path).st_mode
            new_mode = mode | 0o111
            if new_mode != mode:
                os.chmod(path, new_mode)
                changed.append(os.path.relpath(path, build_dir))
    if changed:
        log(f"  [chmod +x] {len(changed)} скрипт(ов): {', '.join(sorted(changed))}")
    return changed


def _read_current(build_root):
    marker = os.path.join(build_root, CURRENT_MARKER)
    if os.path.isfile(marker):
        with open(marker, "r", encoding="utf-8") as f:
            return f.read().strip()
    return None


def _write_current(build_root, name):
    with open(os.path.join(build_root, CURRENT_MARKER), "w", encoding="utf-8") as f:
        f.write(name)


def _active_build(settings):
    """Имя активной сборки: по симлинку current (источник правды для SAS) и по маркеру .current.
    Возвращает множество имён (обычно одно; два — если маркер и симлинк разошлись)."""
    active = set()
    marker = _read_current(settings.build_root)
    if marker:
        active.add(marker)
    if os.path.islink(settings.current_link):
        resolved = os.path.realpath(settings.current_link)
        if os.path.dirname(resolved) == os.path.realpath(settings.build_root):
            active.add(os.path.basename(resolved))
    return active


def _is_active(settings, name):
    return name in _active_build(settings)


def switch_to_build(settings, name, log=print, dry_run=False):
    """Атомарно переключить симлинк custom_config/current -> build/<name>.
    dry_run=True: только проверить, что сборка есть, и сообщить, что было бы сделано."""
    build_dir = names.build_dir(settings.build_root, name, source="switch")
    if not os.path.isdir(build_dir):
        raise RuntimeError(f"Сборка '{name}' не найдена в {settings.build_root}")

    link_target = os.path.join("build", name)  # относительный target (относительно custom_config)
    if dry_run:
        log(f"[dry-run] current -> {link_target} (не переключено)")
        return name

    try:
        # Переключить симлинк current -> build/<name> (атомарно)
        link_path = settings.current_link
        tmp_link = os.path.join(settings.root, ".current.new")

        if os.path.islink(tmp_link) or os.path.exists(tmp_link):
            os.remove(tmp_link)
        os.symlink(link_target, tmp_link)
        os.replace(tmp_link, link_path)  # атомарная замена симлинка (одна операция)
        log(f"  current -> {link_target}")
        audit_log.log_action("switch-symlink", "OK", f"build={name}",
                             settings.audit_log_path, log=log)

        _write_current(settings.build_root, name)
        log(f"Активная сборка: {name}")
        return name
    except Exception as e:
        audit_log.log_action("switch", "FAIL", str(e), settings.audit_log_path, log=log)
        raise


def list_builds(settings, log=print):
    build_root = settings.build_root
    if not os.path.isdir(build_root):
        log(f"Каталог сборок не найден: {build_root}")
        return []
    current = _read_current(build_root)
    # служебные .incoming-*/.trash-* (и всё, что не похоже на имя сборки) не показываем
    names_ = sorted(e for e in os.listdir(build_root)
                    if names.is_valid_build_name(e) and os.path.isdir(os.path.join(build_root, e)))
    log(f"Доступные сборки в {build_root}:")
    for name in names_:
        mark = "  * " if name == current else "    "
        suffix = "  (активна)" if name == current else ""
        log(f"{mark}{name}{suffix}")
    return names_


def _read_archive_header(settings, archive_path):
    """Прочитать BUILD_INFO, проверить FORMAT_VERSION и имена. Диск не трогается.
    Возвращает (top, build_name, target, info)."""
    if not os.path.isfile(archive_path):
        raise RuntimeError(f"Файл '{archive_path}' не найден")
    top, info = archive.read_build_info_from_archive(archive_path)
    archive.check_format_version(info)
    names.validate_build_name(top, source="верхний каталог архива")
    build_name = info.get("BUILD_NAME") or top
    target = names.build_dir(settings.build_root, build_name, source="BUILD_NAME из архива")
    return top, build_name, target, info


def _install_name(settings, build_name, target, info):
    """Фактическое имя каталога для установки сборки build_name. Диск не трогается.

    Обычно это само build_name. Если build/<build_name> — активная сборка (повторный release той
    же ветки), её трогать нельзя: ставим рядом в build/<build_name>-<BUILD_COMMIT[:8]>, а если такой
    каталог уже есть или коммита нет — build/<build_name>-<YYYYmmddHHMMSS>.
    Возвращает (install_name, install_target)."""
    if not (os.path.lexists(target) and _is_active(settings, build_name)):
        return build_name, target
    commit = (info.get("BUILD_COMMIT") or "").strip()
    candidates = []
    if commit:
        candidates.append(f"{build_name}-{commit[:8]}")
    candidates.append(f"{build_name}-{time.strftime('%Y%m%d%H%M%S')}")
    for candidate in candidates:
        if not names.is_valid_build_name(candidate):
            continue
        if os.path.lexists(os.path.join(settings.build_root, candidate)):
            continue
        return candidate, names.build_dir(settings.build_root, candidate, source="имя повторной сборки")
    raise RuntimeError(
        f"Сборка '{build_name}' сейчас активна, а запасные имена ({', '.join(candidates)}) уже заняты; "
        f"повторите release позже или пересоберите архив под другим именем (viya-deploy build -n <имя>)."
    )


def _active_suffix_message(build_name, install_name):
    return (
        f"Сборка '{build_name}' сейчас активна и не перезаписывается; новая сборка будет установлена "
        f"как '{install_name}' (откат: viya-deploy switch {build_name})"
    )


def dry_run_archive(settings, archive_path, viya_step=None, log=print):
    """release --dry-run: ничего не меняет в custom_config.

    Читает архив, проверяет BUILD_INFO/FORMAT_VERSION/имя, распаковывает во ВРЕМЕННЫЙ каталог
    (удаляется по выходу), валидирует jobs-конфиг из архива (пути и timezone — из deploy.yaml
    архива) и, если задан viya_step, вызывает viya_step(config_path, schema_path, build_dir) на
    распакованной сборке. Возвращает (build_name, код viya_step или 0)."""
    from amldeploy import project_config
    from amldeploy.viya.config import model as model_mod

    top, build_name, target, info = _read_archive_header(settings, archive_path)
    log(f"[dry-run] архив: сборка '{build_name}', FORMAT_VERSION={info.get('FORMAT_VERSION')} поддерживается")
    install_name, install_target = _install_name(settings, build_name, target, info)
    if install_name != build_name:
        log(f"[dry-run] {_active_suffix_message(build_name, install_name)}")
        log(f"[dry-run] была бы распакована в {install_target}")
    elif os.path.lexists(target):
        log(f"[dry-run] сборка '{build_name}' уже есть в build/ и была бы заменена")
    else:
        log(f"[dry-run] была бы распакована в {target}")

    tmp = tempfile.mkdtemp(prefix="viya-deploy-dry-run-")
    try:
        archive.extract_archive(archive_path, tmp)
        extracted = os.path.join(tmp, top)
        if not os.path.isdir(extracted):
            raise RuntimeError(f"В архиве не найден ожидаемый каталог сборки '{top}'")
        project = project_config.load_from_dir(extracted)
        config_path = project.config_path(extracted)
        schema_path = project.schema_path(extracted)
        model_mod.load_from_build(project, extracted, config_path, schema_path)
        log(f"[dry-run] {project.jobs_config} и {project.content_dir}/ из архива провалидированы (schema + version)")
        log(f"[dry-run] current -> build/{install_name} (не переключено)")
        rc = 0
        if viya_step is not None:
            rc = viya_step(config_path, schema_path, extracted)
        return build_name, rc
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _install_build(settings, extracted, target, build_name, log):
    """Поставить распакованный каталог extracted на место target (оба в build_root) rename'ом.
    Существующую НЕактивную сборку заменяет через .trash-*. Активную не трогает никогда: для неё
    вызывающий заранее выбирает другое имя (_install_name), здесь — только защитная проверка."""
    if not os.path.lexists(target):
        os.rename(extracted, target)
        return
    if _is_active(settings, build_name):
        raise RuntimeError(f"Сборка '{build_name}' сейчас активна, перезаписывать её нельзя.")
    log(f"Внимание: сборка '{build_name}' уже распакована ранее (не активна), будет заменена.")
    trash = tempfile.mkdtemp(prefix=TRASH_PREFIX, dir=settings.build_root)
    old = os.path.join(trash, build_name)
    os.rename(target, old)
    try:
        os.rename(extracted, target)
    except Exception:
        os.rename(old, target)  # вернуть старую сборку на место
        shutil.rmtree(trash, ignore_errors=True)
        raise
    shutil.rmtree(trash, ignore_errors=True)


def deploy_archive(settings, archive_path, log=print, pre_switch_check=None):
    """Распаковать архив в build/<name>/ (с проверкой FORMAT_VERSION) и переключиться на него.

    pre_switch_check(build_dir) -> код: вызывается на распакованной сборке до переключения current;
    ненулевой код -> PreflightFailed (current не переключён, сборка остаётся неактивной)."""
    if not os.path.isfile(archive_path):
        raise RuntimeError(f"Файл '{archive_path}' не найден")

    try:
        top, build_name, name_target, info = _read_archive_header(settings, archive_path)
        # активное имя не перезаписываем: ставим рядом под суффиксом и переключаем current на него
        install_name, target = _install_name(settings, build_name, name_target, info)
        if install_name != build_name:
            log(_active_suffix_message(build_name, install_name))

        log("Распаковка архива...")
        audit_log.log_action("release-start", "OK", audit_log.format_archive_info_for_log(archive_path),
                             settings.audit_log_path, log=log)

        os.makedirs(settings.build_root, exist_ok=True)
        # та же ФС, что и build/<name>: os.rename атомарен, без копирования
        incoming = tempfile.mkdtemp(prefix=INCOMING_PREFIX, dir=settings.build_root)
        try:
            archive.extract_archive(archive_path, incoming)
            extracted = os.path.join(incoming, top)
            if not os.path.isdir(extracted) or os.path.islink(extracted):
                raise RuntimeError(f"В архиве не найден ожидаемый каталог сборки '{top}'")

            # +x на *.sh до того, как сборка станет видна под своим именем (см. docstring)
            changed = ensure_scripts_executable(extracted, log=log)

            _install_build(settings, extracted, target, install_name, log)
            log(f"Сборка '{install_name}' распакована в {target}")
            detail = f"build={install_name}"
            if install_name != build_name:
                detail += f" archive_build={build_name}"
            audit_log.log_action("release-extract", "OK", detail, settings.audit_log_path, log=log)
            if changed:
                audit_log.log_action("chmod-scripts", "OK", f"build={install_name} count={len(changed)}",
                                     settings.audit_log_path, log=log)
        finally:
            shutil.rmtree(incoming, ignore_errors=True)

        if pre_switch_check is not None:
            rc = pre_switch_check(target)
            if rc:
                raise PreflightFailed(
                    f"preflight сборки '{install_name}' не пройден: current НЕ переключён, сборка лежит в "
                    f"{target} неактивной; исправьте причину и повторите release (или switch {install_name})")
        switch_to_build(settings, install_name, log=log)
        audit_log.log_action("release-finish", "OK", detail, settings.audit_log_path, log=log)
        return install_name
    except Exception as e:
        audit_log.log_action("release", "FAIL", str(e), settings.audit_log_path, log=log)
        raise
