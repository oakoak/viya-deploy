"""
Формат сборки и операции над архивом — упаковка И распаковка в ОДНОМ модуле.

Именно это даёт гарантию, к которой мы стремимся: сборщик и разворачиватель — один код,
один формат, одна FORMAT_VERSION. Сборщик физически не может записать манифест, который
разворачиватель не прочитает.

Архив: build-<name>.tar.gz, внутри один верхний каталог <name>/, а в нём:
    <name>/<content_dir>/... - каталоги верхнего уровня репозитория из deploy.yaml: content_dirs
                               (без deploy.yaml — legacy env/ и jobs/)
    <name>/deploy.yaml       - проектный конфиг, если он есть в git-ref
    <name>/BUILD_INFO        - метаданные сборки (KEY=VALUE)
"""
import copy
import io
import os
import shutil
import subprocess
import tarfile
import tempfile

from amldeploy import legacy
from amldeploy.version import FORMAT_VERSION, SUPPORTED_FORMAT_VERSIONS, TOOL_VERSION

BUILD_INFO_NAME = "BUILD_INFO"
# tarfile filters (PEP 706) есть в 3.12+ и бэкпортах 3.8.17+; на сервере 3.8.8 их нет
_HAS_TAR_FILTERS = hasattr(tarfile, "data_filter")


def format_build_info(build_name, commit, date_iso):
    return (
        f"BUILD_NAME={build_name}\n"
        f"FORMAT_VERSION={FORMAT_VERSION}\n"
        f"TOOL_VERSION={TOOL_VERSION}\n"
        f"BUILD_COMMIT={commit}\n"
        f"BUILD_DATE={date_iso}\n"
    )


def parse_build_info(text):
    info = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        key, _, value = line.partition("=")
        info[key.strip()] = value.strip()
    return info


def check_format_version(info):
    """FORMAT_VERSION из BUILD_INFO обязана входить в SUPPORTED_FORMAT_VERSIONS инструмента
    (v2 — сборки инструмента до фазы 1, нужны для отката). Бросает RuntimeError иначе."""
    got = info.get("FORMAT_VERSION")
    if str(got) not in {str(v) for v in SUPPORTED_FORMAT_VERSIONS}:
        supported = ", ".join(str(v) for v in SUPPORTED_FORMAT_VERSIONS)
        raise RuntimeError(
            f"Версия формата сборки FORMAT_VERSION={got!r} не поддерживается инструментом "
            f"(поддерживаются: {supported}). Разворачивание отменено, диск не тронут. Обновите "
            f"инструмент на сервере или пересоберите архив совместимым инструментом."
        )


def _within(base, target):
    base = os.path.abspath(base)
    target = os.path.abspath(target)
    return target == base or target.startswith(base + os.sep)


# git archive применяет к файлам eol-преобразования рабочей копии: с `* text=auto` и core.autocrlf=true
# (типично для Windows) в архив попал бы CRLF вместо закоммиченного LF. Отключаем это для сборки; явный
# `eol=crlf` в .gitattributes остаётся в силе — проверка всё равно идёт по распакованному архиву.
GIT_ARCHIVE_CONFIG = ("-c", "core.autocrlf=false", "-c", "core.eol=lf")


def git_archive_dirs(git_ref, dirs, repo_root):
    """tar-байты путей dirs (каталоги и отдельные файлы) из git-ref (git archive) — только
    закоммиченное, без рабочих правок и мусора, без eol-преобразований рабочей копии."""
    cmd = ["git", *GIT_ARCHIVE_CONFIG, "archive", "--format=tar", git_ref, "--", *dirs]
    result = subprocess.run(cmd, cwd=repo_root, check=True, stdout=subprocess.PIPE)
    return result.stdout


def _reject_symlinks(content_root):
    """Симлинк в упаковываемом дереве — ошибка: tarfile.add положил бы его как SYMTYPE, и
    extract_archive отклонил бы весь архив уже на сервере. Ловим это при build, до записи архива."""
    found = []
    for root, dirs, files in os.walk(content_root):
        for entry in dirs + files:
            full = os.path.join(root, entry)
            if os.path.islink(full):
                found.append(os.path.relpath(full, content_root).replace(os.sep, "/"))
    if found:
        raise RuntimeError(
            "В сборке есть симлинки, архив не собран (на сервере принимаются только обычные файлы "
            "и каталоги): " + ", ".join(sorted(found))
        )


def write_archive(archive_path, build_name, content_root, build_info_text):
    """Собрать build-<name>.tar.gz из каталога content_root (его содержимое ложится под <name>/) + BUILD_INFO.
    Вынесено отдельно от git, чтобы упаковку можно было тестировать без git-репозитория."""
    _reject_symlinks(content_root)
    out_dir = os.path.dirname(os.path.abspath(archive_path))
    os.makedirs(out_dir, exist_ok=True)
    with tarfile.open(archive_path, "w:gz") as out:
        for root, dirs, files in os.walk(content_root):
            dirs.sort()
            for fn in sorted(files):
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, content_root).replace(os.sep, "/")
                out.add(full, arcname=f"{build_name}/{rel}")
        data = build_info_text.encode("utf-8")
        info_member = tarfile.TarInfo(f"{build_name}/{BUILD_INFO_NAME}")
        info_member.size = len(data)
        out.addfile(info_member, io.BytesIO(data))
    return archive_path


def build_from_git(git_ref, build_name, commit, date_iso, out_dir, repo_root, content_dirs=None,
                   extra_files=(), validate=None):
    """content_dirs — каталоги верхнего уровня (из deploy.yaml; по умолчанию legacy env/ и jobs/),
    extra_files — отдельные файлы корня репозитория (deploy.yaml). validate(каталог) вызывается на
    распакованном содержимом ДО записи архива: проверяются ровно те байты, что попадут в сборку."""
    content_dirs = list(content_dirs or legacy.CONTENT_DIRS)
    tar_bytes = git_archive_dirs(git_ref, content_dirs + list(extra_files), repo_root)
    tmp = tempfile.mkdtemp()
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as src:
            src.extractall(tmp)  # пути от git — repo-relative (env/..., jobs/...), доверенные
        if validate is not None:
            validate(tmp)
        info = format_build_info(build_name, commit, date_iso)
        archive_path = os.path.join(out_dir, f"build-{build_name}.tar.gz")
        return write_archive(archive_path, build_name, tmp, info)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _normalize_member_name(name):
    """Путь элемента архива -> кортеж компонентов. Отказ на абсолютные пути, `..`, пустые и
    Windows-подобные имена. Компоненты `.` и пустые (`a//b`, `./a`) отбрасываются."""
    if not name or name.startswith("/") or "\\" in name or "\0" in name:
        raise RuntimeError(f"Небезопасный путь в архиве: {name!r}")
    parts = tuple(p for p in name.split("/") if p not in ("", "."))
    if not parts or ".." in parts or ":" in parts[0]:
        raise RuntimeError(f"Небезопасный путь в архиве: {name!r}")
    return parts


def _safe_members(tar):
    """Проверить ВСЕ элементы архива до какой-либо записи на диск.

    Возвращает (top, members): имя единственного верхнего каталога и список ОЧИЩЕННЫХ копий
    TarInfo (нормализованное имя, владелец текущего процесса, права без setuid/setgid/sticky).
    Допускаются только обычные файлы и каталоги; любые ссылки, device, fifo — RuntimeError.
    """
    members = tar.getmembers()
    if not members:
        raise RuntimeError("Архив пуст, разворачивание отменено")
    top = None
    safe = []
    # на Windows (сборочная машина) getuid нет — владелец там не применяется
    uid = os.getuid() if hasattr(os, "getuid") else 0
    gid = os.getgid() if hasattr(os, "getgid") else 0
    files, dirs = set(), set()
    for member in members:
        parts = _normalize_member_name(member.name)
        if member.isdir():
            mode = 0o755
        elif member.isfile():  # isfile() == isreg(): REGTYPE/AREGTYPE/CONTTYPE, без ссылок
            if len(parts) < 2:
                raise RuntimeError(f"Файл вне каталога сборки в архиве: {member.name!r}")
            mode = 0o755 if member.mode & 0o100 else 0o644
        else:
            raise RuntimeError(
                f"Недопустимый тип элемента в архиве (разрешены только файлы и каталоги): {member.name!r}"
            )
        if top is None:
            top = parts[0]
        elif parts[0] != top:
            raise RuntimeError(f"В архиве более одного верхнего каталога: {top!r} и {parts[0]!r}")
        path = "/".join(parts)
        # конфликт файл/каталог (файл `a`, затем `a/b`) сломал бы распаковку на полпути
        if path in (dirs if member.isfile() else files) or any(
                "/".join(parts[:i]) in files for i in range(1, len(parts))):
            raise RuntimeError(f"Конфликт файла и каталога в архиве: {member.name!r}")
        (files if member.isfile() else dirs).add(path)
        clean = copy.copy(member)
        clean.name = path
        clean.mode = mode
        clean.uid, clean.gid = uid, gid
        clean.uname, clean.gname = "", ""
        safe.append(clean)
    return top, safe


def read_build_info_from_archive(archive_path):
    """Вернуть (top_dir, info) — имя верхнего каталога и разобранный BUILD_INFO. Без полной распаковки.
    Архив целиком проходит ту же проверку, что и при распаковке; BUILD_INFO берётся строго из <top>/BUILD_INFO."""
    with tarfile.open(archive_path, "r:gz") as tar:
        top, members = _safe_members(tar)
        wanted = f"{top}/{BUILD_INFO_NAME}"
        found = [m for m in members if m.name == wanted]
        if not found or not found[-1].isfile():
            raise RuntimeError(f"В архиве отсутствует {wanted}, разворачивание отменено")
        # при дубликатах tar при распаковке оставляет последний — читаем его же
        text = tar.extractfile(found[-1]).read().decode("utf-8")
        return top, parse_build_info(text)


def extract_archive(archive_path, dest_parent):
    """Безопасная распаковка в dest_parent (рассчитано на Python 3.8 без tarfile filters).

    Сначала проверяются все элементы (_safe_members), и только потом что-либо пишется на диск:
    только файлы и каталоги, без абсолютных путей и `..`, всё под одним верхним каталогом,
    владелец — текущий процесс, права 0755/0644. Если интерпретатор поддерживает filters,
    дополнительно применяется filter='data'. Возвращает имя верхнего каталога."""
    with tarfile.open(archive_path, "r:gz") as tar:
        top, members = _safe_members(tar)
        for member in members:
            if not _within(dest_parent, os.path.join(dest_parent, member.name)):
                raise RuntimeError(f"Небезопасный путь в архиве: {member.name}")
        os.makedirs(dest_parent, exist_ok=True)
        kwargs = {"filter": "data"} if _HAS_TAR_FILTERS else {}
        tar.extractall(dest_parent, members=members, numeric_owner=True, **kwargs)
    return top
